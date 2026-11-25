"""Tools de chamados do GLPI contra um GLPI simulado."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from crewai.tools import ToolFailure

from glpi_tools import GlpiTicketSearchTool, GlpiTicketTool
from glpi_tools.tickets import _html_to_text, _parse_ticket_id

APP, USER, SESSION = "app-x", "user-y", "sess-z"

TICKET = {
    "id": 100,
    "name": "Impressora do 2&#186; andar sem toner",
    "content": "&#60;p&#62;A impressora &#60;b&#62;HP&#60;/b&#62; parou.&#60;/p&#62;&#60;p&#62;Linha 2&#60;/p&#62;",
    "status": 4,
    "type": 1,
    "priority": 3,
    "urgency": 4,
    "itilcategories_id": "Infra &gt; Impressoras",
    "entities_id": "INTS",
    "date": "2026-11-10 09:00:00",
    "date_mod": "2026-11-20 15:30:00",
    "solvedate": None,
    "closedate": None,
}
SUB = {
    "Ticket_User": [
        {"users_id": "Maria Silva", "type": 1},
        {"users_id": "João Técnico", "type": 2},
    ],
    "Group_Ticket": [{"groups_id": "Suporte N1", "type": 2}],
    "ITILFollowup": [
        {"date": "2026-11-12 10:00:00", "users_id": "João Técnico", "content": "&#60;p&#62;Pedido feito&#60;/p&#62;", "is_private": 0},
        {"date": "2026-11-11 08:00:00", "users_id": "Maria Silva", "content": "Alguma novidade?", "is_private": 0},
        {"date": "2026-11-13 11:00:00", "users_id": "João Técnico", "content": "nota interna", "is_private": 1},
    ],
    "ITILSolution": [],
    "Document_Item": [{"documents_id": 55}, {"documents_id": 56}],
}


class _FakeGlpi(BaseHTTPRequestHandler):
    last_search: dict = {}
    killed: int = 0

    def log_message(self, *args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path, h = parsed.path.removeprefix("/apirest.php/"), self.headers
        if path == "initSession":
            ok = h.get("App-Token") == APP and h.get("Authorization") == f"user_token {USER}"
            return self._json(200, {"session_token": SESSION}) if ok else self._json(401, ["ERROR"])
        if h.get("Session-Token") != SESSION:
            return self._json(401, ["ERROR_SESSION_TOKEN_INVALID"])
        if path == "killSession":
            _FakeGlpi.killed += 1
            return self._json(200, [])
        if path == "Ticket/100":
            return self._json(200, TICKET)
        if path == "Ticket/100/TicketTask":
            return self._json(403, ["ERROR_RIGHT_MISSING"])
        if path.startswith("Ticket/100/"):
            return self._json(200, SUB.get(path.split("/")[-1], []))
        if path == "Document/55":
            return self._json(200, {"filename": "toner.pdf", "mime": "application/pdf"})
        if path == "Document/56":
            return self._json(403, ["ERROR_RIGHT_MISSING"])
        if path == "Ticket/200":
            return self._json(403, ["ERROR_RIGHT_MISSING"])
        if path == "search/Ticket":
            _FakeGlpi.last_search = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            return self._json(200, {
                "totalcount": 7,
                "count": 2,
                "data": [
                    {"2": 100, "1": "Impressora sem toner", "12": 4, "3": 3, "7": "Infra > Impressoras",
                     "15": "2026-11-10 09:00:00", "19": "2026-11-20 15:30:00"},
                    {"2": 101, "1": "Acesso VPN", "12": 2, "3": 5, "7": None,
                     "15": "2026-11-18 10:00:00", "19": "2026-11-19 12:00:00"},
                ],
            })
        return self._json(404, ["ERROR_ITEM_NOT_FOUND"])


@pytest.fixture(scope="module")
def glpi():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGlpi)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _FakeGlpi.killed = 0
    _FakeGlpi.last_search = {}
    monkeypatch.delenv("GLPI_APP_TOKEN", raising=False)
    monkeypatch.delenv("GLPI_USER_TOKEN", raising=False)
    monkeypatch.delenv("GLPI_PROFILE", raising=False)


def _kw(glpi):
    return dict(glpi_base_url=glpi, allow_private_networks=True, max_retries=0,
                glpi_app_token=APP, glpi_user_token=USER)


def test_consulta_chamado_completo(glpi):
    out = GlpiTicketTool(**_kw(glpi)).run(chamado="100")
    assert isinstance(out, str), out
    assert "Chamado #100 — Impressora do 2º andar sem toner" in out
    assert "Status: Pendente | Tipo: Incidente | Prioridade: Média | Urgência: Alta" in out
    assert "Categoria: Infra > Impressoras | Entidade: INTS" in out
    assert "Requerentes: Maria Silva" in out
    assert "Técnicos: João Técnico, grupo Suporte N1" in out
    assert "A impressora HP parou.\nLinha 2" in out  # HTML escapado convertido em texto
    assert "## Acompanhamentos (3)" in out
    assert out.index("Alguma novidade?") < out.index("Pedido feito")  # ordem cronológica
    assert "João Técnico (privado):" in out
    assert "## Tarefas\n(sem permissão para ver)" in out
    assert "## Solução" not in out  # vazio é omitido
    assert f"docid 55: toner.pdf (application/pdf) → {glpi}/front/document.send.php?docid=55&tickets_id=100" in out
    assert "docid 56: (nome indisponível)" in out
    assert _FakeGlpi.killed == 1


def test_aceita_link_e_hash():
    assert _parse_ticket_id("https://glpi.ints.org.br/front/ticket.form.php?id=326812") == 326812
    assert _parse_ticket_id("#42") == 42
    assert _parse_ticket_id(" 7 ") == 7
    assert _parse_ticket_id("abc") is None
    assert _parse_ticket_id("0") is None
    assert _parse_ticket_id("https://glpi.ints.org.br/front/computer.form.php?id=1") is None


def test_numero_invalido(glpi):
    out = GlpiTicketTool(**_kw(glpi)).run(chamado="impressora")
    assert isinstance(out, ToolFailure) and out.code == "invalid_ticket"


def test_chamado_sem_acesso_e_inexistente(glpi):
    tool = GlpiTicketTool(**_kw(glpi))
    assert tool.run(chamado="200").code == "glpi_access_denied"
    assert tool.run(chamado="300").code == "glpi_not_found"
    assert _FakeGlpi.killed == 2


def test_corta_textos_longos(glpi):
    out = GlpiTicketTool(**_kw(glpi), max_chars=10).run(chamado="100")
    assert "[... texto cortado em 10 caracteres]" in out


def test_limita_quantidade_de_itens(glpi):
    out = GlpiTicketTool(**_kw(glpi), max_items=1).run(chamado="100")
    assert "(2 mais antigos omitidos)" in out
    assert "nota interna" in out and "Alguma novidade?" not in out


def test_sem_tokens(glpi):
    kw = _kw(glpi) | {"glpi_app_token": None, "glpi_user_token": None}
    out = GlpiTicketTool(**kw).run(chamado="100")
    assert out.code == "glpi_credentials_missing"


def test_busca_com_texto_e_status(glpi):
    out = GlpiTicketSearchTool(**_kw(glpi)).run(texto="toner", status="pendente", limite=5)
    q = _FakeGlpi.last_search
    assert q["criteria[0][field]"] == "12" and q["criteria[0][value]"] == "4"
    assert q["criteria[1][criteria][0][field]"] == "1" and q["criteria[1][criteria][0][value]"] == "toner"
    assert q["criteria[1][criteria][1][link]"] == "OR" and q["criteria[1][criteria][1][field]"] == "21"
    assert q["range"] == "0-4" and q["sort"] == "19" and q["order"] == "DESC"
    assert out.startswith("7 chamado(s) encontrado(s) (status 'pendente', texto 'toner'); mostrando 2")
    assert "- #100 [Pendente] Impressora sem toner — prioridade Média, categoria Infra > Impressoras" in out
    assert "- #101 [Em atendimento (atribuído)] Acesso VPN — prioridade Muito alta, aberto" in out
    assert _FakeGlpi.killed == 1


def test_busca_padrao_so_abertos_sem_texto(glpi):
    GlpiTicketSearchTool(**_kw(glpi)).run()
    q = _FakeGlpi.last_search
    assert q["criteria[0][value]"] == "notold" and "criteria[1][link]" not in q and q["range"] == "0-9"


def test_busca_valida_argumentos(glpi):
    tool = GlpiTicketSearchTool(**_kw(glpi))
    with pytest.raises(Exception):
        tool.run(status="qualquer")
    with pytest.raises(Exception):
        tool.run(limite=500)


def test_html_para_texto():
    assert _html_to_text("&#60;p&#62;a&#60;br&#62;b&#60;/p&#62;") == "a\nb"
    assert _html_to_text("<div>x&amp;y</div>") == "x&y"
    assert _html_to_text(None) == ""


def test_tokens_nao_aparecem(glpi):
    for tool, kwargs in [(GlpiTicketTool, {"chamado": "200"}), (GlpiTicketSearchTool, {})]:
        t = tool(**_kw(glpi))
        assert APP not in repr(t) and USER not in repr(t)
        out = t.run(**kwargs)
        text = out if isinstance(out, str) else out.message
        assert APP not in text and USER not in text and SESSION not in text
