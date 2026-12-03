"""GlpiTicketUpdateTool ("Atualizar chamado do GLPI"): as alterações mais comuns num
chamado — adicionar acompanhamento, registrar solução e mudar status.

O que é permitido depende do perfil do usuário dono de GLPI_USER_TOKEN; recusas do
GLPI voltam como ToolFailure com a mensagem dele.
"""

from __future__ import annotations

import html
from typing import Any, Literal, Optional, Type, Union

import requests
from crewai.tools import BaseTool, EnvVar, ToolFailure
from pydantic import BaseModel, Field

from ._http import (
    DEFAULT_GLPI_BASE_URL,
    DEFAULT_SSL_UNVERIFIED_HOSTS,
    DownloadError,
    glpi_env_vars,
    glpi_error,
)
from .tickets import STATUS, _GlpiReadTool, _parse_ticket_id

Action = Literal["acompanhamento", "solucao", "status"]
NEW_STATUS = {"em_atendimento": 2, "pendente": 4, "fechado": 6}


class GlpiTicketUpdateInput(BaseModel):
    chamado: str = Field(..., description="Número do chamado (ex.: 326812) ou link dele no GLPI.")
    acao: Action = Field(
        ...,
        description=(
            "'acompanhamento' = adiciona um acompanhamento (precisa de texto); "
            "'solucao' = registra a solução (precisa de texto; o GLPI marca o chamado como Solucionado); "
            "'status' = muda o status para pendente, em atendimento ou fechado (precisa de status; "
            "texto opcional vira acompanhamento explicando)."
        ),
    )
    texto: Optional[str] = Field(None, description="Texto do acompanhamento ou da solução.")
    status: Optional[Literal["pendente", "em_atendimento", "fechado"]] = Field(
        None,
        description=(
            "Novo status quando acao='status'. 'fechado' encerra o chamado (normalmente depois de "
            "registrar a solução); o GLPI pode recusar, conforme o perfil."
        ),
    )
    privado: bool = Field(False, description="Acompanhamento privado (visível só para técnicos).")


