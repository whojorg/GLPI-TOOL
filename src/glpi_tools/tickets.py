"""Tools de leitura de chamados do GLPI (API REST).

- GlpiTicketTool ("Consultar chamado do GLPI"): dados, pessoas, descrição,
  acompanhamentos, tarefas, solução e anexos (com link para a tool de download).
- GlpiTicketSearchTool ("Buscar chamados do GLPI"): busca por texto e status.

Somente leitura. O que cada chamada enxerga depende do perfil do usuário dono de
GLPI_USER_TOKEN (um perfil Self-Service, por exemplo, só vê os próprios chamados).
"""

from __future__ import annotations

import html
import re
from typing import Any, Literal, Optional, Type, Union
from urllib.parse import parse_qs, urlparse

import requests
from crewai.tools import BaseTool, EnvVar, ToolFailure
from pydantic import BaseModel, Field

from ._http import (
    DEFAULT_GLPI_BASE_URL,
    DEFAULT_SSL_UNVERIFIED_HOSTS,
    DownloadError,
    HttpMixin,
    glpi_env_vars,
)

STATUS = {
    1: "Novo",
    2: "Em atendimento (atribuído)",
    3: "Em atendimento (planejado)",
    4: "Pendente",
    5: "Solucionado",
    6: "Fechado",
}
LEVEL = {1: "Muito baixa", 2: "Baixa", 3: "Média", 4: "Alta", 5: "Muito alta", 6: "Crítica"}
TICKET_TYPE = {1: "Incidente", 2: "Requisição"}
ACTOR_TYPE = {1: "Requerentes", 2: "Técnicos", 3: "Observadores"}

# Valor do critério de status (campo 12) na busca do GLPI.
STATUS_FILTER = {
    "abertos": "notold",
    "novo": "1",
    "em_atendimento": "process",
    "pendente": "4",
    "solucionado": "5",
    "fechado": "6",
    "encerrados": "old",
    "todos": "all",
}
# IDs padrão das opções de busca de Ticket no GLPI.
F_NAME, F_ID, F_PRIORITY, F_CATEGORY, F_STATUS, F_OPENED, F_UPDATED, F_CONTENT = (
    1, 2, 3, 7, 12, 15, 19, 21,
)
F_TECHNICIAN = 5  # técnico atribuído (aceita o valor especial 'myself')


class _GlpiReadTool(HttpMixin):
    """Partes comuns das tools de chamados (não é uma tool)."""

    def _call(self, func) -> Union[str, ToolFailure]:
        try:
            with requests.Session() as session:
                session.headers["User-Agent"] = "CrewAI-GlpiTools/1.0"
                with self._glpi_session(session) as headers:
                    return func(session, headers)
        except DownloadError as exc:
            return ToolFailure(message=f"Falha no GLPI: {exc}", code=exc.code, retryable=exc.retryable)
        except requests.RequestException as exc:
            return ToolFailure(message=f"Falha de rede no GLPI: {exc}", code="network_error", retryable=True)

    def _base(self) -> str:
        return (self.glpi_base_url or "").rstrip("/")

    def _check_configured(self) -> Optional[ToolFailure]:
        if not self.glpi_base_url:
            return ToolFailure(message="glpi_base_url não configurado.", code="glpi_not_configured")
        return None


class GlpiTicketInput(BaseModel):
    chamado: str = Field(
        ...,
        description=(
            "Número do chamado (ex.: 326812) ou link dele no GLPI "
            "(ex.: https://glpi.ints.org.br/front/ticket.form.php?id=326812)."
        ),
    )


