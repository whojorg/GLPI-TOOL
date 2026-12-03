"""Atualizar chamado do GLPI e Operar no GLPI, contra um GLPI simulado com estado."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from crewai.tools import ToolFailure

from glpi_tools import GlpiApiTool, GlpiTicketUpdateTool
from glpi_tools.ticket_update import _to_html

APP, USER, SESSION = "app-x", "user-y", "sess-z"


class _State:
    def reset(self):
        self.tickets = {100: {"id": 100, "name": "Impressora", "status": 2, "content": "&#60;p&#62;x&#60;/p&#62;"},
                        200: {"id": 200, "name": "Bloqueado", "status": 1}}
        self.followups, self.solutions, self.requests = {}, {}, []
        self.next_id = 1000
        self.fail_next_post_500 = False
        self.refuse_close = False
        self.ignore_status = False
        self.active_profile = 1


STATE = _State()


class _FakeGlpi(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status, payload, headers=None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"null")

    def _handle(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.removeprefix("/apirest.php/")
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        body = self._body() if method in {"POST", "PUT"} else None
        h = self.headers
        if path == "initSession":
            ok = h.get("App-Token") == APP and h.get("Authorization") == f"user_token {USER}"
            return self._json(200, {"session_token": SESSION}) if ok else self._json(401, ["ERROR"])
        if h.get("Session-Token") != SESSION:
            return self._json(401, ["ERROR_SESSION_TOKEN_INVALID"])
        if path == "killSession":
            return self._json(200, [])
        if path == "getMyProfiles":
            return self._json(200, {"myprofiles": [
                {"id": 1, "name": "1 - Self-Service"}, {"id": 6, "name": "Technician"}, {"id": 4, "name": "Super-Admin"}]})
        if path == "changeActiveProfile" and method == "POST":
            if body.get("profiles_id") not in (1, 4, 6):
                return self._json(404, ["ERROR_ITEM_NOT_FOUND", "perfil inexistente"])
            STATE.active_profile = body["profiles_id"]
            return self._json(200, [])
        STATE.requests.append((method, path, query, body))
        parts = path.split("/")

        if method == "GET" and parts[0] == "Ticket" and len(parts) == 2:
            tid = int(parts[1])
            if tid == 200 and STATE.active_profile != 6:
                return self._json(403, ["ERROR_RIGHT_MISSING", "Você não tem permissão para executar esta ação."])
            if tid not in STATE.tickets:
                return self._json(404, ["ERROR_ITEM_NOT_FOUND", "Item não encontrado"])
            return self._json(200, STATE.tickets[tid])
        if method == "GET" and path == "Ticket":
            return self._json(200, list(STATE.tickets.values()), {"Content-Range": f"0-1/{len(STATE.tickets)}"})
        if method == "GET" and parts[0] == "listSearchOptions":
            return self._json(200, {"common": "Características", "1": {"name": "Título", "table": "glpi_tickets", "field": "name"},
                                    "12": {"name": "Status", "table": "glpi_tickets", "field": "status"}})
        if method == "GET" and parts[0] == "search":
            return self._json(200, {"totalcount": 0, "data": []})
        if method == "POST" and path in {"ITILFollowup", "ITILSolution"}:
            if STATE.fail_next_post_500:
                STATE.fail_next_post_500 = False
                return self._json(500, ["ERROR", "erro interno"])
            data = body["input"]
            if not data.get("content"):
                return self._json(400, ["ERROR_GLPI_ADD", "Campo obrigatório: Descrição"])
            STATE.next_id += 1
            store = STATE.followups if path == "ITILFollowup" else STATE.solutions
            store[STATE.next_id] = data
            if path == "ITILSolution":
                STATE.tickets[data["items_id"]]["status"] = 5
            return self._json(201, {"id": STATE.next_id, "message": ""})
        if method == "POST" and path == "Ticket":
            STATE.next_id += 1
            STATE.tickets[STATE.next_id] = {"id": STATE.next_id, **body["input"]}
            return self._json(201, {"id": STATE.next_id, "message": ""})
        if method == "POST" and path == "Computer":
            return self._send_redirect()
        if method == "PUT" and parts[0] == "Ticket":
            tid = int(parts[1])
            if STATE.refuse_close and body["input"].get("status") == 6:
                return self._json(400, ["ERROR_GLPI_UPDATE", "Transição de status não permitida"])
            if STATE.ignore_status:
                return self._json(200, [{str(tid): True, "message": ""}])
            STATE.tickets[tid].update(body["input"])
            return self._json(200, [{str(tid): True, "message": ""}])
        if method == "DELETE" and parts[0] == "Ticket":
            tid = int(parts[1])
            STATE.tickets.pop(tid, None)
            return self._json(200, [{str(tid): True, "message": ""}])
        return self._json(404, ["ERROR_RESOURCE_NOT_FOUND_NOR_COMMONDBTM"])

    def _send_redirect(self):
        self.send_response(302)
        self.send_header("Location", "http://localhost:1/roubar")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")


@pytest.fixture(scope="module")
def glpi():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGlpi)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    STATE.reset()
    monkeypatch.delenv("GLPI_PROFILE", raising=False)


def _kw(glpi, **extra):
    return dict(glpi_base_url=glpi, allow_private_networks=True, max_retries=1,
                glpi_app_token=APP, glpi_user_token=USER) | extra


def _ok(result) -> str:
    assert isinstance(result, str), result
    return result


def _fail(result, code) -> ToolFailure:
    assert isinstance(result, ToolFailure), result
    assert result.code == code, result
    return result


def _writes():
    return [r for r in STATE.requests if r[0] != "GET"]


# ---------------------------------------------------- Atualizar chamado do GLPI
def test_adiciona_acompanhamento(glpi):
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="100", acao="acompanhamento", texto="Toner pedido.\nChega amanhã."))
    assert out.startswith("Acompanhamento #1001 adicionado ao chamado #100.")
    assert STATE.followups[1001] == {"itemtype": "Ticket", "items_id": 100,
                                     "content": "<p>Toner pedido.<br>Chega amanhã.</p>", "is_private": 0}
    assert "- Status atual: Em atendimento (atribuído)" in out


def test_acompanhamento_privado(glpi):
    _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="100", acao="acompanhamento", texto="nota", privado=True))
    assert STATE.followups[1001]["is_private"] == 1
    _fail(GlpiTicketUpdateTool(**_kw(glpi, allow_private_followups=False)).run(
        chamado="100", acao="acompanhamento", texto="nota", privado=True), "action_not_allowed")


def test_registra_solucao_e_reflete_status(glpi):
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="100", acao="solucao", texto="Toner trocado."))
    assert "Solução #1001 registrada no chamado #100." in out
    assert "- Status atual: Solucionado" in out
    assert STATE.solutions[1001]["content"] == "<p>Toner trocado.</p>"


def test_muda_para_pendente_com_justificativa(glpi):
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(
        chamado="https://glpi/front/ticket.form.php?id=100", acao="status", status="pendente", texto="Aguardando fornecedor."))
    assert "alterado de 'Em atendimento (atribuído)' para 'Pendente'" in out
    assert "Justificativa registrada no acompanhamento #1001." in out
    assert STATE.tickets[100]["status"] == 4
    assert ("PUT", "Ticket/100", {}, {"input": {"status": 4}}) in STATE.requests


def test_fecha_chamado_com_justificativa_antes(glpi):
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(
        chamado="100", acao="status", status="fechado", texto="Chamado recusado."))
    assert "para 'Fechado'" in out and "- Status atual: Fechado" in out
    assert "Justificativa registrada no acompanhamento #1001." in out
    writes = [(m, p) for m, p, *_ in STATE.requests if m in {"POST", "PUT"}]
    assert writes == [("POST", "ITILFollowup"), ("PUT", "Ticket/100")]  # nota antes de fechar
    assert STATE.tickets[100]["status"] == 6


def test_fecha_chamado_sem_texto(glpi):
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="100", acao="status", status="fechado"))
    assert "- Status atual: Fechado" in out
    assert ("PUT", "Ticket/100", {}, {"input": {"status": 6}}) in STATE.requests
    assert not STATE.followups


def test_fechar_chamado_ja_fechado_nao_escreve(glpi):
    STATE.tickets[100]["status"] = 6
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="100", acao="status", status="fechado", texto="x"))
    assert "já está fechado; nada foi alterado" in out
    assert _writes() == []


def test_fechamento_recusado_avisa_que_a_justificativa_ja_entrou(glpi):
    STATE.refuse_close = True
    failure = _fail(GlpiTicketUpdateTool(**_kw(glpi)).run(
        chamado="100", acao="status", status="fechado", texto="Chamado recusado."), "glpi_bad_request")
    assert "JÁ foi registrada no acompanhamento #1001" in failure.message
    assert "use status='fechado' sem texto" in failure.message
    assert failure.retryable is False
    assert len(STATE.followups) == 1


def test_status_ignorado_pelo_glpi_nao_e_relatado_como_feito(glpi):
    STATE.ignore_status = True
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="100", acao="status", status="fechado"))
    assert "NÃO ficou 'Fechado': continua 'Em atendimento (atribuído)'" in out
    assert "alterado de" not in out


def test_trava_de_status(glpi):
    tool = GlpiTicketUpdateTool(**_kw(glpi, allowed_statuses=["pendente"]))
    _fail(tool.run(chamado="100", acao="status", status="fechado"), "action_not_allowed")
    assert STATE.requests == []


def test_valida_argumentos_sem_chamar_o_glpi(glpi):
    tool = GlpiTicketUpdateTool(**_kw(glpi))
    _fail(tool.run(chamado="100", acao="acompanhamento"), "invalid_argument")
    _fail(tool.run(chamado="100", acao="status"), "invalid_argument")
    _fail(tool.run(chamado="xyz", acao="solucao", texto="a"), "invalid_ticket")
    _fail(GlpiTicketUpdateTool(**_kw(glpi, allowed_actions=["acompanhamento"])).run(
        chamado="100", acao="solucao", texto="a"), "action_not_allowed")
    assert STATE.requests == []


def test_chamado_inexistente_ou_sem_acesso_nao_escreve(glpi):
    tool = GlpiTicketUpdateTool(**_kw(glpi))
    _fail(tool.run(chamado="999", acao="acompanhamento", texto="a"), "glpi_not_found")
    _fail(tool.run(chamado="200", acao="acompanhamento", texto="a"), "glpi_access_denied")
    assert _writes() == []


def test_escrita_nao_e_repetida_em_erro(glpi):
    STATE.fail_next_post_500 = True
    failure = _fail(GlpiTicketUpdateTool(**_kw(glpi, max_retries=3)).run(
        chamado="100", acao="acompanhamento", texto="a"), "http_500")
    assert len(_writes()) == 1
    assert failure.retryable is True


def test_html_do_texto_e_escapado():
    assert _to_html("<script>x</script>") == "<p>&lt;script&gt;x&lt;/script&gt;</p>"
    assert _to_html("a\n\nb") == "<p>a</p><p>b</p>"


# ------------------------------------------------------------- Operar no GLPI
def test_ler_e_listar(glpi):
    tool = GlpiApiTool(**_kw(glpi))
    out = _ok(tool.run(acao="ler", itemtype="Ticket", id=100))
    assert out.startswith("OK: ler Ticket/100") and '"content": "<p>x</p>"' in out
    assert STATE.requests[-1][2] == {"expand_dropdowns": "true"}
    out = _ok(tool.run(acao="listar", itemtype="Ticket"))
    assert "(itens 0-1/2; use parametros.range para paginar)" in out
    assert STATE.requests[-1][2]["range"] == "0-19"


def test_buscar_repassa_criterios(glpi):
    params = {"criteria[0][field]": 12, "criteria[0][searchtype]": "equals", "criteria[0][value]": 4}
    _ok(GlpiApiTool(**_kw(glpi)).run(acao="buscar", itemtype="Ticket", parametros=params))
    assert STATE.requests[-1][:3] == ("GET", "search/Ticket", {k: str(v) for k, v in params.items()})


def test_buscar_sem_criterios_e_recusado(glpi):
    failure = _fail(GlpiApiTool(**_kw(glpi)).run(acao="buscar", itemtype="Ticket", parametros={}), "invalid_argument")
    assert "atribuidos_a_mim=true" in failure.message
    failure = _fail(GlpiApiTool(**_kw(glpi)).run(acao="buscar", itemtype="Ticket", parametros={"range": "0-49"}),
                    "invalid_argument")
    assert STATE.requests == []


def test_opcoes_busca_resumidas(glpi):
    out = _ok(GlpiApiTool(**_kw(glpi)).run(acao="opcoes_busca", itemtype="Ticket"))
    assert "1: Título (glpi_tickets.name)" in out and "12: Status (glpi_tickets.status)" in out


def test_criar_e_atualizar(glpi):
    tool = GlpiApiTool(**_kw(glpi))
    out = _ok(tool.run(acao="criar", itemtype="Ticket", dados={"name": "Novo", "content": "c"}))
    assert '"id": 1001' in out and STATE.tickets[1001]["name"] == "Novo"
    _ok(tool.run(acao="atualizar", itemtype="Ticket", id=1001, dados={"status": 4}))
    assert STATE.tickets[1001]["status"] == 4


def test_erro_do_glpi_chega_ao_agente(glpi):
    failure = _fail(GlpiApiTool(**_kw(glpi)).run(
        acao="criar", itemtype="ITILFollowup", dados={"itemtype": "Ticket", "items_id": 100}), "glpi_bad_request")
    assert "Campo obrigatório: Descrição" in failure.message


def test_excluir_desligado_por_padrao_e_vai_para_lixeira(glpi):
    _fail(GlpiApiTool(**_kw(glpi)).run(acao="excluir", itemtype="Ticket", id=100), "action_not_allowed")
    assert 100 in STATE.tickets
    tool = GlpiApiTool(**_kw(glpi, allowed_actions=["excluir"]))
    _fail(tool.run(acao="excluir", itemtype="Ticket", id=100, parametros={"force_purge": True}), "action_not_allowed")
    out = _ok(tool.run(acao="excluir", itemtype="Ticket", id=100))
    assert "enviado para a lixeira" in out
    assert STATE.requests[-1][:3] == ("DELETE", "Ticket/100", {"force_purge": "false"})


def test_restricao_de_tipos_e_validacao(glpi):
    tool = GlpiApiTool(**_kw(glpi, allowed_itemtypes=["Ticket", "ITILFollowup"]))
    _fail(tool.run(acao="listar", itemtype="User"), "itemtype_not_allowed")
    _fail(tool.run(acao="subitens", itemtype="Ticket", id=100, subitemtype="TicketTask"), "itemtype_not_allowed")
    _fail(tool.run(acao="ler", itemtype="../Ticket", id=1), "invalid_argument")
    _fail(tool.run(acao="ler", itemtype="Ticket"), "invalid_argument")
    _fail(tool.run(acao="criar", itemtype="Ticket"), "invalid_argument")
    assert STATE.requests == []


def test_escrita_nao_segue_redirecionamento(glpi):
    _fail(GlpiApiTool(**_kw(glpi)).run(acao="criar", itemtype="Computer", dados={"name": "pc"}), "unsafe_redirect")


def test_tokens_nao_aparecem(glpi):
    for tool, kwargs in [
        (GlpiApiTool, {"acao": "ler", "itemtype": "Ticket", "id": 200}),
        (GlpiTicketUpdateTool, {"chamado": "100", "acao": "acompanhamento", "texto": "a"}),
    ]:
        t = tool(**_kw(glpi))
        assert APP not in repr(t) and USER not in repr(t)
        out = t.run(**kwargs)
        text = out if isinstance(out, str) else out.message
        assert APP not in text and USER not in text and SESSION not in text


# ------------------------------------------------------------- perfil (GLPI_PROFILE)
def test_sem_perfil_configurado_usa_o_padrao(glpi, monkeypatch):
    monkeypatch.delenv("GLPI_PROFILE", raising=False)
    _fail(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="200", acao="acompanhamento", texto="a"), "glpi_access_denied")
    assert STATE.active_profile == 1


@pytest.mark.parametrize("profile", ["Technician", "technician", "6"])
def test_troca_de_perfil_por_nome_ou_id(glpi, monkeypatch, profile):
    monkeypatch.setenv("GLPI_PROFILE", profile)
    STATE.tickets[200]["status"] = 2
    out = _ok(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="200", acao="acompanhamento", texto="a"))
    assert STATE.active_profile == 6
    assert "adicionado ao chamado #200" in out


def test_perfil_inexistente_nao_escreve(glpi, monkeypatch):
    monkeypatch.setenv("GLPI_PROFILE", "Gerente")
    failure = _fail(GlpiTicketUpdateTool(**_kw(glpi)).run(chamado="100", acao="acompanhamento", texto="a"),
                    "glpi_profile_not_found")
    assert "Technician" in failure.message and "Super-Admin" in failure.message
    assert STATE.requests == []
