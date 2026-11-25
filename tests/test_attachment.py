"""Baixar anexo do GLPI, contra um GLPI simulado."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from crewai.tools import ToolFailure

from glpi_tools import GlpiAttachmentTool

APP, USER, SESSION = "app-token-teste", "user-token-teste", "sessao-123"
PDF = b"%PDF-1.4\n" + b"c" * 3000


class _FakeGlpi(BaseHTTPRequestHandler):
    killed: list[str] = []
    web_hits: int = 0
    port: int = 0

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, payload):
        self._send(status, json.dumps(payload).encode(), {"Content-Type": "application/json"})

    def do_GET(self):
        path = self.path.split("?")[0]
        h = self.headers
        if path.startswith("/front/"):
            _FakeGlpi.web_hits += 1
            return self._send(200, b"<title>Acesso negado - GLPI</title>", {"Content-Type": "text/html"})
        if path == "/apirest.php/initSession":
            if h.get("App-Token") != APP:
                return self._json(400, ["ERROR_WRONG_APP_TOKEN_PARAMETER"])
            if h.get("Authorization") != f"user_token {USER}":
                return self._json(401, ["ERROR_GLPI_LOGIN_USER_TOKEN"])
            return self._json(200, {"session_token": SESSION})
        if h.get("Session-Token") != SESSION or h.get("App-Token") != APP:
            return self._json(401, ["ERROR_SESSION_TOKEN_INVALID"])
        if path == "/apirest.php/killSession":
            _FakeGlpi.killed.append(h.get("Session-Token"))
            return self._json(200, [])
        if path == "/apirest.php/Document/418944":
            if h.get("Accept") != "application/octet-stream":
                return self._json(200, {"id": 418944})
            return self._send(200, PDF, {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="Consulta Regularidade do Empregador.pdf"',
            })
        if path == "/apirest.php/Document/2":
            return self._send(200, PDF, {"Content-Type": "application/pdf"})
        if path == "/apirest.php/Document/3":
            return self._send(200, b"MZ", {"Content-Type": "application/octet-stream",
                                           "Content-Disposition": 'attachment; filename="setup.exe"'})
        if path == "/apirest.php/Document/8":
            return self._json(403, ["ERROR_RIGHT_MISSING"])
        if path == "/apirest.php/Document/9":
            return self._json(404, ["ERROR_ITEM_NOT_FOUND"])
        if path == "/apirest.php/Document/10":
            return self._send(302, headers={"Location": f"http://localhost:{_FakeGlpi.port}/roubar"})
        return self._send(404)


@pytest.fixture(scope="module")
def glpi():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGlpi)
    _FakeGlpi.port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{_FakeGlpi.port}"
    httpd.shutdown()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _FakeGlpi.killed.clear()
    _FakeGlpi.web_hits = 0
    monkeypatch.delenv("GLPI_APP_TOKEN", raising=False)
    monkeypatch.delenv("GLPI_USER_TOKEN", raising=False)
    monkeypatch.delenv("GLPI_PROFILE", raising=False)


def _tool(glpi, tmp_path, **kw):
    params = dict(download_dir=str(tmp_path), allow_private_networks=True, glpi_base_url=glpi,
                  max_retries=0, glpi_app_token=APP, glpi_user_token=USER)
    params.update(kw)
    return GlpiAttachmentTool(**params)


def _link(glpi, docid):
    return f"{glpi}/front/document.send.php?docid={docid}&tickets_id=326812"


def _saved(result) -> Path:
    assert isinstance(result, str), result
    line = next(l for l in result.splitlines() if l.startswith("- Arquivo: "))
    return Path(line.removeprefix("- Arquivo: "))


def _failure(result, code) -> ToolFailure:
    assert isinstance(result, ToolFailure), result
    assert result.code == code, result
    return result


def test_baixa_pelo_link_com_tokens_do_ambiente(glpi, tmp_path, monkeypatch):
    monkeypatch.setenv("GLPI_APP_TOKEN", APP)
    monkeypatch.setenv("GLPI_USER_TOKEN", USER)
    result = _tool(glpi, tmp_path, glpi_app_token=None, glpi_user_token=None).run(anexo=_link(glpi, 418944))
    path = _saved(result)
    assert path.name == "Consulta Regularidade do Empregador.pdf"
    assert path.read_bytes() == PDF
    assert "API do GLPI (documento 418944)" in result
    assert _FakeGlpi.web_hits == 0
    assert _FakeGlpi.killed == [SESSION]


def test_aceita_so_o_numero_e_subpasta(glpi, tmp_path):
    path = _saved(_tool(glpi, tmp_path).run(anexo="418944", subfolder="chamado_326812"))
    assert path.parent == tmp_path / "chamado_326812"


def test_nome_padrao_sem_content_disposition(glpi, tmp_path):
    assert _saved(_tool(glpi, tmp_path).run(anexo=_link(glpi, 2))).name == "glpi_documento_2.pdf"


def test_nao_sobrescreve(glpi, tmp_path):
    tool = _tool(glpi, tmp_path)
    assert _saved(tool.run(anexo="2")).name == "glpi_documento_2.pdf"
    assert _saved(tool.run(anexo="2")).name == "glpi_documento_2 (1).pdf"


def test_bloqueia_extensao_perigosa(glpi, tmp_path):
    _failure(_tool(glpi, tmp_path).run(anexo="3"), "extension_not_allowed")
    assert list(tmp_path.iterdir()) == []


def test_link_de_outro_site_e_recusado(glpi, tmp_path):
    tool = _tool(glpi, tmp_path)
    _failure(tool.run(anexo="https://exemplo.com/relatorio.pdf"), "invalid_attachment")
    _failure(tool.run(anexo=f"{glpi}/front/ticket.form.php?id=1"), "invalid_attachment")
    _failure(tool.run(anexo="abc"), "invalid_attachment")


def test_sem_tokens(glpi, tmp_path):
    failure = _failure(
        _tool(glpi, tmp_path, glpi_app_token=None, glpi_user_token=None).run(anexo="418944"),
        "glpi_credentials_missing",
    )
    assert "GLPI_APP_TOKEN" in failure.message and "GLPI_USER_TOKEN" in failure.message


@pytest.mark.parametrize("app, user", [("errado", USER), (APP, "errado")])
def test_tokens_invalidos(glpi, tmp_path, app, user):
    failure = _failure(_tool(glpi, tmp_path, glpi_app_token=app, glpi_user_token=user).run(anexo="418944"),
                       "glpi_auth_failed")
    assert "errado" not in failure.message


def test_sem_permissao_encerra_sessao(glpi, tmp_path):
    _failure(_tool(glpi, tmp_path).run(anexo="8"), "glpi_access_denied")
    assert _FakeGlpi.killed == [SESSION]
    assert list(tmp_path.iterdir()) == []


def test_documento_inexistente(glpi, tmp_path):
    _failure(_tool(glpi, tmp_path).run(anexo="9"), "glpi_not_found")


def test_nao_envia_tokens_para_outro_host(glpi, tmp_path):
    _failure(_tool(glpi, tmp_path).run(anexo="10"), "unsafe_redirect")
    assert _FakeGlpi.killed == [SESSION]


def test_tokens_nunca_aparecem(glpi, tmp_path):
    tool = _tool(glpi, tmp_path)
    assert APP not in repr(tool) and USER not in repr(tool)
    for docid in ("418944", "8", "9", "10"):
        result = tool.run(anexo=docid)
        text = result if isinstance(result, str) else result.message
        assert APP not in text and USER not in text and SESSION not in text