class GlpiTicketTool(_GlpiReadTool, BaseTool):
    name: str = "Consultar chamado do GLPI"
    description: str = (
        "Lê um chamado do GLPI pelo número: título, status, prioridade, categoria, datas, "
        "requerentes, técnicos, descrição, acompanhamentos, tarefas, solução e a lista de "
        "anexos do chamado e dos acompanhamentos públicos, com a origem (e o autor), a data de cada "
        "um e o total no cabeçalho. Cada anexo vem com um link que pode ser baixado com a tool "
        "'Baixar anexo do GLPI'. Somente leitura."
    )
    args_schema: Type[BaseModel] = GlpiTicketInput
    env_vars: list[EnvVar] = Field(default_factory=lambda: glpi_env_vars("obrigatório"))

    # ---- Configuração ----
    glpi_base_url: Optional[str] = DEFAULT_GLPI_BASE_URL
    glpi_app_token: Optional[str] = Field(default=None, repr=False)
    glpi_user_token: Optional[str] = Field(default=None, repr=False)
    max_items: int = Field(default=30, description="Máximo de acompanhamentos/tarefas/soluções listados (os mais recentes).")
    max_documents: int = Field(
        default=500, description="Máximo de anexos listados (os mais recentes); o total sempre aparece no cabeçalho."
    )
    include_private_followup_documents: bool = Field(
        default=False,
        description=(
            "Lista também os anexos de acompanhamentos privados (notas internas da equipe). "
            "Por padrão eles só são contados, para não serem tratados como documentos do requerente."
        ),
    )
    max_chars: int = Field(default=4000, description="Máximo de caracteres por texto (descrição, acompanhamento...).")
    timeout: float = 30.0
    max_retries: int = 2
    max_redirects: int = 5
    allow_private_networks: bool = False
    ssl_unverified_hosts: list[str] = Field(default_factory=lambda: list(DEFAULT_SSL_UNVERIFIED_HOSTS))

    def _run(self, chamado: str) -> Union[str, ToolFailure]:
        if failure := self._check_configured():
            return failure
        ticket_id = _parse_ticket_id(chamado)
        if ticket_id is None:
            return ToolFailure(
                message=f"'{chamado}' não é um número de chamado nem um link de chamado do GLPI.",
                code="invalid_ticket",
            )
        return self._call(lambda s, h: self._render(s, h, ticket_id))

    # ------------------------------------------------------------------
    def _render(self, session: requests.Session, headers: dict[str, str], tid: int) -> str:
        try:
            t = self._glpi_get_json(session, headers, f"Ticket/{tid}", {"expand_dropdowns": "true"})
        except DownloadError as exc:
            if exc.code in {"http_401", "http_403"}:
                raise DownloadError(
                    f"o usuário do GLPI não tem acesso ao chamado {tid} (o perfil dele limita "
                    "quais chamados pode ver).",
                    code="glpi_access_denied",
                ) from None
            if exc.code == "http_404":
                raise DownloadError(f"o chamado {tid} não existe no GLPI.", code="glpi_not_found") from None
            raise

        sub = lambda item: self._sub_items(session, headers, tid, item)  # noqa: E731
        actors, groups = sub("Ticket_User"), sub("Group_Ticket")
        followups, tasks, solutions = sub("ITILFollowup"), sub("TicketTask"), sub("ITILSolution")
        documents = self._documents(session, headers, tid, followups)

        out = [
            f"Chamado #{tid} — {_txt(t.get('name'))}",
            f"- Link: {self._base()}/front/ticket.form.php?id={tid}",
            "- "
            + " | ".join(
                [
                    f"Status: {STATUS.get(t.get('status'), t.get('status'))}",
                    f"Tipo: {TICKET_TYPE.get(t.get('type'), t.get('type'))}",
                    f"Prioridade: {LEVEL.get(t.get('priority'), t.get('priority'))}",
                    f"Urgência: {LEVEL.get(t.get('urgency'), t.get('urgency'))}",
                ]
            ),
            f"- Categoria: {_txt(t.get('itilcategories_id')) or '-'} | Entidade: {_txt(t.get('entities_id')) or '-'}",
            "- "
            + " | ".join(
                f"{label}: {t[key]}"
                for label, key in [
                    ("Aberto em", "date"),
                    ("Atualizado em", "date_mod"),
                    ("Solucionado em", "solvedate"),
                    ("Fechado em", "closedate"),
                ]
                if t.get(key)
            ),
        ]
        out += self._actors_lines(actors, groups)
        out += ["", "## Descrição", self._clip(t.get("content")) or "(vazia)"]
        out += self._entries("Acompanhamentos", followups, "date")
        out += self._entries("Tarefas", tasks, "date")
        out += self._entries("Solução", solutions, "date_creation")
        out += self._documents_lines(documents, tid)
        return "\n".join(out)

    def _sub_items(self, session, headers, tid: int, item: str) -> Union[list, str]:
        """Lista de subitens, ou um texto explicando por que não foi possível ler."""
        try:
            data = self._glpi_get_json(
                session, headers, f"Ticket/{tid}/{item}", {"expand_dropdowns": "true", "range": "0-999"}
            )
        except DownloadError as exc:
            if exc.code in {"http_401", "http_403"}:
                return "sem permissão para ver"
            return f"não foi possível ler ({exc.code})"
        return data if isinstance(data, list) else []

    def _documents(self, session, headers, tid: int, followups) -> Union[dict, str]:
        """Anexos do chamado e dos acompanhamentos públicos, mais recentes por último.

        Num GLPI 10, o arquivo anexado num acompanhamento fica ligado ao ITILFollowup, não ao
        chamado; por isso os acompanhamentos são lidos um a um. Anexos de tarefas e soluções
        (itens da equipe técnica) não entram. Devolve um texto se nem os anexos do próprio
        chamado puderem ser lidos.
        """
        try:
            links = self._glpi_get_json(session, headers, f"Ticket/{tid}/Document_Item", {"range": "0-999"})
        except DownloadError as exc:
            return "sem permissão para ver" if exc.code in {"http_401", "http_403"} else f"não foi possível ler ({exc.code})"
        found: dict[str, dict] = {}

        def add(link: dict, origem: str, fallback_date: Any = None) -> None:
            docid = link.get("documents_id")
            if docid is None or str(docid) in found:
                return
            found[str(docid)] = {
                "id": docid,
                "origem": origem,
                "date": str(link.get("date_creation") or link.get("date") or fallback_date or ""),
                "inline": str(link.get("timeline_position")) == "-1",  # imagem colada no texto
            }

        for link in links if isinstance(links, list) else []:
            add(link, "no chamado")

        private: set[str] = set()
        failed: list[str] = []
        if isinstance(followups, str):
            failed.append(f"os acompanhamentos não puderam ser lidos ({followups})")
        pending = [f for f in followups if f.get("id") is not None] if isinstance(followups, list) else []
        for n, f in enumerate(pending):
            fid = f["id"]
            try:
                flinks = self._glpi_get_json(session, headers, f"ITILFollowup/{fid}/Document_Item", {"range": "0-999"})
            except DownloadError as exc:
                failed.append(f"#{fid} ({exc.code})")
                if exc.retryable:  # GLPI instável: não insiste nos demais (cada um já teve retentativas)
                    rest = len(pending) - n - 1
                    if rest:
                        failed.append(f"demais {rest} acompanhamento(s) não consultados")
                    break
                continue
            author = _txt(f.get("users_id"))
            for link in flinks if isinstance(flinks, list) else []:
                if f.get("is_private") and not self.include_private_followup_documents:
                    if link.get("documents_id") is not None and str(link["documents_id"]) not in found:
                        private.add(str(link["documents_id"]))
                    continue
                origem = f"no acompanhamento #{fid}" + (f" de {author}" if author else "")
                origem += " (privado)" if f.get("is_private") else ""
                add(link, origem, f.get("date"))

        names = self._document_names(session, headers, [d["id"] for d in found.values()])
        for d in found.values():
            d.update(names.get(str(d["id"]), {}))
        # Imagens coladas no texto (prints, logos de assinatura de e-mail) não são anexos de verdade.
        inline = {k for k, d in found.items() if d["inline"] and str(d.get("mime") or "").startswith("image/")}
        docs = sorted((d for k, d in found.items() if k not in inline), key=lambda d: d["date"])
        shown = docs[-self.max_documents :] if self.max_documents > 0 else []
        return {
            "docs": shown,
            "total": len(docs),
            "private": len(private - set(found)),
            "inline": len(inline),
            "failed": failed,
        }

    def _document_names(self, session, headers, ids: list) -> dict[str, dict]:
        """Nome do arquivo e tipo de cada documento, lidos em lotes com getMultipleItems.

        No GLPI, um único documento proibido ou inexistente derruba o lote inteiro: nesse caso
        o lote é dividido ao meio até isolar o documento. Com erro passageiro (5xx, 429, rede)
        a leitura para, e esses anexos ficam sem nome (o link de download continua valendo).
        """
        out: dict[str, dict] = {}
        state = {"stop": False}

        def read(chunk: list) -> None:
            if not chunk or state["stop"]:
                return
            params: dict[str, Any] = {}
            for k, docid in enumerate(chunk):
                params[f"items[{k}][itemtype]"] = "Document"
                params[f"items[{k}][items_id]"] = docid
            try:
                data = self._glpi_get_json(session, headers, "getMultipleItems", params)
            except DownloadError as exc:
                if exc.retryable:
                    state["stop"] = True
                elif len(chunk) > 1:
                    half = len(chunk) // 2
                    read(chunk[:half])
                    read(chunk[half:])
                return
            for d in data if isinstance(data, list) else []:
                if isinstance(d, dict) and d.get("id") is not None:
                    out[str(d["id"])] = {"name": d.get("filename") or d.get("name"), "mime": d.get("mime")}

        for start in range(0, len(ids), 50):
            read(ids[start : start + 50])
        return out

    def _actors_lines(self, actors, groups) -> list[str]:
        if isinstance(actors, str):
            return [f"- Pessoas: {actors}"]
        lines = []
        for code, label in ACTOR_TYPE.items():
            names = [_txt(a.get("users_id")) for a in actors if a.get("type") == code]
            names += [
                f"grupo {_txt(g.get('groups_id'))}"
                for g in (groups if isinstance(groups, list) else [])
                if g.get("type") == code
            ]
            if names:
                lines.append(f"- {label}: {', '.join(n for n in names if n)}")
        return lines

    def _entries(self, title: str, items, date_key: str) -> list[str]:
        if isinstance(items, str):
            return ["", f"## {title}", f"({items})"]
        if not items:
            return []
        items = sorted(items, key=lambda i: str(i.get(date_key) or ""))
        hidden = max(0, len(items) - self.max_items)
        out = ["", f"## {title} ({len(items)})"]
        if hidden:
            out.append(f"({hidden} mais antigos omitidos)")
        for i in items[-self.max_items :]:
            who = _txt(i.get("users_id")) or "?"
            extra = " (privado)" if i.get("is_private") else ""
            ident = f" #{i['id']}" if i.get("id") is not None else ""
            out += [f"[{i.get(date_key) or '?'}]{ident} {who}{extra}:", self._clip(i.get("content")) or "(sem texto)", ""]
        return out

    def _documents_lines(self, docs, tid: int) -> list[str]:
        if isinstance(docs, str):
            return ["", "## Anexos", f"({docs})"]
        items, total = docs["docs"], docs["total"]
        out = ["", f"## Anexos ({total}) — baixe com a tool 'Baixar anexo do GLPI'"]
        if docs["failed"]:
            shown_failed = docs["failed"][:5] + (
                [f"e mais {len(docs['failed']) - 5}"] if len(docs["failed"]) > 5 else []
            )
            out.append(
                "ATENÇÃO: lista incompleta — não foi possível ler os anexos dos acompanhamentos: "
                + ", ".join(shown_failed) + "."
            )
        if len(items) < total:
            out.append(
                f"(mostrando os {len(items)} mais recentes de {total}; lista incompleta: os mais antigos não foram listados)"
            )
        if not total and not docs["failed"]:
            out.append("(nenhum)")
        for d in items:
            label = d.get("name") or "(nome indisponível)"
            mime = f" ({d['mime']})" if d.get("mime") else ""
            out.append(
                f"- docid {d['id']}: {label}{mime} | {d['origem']} | {d.get('date') or '?'} → "
                f"{self._base()}/front/document.send.php?docid={d['id']}&tickets_id={tid}"
            )
        if docs["inline"]:
            out.append(f"({docs['inline']} imagem(ns) colada(s) no texto, como prints e assinaturas de e-mail, fora da lista e do total)")
        if docs["private"]:
            out.append(
                f"({docs['private']} anexo(s) de acompanhamentos privados — notas internas da equipe — fora da lista e do total; não os leia)"
            )
        return out

    def _clip(self, value: Any) -> str:
        text = _html_to_text(value)
        if len(text) > self.max_chars:
            text = text[: self.max_chars].rstrip() + f"\n[... texto cortado em {self.max_chars} caracteres]"
        return text


