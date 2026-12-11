# Mini harness agêntico local

Uma missão passa por quatro tempos. Um agente único executa; um humano aprova o plano; uma
validação, uma vez, confere o resultado. Tudo roda na sua máquina (Ollama, LM Studio ou o modo
offline determinístico) e nada chama API paga ou de nuvem.

```text
missão ─► 1 ESCOPO ─► 2 PLANO ─► (aprovação humana) ─► 3 EXECUÇÃO ─► 4 VALIDAÇÃO FINAL
          perguntas    tarefas,    deferred call        1 agente,      critérios do plano,
          se aberto    critérios,  approve_plan         1 workspace    1 vez; falhas voltam
                       estimativas                                     específicas (≤ 2 retries)
```

## Rodar no seu PC

Pré-requisitos: Python 3.11/3.12 e [uv](https://docs.astral.sh/uv/getting-started/installation/).
Windows, macOS e Linux funcionam; os exemplos de shell usam bash, e no PowerShell troque
`export X=y` por `$env:X="y"`.

```bash
uv sync --locked
cp .env.example .env            # opcional: o harness lê .env na pasta atual
uv run --locked issue-brief-harness
# abra http://127.0.0.1:8000/
```

1. **Offline (sem modelo, para ver o fluxo):** é o padrão. Escreva "Brief me" para ver as
   perguntas clicáveis, ou uma frase longa para ir direto ao plano. O modo offline sempre planeja
   um brief das issues de `examples/issues.json`; serve para testes e evals, não mede qualidade de LLM.
2. **Ollama + Qwen:**
   ```bash
   ollama pull qwen3:8b            # 4b roda, mas erra mais no tool calling; 8b+ é mais confiável
   export HARNESS_BACKEND=ollama OLLAMA_MODEL=qwen3:8b
   uv run --locked issue-brief-harness
   ```
3. **LM Studio:** carregue um modelo com tool calling (ex.: um Qwen3 instruct), abra a aba
   *Developer* e inicie o servidor local (porta 1234).
   ```bash
   export HARNESS_BACKEND=lmstudio          # LMSTUDIO_MODEL vazio = primeiro modelo carregado
   uv run --locked issue-brief-harness
   ```
   Também dá para trocar o backend e o modelo na própria UI (a lista de modelos vem do servidor local).

**Missão de exemplo** (usa as ferramentas MCP de issues e o workspace):

> Triagem das issues abertas de examples/issues.json: escolha até três, priorize por impacto, cite
> evidência literal do corpo de cada uma e escreva report.json e um brief.md para leitura humana.

Para um uso geral, descreva qualquer entrega em arquivos (ex.: "crie um script Python que ordena
um CSV e um teste que o prove"). Os arquivos ficam em `.harness/missions/<id>/workspace/`.

**Contexto:** o Ollama usa `OLLAMA_NUM_CTX` (padrão 16384). No LM Studio o tamanho do contexto é
definido ao carregar o modelo. Cada tarefa começa com contexto novo; o workspace carrega o estado.

## Como o desenho segue as regras do artigo "Unhobbling agent harnesses"

| Regra | Onde está no código |
| --- | --- |
| Validar o trabalho pronto, uma vez, contra critérios claros; sem revisor por passo | `validator.validate` roda só depois de todas as tarefas. Falhas voltam como um único prompt de reparo com só os critérios reprovados (`executor.repair_prompt`), com no máximo `HARNESS_VALIDATION_RETRIES` (2) retentativas. |
| Sem boosters nem raciocínio roteirizado; esforço por parâmetro | Os prompts (`skills/*.md`, `executor.py`) são prosa curta, sem IMPORTANT/MUST. O esforço é `low/medium/high`, mapeado para `think` (Ollama) e `reasoning_effort` (LM Studio). |
| Dar objetivo, razões e critérios de conclusão, não passos | Cada tarefa tem `objective`, `why` e `done_when`. As subtarefas aparecem ao executor como "aspectos cobertos (escopo, não passos; o método é seu)". |
| Ferramentas gerais simples primeiro | `read_file`, `write_file`, `list_files`, `run_command`, `load_skill`. As únicas ferramentas estreitas são as MCP de issues, que impõem a fronteira somente leitura. |
| Agente único com skills, sem delegação | Um loop (`executor.run_task`); skills são notas markdown carregadas sob demanda. |
| Sinais de recurso visíveis; limites duros só como backstop | Cada resultado de ferramenta termina com `[resources] time … tokens … tool calls …` (reais). A UI mostra os mesmos números. Os limites derivam do plano (≥ 5× o estimado, com pisos) e só interrompem uma execução descontrolada. |
| Inegociáveis | Fronteira do workspace na ferramenta, aprovação humana obrigatória, backstops, ferramentas de issues somente leitura, Pydantic estrito, mypy strict, ruff, testes e evals. |

### Estimativas geradas pelo sistema
O modelo só informa `expected_tool_calls` por tarefa. O sistema converte isso em **tokens**
(contexto que cresce a cada chamada) e **tempo** usando a velocidade *medida nesta máquina*
(`.harness/calibration.json`, atualizada a cada chamada de escopo/plano). Na primeira vez vale o
padrão de 25 tok/s, e a UI diz se a base é "medida" ou "valor padrão". É uma aproximação; compare
com os números reais da execução.

## A fronteira de isolamento (leia antes de confiar)

- **Arquivos:** `read_file`/`write_file`/`list_files` resolvem o caminho real e recusam `..`,
  caminhos absolutos, unidades do Windows e symlinks que saiam do workspace (testado). Há limite de
  tamanho por arquivo (256 KiB) e por workspace (8 MiB).
- **Comandos:** `run_command` roda **sem shell** (sem pipes/redirecionamentos), com `cwd` no
  workspace, ambiente filtrado (sem suas variáveis; `HOME` aponta para o workspace), lista de
  programas permitidos, argumentos com caminhos validados, timeout (60 s) e limites de CPU/arquivo no POSIX.
  `python` é sempre o interpretador do próprio harness.
- **Limite real:** isso **não é um sandbox de SO**. Um programa permitido, como `python`, executa
  código arbitrário com as permissões do seu usuário e pode ler fora da pasta por dentro do
  próprio código. O que a ferramenta garante é a fronteira das ferramentas de arquivo. Para
  isolamento forte, rode em contêiner ou VM, ou desligue os comandos com `HARNESS_ALLOW_COMMANDS=`.
- **UI local:** só aceita `Host` local (contra DNS rebinding); POSTs exigem um token embutido na
  página e `Origin` igual; escuta em `127.0.0.1`. As rotas de triagem antigas seguem sem escrita.

## Costuras para a fase 2 (always-on)

A fase 1 já se organiza como o artigo "Building always-on agents" pede, sem implementar a camada:

| Primitiva | Costura na fase 1 | Fase 2 |
| --- | --- | --- |
| Event inbox | Toda ação externa vira um `InboxEvent` com `dedupe_key`; **um worker** os consome (`inbox.py`, `Harness.work`). A interface `Inbox` tem uma implementação em memória. | Tabela durável no PostgreSQL com a mesma interface, worker único por lock, retomada ao reiniciar |
| Timers | — | Tabela separada e scheduler que despeja eventos na inbox |
| Memória | Cada missão grava `memory/progress.md` fora do workspace do agente | Diretório por workspace: instruções, notas, já-reportado, progresso; índice no início de cada run |
| Permissões | Aprovação do plano é uma *deferred tool call*: a run termina com `pending = approve_plan`; a resposta volta como evento `approval.granted` com o hash do plano | Mesmo padrão sobre a inbox durável; credenciais fora do ambiente do agente |
| Outbox | Eventos da missão em `events.jsonl` alimentam a UI | Tabela e dispatcher, começando quieto |

Estado em `MissionStore` (arquivos hoje); `state.json` é gravado de forma atômica. Missões
interrompidas por um reinício ficam `failed` na fase 1; na fase 2 serão retomadas.

## Mapa do código (`src/issue_brief/harness/`)

`config.py` (env) · `llm.py` (Ollama, LM Studio, saída estruturada) · `offline.py` (modelo
determinístico) · `models.py` (Pydantic estrito: plano, critérios, missão) · `planner.py` (escopo e
plano) · `meter.py` (tempo/tokens reais, estimativas, limites) · `workspace.py` (a fronteira) ·
`tools.py` · `executor.py` · `validator.py` (reusa `check_report`) · `mission.py` (máquina de estados e
worker) · `inbox.py` · `store.py` · `api.py` + `static/index.html` (UI sem build).
