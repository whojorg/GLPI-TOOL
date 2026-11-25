"""Rede segura e sessão na API REST do GLPI, compartilhadas pelas tools do pacote.

- requisições com retry, validação de host (anti-SSRF) a cada redirecionamento;
- certificado HTTPS verificado, exceto nos hosts de ssl_unverified_hosts;
- requisições autenticadas nunca seguem redirecionamento para outro host;
- sessão do GLPI aberta com GLPI_APP_TOKEN/GLPI_USER_TOKEN e sempre encerrada.

``HttpMixin`` espera na classe os campos: timeout, max_retries, max_redirects,
allow_private_networks, ssl_unverified_hosts, glpi_base_url, glpi_app_token, glpi_user_token.
"""

from __future__ import annotations

import html
import ipaddress
import os
import re
import socket
import time
import warnings
from contextlib import contextmanager
from typing import Any, Iterator, Optional
from urllib.parse import urljoin, urlparse

import requests
from crewai.tools import EnvVar
from urllib3.exceptions import InsecureRequestWarning

# O GLPI da INTS envia o certificado sem a cadeia intermediária (GlobalSign AlphaSSL),
# o que falha fora do Windows/navegadores. Exceção restrita a este host.
DEFAULT_SSL_UNVERIFIED_HOSTS: list[str] = ["glpi.ints.org.br"]

# Links .../front/document.send.php?docid=N deste GLPI são baixados pela API REST,
# autenticada com GLPI_APP_TOKEN e GLPI_USER_TOKEN.
DEFAULT_GLPI_BASE_URL = "https://glpi.ints.org.br"
GLPI_APP_TOKEN_ENV = "GLPI_APP_TOKEN"
GLPI_USER_TOKEN_ENV = "GLPI_USER_TOKEN"
# Opcional: perfil (nome ou id) a ativar na sessão. Sem ele vale o perfil padrão do usuário.
GLPI_PROFILE_ENV = "GLPI_PROFILE"

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_REDIRECT_STATUS = {301, 302, 303, 307, 308}