class GlpiTicketSearchInput(BaseModel):
    texto: Optional[str] = Field(
        None, description="Palavras procuradas no título ou na descrição do chamado (opcional)."
    )
    status: Literal[
        "abertos", "novo", "em_atendimento", "pendente", "solucionado", "fechado", "encerrados", "todos"
    ] = Field(
        "abertos",
        description=(
            "Filtro de status. 'abertos' = ainda não solucionados; 'encerrados' = solucionados "
            "ou fechados; 'todos' = sem filtro."
        ),
    )
    limite: int = Field(10, ge=1, le=50, description="Quantos chamados listar (1 a 50), mais recentes primeiro.")
    atribuidos_a_mim: bool = Field(
        False,
        description=(
            "true = lista só os chamados em que o usuário do GLPI configurado (o desta automação) é "
            "técnico atribuído. Use para listar a fila de trabalho antes de consultar os chamados."
        ),
    )
    pagina: int = Field(1, ge=1, description="Página da lista (1 = os mais recentes). Use quando o total passar do limite.")


class GlpiTicketSearchTool(_GlpiReadTool, BaseTool):
    name: str = "Buscar chamados do GLPI"
    description: str = (
        "Lista ou busca chamados do GLPI por status, texto (título/descrição) e, com "
        "atribuidos_a_mim=true, só os atribuídos ao usuário configurado; mostra número, status, "
        "título, categoria e datas, mais recentes primeiro, com o total. Para ver detalhes e anexos "
        "de um chamado, use depois a tool 'Consultar chamado do GLPI'. Somente leitura."
    )
    args_schema: Type[BaseModel] = GlpiTicketSearchInput
    env_vars: list[EnvVar] = Field(default_factory=lambda: glpi_env_vars("obrigatório"))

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
        texto: Optional[str] = None,
        status: str = "abertos",
        limite: int = 10,
        atribuidos_a_mim: bool = False,
        pagina: int = 1,
    ) -> Union[str, ToolFailure]:
        if failure := self._check_configured():
            return failure
        return self._call(
            lambda s, h: self._search(s, h, (texto or "").strip(), status, limite, bool(atribuidos_a_mim), max(1, int(pagina or 1)))
        )

    def _search(self, session, headers, texto: str, status: str, limite: int, mine: bool = False, pagina: int = 1) -> str:
        params = _search_params(texto, STATUS_FILTER[status], limite, mine, pagina)
        try:
            data = self._glpi_get_json(session, headers, "search/Ticket", params)
        except DownloadError as exc:
            if exc.code in {"http_401", "http_403"}:
                raise DownloadError("o usuário do GLPI não pode buscar chamados.", code="glpi_access_denied") from None
            raise
        if not isinstance(data, dict):
            raise DownloadError("resposta inesperada da busca do GLPI.", code="glpi_bad_response")
        rows = data.get("data") or []
        total = data.get("totalcount", len(rows))
        filtro = (
            f"status '{status}'"
            + (", atribuídos ao usuário configurado" if mine else "")
            + (f", texto '{texto}'" if texto else "")
        )
        if not rows:
            return f"Nenhum chamado encontrado ({filtro}" + (f", página {pagina}" if pagina > 1 else "") + ")."
        first = (pagina - 1) * limite + 1
        out = [
            f"{total} chamado(s) encontrado(s) ({filtro}); mostrando {first}-{first + len(rows) - 1}, "
            "mais recentes primeiro:"
        ]
        for r in rows:
            g = lambda f: r.get(str(f))  # noqa: E731
            st = g(F_STATUS)
            st = STATUS.get(int(st), st) if str(st).isdigit() else st
            pr = g(F_PRIORITY)
            pr = LEVEL.get(int(pr), pr) if str(pr).isdigit() else pr
            cat = _txt(g(F_CATEGORY))
            out.append(
                f"- #{g(F_ID)} [{st}] {_txt(g(F_NAME))} — prioridade {pr}"
                + (f", categoria {cat}" if cat else "")
                + f", aberto {g(F_OPENED)}, atualizado {g(F_UPDATED)}"
            )
        if str(total).isdigit() and first + len(rows) - 1 < int(total):
            out.append(f"Há mais chamados: repita com pagina={pagina + 1} (mesmos filtros) para ver os próximos.")
        out.append("Use 'Consultar chamado do GLPI' com o número para ver detalhes e anexos.")
        return "\n".join(out)


