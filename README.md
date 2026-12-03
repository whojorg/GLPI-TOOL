# glpi_tools

Tools CrewAI para o GLPI (`https://glpi.ints.org.br`) pela API REST, com login automático:
cada chamada abre uma sessão com os tokens e a encerra ao final. **O que cada tool consegue
fazer é decidido pelo perfil do usuário do `GLPI_USER_TOKEN`** — recusas do GLPI voltam ao
agente com a mensagem dele.

| Tool | Classe | O agente informa | Devolve |
|---|---|---|---|
| Buscar chamados do GLPI | `GlpiTicketSearchTool` | `texto` (título/descrição), `status` (`abertos`, `novo`, `em_atendimento`, `pendente`, `solucionado`, `fechado`, `encerrados`, `todos`), `limite` (1–50), `atribuidos_a_mim` (só os chamados em que o usuário da automação é técnico), `pagina` | Número, status, título, prioridade, categoria e datas, mais recentes primeiro, com o total e aviso de próxima página |
| Consultar chamado do GLPI | `GlpiTicketTool` | `chamado` (número ou link `ticket.form.php?id=N`) | Dados, requerentes/técnicos/grupos, descrição, acompanhamentos (com id), tarefas, solução e anexos do chamado e dos acompanhamentos públicos, com origem, data, link e o total no cabeçalho |
| Baixar anexo do GLPI | `GlpiAttachmentTool` | `anexo` (link `document.send.php?docid=N` ou o número), `filename`, `subfolder` | Arquivo salvo: caminho, tamanho, tipo e SHA-256 |
| Atualizar chamado do GLPI | `GlpiTicketUpdateTool` | `chamado`, `acao` (`acompanhamento`, `solucao`, `status`), `texto`, `status` (`pendente`, `em_atendimento`, `fechado`), `privado` | O que foi feito e o status atual relido do GLPI |
| Operar no GLPI | `GlpiApiTool` | `acao` (`ler`, `listar`, `buscar`, `subitens`, `opcoes_busca`, `criar`, `atualizar`, `excluir`), `itemtype`, `id`, `subitemtype`, `dados`, `parametros` | JSON do GLPI (qualquer tipo de item) |

### Travas de escrita (configuradas por quem monta a crew)

| Campo | Padrão | Tool |
|---|---|---|
| `allowed_actions` | `acompanhamento`, `solucao`, `status` | Atualizar chamado |
| `allow_private_followups` | `True` | Atualizar chamado |
| `allowed_statuses` | `pendente`, `em_atendimento`, `fechado` | Atualizar chamado (tire `fechado` para proibir fechar) |
| `allowed_actions` | todas **exceto `excluir`** | Operar no GLPI |
| `allowed_itemtypes` | `None` (todos) | Operar no GLPI |
| `allow_purge` | `False` — excluir manda para a lixeira | Operar no GLPI |

Criar/atualizar/excluir **nunca são repetidos automaticamente** (evita duplicar em falha de
rede; a mensagem avisa para conferir no GLPI). Antes de alterar um chamado, a tool
"Atualizar chamado" confirma que ele existe e é visível, e depois relê o status.
Ao fechar (`status='fechado'`) com `texto`, o acompanhamento com a justificativa é registrado
antes do fechamento, porque chamado fechado não recebe acompanhamento.

**Anexos de acompanhamentos:** no GLPI 10, o arquivo anexado dentro de um acompanhamento fica
ligado ao acompanhamento (`ITILFollowup`), não ao chamado. A "Consultar chamado" lê os anexos
de cada acompanhamento e mostra a origem de cada arquivo (`no chamado` ou
`no acompanhamento #id de <autor>`), a data e o total no cabeçalho `Anexos (T)`. Ficam fora da
lista e do total, só contados: anexos de acompanhamentos **privados** (notas internas; liste com
`include_private_followup_documents=True`) e **imagens coladas no texto** (prints, logos de
assinatura de e-mail). Anexos de tarefas e soluções (itens da equipe técnica) não são lidos.
Se a leitura dos anexos de algum acompanhamento falhar, ou a lista passar de `max_documents`, a
saída traz o aviso `lista incompleta`. Os nomes dos arquivos são lidos em lote (`getMultipleItems`).

Exemplo de crew somente leitura com a tool geral:
`GlpiApiTool(allowed_actions=["ler", "listar", "buscar", "subitens", "opcoes_busca"])`.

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
| `GLPI_PROFILE` (opcional) | Nome ou id do perfil a ativar na sessão, ex.: `Technician` |

A sessão da API abre no **perfil padrão** do usuário. Se ele tem vários perfis (ex.:
Self-Service e Technician), defina `GLPI_PROFILE` para usar o certo — sem isso, um usuário
técnico cujo padrão é Self-Service só enxerga os próprios chamados. Perfil inexistente para o
usuário falha com `glpi_profile_not_found`, listando os disponíveis. Prefira o perfil com o
mínimo de poder necessário (Technician em vez de Super-Admin).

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
| `max_items`, `max_chars` | `30`, `4000` | Consultar chamado (acompanhamentos/tarefas/soluções) |
| `max_documents`, `include_private_followup_documents` | `500`, `False` | Consultar chamado (anexos) |
| `download_dir`, `max_size_mb`, `allowed_extensions`, `overwrite` | `downloads`, `200`, PDF/Office/imagens/ZIP/MSG/EML, `False` | Baixar anexo |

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
