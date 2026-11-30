"""GlpiAttachmentTool ("Baixar anexo do GLPI"): baixa o arquivo original de um anexo
do GLPI pela API REST (/apirest.php/Document/N), com login automático."""

from __future__ import annotations

from typing import Optional, Type, Union
from urllib.parse import parse_qs, urlparse

import requests
from crewai.tools import BaseTool, EnvVar, ToolFailure
from pydantic import BaseModel, Field

from ._files import (
    DEFAULT_ALLOWED_EXTENSIONS,
    check_extension,
    choose_filename,
    resolve_target_dir,
    stream_to_file,
    unique_path,
)
from ._http import (
    DEFAULT_GLPI_BASE_URL,
    DEFAULT_SSL_UNVERIFIED_HOSTS,
    DownloadError,
    HttpMixin,
    glpi_env_vars,
)


class GlpiAttachmentInput(BaseModel):
    anexo: str = Field(
        ...,
        description=(
            "Link do anexo no GLPI (ex.: https://glpi.ints.org.br/front/document.send.php?"
            "docid=418944&tickets_id=326812) ou só o número do documento (docid)."
        ),
    )
    filename: Optional[str] = Field(
        None, description="Nome para salvar o arquivo (opcional). Se omitido, usa o nome do GLPI."
    )
    subfolder: Optional[str] = Field(
        None, description="Subpasta dentro da pasta de downloads, ex.: 'chamado_326812' (opcional)."
    )


class GlpiAttachmentTool(HttpMixin, BaseTool):
    name: str = "Baixar anexo do GLPI"
    description: str = (
        "Baixa um anexo do GLPI (links .../front/document.send.php?docid=...) com login "
        "automático pela API e salva em disco. Retorna o caminho local, o tamanho e o "
        "SHA-256. Para arquivos de outros sites, use outra tool de download."
    )
    args_schema: Type[BaseModel] = GlpiAttachmentInput
    env_vars: list[EnvVar] = Field(default_factory=lambda: glpi_env_vars("obrigatório"))

    # ---- Configuração ----
    download_dir: str = "downloads"
    max_size_mb: float = 200.0
    allowed_extensions: Optional[list[str]] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_EXTENSIONS),
        description="Extensões permitidas. None libera qualquer extensão.",
    )
    overwrite: bool = False
    glpi_base_url: Optional[str] = DEFAULT_GLPI_BASE_URL
    glpi_app_token: Optional[str] = Field(default=None, repr=False)
    glpi_user_token: Optional[str] = Field(default=None, repr=False)
    timeout: float = 30.0
    max_retries: int = 2
    max_redirects: int = 5
    allow_private_networks: bool = False
    ssl_unverified_hosts: list[str] = Field(default_factory=lambda: list(DEFAULT_SSL_UNVERIFIED_HOSTS))

    def _run(
        self, anexo: str, filename: Optional[str] = None, subfolder: Optional[str] = None
    ) -> Union[str, ToolFailure]:
        try:
            docid = self._docid(anexo)
            return self._download(docid, filename, subfolder)
        except DownloadError as exc:
            return ToolFailure(message=f"Falha ao baixar o anexo {anexo}: {exc}", code=exc.code, retryable=exc.retryable)
        except requests.RequestException as exc:
            return ToolFailure(message=f"Falha de rede ao baixar o anexo {anexo}: {exc}", code="network_error", retryable=True)

    def _docid(self, value: str) -> str:
        text = str(value).strip()
        if text.isdigit() and int(text) > 0:
            return text
        if not self.glpi_base_url:
            raise DownloadError("glpi_base_url não configurado.", code="glpi_not_configured")
        parsed, base = urlparse(text), urlparse(self.glpi_base_url)
        docid = (parse_qs(parsed.query).get("docid") or [""])[0]
        if (
            (parsed.hostname or "").lower() == (base.hostname or "").lower()
            and parsed.path.rstrip("/").endswith("/front/document.send.php")
            and docid.isdigit()
        ):
            return docid
        raise DownloadError(
            "não é um anexo deste GLPI. Informe um link .../front/document.send.php?docid=N "
            f"de {self.glpi_base_url} ou o número do documento.",
            code="invalid_attachment",
        )

    def _download(self, docid: str, filename: Optional[str], subfolder: Optional[str]) -> str:
        target_dir = resolve_target_dir(self.download_dir, subfolder)
        max_bytes = int(self.max_size_mb * 1024 * 1024)
        with requests.Session() as session:
            session.headers["User-Agent"] = "CrewAI-GlpiTools/1.0"
            with self._glpi_session(session) as headers:
                with self._open_document(session, headers, docid) as response:
                    content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    declared = response.headers.get("Content-Length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise DownloadError(
                            f"arquivo tem {int(declared) / 1048576:.1f} MB, acima do limite de "
                            f"{self.max_size_mb:g} MB.",
                            code="too_large",
                        )
                    name = choose_filename(filename, response, f"glpi_documento_{docid}", content_type)
                    check_extension(name, self.allowed_extensions)
                    dest = unique_path(target_dir / name, self.overwrite)
                    size, sha256 = stream_to_file(response, dest, max_bytes)
        return (
            "Download concluído.\n"
            f"- Arquivo: {dest}\n"
            f"- Tamanho: {size} bytes ({size / 1048576:.2f} MB)\n"
            f"- Tipo: {content_type or 'desconhecido'}\n"
            f"- SHA-256: {sha256}\n"
            f"- Origem: API do GLPI (documento {docid})"
        )

    def _open_document(self, session: requests.Session, headers: dict[str, str], docid: str) -> requests.Response:
        try:
            return self._get_with_retries(
                session,
                f"{self._glpi_api_url()}/Document/{docid}",
                {**headers, "Accept": "application/octet-stream"},
            )
        except DownloadError as exc:
            if exc.code in {"http_401", "http_403"}:
                raise DownloadError(
                    f"o usuário do GLPI não tem permissão para ler o documento {docid} "
                    "(verifique o direito 'Documentos' no perfil dele).",
                    code="glpi_access_denied",
                ) from None
            if exc.code == "http_404":
                raise DownloadError(f"o documento {docid} não existe no GLPI.", code="glpi_not_found") from None
            raise
