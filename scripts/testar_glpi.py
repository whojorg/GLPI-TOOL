"""Teste manual das tools contra o GLPI real, usando os tokens do arquivo .env.

Uso (na pasta glpi_tools):
    uv run python scripts/testar_glpi.py [docid]

Os tokens nunca são impressos. Da consulta de chamado, mostra só o cabeçalho e as seções.
"""

import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
load_dotenv(ROOT / ".env")

from glpi_tools import GlpiAttachmentTool, GlpiTicketSearchTool, GlpiTicketTool  # noqa: E402


def show(result):
    return result if isinstance(result, str) else f"FALHA [{result.code}]: {result.message}"


for name in ("GLPI_APP_TOKEN", "GLPI_USER_TOKEN"):
    print(f"{name}: {'definido' if os.environ.get(name) else 'FALTANDO'}")

docid = sys.argv[1] if len(sys.argv) > 1 else "418944"
print("\n=== Baixar anexo do GLPI ===")
print(show(GlpiAttachmentTool(download_dir=str(ROOT / "downloads")).run(anexo=docid)))

print("\n=== Buscar chamados do GLPI ===")
busca = GlpiTicketSearchTool().run(status="todos", limite=5)
print(show(busca))

ids = re.findall(r"^- #(\d+)", busca if isinstance(busca, str) else "", re.M)
if ids:
    print(f"\n=== Consultar chamado do GLPI #{ids[0]} (cabeçalho e seções) ===")
    out = GlpiTicketTool().run(chamado=ids[0])
    if isinstance(out, str):
        lines = out.splitlines()
        print("\n".join(lines[:7] + [l for l in lines[7:] if l.startswith(("## ", "- docid", "("))]))
    else:
        print(show(out))
