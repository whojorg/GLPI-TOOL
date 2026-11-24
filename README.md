# glpi_tools

Tools CrewAI de **leitura** do GLPI (`https://glpi.ints.org.br`) pela API REST, com login
automático: cada chamada abre uma sessão com os tokens e a encerra ao final.

| Tool | Classe | O agente informa | Devolve |
|---|---|---|---|
| Buscar chamados do GLPI | `GlpiTicketSearchTool` | `texto` (título/descrição), `status` (`abertos`, `novo`, `em_atendimento`, `pendente`, `solucionado`, `fechado`, `encerrados`, `todos`), `limite` (1–50) | Número, status, título, prioridade, categoria e datas, mais recentes primeiro |
| Consultar chamado do GLPI | `GlpiTicketTool` | `chamado` (número ou link `ticket.form.php?id=N`) | Dados, requerentes/técnicos/grupos, descrição, acompanhamentos, tarefas, solução e anexos com link |
| Baixar anexo do GLPI | `GlpiAttachmentTool` | `anexo` (link `document.send.php?docid=N` ou o número), `filename`, `subfolder` | Arquivo salvo: caminho, tamanho, tipo e SHA-256 |

```python
from crewai import Agent
from glpi_tools import GlpiAttachmentTool, GlpiTicketSearchTool, GlpiTicketTool

agente = Agent(
    role="Analista de chamados",
    goal="Levantar chamados e seus documentos",
    backstory="...",
    tools=[GlpiTicketSearchTool(), GlpiTicketTool(), GlpiAttachmentTool(download_dir="downloads")],
)
```

Fluxo típico: **buscar** → **consultar** (lista os anexos com link) → **baixar anexo**.
Para arquivos de outros sites, use o pacote `file-download-tool`.

## Credenciais

| Variável | Onde obter no GLPI |
|---|---|
| `GLPI_APP_TOKEN` | Configurar → Geral → API → cliente da API |
| `GLPI_USER_TOKEN` | Minhas preferências → Chaves de acesso remoto → Token de API |

No CrewAI AMP, cadastre como variáveis de ambiente da crew. Localmente, copie
`.env.example` para `.env` (ignorado pelo git). Os tokens nunca aparecem nas respostas, e
requisições autenticadas não seguem redirecionamento para outro host.

**O que as tools enxergam depende do perfil do usuário do `GLPI_USER_TOKEN`.** Um perfil
Self-Service só vê os próprios chamados; seções sem permissão aparecem como
"(sem permissão para ver)". Para uso amplo, use um usuário de serviço com perfil de leitura
em chamados, tarefas e documentos.

## Configuração

| Campo | Padrão | Tools |
|---|---|---|
| `glpi_base_url` | `https://glpi.ints.org.br` | todas |
| `ssl_unverified_hosts` | `["glpi.ints.org.br"]` | todas — o servidor do GLPI não envia a cadeia intermediária do certificado |
| `timeout`, `max_retries`, `max_redirects` | `30`, `2`, `5` | todas |
| `max_items`, `max_chars` | `30`, `4000` | Consultar chamado |
| `download_dir`, `max_size_mb`, `allowed_extensions`, `overwrite` | `downloads`, `50`, PDF/Office/imagens/ZIP/MSG/EML, `False` | Baixar anexo |

Falhas voltam como `ToolFailure` com `code`: `glpi_credentials_missing`, `glpi_auth_failed`,
`glpi_access_denied`, `glpi_not_found`, `invalid_ticket`, `invalid_attachment`,
`unsafe_redirect`, `extension_not_allowed`, `too_large`, `network_error`...

## Desenvolvimento

```powershell
crewai install
uv run --group dev pytest -q                 # testes com GLPI simulado
uv run python scripts/testar_glpi.py 418944  # teste real, usa o .env
```

## Publicação (CrewAI AMP)

```powershell
crewai tool publish                  # privada na organização
crewai tool install glpi-tools       # em outra crew
```