class GlpiTicketUpdateTool(_GlpiReadTool, BaseTool):
    name: str = "Atualizar chamado do GLPI"
    description: str = (
        "Altera um chamado do GLPI: adiciona acompanhamento (acao='acompanhamento' + texto), "
        "registra solução (acao='solucao' + texto) ou muda o status para pendente, em atendimento ou fechado "
        "(acao='status' + status, texto opcional como justificativa). Confirma o resultado "
        "relendo o chamado. O que é permitido depende do perfil do usuário do GLPI."
    )
    args_schema: Type[BaseModel] = GlpiTicketUpdateInput
    env_vars: list[EnvVar] = Field(default_factory=lambda: glpi_env_vars("obrigatório"))

    # ---- Travas (definidas por quem monta a crew) ----
    allowed_actions: list[str] = Field(
        default_factory=lambda: ["acompanhamento", "solucao", "status"],
        description="Ações que esta crew pode usar.",
    )
    allow_private_followups: bool = True
    allowed_statuses: list[str] = Field(
        default_factory=lambda: ["pendente", "em_atendimento", "fechado"],
        description="Status que a ação 'status' pode aplicar (tire 'fechado' para proibir fechar chamados).",
    )

    # ---- Conexão ----
    glpi_base_url: Optional[str] = DEFAULT_GLPI_BASE_URL
    glpi_app_token: Optional[str] = Field(default=None, repr=False)
    glpi_user_token: Optional[str] = Field(default=None, repr=False)
    timeout: float = 30.0
    max_retries: int = 2
    max_redirects: int = 5
    allow_private_networks: bool = False
    ssl_unverified_hosts: list[str] = Field(default_factory=lambda: list(DEFAULT_SSL_UNVERIFIED_HOSTS))

    def _run(
        self,
        chamado: str,
        acao: str,
        texto: Optional[str] = None,
        status: Optional[str] = None,
        privado: bool = False,
    ) -> Union[str, ToolFailure]:
        if failure := self._check_configured():
            return failure
        if acao not in self.allowed_actions:
            return ToolFailure(
                message=f"a ação '{acao}' não está liberada para esta crew (liberadas: {', '.join(self.allowed_actions)}).",
                code="action_not_allowed",
            )
        tid = _parse_ticket_id(chamado)
        if tid is None:
            return ToolFailure(message=f"'{chamado}' não é um número ou link de chamado do GLPI.", code="invalid_ticket")
        texto = (texto or "").strip()
        if acao in {"acompanhamento", "solucao"} and not texto:
            return ToolFailure(message=f"a ação '{acao}' precisa de texto.", code="invalid_argument")
        if acao == "status" and status not in NEW_STATUS:
            return ToolFailure(
                message="a ação 'status' precisa de status='pendente', 'em_atendimento' ou 'fechado'.",
                code="invalid_argument",
            )
        if acao == "status" and status not in self.allowed_statuses:
            return ToolFailure(
                message=f"o status '{status}' não está liberado para esta crew (liberados: {', '.join(self.allowed_statuses)}).",
                code="action_not_allowed",
            )
        if privado and not self.allow_private_followups:
            return ToolFailure(message="acompanhamentos privados não estão liberados para esta crew.", code="action_not_allowed")
        return self._call(lambda s, h: self._apply(s, h, tid, acao, texto, status, privado))

    # ------------------------------------------------------------------
    def _apply(self, s, h, tid: int, acao: str, texto: str, status: Optional[str], privado: bool) -> str:
        before = self._ticket_status(s, h, tid)  # confirma que o chamado existe e é visível
        link = f"- Link: {self._base()}/front/ticket.form.php?id={tid}"
        lines: list[str] = []
        if acao == "acompanhamento":
            fid = self._add_followup(s, h, tid, texto, privado)
            lines.append(f"Acompanhamento #{fid} adicionado ao chamado #{tid}" + (" (privado)." if privado else "."))
        elif acao == "solucao":
            sid = self._create(s, h, "ITILSolution", {"itemtype": "Ticket", "items_id": tid, "content": _to_html(texto)})
            lines.append(f"Solução #{sid} registrada no chamado #{tid}.")
        else:
            return self._change_status(s, h, tid, before, NEW_STATUS[status], texto, privado, link)
        after = self._ticket_status(s, h, tid)
        lines += [f"- Status atual: {STATUS.get(after, after)}", link]
        return "\n".join(lines)

    def _change_status(self, s, h, tid: int, before: Any, wanted: int, texto: str, privado: bool, link: str) -> str:
        closing = wanted == NEW_STATUS["fechado"]
        if closing and before == wanted:
            return f"O chamado #{tid} já está fechado; nada foi alterado.\n{link}"
        # Chamado fechado não recebe acompanhamento: a justificativa vem antes do fechamento.
        fid = self._add_followup(s, h, tid, texto, privado) if texto and closing else None
        try:
            self._update(s, h, "Ticket", tid, {"status": wanted})
        except DownloadError as exc:
            if fid is None:
                raise
            raise DownloadError(
                f"a justificativa JÁ foi registrada no acompanhamento #{fid}, mas o chamado #{tid} não foi "
                f"fechado: {exc}. Não repita o texto; para tentar de novo, use status='fechado' sem texto.",
                code=exc.code,
                retryable=False,
            ) from None
        if texto and fid is None:
            fid = self._add_followup(s, h, tid, texto, privado)
        after = self._ticket_status(s, h, tid)
        if after == wanted:
            lines = [f"Status do chamado #{tid} alterado de '{STATUS.get(before, before)}' para '{STATUS[wanted]}'."]
        else:
            lines = [
                f"O GLPI aceitou o pedido, mas o chamado #{tid} NÃO ficou '{STATUS[wanted]}': continua "
                f"'{STATUS.get(after, after)}' (regras do GLPI ou do perfil)."
            ]
        if fid is not None:
            lines.append(f"Justificativa registrada no acompanhamento #{fid}.")
        lines += [f"- Status atual: {STATUS.get(after, after)}", link]
        return "\n".join(lines)

    def _ticket_status(self, s, h, tid: int) -> Any:
        response = self._glpi_call(s, h, "GET", f"Ticket/{tid}")
        with response:
            if response.status_code != 200:
                err = glpi_error(response)
                if err.code == "glpi_not_found":
                    raise DownloadError(f"o chamado {tid} não existe no GLPI.", code="glpi_not_found")
                if err.code == "glpi_access_denied":
                    raise DownloadError(
                        f"o usuário do GLPI não tem acesso ao chamado {tid} (o perfil dele limita quais chamados pode ver).",
                        code="glpi_access_denied",
                    )
                raise err
            return response.json().get("status")

    def _add_followup(self, s, h, tid: int, texto: str, privado: bool) -> Any:
        return self._create(
            s, h, "ITILFollowup",
            {"itemtype": "Ticket", "items_id": tid, "content": _to_html(texto), "is_private": int(privado)},
        )

    def _create(self, s, h, itemtype: str, data: dict) -> Any:
        response = self._glpi_call(s, h, "POST", itemtype, json_body={"input": data})
        with response:
            if response.status_code not in (200, 201):
                raise glpi_error(response)
            body = response.json()
        if isinstance(body, list):
            body = body[0] if body else {}
        if not isinstance(body, dict) or not body.get("id"):
            raise DownloadError(f"o GLPI não confirmou a criação de {itemtype}: {str(body)[:300]}", code="glpi_bad_response")
        return body["id"]

    def _update(self, s, h, itemtype: str, item_id: int, data: dict) -> None:
        response = self._glpi_call(s, h, "PUT", f"{itemtype}/{item_id}", json_body={"input": data})
        with response:
            if response.status_code not in (200, 207):
                raise glpi_error(response)
            body = response.json()
        results = body if isinstance(body, list) else [body]
        for result in results:
            if isinstance(result, dict) and result.get(str(item_id)) is False:
                raise DownloadError(
                    f"o GLPI recusou a alteração de {itemtype} {item_id}: {result.get('message') or 'sem detalhes'}",
                    code="glpi_update_refused",
                )


def _to_html(text: str) -> str:
    """Texto simples -> HTML do GLPI, preservando parágrafos e quebras de linha."""
    paragraphs = [p for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
    return "".join(f"<p>{html.escape(p.strip()).replace(chr(10), '<br>')}</p>" for p in paragraphs)
