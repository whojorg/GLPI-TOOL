"""Gravação segura de arquivos baixados: nome saneado, sem path traversal, sem
sobrescrever, limite de tamanho e escrita atômica (.part -> final)."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import unicodedata
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import requests

from ._http import DownloadError

DEFAULT_ALLOWED_EXTENSIONS: list[str] = [
    ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt",
    ".xls", ".xlsx", ".ods", ".csv",
    ".ppt", ".pptx", ".odp",
    ".xml", ".json", ".zip",
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".msg", ".eml",
]

_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {
    f"LPT{i}" for i in range(1, 10)
}
_EXTRA_MIME_EXT = {
    "application/pdf": ".pdf",
    "text/csv": ".csv",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "application/zip": ".zip",
}


def sanitize_filename(name: str, max_length: int = 150) -> str:
    """Remove caminhos, caracteres inválidos no Windows/Linux e nomes reservados."""
    name = unicodedata.normalize("NFC", name)
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        return ""
    stem, suffix = os.path.splitext(name)
    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    if len(stem) + len(suffix) > max_length:
        stem = stem[: max(1, max_length - len(suffix))]
    return stem + suffix


def filename_from_content_disposition(header: Optional[str]) -> Optional[str]:
    if not header:
        return None
    match = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;]+)", header, re.IGNORECASE)
    if match:
        encoding = match.group(1) or "utf-8"
        value = match.group(2).strip().strip('"')
        try:
            return unquote(value, encoding=encoding)
        except LookupError:
            return unquote(value)
    match = re.search(r'filename\s*=\s*"([^"]+)"', header, re.IGNORECASE) or re.search(
        r"filename\s*=\s*([^;]+)", header, re.IGNORECASE
    )
    return match.group(1).strip() if match else None


def extension_for(content_type: str) -> Optional[str]:
    if not content_type:
        return None
    return _EXTRA_MIME_EXT.get(content_type) or mimetypes.guess_extension(content_type)


def choose_filename(requested: Optional[str], response: requests.Response, fallback: str, content_type: str) -> str:
    candidate = (
        requested
        or filename_from_content_disposition(response.headers.get("Content-Disposition"))
        or fallback
    )
    name = sanitize_filename(candidate or "") or fallback
    guessed = extension_for(content_type)
    if not Path(name).suffix and guessed:
        name += guessed
    return name


def check_extension(name: str, allowed_extensions: Optional[list[str]]) -> None:
    if allowed_extensions is None:
        return
    allowed = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in allowed_extensions}
    ext = Path(name).suffix.lower()
    if ext not in allowed:
        raise DownloadError(
            f"extensão '{ext or '(nenhuma)'}' não permitida. Permitidas: {', '.join(sorted(allowed))}.",
            code="extension_not_allowed",
        )


def resolve_target_dir(download_dir: str, subfolder: Optional[str]) -> Path:
    base = Path(download_dir).resolve()
    target = (base / subfolder).resolve() if subfolder else base
    if target != base and base not in target.parents:
        raise DownloadError("a subpasta precisa ficar dentro da pasta de downloads.", code="invalid_subfolder")
    target.mkdir(parents=True, exist_ok=True)
    return target


def unique_path(path: Path, overwrite: bool) -> Path:
    if overwrite or not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(1, 10_000):
        candidate = path.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
    raise DownloadError("não foi possível gerar um nome de arquivo livre.", code="name_conflict")


def stream_to_file(response: requests.Response, dest: Path, max_bytes: int) -> tuple[int, str]:
    tmp = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(tmp, "wb") as fh:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise DownloadError(
                        f"arquivo ultrapassou o limite de {max_bytes / 1048576:g} MB; download interrompido.",
                        code="too_large",
                    )
                digest.update(chunk)
                fh.write(chunk)
        if size == 0:
            raise DownloadError("o GLPI devolveu um arquivo vazio.", code="empty_file")
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return size, digest.hexdigest()
