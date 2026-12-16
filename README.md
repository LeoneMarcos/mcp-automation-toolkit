# MCP Automation Toolkit

[![CI](https://github.com/LeoneMarcos/mcp-automation-toolkit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/LeoneMarcos/mcp-automation-toolkit/actions/workflows/ci.yml)

> **Demo: Issue Brief.** Transforme um backlog de issues em até três recomendações com prioridade, evidência citada e próximo passo. O agente usa um servidor MCP real e não altera nenhuma issue.

Quando o backlog cresce, o trabalho não é só resumir: é decidir o que merece atenção e mostrar por quê. Nesta demo, o agente lê um snapshot local via MCP. A aplicação só aceita recomendações sobre issues abertas que foram consultadas, com uma citação literal do corpo da issue.

## Rodar em um minuto

Pré-requisitos: **Python 3.11 ou 3.12** e [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
uv sync --locked
uv run --locked issue-brief examples/issues.json
uv run --locked issue-brief examples/issues.json --format json
```

A primeira instalação baixa dependências. Depois disso, a demo funciona sem rede e sem chave (`uv run --offline --locked issue-brief examples/issues.json`). O modo padrão usa respostas determinísticas no lugar do modelo, mas **o processo servidor e as chamadas MCP são reais**. A amostra é fictícia e vem com bugs, melhorias e uma issue encerrada.

<details>
<summary>Ver a saída Markdown da demo offline</summary>

```markdown
# Issue triage

Mode: offline

## #12 · high
- Summary: CSV export fails for an empty date range
- Evidence (#12): The export button returns an error whenever the chosen date range has zero events. A CSV with headers only would let the scheduled import continue.
- Next step: Confirm impact and reproduce using a minimal local fixture.

## #17 · normal
- Summary: Saving a renamed board resets its selected filter
- Evidence (#17): Renaming a board while the archived filter is active resets the filter to All after saving. The filter should stay active.
- Next step: Verify the reported behavior and add a regression test.

## #22 · low
- Summary: Clarify timezone in the weekly digest
- Evidence (#22): The weekly digest shows a time but does not specify its timezone. Add an explicit timezone to the timestamp.
- Next step: Clarify scope and expected behavior before implementation.
```

</details>

Para usar outro conjunto de dados, crie um JSON com a mesma estrutura de [examples/issues.json](examples/issues.json). Os campos são `id` (inteiro positivo e único), `title`, `body`, `labels` (opcional) e `state` (opcional, `open` por padrão). Limites: 40 issues, 4.000 caracteres por corpo e 256 KiB por snapshot. Nesta versão, a importação é por arquivo; não há sincronização com o GitHub.

## Rodar com um LLM local

Em uma máquina com [Ollama](https://docs.ollama.com/) instalado e em execução:

```bash
ollama pull qwen3:4b
uv run --locked issue-brief examples/issues.json --backend ollama
```

O modelo precisa suportar [tool calling](https://docs.ollama.com/capabilities/tool-calling) e [saída estruturada](https://docs.ollama.com/capabilities/structured-outputs). O padrão é `qwen3:4b`. Para trocar o modelo ou a porta, use as variáveis do [`.env.example`](.env.example). O cliente conecta somente em loopback, sem proxy nem redirecionamento. Use um modelo instalado que rode localmente; não exponha o Ollama à rede para esta demo.

## API REST (FastAPI)

O mesmo agente e as mesmas ferramentas MCP, expostos por HTTP assíncrono:

```bash
uv run --locked issue-brief-api          # http://127.0.0.1:8000 (docs em /docs)
curl -X POST http://127.0.0.1:8000/v1/triage
curl -X POST http://127.0.0.1:8000/v1/triage -H 'content-type: application/json' -d '{"backend":"offline"}'
```

| Rota | Papel |
| --- | --- |
| `GET /health` | Liveness e fonte de dados em uso (`snapshot` ou `postgres`) |
| `POST /v1/triage` | Executa a triagem; corpo opcional `{"backend": "offline" \| "ollama"}` (padrão `offline`) |

Resposta: `{"backend", "source", "recommendations": [...]}`, com os mesmos cartões validados do CLI (Pydantic com `extra="forbid"`, IDs inteiros estritos). Não há rota de escrita: só essas duas rotas existem e um teste garante isso. Cada execução inicia um subprocesso MCP, então há limite de concorrência (excesso responde **429**), timeout (**504**) e mensagens de erro que não vazam detalhes internos (**502** para modelo indisponível ou relatório reprovado na validação, **503** para backend não utilizável). O backend `ollama` continua restrito a loopback; dentro de um contêiner isso significa que ele só alcança um Ollama no próprio contêiner. Variáveis: `ISSUE_BRIEF_SNAPSHOT` (padrão `examples/issues.json`), `ISSUE_BRIEF_DATABASE_URL`, `ISSUE_BRIEF_HOST` (padrão `127.0.0.1`) e `ISSUE_BRIEF_PORT`.

## PostgreSQL e Docker Compose

As ferramentas `list_issues` e `get_issue` leem de uma interface única (`IssueStore`) com duas implementações: o snapshot JSON (padrão, usado nos testes e no modo offline) e o PostgreSQL. A regra de busca é uma só função compartilhada, então os dois backends não divergem, e um teste compara os resultados dos dois. A sessão do PostgreSQL é aberta com `default_transaction_read_only=on`: as ferramentas continuam somente leitura também no banco.

Modelo relacional (`src/issue_brief/schema.sql`): `issues` (id, título, corpo, estado), `labels` (nome único) e `issue_labels` (N:N, com `position` para preservar a ordem dos rótulos). As restrições `CHECK` espelham os limites do Pydantic.

```bash
docker compose up --build        # db + seed (único) + api em http://127.0.0.1:8000
curl -X POST http://127.0.0.1:8000/v1/triage
docker compose down -v           # remove também o volume do banco
```

O serviço `migrate` cria o esquema e carrega `examples/issues.json` (upsert idempotente; não remove issues que saíram do snapshot). O banco **não publica porta** e a API escuta só em `127.0.0.1` no host. A senha padrão é de desenvolvimento; troque com `POSTGRES_PASSWORD` (use caracteres seguros para URL). A string de conexão vai ao subprocesso MCP por variável de ambiente, nunca por argumento de linha de comando.

Sem Docker: `export ISSUE_BRIEF_DATABASE_URL=postgresql://...`, depois `uv run --locked issue-brief-db seed examples/issues.json` e `uv run --locked issue-brief --postgres` (ou `issue-brief-api`). Os testes de PostgreSQL usam `ISSUE_BRIEF_TEST_DATABASE_URL` (um banco descartável: as tabelas são **truncadas**); sem ela são pulados localmente, e o CI exige a variável.

## Evals determinísticas

```bash
uv run --locked issue-brief-eval                         # relatório em Markdown
uv run --locked issue-brief-eval --format json --output evals-report.json
```

`evals/golden.json` tem 13 casos de issues com a recomendação esperada (IDs e prioridades, em ordem): backlog vazio, só issues fechadas, bloqueador fechado, mais candidatos que vagas, desempate por ID, rótulos em caixa mista, injeção de prompt no corpo da issue, corpo longo, Unicode e orçamento de ferramentas com 25 issues. O runner executa o agente real (subprocesso MCP incluído) em cada caso e calcula: taxa de acerto exato, precisão e revocação de IDs, acurácia de prioridade, validade das citações (a evidência é substring do corpo, conferida de forma independente), recomendações em issues fechadas ou inexistentes, e cumprimento do orçamento (4 rodadas, 10 chamadas, nenhuma chamada recusada). O comando sai com código 1 se houver regressão; o CI roda a suíte e publica o relatório no resumo do job. A saída é idêntica entre execuções.

**O que isso mede, e o que não mede.** No modo offline o "modelo" é o ranqueador determinístico do projeto (rótulos `blocking` > `bug` > resto, empate por ID). Então as evals offline protegem o *pipeline* (ferramentas, limites, validação de evidência, ordenação) contra regressões, mas **não avaliam a qualidade de um LLM**. Para pontuar um modelo real contra os mesmos casos: `issue-brief-eval --backend ollama --min-exact-match 0.6`. Os testes incluem controles negativos (modelos que trocam prioridades, fabricam recomendações ou estouram o orçamento) para mostrar que as métricas realmente falham.

## Observabilidade do agente

```bash
uv run --offline --locked issue-brief examples/issues.json --trace ./issue-brief-run.jsonl
```

`--trace PATH` cria um arquivo **local e novo**; não sobrescreve arquivos existentes e não mistura execuções. O relatório continua no stdout. Cada tentativa processada tem um evento JSONL, gravado na hora: schema versionado, sequência, rodada, ferramenta, argumentos, latência em milissegundos, status, resumo do resultado e motivo de rejeição. Chamadas bloqueadas pelo limite ou proibidas na resposta final não são executadas e têm duração zero.

```json
{"schema_version":1,"sequence":1,"round":1,"tool":"list_issues","arguments":{},"elapsed_ms":27.684,"status":"ok","result":{"issue_count":4},"rejection_reason":null}
```

O registro preserva apenas os argumentos estruturados permitidos (estado e ID) e resultados resumidos (contagem ou ID). Texto livre, payload completo, nomes de ferramentas desconhecidas e detalhes brutos de erros ficam de fora. Motivos como `unpublished_tool`, `mcp_rejected` e `call_limit` permitem separar falhas de autorização, de execução e de orçamento. Mesmo assim, revise o arquivo antes de compartilhá-lo: IDs e contagens podem ser internos. Sem `--trace`, nenhum arquivo de observabilidade é criado.

## My Harness: harness agêntico local (missões)

Uma missão em quatro tempos: **escopo** (perguntas clicáveis se estiver aberto) → **plano** com
tarefas, critérios de conclusão e estimativas de tempo/tokens → **sua aprovação** → **execução** por
um agente único numa pasta isolada, com ferramentas MCP e gerais → **validação única no final**, com
retentativas limitadas. Backends 100% locais: Ollama (Qwen), LM Studio ou o modo offline.

```bash
uv run --locked issue-brief-harness     # UI em http://127.0.0.1:8000/
# No Windows, sem terminal: duplo clique em scripts\iniciar-harness.cmd (sobe e abre a tela).
```

A UI é um chat local (sem build em tempo de execução nem CDN; Tailwind compilado e versionado): escopo, perguntas, plano com aprovação, execução com cada ferramenta visível e validação aparecem em sequência, com status e contadores de tempo e tokens ao vivo, e a pasta de trabalho é escolhida no próprio campo de mensagem. A camada always-on (inbox durável, timers/agendamentos, memória em arquivos, aprovação como chamada adiada e avisos quietos) funciona com SQLite por padrão (sem Docker) ou PostgreSQL. Como rodar com Ollama/LM Studio, no Windows, a missão de exemplo, as regras de design e os limites da fronteira
de isolamento estão em [docs/harness.md](docs/harness.md).

## Arquitetura

```text
CLI ─┐
     ├→ agente ── stdio (MCP) ──→ servidor → snapshot JSON ou PostgreSQL (leitura)
API ─┘    │
          ├─ mock offline ou Ollama local
          ├─ trace JSONL local, opcional
          └─ validação das evidências → relatório Markdown ou JSON
```

1. O cliente inicia o servidor pelo [SDK Python de MCP](https://py.sdk.modelcontextprotocol.io/) e descobre os schemas de ferramentas com `tools/list`.
2. O modelo escolhe entre **`list_issues`** (lista títulos e rótulos, com filtro por estado e busca) e **`get_issue`** (carrega o relato completo de um ID). O cliente executa as chamadas via MCP e devolve as respostas ao modelo.
3. O modelo propõe até três recomendações. O código rejeita IDs repetidos, issues fechadas ou não consultadas e citações que não constam literalmente no relato.
4. A CLI imprime o resultado; não modifica o snapshot, não executa comandos sugeridos pelo modelo e não escreve no GitHub.

## Execução restrita e somente leitura

Isto **não é um sandbox do sistema operacional**. No agente de triagem, o cliente inicia apenas o subprocesso MCP da própria aplicação por stdio; não tem ferramenta de shell e não executa comandos vindos do modelo. (O mini harness, mais abaixo, é outro agente: tem `run_command` restrito ao workspace, com os limites descritos em [docs/harness.md](docs/harness.md).) As duas ferramentas leem o snapshot, sem alterar arquivos de entrada nem o GitHub. O trace é uma saída local opcional, em caminho indicado pela pessoa. Com Ollama, o cliente HTTP aceita só loopback e não usa proxy nem segue redirecionamentos. O processo ainda roda com as permissões do usuário local.

O texto de uma issue é tratado como dado não confiável. O agente permite apenas duas ferramentas de leitura, com até quatro rodadas e dez chamadas. Validar a citação prova que ela está no relato, não que o relato seja verdadeiro ou que a prioridade esteja correta. O relatório é para revisão humana.

### Estrutura

| Caminho | Papel |
| --- | --- |
| `src/issue_brief/server.py` | Servidor MCP e ferramentas de consulta |
| `src/issue_brief/agent.py` | Descoberta e chamada de ferramentas, com limites |
| `src/issue_brief/model.py` | Adaptadores offline e Ollama |
| `src/issue_brief/domain.py` | Validação do snapshot, relatório e evidências |
| `src/issue_brief/store.py` · `db.py` · `schema.sql` | Fontes de dados somente leitura (JSON e PostgreSQL), esquema e seed |
| `src/issue_brief/api.py` | API FastAPI sobre o mesmo agente |
| `src/issue_brief/evals.py` · `evals/golden.json` | Runner de evals, métricas e dataset dourado |
| `src/issue_brief/harness/` | Mini harness de missões (UI local, backends locais); veja [docs/harness.md](docs/harness.md) |
| `Dockerfile` · `docker-compose.yml` | Banco, seed e API em contêineres |
| `src/issue_brief/cli.py` | Entrada e saída da demo |
| `src/issue_brief/trace.py` | Registro JSONL local e filtragem dos dados |
| `examples/` · `tests/` | Dados fictícios e testes automatizados |

## Verificações

```bash
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy
uv run --locked pytest -q
uv run --locked issue-brief-eval
```

O GitHub Actions roda essas verificações, a CLI offline e as evals no Python 3.11 e 3.12, com um PostgreSQL de serviço para os testes de banco, e um job separado sobe o `docker compose` e faz um teste de fumaça na API. Os testes percorrem o subprocesso MCP real, verificam limites e rejeições, exercitam a API por ASGI e o contrato HTTP do Ollama com um transporte simulado. O CI não baixa pesos de modelos.

## Licença

[MIT](LICENSE).

## Autor

Leone Marcos · [Site](https://leonemarcos.com/) · [GitHub](https://github.com/LeoneMarcos)