# ------------------------------------------------------------------ utilitários
def _parse_ticket_id(value: Union[str, int]) -> Optional[int]:
    text = str(value).strip().lstrip("#")
    if text.isdigit():
        return int(text) or None
    parsed = urlparse(text)
    if parsed.path.endswith("/front/ticket.form.php"):
        ticket = (parse_qs(parsed.query).get("id") or [""])[0]
        return int(ticket) if ticket.isdigit() and int(ticket) > 0 else None
    return None


def _search_params(texto: str, status_value: str, limite: int, mine: bool = False, pagina: int = 1) -> dict[str, str]:
    start = (max(1, pagina) - 1) * limite
    p: dict[str, str] = {
        "criteria[0][field]": str(F_STATUS),
        "criteria[0][searchtype]": "equals",
        "criteria[0][value]": status_value,
        "sort": str(F_UPDATED),
        "order": "DESC",
        "range": f"{start}-{start + limite - 1}",
    }
    if mine:  # técnico atribuído = o próprio usuário da sessão da API
        k = 2 if texto else 1
        p.update(
            {
                f"criteria[{k}][link]": "AND",
                f"criteria[{k}][field]": str(F_TECHNICIAN),
                f"criteria[{k}][searchtype]": "equals",
                f"criteria[{k}][value]": "myself",
            }
        )
    if texto:
        p.update(
            {
                "criteria[1][link]": "AND",
                "criteria[1][criteria][0][field]": str(F_NAME),
                "criteria[1][criteria][0][searchtype]": "contains",
                "criteria[1][criteria][0][value]": texto,
                "criteria[1][criteria][1][link]": "OR",
                "criteria[1][criteria][1][field]": str(F_CONTENT),
                "criteria[1][criteria][1][searchtype]": "contains",
                "criteria[1][criteria][1][value]": texto,
            }
        )
    for i, f in enumerate([F_ID, F_NAME, F_STATUS, F_PRIORITY, F_CATEGORY, F_OPENED, F_UPDATED]):
        p[f"forcedisplay[{i}]"] = str(f)
    return p


_BLOCK_END = re.compile(r"(?i)<\s*(br\s*/?|/p|/div|/li|/tr|/h[1-6])\s*>")
_TAG = re.compile(r"<[^>]+>")


def _html_to_text(value: Any) -> str:
    """O GLPI guarda HTML (às vezes com entidades escapadas); devolve texto simples."""
    if value is None:
        return ""
    text = html.unescape(str(value))
    if "<" in text:
        text = _BLOCK_END.sub("\n", text)
        text = _TAG.sub("", text)
        text = html.unescape(text)
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _txt(value: Any) -> str:
    return _html_to_text(value) if value not in (None, 0, "0") else ""