class DownloadError(Exception):
    """Erro de download com mensagem pensada para ser lida pelo agente."""

    def __init__(self, message: str, code: str = "download_failed", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def glpi_env_vars(purpose: str) -> list[EnvVar]:
    return [
        EnvVar(
            name=GLPI_APP_TOKEN_ENV,
            description=f"App-Token do cliente da API REST do GLPI ({purpose}).",
            required=False,
        ),
        EnvVar(
            name=GLPI_USER_TOKEN_ENV,
            description=f"Token de API do usuário do GLPI ({purpose}).",
            required=False,
        ),
        EnvVar(
            name=GLPI_PROFILE_ENV,
            description=(
                "Perfil do GLPI a ativar na sessão, por nome ou id (ex.: Technician). "
                "Opcional; sem ele vale o perfil padrão do usuário."
            ),
            required=False,
        ),
    ]


class HttpMixin:
    """Métodos de rede/GLPI. Misture antes de BaseTool: ``class X(HttpMixin, BaseTool)``."""

    # ------------------------------------------------------------- rede
    def _get_with_retries(
        self, session: requests.Session, url: str, headers: Optional[dict[str, str]] = None
    ) -> requests.Response:
        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._get_following_redirects(session, url, headers)
            except requests.exceptions.SSLError as exc:
                # Certificado inválido não melhora com novas tentativas.
                raise DownloadError(
                    "o certificado HTTPS do servidor não pôde ser verificado "
                    f"({exc.__class__.__name__}). Só hosts em ssl_unverified_hosts são aceitos "
                    "sem certificado válido.",
                    code="ssl_error",
                ) from exc
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = exc
            else:
                if response.status_code == 200:
                    return response
                status = response.status_code
                retry_after = response.headers.get("Retry-After", "")
                response.close()
                if status not in _RETRYABLE_STATUS:
                    raise DownloadError(f"o servidor respondeu HTTP {status}.", code=f"http_{status}")
                last_error = DownloadError(
                    f"o servidor respondeu HTTP {status}.", code=f"http_{status}", retryable=True
                )
                if attempt < self.max_retries and retry_after.isdigit():
                    time.sleep(min(int(retry_after), 30))
                    continue
            if attempt < self.max_retries:
                time.sleep(min(2**attempt, 10))
        if isinstance(last_error, DownloadError):
            raise DownloadError(
                f"{last_error} (após {self.max_retries + 1} tentativas)",
                code=last_error.code,
                retryable=True,
            )
        raise DownloadError(
            f"falha de rede após {self.max_retries + 1} tentativas: {last_error}",
            code="network_error",
            retryable=True,
        )

    def _get_following_redirects(
        self, session: requests.Session, url: str, headers: Optional[dict[str, str]] = None
    ) -> requests.Response:
        """Segue redirecionamentos manualmente para validar o host de cada salto.

        Com ``headers`` (credenciais), redirecionamento para outro host é recusado para
        que os tokens nunca sejam enviados a terceiros.
        """
        current = url
        origin_host = (urlparse(url).hostname or "").lower()
        for _ in range(self.max_redirects + 1):
            self._check_scheme(current)
            self._check_host(current)
            # Decidido a cada salto: um redirecionamento do host liberado para outro
            # host volta a exigir certificado válido.
            verify = not self._skip_ssl_verification(current)
            with warnings.catch_warnings():
                if not verify:
                    # Exceção configurada de propósito: não poluir o log a cada download.
                    warnings.simplefilter("ignore", InsecureRequestWarning)
                response = session.get(
                    current,
                    stream=True,
                    timeout=self.timeout,
                    allow_redirects=False,
                    verify=verify,
                    headers=headers,
                )
            if response.status_code in _REDIRECT_STATUS and response.headers.get("Location"):
                current = urljoin(current, response.headers["Location"])
                response.close()
                if headers and (urlparse(current).hostname or "").lower() != origin_host:
                    raise DownloadError(
                        "o servidor tentou redirecionar uma requisição autenticada para outro "
                        "host; download cancelado para não expor as credenciais.",
                        code="unsafe_redirect",
                    )
                continue
            return response
        raise DownloadError(
            f"excedeu o limite de {self.max_redirects} redirecionamentos.", code="too_many_redirects"
        )

    def _glpi_api_url(self) -> str:
        return f"{(self.glpi_base_url or '').rstrip('/')}/apirest.php"

    @contextmanager
    def _glpi_session(self, session: requests.Session) -> Iterator[dict[str, str]]:
        """Abre uma sessão na API do GLPI e a encerra ao final, mesmo em caso de erro."""
        app_token = self.glpi_app_token or os.environ.get(GLPI_APP_TOKEN_ENV)
        user_token = self.glpi_user_token or os.environ.get(GLPI_USER_TOKEN_ENV)
        if not app_token or not user_token:
            raise DownloadError(
                "o acesso ao GLPI exige login pela API. Configure as variáveis de ambiente "
                f"{GLPI_APP_TOKEN_ENV} e {GLPI_USER_TOKEN_ENV}.",
                code="glpi_credentials_missing",
            )
        api = self._glpi_api_url()
        auth_headers = {
            "App-Token": app_token,
            "Authorization": f"user_token {user_token}",
            "Accept": "application/json",
        }
        try:
            response = self._get_with_retries(session, f"{api}/initSession", auth_headers)
        except DownloadError as exc:
            if exc.code in {"http_400", "http_401", "http_403"}:
                raise DownloadError(
                    "o GLPI recusou o login pela API (App-Token ou token do usuário inválido, "
                    "ou cliente da API sem acesso).",
                    code="glpi_auth_failed",
                ) from None
            raise
        with response:
            try:
                session_token = response.json()["session_token"]
            except (ValueError, KeyError, TypeError):
                raise DownloadError(
                    "resposta inesperada do GLPI ao abrir a sessão da API.",
                    code="glpi_auth_failed",
                ) from None

        headers = {"App-Token": app_token, "Session-Token": session_token}
        try:
            self._glpi_switch_profile(session, headers)
            yield headers
        finally:
            try:
                self._get_with_retries(session, f"{api}/killSession", headers).close()
            except Exception:  # noqa: BLE001 - encerrar a sessão é melhor esforço
                pass

    def _glpi_switch_profile(self, session: requests.Session, headers: dict[str, str]) -> None:
        """Ativa o perfil de GLPI_PROFILE (nome ou id), se configurado."""
        wanted = str(getattr(self, "glpi_profile", None) or os.environ.get(GLPI_PROFILE_ENV) or "").strip()
        if not wanted:
            return
        api = self._glpi_api_url()
        response = self._get_with_retries(session, f"{api}/getMyProfiles", {**headers, "Accept": "application/json"})
        with response:
            try:
                profiles = response.json().get("myprofiles") or []
            except (ValueError, AttributeError):
                profiles = []
        match = next(
            (
                p for p in profiles
                if str(p.get("id")) == wanted or str(p.get("name", "")).strip().lower() == wanted.lower()
            ),
            None,
        )
        if match is None:
            available = ", ".join(str(p.get("name")) for p in profiles) or "nenhum"
            raise DownloadError(
                f"o usuário do GLPI não tem o perfil '{wanted}' (disponíveis: {available}).",
                code="glpi_profile_not_found",
            )
        response = self._glpi_call(
            session, headers, "POST", "changeActiveProfile", json_body={"profiles_id": int(match["id"])}
        )
        with response:
            if response.status_code != 200:
                raise glpi_error(response)

    def _skip_ssl_verification(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
        allowed = {h.lower().rstrip(".") for h in self.ssl_unverified_hosts}
        return host in allowed

    @staticmethod
    def _check_scheme(url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise DownloadError(
                "a URL precisa ser absoluta e começar com http:// ou https://.", code="invalid_url"
            )

    def _check_host(self, url: str) -> None:
        if self.allow_private_networks:
            return
        host = urlparse(url).hostname or ""
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror as exc:
            raise DownloadError(
                f"não foi possível resolver o host '{host}': {exc}", code="dns_error", retryable=True
            ) from exc
        for info in infos:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if not ip.is_global:
                raise DownloadError(
                    f"o host '{host}' aponta para um endereço interno ({ip}); download bloqueado.",
                    code="blocked_host",
                )


    def _glpi_get_json(
        self,
        session: requests.Session,
        headers: dict[str, str],
        path: str,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:
        """GET autenticado na API do GLPI devolvendo JSON (path relativo a apirest.php)."""
        url = f"{self._glpi_api_url()}/{path.lstrip('/')}"
        if params:
            url = requests.Request("GET", url, params=params).prepare().url
        response = self._get_with_retries(session, url, {**headers, "Accept": "application/json"})
        with response:
            try:
                return response.json()
            except ValueError:
                raise DownloadError(
                    "resposta inesperada (não-JSON) da API do GLPI.", code="glpi_bad_response"
                ) from None

    def _glpi_call(
        self,
        session: requests.Session,
        headers: dict[str, str],
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Any = None,
    ) -> requests.Response:
        """Qualquer método na API do GLPI. Devolve a resposta mesmo com status de erro
        (use ``glpi_error``). Só GET é repetido em falha: escrita nunca, para não duplicar."""
        method = method.upper()
        url = f"{self._glpi_api_url()}/{path.lstrip('/')}"
        if params:
            url = requests.Request(method, url, params=params).prepare().url
        self._check_scheme(url)
        self._check_host(url)
        verify = not self._skip_ssl_verification(url)
        request_headers = {**headers, "Accept": "application/json"}
        attempts = self.max_retries + 1 if method == "GET" else 1
        last_exc: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                with warnings.catch_warnings():
                    if not verify:
                        warnings.simplefilter("ignore", InsecureRequestWarning)
                    response = session.request(
                        method,
                        url,
                        headers=request_headers,
                        json=json_body,
                        timeout=self.timeout,
                        allow_redirects=False,
                        verify=verify,
                    )
            except requests.exceptions.SSLError as exc:
                raise DownloadError(
                    "o certificado HTTPS do GLPI não pôde ser verificado.", code="ssl_error"
                ) from exc
            except (requests.ConnectionError, requests.Timeout) as exc:
                if method != "GET":
                    raise DownloadError(
                        f"falha de rede durante a alteração ({exc.__class__.__name__}); ela PODE ter "
                        "sido aplicada. Confira no GLPI antes de repetir.",
                        code="network_error_write",
                    ) from exc
                last_exc = exc
            else:
                if response.status_code in _REDIRECT_STATUS:
                    response.close()
                    raise DownloadError(
                        "o GLPI respondeu com redirecionamento a uma requisição autenticada; "
                        "cancelado para não expor as credenciais.",
                        code="unsafe_redirect",
                    )
                if method == "GET" and response.status_code in _RETRYABLE_STATUS and attempt < attempts - 1:
                    response.close()
                    time.sleep(min(2**attempt, 10))
                    continue
                return response
            if attempt < attempts - 1:
                time.sleep(min(2**attempt, 10))
        raise DownloadError(
            f"falha de rede após {attempts} tentativas ({last_exc.__class__.__name__}).",
            code="network_error",
            retryable=True,
        )


_GLPI_ERROR_CODES = {
    400: "glpi_bad_request",
    401: "glpi_access_denied",
    403: "glpi_access_denied",
    404: "glpi_not_found",
}


def glpi_error(response: requests.Response) -> DownloadError:
    """Converte uma resposta de erro do GLPI (``["ERROR_X", "mensagem"]``) em DownloadError."""
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, list):
        detail = " — ".join(str(x) for x in body[:2])
    elif isinstance(body, dict):
        detail = str(body.get("message") or body)
    else:
        detail = ""
    detail = re.sub(r"<[^>]+>", "", html.unescape(detail)).strip()[:500]
    return DownloadError(
        f"o GLPI recusou a operação (HTTP {status})" + (f": {detail}" if detail else "."),
        code=_GLPI_ERROR_CODES.get(status, f"http_{status}"),
        retryable=status in _RETRYABLE_STATUS,
    )
