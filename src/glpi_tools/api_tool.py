"""GlpiApiTool ("Operar no GLPI"): acesso geral à API REST do GLPI — ler, listar, buscar,
ver subitens, criar, atualizar e (se liberado) excluir qualquer tipo de item.

O GLPI aplica as permissões do perfil do usuário dono de GLPI_USER_TOKEN. Além disso,
quem monta a crew pode restringir ações e tipos de item (allowed_actions,
allowed_itemtypes). Excluir vem desligado; purgar (apagar sem lixeira) exige allow_purge.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Literal, Optional, Type, Union

from crewai.tools import BaseTool, EnvVar, ToolFailure
from pydantic import BaseModel, Field

from ._http import DEFAULT_GLPI_BASE_URL, DEFAULT_SSL_UNVERIFIED_HOSTS, glpi_env_vars, glpi_error
from .tickets import _GlpiReadTool

Action = Literal["ler", "listar", "buscar", "subitens", "opcoes_busca", "criar", "atualizar", "excluir"]
READ_ACTIONS = ["ler", "listar", "buscar", "subitens", "opcoes_busca"]
WRITE_ACTIONS = ["criar", "atualizar"]
_ITEMTYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,63}$")


class GlpiApiInput(BaseModel):
    acao: Action = Field(
        ...,
        description=(
            "'ler' (um item pelo id), 'listar' (itens do tipo), 'buscar' (busca com critérios em "
            "parametros), 'subitens' (itens ligados a um item, ex.: acompanhamentos de um chamado), "
            "'opcoes_busca' (ids dos campos usados nos critérios de busca), 'criar', 'atualizar', 'excluir'."
        ),
    )
    itemtype: str = Field(
        ...,
        description=(
            "Tipo de item do GLPI, ex.: Ticket, ITILFollowup, TicketTask, ITILSolution, Computer, "
            "Monitor, Printer, User, Group, Entity, ITILCategory, Location, Document, Problem, Change."
        ),
    )
    id: Optional[int] = Field(None, description="ID do item (para ler, subitens, atualizar e excluir).")
    subitemtype: Optional[str] = Field(
        None, description="Para 'subitens': tipo ligado, ex.: ITILFollowup, TicketTask, Document_Item, Ticket_User."
    )
    dados: Optional[dict[str, Any]] = Field(
        None,
        description=(
            "Para criar/atualizar: campos do item, ex.: {'name': 'Título', 'content': 'Descrição'} "
            "ou {'status': 4}. Para acompanhamento: itemtype ITILFollowup com "
            "{'itemtype': 'Ticket', 'items_id': 123, 'content': 'texto'}."
        ),
    )
    parametros: Optional[dict[str, Any]] = Field(
        None,
        description=(
            "Parâmetros extras da API, ex.: {'range': '0-49', 'expand_dropdowns': true} ou critérios de "
            "busca {'criteria[0][field]': 12, 'criteria[0][searchtype]': 'equals', 'criteria[0][value]': 4}."
        ),
    )


class GlpiApiTool(_GlpiReadTool, BaseTool):
    name: str = "Operar no GLPI"
    description: str = (
        "Acesso geral à API do GLPI para qualquer tipo de item (chamados, acompanhamentos, tarefas, "
        "ativos, usuários, categorias...): ler, listar, buscar, ver subitens, criar e atualizar. "
        "Devolve o JSON do GLPI. Para as operações comuns em chamados, prefira as tools específicas "
        "('Consultar chamado do GLPI', 'Atualizar chamado do GLPI'). O GLPI aplica as permissões do "
        "perfil do usuário; recusas trazem a mensagem do GLPI."
    )
    args_schema: Type[BaseModel] = GlpiApiInput
    env_vars: list[EnvVar] = Field(default_factory=lambda: glpi_env_vars("obrigatório"))

    # ---- Travas (definidas por quem monta a crew) ----
    allowed_actions: list[str] = Field(
        default_factory=lambda: READ_ACTIONS + WRITE_ACTIONS,
        description="Ações liberadas. 'excluir' fica de fora por padrão.",
    )
    allowed_itemtypes: Optional[list[str]] = Field(
        default=None, description="Tipos de item liberados (ex.: ['Ticket', 'ITILFollowup']). None = todos."
    )
    allow_purge: bool = Field(
        default=False, description="Permite apagar sem lixeira (force_purge). Sem isso, excluir manda para a lixeira."
    )
    max_chars: int = Field(default=12000, description="Tamanho máximo da resposta devolvida ao agente.")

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
        acao: str,
        itemtype: str,
        id: Optional[int] = None,
        subitemtype: Optional[str] = None,
        dados: Optional[dict[str, Any]] = None,
        parametros: Optional[dict[str, Any]] = None,
    ) -> Union[str, ToolFailure]:
        if failure := self._check_configured() or self._validate(acao, itemtype, id, subitemtype, dados, parametros):
            return failure
        return self._call(lambda s, h: self._execute(s, h, acao, itemtype, id, subitemtype, dados, dict(parametros or {})))

    # ------------------------------------------------------------------
    def _validate(self, acao, itemtype, id, subitemtype, dados, parametros) -> Optional[ToolFailure]:
        def bad(msg: str, code: str = "invalid_argument") -> ToolFailure:
            return ToolFailure(message=msg, code=code)

        if acao not in self.allowed_actions:
            return bad(f"a ação '{acao}' não está liberada para esta crew (liberadas: {', '.join(self.allowed_actions)}).", "action_not_allowed")
        for value, label in [(itemtype, "itemtype"), (subitemtype, "subitemtype")]:
            if value is not None and not _ITEMTYPE.match(value):
                return bad(f"{label} inválido: '{value}'.")
        if self.allowed_itemtypes is not None:
            allowed = {t.lower() for t in self.allowed_itemtypes}
            for value in filter(None, [itemtype, subitemtype]):
                if value.lower() not in allowed:
                    return bad(f"o tipo '{value}' não está liberado para esta crew.", "itemtype_not_allowed")
        if acao in {"ler", "subitens", "atualizar", "excluir"} and not (id and id > 0):
            return bad(f"a ação '{acao}' precisa de id.")
        if acao == "subitens" and not subitemtype:
            return bad("a ação 'subitens' precisa de subitemtype.")
        if acao == "buscar" and not any(str(k).startswith("criteria") for k in (parametros or {})):
            return bad(
                "a ação 'buscar' precisa de critérios em parametros (ex.: {'criteria[0][field]': 12, "
                "'criteria[0][searchtype]': 'equals', 'criteria[0][value]': 'notold'}); sem eles o GLPI "
                "devolve todos os itens (centenas de milhares de chamados). Para listar os chamados atribuídos "
                "ao usuário desta automação, use a tool 'Buscar chamados do GLPI' com atribuidos_a_mim=true."
            )
        if acao in {"criar", "atualizar"} and not dados:
            return bad(f"a ação '{acao}' precisa de dados.")
        if acao == "excluir" and parametros and str(parametros.get("force_purge", "")).lower() in {"1", "true"} and not self.allow_purge:
            return bad("apagar sem lixeira (force_purge) não está liberado para esta crew.", "action_not_allowed")
        return None

    def _execute(self, s, h, acao, itemtype, id, subitemtype, dados, params) -> str:
        if acao in {"ler", "listar", "subitens"}:
            params.setdefault("expand_dropdowns", "true")
        if acao in {"listar", "subitens"}:
            params.setdefault("range", "0-19")
        if acao == "excluir":
            params.setdefault("force_purge", "false")
        params = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in params.items()}

        method, path, body = {
            "ler": ("GET", f"{itemtype}/{id}", None),
            "listar": ("GET", itemtype, None),
            "buscar": ("GET", f"search/{itemtype}", None),
            "subitens": ("GET", f"{itemtype}/{id}/{subitemtype}", None),
            "opcoes_busca": ("GET", f"listSearchOptions/{itemtype}", None),
            "criar": ("POST", itemtype, {"input": dados}),
            "atualizar": ("PUT", f"{itemtype}/{id}", {"input": dados}),
            "excluir": ("DELETE", f"{itemtype}/{id}", None),
        }[acao]

        response = self._glpi_call(s, h, method, path, params=params or None, json_body=body)
        with response:
            if response.status_code not in (200, 201, 206, 207):
                raise glpi_error(response)
            content_range = response.headers.get("Content-Range")
            try:
                data = response.json()
            except ValueError:
                data = response.text

        if acao == "opcoes_busca" and isinstance(data, dict):
            return self._format_search_options(itemtype, data)

        header = f"OK: {acao} {itemtype}" + (f"/{id}" if id else "") + (f"/{subitemtype}" if subitemtype else "")
        if content_range:
            header += f" (itens {content_range}; use parametros.range para paginar)"
        if acao == "excluir":
            header += " — enviado para a lixeira" if params.get("force_purge") == "false" else " — apagado definitivamente"
        return self._clip(header + "\n" + json.dumps(_unescape(data), ensure_ascii=False, indent=1))

    def _format_search_options(self, itemtype: str, data: dict) -> str:
        lines = [f"Campos de busca de {itemtype} (use o número em criteria[N][field]):"]
        for key, opt in data.items():
            if str(key).isdigit() and isinstance(opt, dict):
                lines.append(f"{key}: {opt.get('name')} ({opt.get('table')}.{opt.get('field')})")
        return self._clip("\n".join(lines))

    def _clip(self, text: str) -> str:
        if len(text) > self.max_chars:
            return text[: self.max_chars] + f"\n[... resposta cortada em {self.max_chars} caracteres; refine com parametros/range]"
        return text


def _unescape(value: Any) -> Any:
    """O GLPI devolve textos com entidades HTML (&#60;p&#62;); deixa legíveis."""
    if isinstance(value, str):
        return html.unescape(value)
    if isinstance(value, list):
        return [_unescape(v) for v in value]
    if isinstance(value, dict):
        return {k: _unescape(v) for k, v in value.items()}
    return value
