# MCP Automation Toolkit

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

Trecho de uma execução:

```text
## #12 · high
- Summary: CSV export fails for an empty date range
- Evidence (#12): The export button returns an error whenever the chosen date range has zero events.
  (...)
- Next step: Confirm impact and reproduce using a minimal local fixture.
```

Para usar outro conjunto de dados, crie um JSON com a mesma estrutura de [examples/issues.json](examples/issues.json). Os campos são `id` (inteiro positivo e único), `title`, `body`, `labels` (opcional) e `state` (opcional, `open` por padrão). Limites: 40 issues, 4.000 caracteres por corpo e 256 KiB por snapshot. Nesta versão, a importação é por arquivo; não há sincronização com o GitHub.

## Rodar com um LLM local

Em uma máquina com [Ollama](https://docs.ollama.com/) instalado e em execução:

```bash
ollama pull qwen3:4b
uv run --locked issue-brief examples/issues.json --backend ollama
```

O modelo precisa suportar [tool calling](https://docs.ollama.com/capabilities/tool-calling) e [saída estruturada](https://docs.ollama.com/capabilities/structured-outputs). O padrão é `qwen3:4b`. Para trocar o modelo ou a porta, use as variáveis do [`.env.example`](.env.example). O cliente conecta somente em loopback, sem proxy nem redirecionamento. Use um modelo instalado que rode localmente; não exponha o Ollama à rede para esta demo.

## Arquitetura

```text
CLI → agente ── stdio (MCP) ──→ servidor → snapshot JSON
        │
        ├─ mock offline ou Ollama local
        └─ validação das evidências → relatório Markdown ou JSON
```

1. O cliente inicia o servidor pelo [SDK Python de MCP](https://py.sdk.modelcontextprotocol.io/) e descobre os schemas de ferramentas com `tools/list`.
2. O modelo escolhe entre **`list_issues`** (lista títulos e rótulos, com filtro por estado e busca) e **`get_issue`** (carrega o relato completo de um ID). O cliente executa as chamadas via MCP e devolve as respostas ao modelo.
3. O modelo propõe até três recomendações. O código rejeita IDs repetidos, issues fechadas ou não consultadas e citações que não constam literalmente no relato.
4. A CLI imprime o resultado; não modifica o snapshot, não executa comandos sugeridos pelo modelo e não escreve no GitHub.

O texto de uma issue é tratado como dado não confiável. O agente permite apenas duas ferramentas de leitura, com até quatro rodadas e dez chamadas. Validar a citação prova que ela está no relato, não que o relato seja verdadeiro ou que a prioridade esteja correta. O relatório é para revisão humana.

### Estrutura

| Caminho | Papel |
| --- | --- |
| `src/issue_brief/server.py` | Servidor MCP e ferramentas de consulta |
| `src/issue_brief/agent.py` | Descoberta e chamada de ferramentas, com limites |
| `src/issue_brief/model.py` | Adaptadores offline e Ollama |
| `src/issue_brief/domain.py` | Validação do snapshot, relatório e evidências |
| `src/issue_brief/cli.py` | Entrada e saída da demo |
| `examples/` · `tests/` | Dados fictícios e testes automatizados |

## Verificações

```bash
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy
uv run --locked pytest -q
```

O GitHub Actions roda essas verificações e a CLI offline no Python 3.11 e 3.12. Os testes percorrem o subprocesso MCP real, verificam limites e rejeições e exercitam o contrato HTTP do Ollama com um transporte simulado. O CI não baixa pesos de modelos.

## Autor

Leone Marcos · [Site](https://leonemarcos.com/) · [GitHub](https://github.com/LeoneMarcos)
