# My Harness: harness agêntico local

Uma missão passa por quatro tempos. Um agente único executa; um humano aprova o plano; uma
validação final confere cada versão do resultado. Tudo roda na sua máquina (Ollama, LM Studio ou o modo
offline determinístico) e nada chama API paga ou de nuvem, a não ser que você escolha a Groq (opcional, veja abaixo).

```text
missão ─► 1 ESCOPO ─► 2 PLANO ─► (aprovação humana) ─► 3 EXECUÇÃO ─► 4 VALIDAÇÃO FINAL
          perguntas    tarefas,    deferred call        1 agente,      critérios do plano,
          se aberto    critérios,  approve_plan         1 workspace    falhas voltam com
                       estimativas                                     evidência para corrigir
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
4. **Groq (nuvem, opcional):** o único backend que sai do seu PC. Com ele selecionado, o texto da
   missão e o conteúdo dos arquivos da pasta de trabalho são enviados à Groq. O host é fixo
   (`https://api.groq.com/openai/v1`) e a lista de modelos vem da própria API; o padrão é
   `qwen/qwen3.8-27b` quando ela o lista (troque com `GROQ_MODEL` ou no seletor).
   A chave **não vai para variável de ambiente nem para arquivo**: abra **Configurações → Chave da
   Groq**, cole a chave (`gsk_…`) e clique em **Salvar no cofre do Windows**. O harness testa a
   chave na Groq antes de guardar e a grava no Gerenciador de Credenciais (criptografada pelo
   DPAPI da sua conta; serviço `my-harness`, usuário `groq`, visível em `cmdkey /list`). A chave
   nunca volta para a página, nem aparece em log, banco, evento ou `preferences.json`; **Remover
   chave** apaga a credencial. Sem cofre (Docker, servidor Linux), `GROQ_API_KEY` serve de
   alternativa e o cofre, quando existe, tem prioridade.
   ```bash
   export HARNESS_BACKEND=groq              # opcional: Groq como servidor padrão
   uv run --locked issue-brief-harness
   ```
   Também dá para trocar o servidor e o modelo na própria UI, no chip de modelo do campo de
   mensagem. A lista de modelos vem do servidor local e mostra **todos** os modelos instalados,
   um por opção, com a contagem logo abaixo tirada da mesma resposta; o campo "Nome do modelo"
   aceita um nome fora da lista. Vale para missão nova, pausada ou aguardando você.

**Missão de exemplo** (usa as ferramentas MCP de issues e o workspace):

> Triagem das issues abertas de examples/issues.json: escolha até três, priorize por impacto, cite
> evidência literal do corpo de cada uma e escreva report.json e um brief.md para leitura humana.

Para um uso geral, descreva qualquer entrega em arquivos (ex.: "crie um script Python que ordena
um CSV e um teste que o prove"). Os arquivos ficam na **pasta de trabalho** da missão; veja
"Pasta de trabalho" abaixo (por padrão, `.harness/missions/<título>-<id8>/workspace/`).

**Contexto:** o Ollama usa `OLLAMA_NUM_CTX` (padrão 16384). No LM Studio o tamanho do contexto é
definido ao carregar o modelo. Cada tarefa começa com contexto novo; o workspace carrega o estado.

## Pasta de trabalho (onde os arquivos ficam)

O campo de mensagem tem um **chip de pasta** (ícone de pasta, ao lado do modelo), sempre visível
antes de enviar; logo abaixo do campo, uma linha diz para onde os arquivos vão
(`<pasta base>/‹id›/workspace`) com o atalho **Trocar pasta**.

- **Estrutura:** cada missão cria a própria pasta isolada em `<pasta base>/<título>-<id8>/workspace`, onde a pasta leva o título da missão e os 8 primeiros caracteres do id (ex.: `jogo-tetris-65e569f7`). O agente
  só enxerga essa pasta (a fronteira é da ferramenta, como em "A fronteira de isolamento"); o resto
  da pasta base, e das outras missões, fica fora do alcance dele.
- **Padrão:** `<HARNESS_HOME>/missions` (por padrão, `.harness/missions`). Com `HARNESS_WORKSPACES`
  definida, ela vira o padrão.
- **Trocar:** digite ou cole o caminho **completo** (no Windows, copie a barra de endereço do
  Explorador de Arquivos, ex.: `C:\Users\voce\missoes`) e clique **Usar esta pasta** (ou Enter). A pasta é criada se não
  existir e testada com uma escrita. Recusados, com o motivo na tela: caminho relativo, raiz do
  disco, arquivo no lugar de pasta, pasta sem permissão de escrita e pastas dentro do estado interno
  do harness. **Voltar à padrão** desfaz a escolha.
- **Persiste:** a escolha fica em `<HARNESS_HOME>/preferences.json` e vale após reiniciar. Uma
  escolha salva vale mais do que `HARNESS_WORKSPACES`. Não mexe em SQLite nem em PostgreSQL.
- **Missões já criadas não mudam de lugar.** Cada missão grava o caminho exato do próprio
  workspace ao ser criada, então trocar a pasta base só vale para as missões novas (inclusive as
  agendadas, que usam a pasta vigente na hora em que disparam). Missões de antes desta mudança
  continuam em `<HARNESS_HOME>/missions/<id>/workspace`, e **excluir uma missão na UI apaga também a pasta dela e os arquivos produzidos** (só pastas com o nome da própria missão; nada fora disso é tocado).
- **Onde ver:** na conversa, logo abaixo da sua mensagem, aparece o caminho exato do workspace da
  missão (e o chip de pasta passa a mostrá-lo). O cartão final repete o caminho, com botão para
  copiá-lo, e lista os arquivos gerados (clique para ver o conteúdo).

Só quem tem o token da página (a própria UI) pode trocar a pasta. Escolha uma pasta sua; o agente
cria e altera arquivos apenas dentro de `<base>/<título>-<id8>/workspace`, mas roda com as suas permissões
(veja o aviso sobre `run_command`).

## A interface: um chat

A missão inteira é **uma conversa**, em ordem: a sua mensagem (com modelo e pasta logo abaixo), o
entendimento do escopo e as premissas, as **perguntas** num cartão com opções clicáveis (a última, "Outra resposta (especificar)",
revela o campo de texto; o que você digita ali é a resposta, palavra por palavra; perguntas com
`"multiple": true` mostram caixas de seleção e enviam uma lista), o **plano**
num cartão legível (objetivo, tarefas com estimativa, "como vou saber que terminou", limites) com
**Aprovar e executar** / **Pedir ajuste** / **Cancelar** ali mesmo, a **execução** em blocos por
tarefa com cada ferramenta usada aparecendo enquanto roda, a **validação** critério por critério e
um **cartão final** com o resultado, os arquivos e a pasta.

- **Campo de mensagem:** texto (Enter envia, Shift+Enter quebra linha), **chip de modelo** (servidor,
  modelo e esforço) e **chip de pasta**, ambos visíveis antes de enviar. Com um plano esperando,
  o que você escreve vira um pedido de ajuste do plano. Enquanto o modelo trabalha, o botão de
  enviar vira **Parar**.
- **Transparência:** acima do campo, uma linha de status sempre visível diz se o modelo está
  rodando ou parado e o que está fazendo agora ("Montando o plano", "Executando a tarefa 2 de 3:
  …", "usou write_file", "modelo respondendo há 12s"), com contadores ao vivo de **tempo**,
  **tokens** e **chamadas ao modelo** da missão inteira (escopo, plano, execução e validação; os
  totais ficam salvos na missão). O tempo corre a cada segundo; os tokens sobem a cada resposta do
  modelo. A interface consulta o processo de execução a cada segundo. O raciocínio enviado
  em campos separados por Ollama ou LM Studio aparece durante a chamada, até 2.000 caracteres.
  Com respostas sem streaming ou tags `<think>` no texto, aparece no fim da resposta.
- **Idioma.** A engrenagem abre **Settings → Interface language**. O padrão é inglês.
  A escolha de português fica neste navegador. O modelo recebe a instrução de escrever no
  idioma da missão. A simulação offline usa exemplos fixos em inglês.
- **Plano de execução.** A lista recolhível mostra tarefas concluídas, atual e pendentes.
  Excluir em **Recentes** remove registro, eventos, capturas, avisos e lembretes. Pare uma
  execução antes de excluir. A pasta de trabalho, as notas globais e as recorrências ficam.
- **Entrega.** O último retorno do executor deve resumir o resultado, como usar e limitações.
  Se vier incompleto, o agente pode fazer uma chamada adicional sem ferramentas na validação,
  respeitando os limites. O cartão permite copiar o caminho, abrir a pasta na máquina do
  servidor ou iniciar outra missão em outra pasta. Missões antigas usam os dados disponíveis.
- **Sem detalhe técnico na tela principal.** Worker, banco (SQLite/PostgreSQL), comandos permitidos
  e pastas padrão ficam em **Configurações → Diagnóstico**. Instruções permanentes e
  missões recorrentes ficam nas outras abas do mesmo painel.
- **Visual:** nome **My Harness**, marca própria (um "H" com um nó no centro, recortado de um
  quadrado; `static/logo.svg` é o favicon e segue o tema do sistema), esquema **monocromático**
  claro e escuro com os tokens do shadcn/ui (`--primary`, `--radius`, ...) em `oklch` neutro, no
  padrão do Lume Design. A única cor é o vermelho de erro; sucesso e andamento são ditos por ícone
  e peso. Inter (variável, OFL) e ícones Lucide (ISC), servidos por arquivo local. Foco visível,
  `prefers-reduced-motion` respeitado, alvos de toque ≥ 40 px e sem rolagem lateral no celular
  (a lista de missões vira gaveta).
- **Sem build em tempo de execução e sem CDN.** O `static/app.css` é gerado uma vez e **versionado**;
  a página só carrega arquivos do próprio servidor (`/static/...`). A política de segurança da página
  (`Content-Security-Policy`) proíbe script, estilo e fonte de qualquer outra origem.
- **Alterou classes ou o tema?** Recompile (precisa de Node 20+, só para desenvolvimento):

  ```bash
  cd ui && npm ci && npm run build   # gera static/app.css e static/icons.svg
  ```

  Os fontes ficam em `ui/input.css` (tokens e componentes) e `static/app.js`/`index.html` (classes).
  Licenças dos ativos de terceiros: `ui/NOTICE.md`.

## Testar entregas web

Para validar HTML, instale o Chromium do Playwright uma vez e inicie com o extra visual.
Para JavaScript, instale também o Node.js e deixe `node` no PATH.

```bash
uv sync --locked --extra visual
uv run --locked --extra visual playwright install chromium
uv run --locked --extra visual issue-brief-harness
```

O botão **Testar** amplia a prévia servida pelo harness. Scripts, módulos ES, CSS, imagens e
JSON devem usar caminhos relativos à página ou ao módulo. O iframe tem origem opaca, sem
acesso ao documento pai. Uma chave de leitura por missão restringe os recursos acessíveis.
A prévia bloqueia recursos externos. Projetos que exigem servidor próprio, CDN, caminhos
absolutos da raiz ou APIs de armazenamento podem precisar de outro ambiente.

Para testar separadamente, abra um terminal na pasta da missão e rode
`python -m http.server 8080 --bind 127.0.0.1`. Acesse `http://127.0.0.1:8080/index.html`.
Encerre com Ctrl+C. Esse servidor serve a pasta inteira e não aplica o isolamento da prévia.

Na validação final, o harness confere JSON, compila Python em memória, resolve referências
locais do HTML e passa JavaScript ao `node --check` por entrada padrão, respeitando o modo
de cada script. Depois, se houver HTML, o Chromium abre uma cópia em memória sem rede,
priorizando a entrada HTML aprovada ou, na ausência dela, o `index.html` mais próximo da raiz. Por tentativa, registra uma captura de
1280 × 720 e até 12 diagnósticos de inicialização, incluindo erros de script, console e 404.
A observação vai até cerca de 1,2 s após o carregamento.

A validação tem **duas camadas**.

**1. Portões mecânicos (do harness, inegociáveis).** Só entram aqui checagens cujo feedback é
exato e literal: sintaxe e parse (JS, Python, JSON), os arquivos do contrato e o ponto de entrada
aprovado existem, comandos de verificação do plano, a página carrega e os erros de console na
inicialização. A reprovação devolve o diagnóstico literal (arquivo, linha, erro), nunca um
julgamento. Enquanto um portão reprova, o plano de correção nasce desses diagnósticos e o modelo
nem é chamado para testar: não adianta testar uma página que não abre.

**2. Autovalidação instrumentada (do próprio executor).** Com os portões verdes, o mesmo modelo
que executou o plano testa a entrega com as ferramentas do harness, e ninguém o avalia de fora.
Os critérios "julgados" do plano viram o checklist que guia o teste, não notas dadas por outro
modelo. As ferramentas, disponíveis só nessa fase:

- `browser_open`: serve o artefato localmente, sem rede, e abre no Chromium; responde o título,
  botões, campos, canvas principal, se a página ouve teclas e se usa a Gamepad API;
- `browser_screenshot`: salva a captura como evidência da missão e diz quanto da página (e do
  canvas principal) mudou desde a anterior;
- `browser_click`, `browser_keys` (com tempo de pressão), `browser_type`, `browser_wait`;
- `gamepad_connect` e `gamepad_input`: um **gamepad virtual** padrão, conectado pela Gamepad API,
  com botões (a, b, x, y, start, setas…) e eixos; o harness avisa se a página leu o controle;
- `browser_console` e `browser_dom` (inspeção do DOM por seletor);
- as ferramentas gerais de leitura e comando. Escrever arquivos é recusado durante o teste: o que
  precisa mudar vai no diagnóstico e é corrigido logo depois.

O modelo **precisa** registrar uma sessão e responder um **relatório de verificação** nas palavras
dele: o que testou, o que observou e a conclusão (funciona ou não funciona, com diagnóstico). O
harness confere só a **evidência**, de forma mecânica: a página foi aberta, houve captura, numa
página interativa os controles foram usados com captura depois, e numa missão com gamepad o
gamepad foi usado. Faltando algo, devolve ao modelo exatamente o que falta, na mesma conversa,
sem limite de tentativas. Numa página estática bastam abrir e capturar.

A conclusão é do modelo. Se ele conclui que **não funciona**, o plano de correção nasce do
diagnóstico dele, o executor corrige e a validação roda de novo: portões e um novo autoteste. Se
conclui que **funciona** e os portões passam, a missão termina, e o resumo final mostra "Como foi
verificado" com o relatório dele. O cartão de validação mostra o relatório (testei, observei,
conclusão) e as capturas da sessão.

**Removido:** o juiz externo que pontuava critérios abstratos em linguagem natural e injetava o
veredito no loop de correção, e o teste de fluxo roteirizado que clicava e apertava teclas por
conta própria. A máquina do teste de fluxo virou o conjunto de ferramentas do modelo.

Sem Playwright/Chromium, o autoteste fica **Não verificado** e vale a regra de sempre: só com
verificações indisponíveis restando, a missão pausa e mostra "Algumas verificações não puderam
ser executadas.", sem pedir ao modelo que instale software. As capturas ficam fora da pasta de
trabalho, em `missions/<id>/memory/validation-<tentativa>.png` (inicialização) e
`selftest-<tentativa>-<n>.png` (sessão do executor).

Para gerar as imagens do cartão em `docs/prints/` (só desenvolvimento, com o extra visual):
`uv run --locked --extra visual python scripts/selftest_prints.py`. Para o seletor de modelo aberto
com dois modelos instalados: `scripts/model_picker_prints.py`. O CI faz o mesmo no job `browser`
e anexa as imagens como artefato.

## Contrato de entrega e correções

Antes da aprovação, o plano mostra o ponto de entrada e os comandos de verificação.
O campo `entry_point` integra o hash aprovado. Se o modelo omitir a entrada, o harness
tenta identificá-la pelo comando de inicialização ou por um arquivo inequívoco do plano.
Por exemplo, `python game_prototype_executable.py` completa um critério de arquivo escrito
sem a extensão. Se a entrada declarada contradiz o comando direto, o modelo precisa revisar
o plano antes de apresentá-lo. Projetos sem um arquivo principal podem deixar o campo vazio.

Cada tarefa recebe o caminho acordado e os critérios completos. Antes da validação, se faltar
a entrada e o executor tiver criado um único candidato convencional, como `main.py` na mesma
pasta, o harness corrige o nome e registra os dois caminhos. Preserva arquivos anteriores,
destinos existentes e auxiliares exigidos pelo plano. Quando houver dúvida, devolve os nomes
esperado e encontrados ao executor para ele ajustar a entrega e as referências.

A primeira validação é a tentativa 1. Se falhar, o executor recebe os critérios pendentes,
arquivos, comandos e diagnósticos. A interface mostra a tentativa seguinte, o critério em
foco e a estratégia. Se a mesma falha persistir sem reduzir a quantidade de pendências,
a estratégia muda de correção pontual para isolar a causa, dividir em etapas menores e
trocar a implementação. A partir daí, alterna as três últimas abordagens. Repetir o mesmo
diagnóstico do autoteste, por si só, não conta como progresso.
Cada tentativa volta à validação completa, inclusive para detectar regressões.

**Não há orçamento.** Modelo local não custa dinheiro, então nada interrompe a missão por tokens,
tempo, chamadas ou rodadas: a correção roda até todos os critérios passarem ou até **você parar**
(**Parar** registra o cancelamento e preserva os arquivos). As variáveis `HARNESS_MAX_*` foram
removidas e são ignoradas. Permanecem só as proteções que não são orçamento: backends em loopback,
workspace isolado e a detecção de estagnação (falha repetida muda a estratégia, nunca pausa).

**Plano vivo.** Quando a validação reprova, o harness escreve um **plano de correção** novo, com um
passo por critério que falhou, e o cartão "Plano de execução" passa a mostrá-lo como o plano ativo
(feita/atual/pendente ao vivo). O plano original e os planos de correção anteriores ficam acima,
recolhíveis. Se a validação reprovar de novo, nasce o próximo plano de correção, quantas vezes for
preciso. Replanejar só acontece depois de uma reprovação, nunca por retomar.

**Continuidade.** Plano, aprovação, planos de correção, estado de cada passo, validações com
evidências e as issues já lidas são gravados de forma incremental. Se o processo cair, a missão
volta como **interrompida** com o botão **Continuar**: sem reaprovar, sem regenerar o plano e sem
refazer passo concluído. Ela segue do passo que estava em andamento (inclusive dentro de um plano
de correção), aproveitando os arquivos já produzidos. Só pausam a missão a perda de conexão com o
modelo, um erro do harness ou restarem apenas verificações indisponíveis; nesses casos o modelo
pode ser trocado na própria pausa (vale para os próximos passos) e a pasta da missão, com **Abrir
pasta** e o caminho completo, fica visível em todos os estados.
A persistência não garante que o modelo conseguirá satisfazer um requisito impossível.

## Modelos pequenos e erros

Modelos locais pequenos (ex.: `gemma4:e4b`) às vezes devolvem um plano "quase certo". O harness
aceita o que dá para aproveitar sem inventar conteúdo:

- **Campos que faltam e têm fonte óbvia são derivados:** tarefa sem `title` ganha um título tirado
  do começo do `objective` (primeira oração, até 8 palavras); só `title` vira o objetivo;
  `done_when` ausente vira o próprio objetivo; `why` é opcional; `goal` ausente vem da primeira
  tarefa. Sinônimos comuns (`description`, `steps`, `acceptance_criteria`, `type`, `file`, ...) são
  aceitos e chaves desconhecidas, ignoradas. Listas longas demais são cortadas no limite.
- **Uma nova tentativa com os erros específicos.** Se ainda assim não fechar com o esquema, o modelo
  recebe de volta uma linha por problema (`- tasks.0.objective: Field required`) e responde de novo,
  uma vez. A conversa mostra que isso aconteceu.
- **Erro nunca aparece cru.** Se a segunda resposta também falha, a missão pausa com uma frase curta
  ("O modelo local não conseguiu montar um plano completo… Tente de novo; um esforço maior ou um
  modelo maior costuma resolver."). O detalhe técnico (o relatório do Pydantic, a exceção) vai
  **só para o log do servidor**. Erros de conexão com Ollama/LM Studio também viram uma frase
  ("Não consegui falar com o Ollama. Ele está aberto neste computador?").

## Como o desenho segue as regras do artigo "Unhobbling agent harnesses"

| Regra | Onde está no código |
| --- | --- |
| Validar o trabalho pronto, uma vez, contra critérios claros; sem revisor por passo | Os portões mecânicos (`validator.validate`, `checks`, captura de inicialização) rodam só depois de todas as tarefas; depois, o próprio executor testa com as ferramentas de `selftest.py` e conclui. Cada correção recebe o diagnóstico literal dos portões ou o do próprio modelo em `executor.repair_prompt` e volta à validação completa. |
| Sem boosters nem raciocínio roteirizado; esforço por parâmetro | Os prompts (`skills/*.md`, `executor.py`) são prosa curta, sem IMPORTANT/MUST. O esforço é `low/medium/high`, mapeado para `think` (Ollama) e `reasoning_effort` (LM Studio). |
| Dar objetivo, razões e critérios de conclusão, não passos | Cada tarefa tem `objective`, `why` e `done_when`. As subtarefas aparecem ao executor como "aspectos cobertos (escopo, não passos; o método é seu)". |
| Ferramentas gerais simples primeiro | `read_file`, `write_file`, `list_files`, `run_command`, `load_skill`. As únicas ferramentas estreitas são as MCP de issues, que impõem a fronteira somente leitura. |
| Agente único com skills, sem delegação | Um loop (`executor.run_task`); skills são notas markdown carregadas sob demanda. |
| Sinais de recurso visíveis, sem limites | Cada resultado de ferramenta termina com `[resources] time … tokens … tool calls … no limit` (reais). A UI mostra os mesmos números. Nada interrompe a missão por gasto. |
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
  programas permitidos (padrão: só `python`/`pytest`), argumentos com caminhos validados, timeout (60 s) e limites de CPU/arquivo no POSIX.
  `python` é sempre o interpretador do próprio harness.
- **Limite real:** isso **não é um sandbox de SO**. Um programa permitido, como `python`, executa
  código arbitrário com as permissões do seu usuário e pode ler fora da pasta por dentro do
  próprio código. O que a ferramenta garante é a fronteira das ferramentas de arquivo. Para
  isolamento forte, rode em contêiner ou VM, ou desligue os comandos com `HARNESS_ALLOW_COMMANDS=`.
- **UI local:** só aceita `Host` local (contra DNS rebinding); POSTs exigem um token embutido na
  página e `Origin` igual; escuta em `127.0.0.1`. As rotas de triagem antigas seguem sem escrita.

## Fase 2: a camada always-on

Segue as cinco primitivas do artigo "Building always-on agents", adaptadas ao local. O agente
continua único e a aprovação do plano continua obrigatória: nada é executado sem ela, nem as
missões agendadas.

```text
UI / HTTP ─► INBOX (tabela) ─► 1 worker ─► run (escopo | plano | execução+validação)
                ▲                              │ grava estado em arquivos, memória e outbox
SCHEDULER ──────┘ (timers)                     ▼
                                   OUTBOX (tabela) ─► dispatcher ─► avisos na UI
```

| Primitiva | Como funciona aqui |
| --- | --- |
| **Inbox** | Tabela `harness_inbox`, a fonte da verdade. Cada ação (respostas, aprovação, revisão, cancelamento, disparo de timer) é um evento com chave de deduplicação única por missão (`UNIQUE (mission_id, dedupe_key)`). O handler HTTP só grava e responde. **Um único worker** processa em ordem, sob um *lease* (`harness_lease`, renovado a cada `lease_ttl/3`): um segundo processo no mesmo banco aceita eventos, mas não trabalha. Ao subir, eventos que um worker morto segurava (`processing`) voltam a `pending` (entrega ao-menos-uma-vez; os handlers são idempotentes). Um evento que falha tenta de novo até 3 vezes. |
| **Timers** | Tabela separada `harness_timers`. *Follow-up*: lembrete de plano aguardando aprovação (`HARNESS_APPROVAL_REMINDER_MINUTES`, padrão 60; um só por plano; cancelado ao aprovar, revisar ou cancelar). *Schedule*: missão recorrente (mínimo 5 min, até 20). O scheduler faz polling e, **numa só transação**, insere o evento na inbox e avança o timer; uma queda não perde nem duplica o disparo. Execuções perdidas (máquina desligada) não são repetidas em rajada. Um timer nunca inicia uma run por si: só gera um evento. Uma missão agendada só abre uma nova se a anterior já terminou (sem acúmulo). |
| **Memória** | Diretório `<HARNESS_HOME>/memory/`: `instructions.md` (suas instruções permanentes, editadas só por você, na UI), `index.md` (gerado: notas e ponteiros das últimas missões), `reported.md` (o que já foi avisado, escrito só pelo dispatcher) e `notes/*.md` (notas curtas que o agente salva com `save_note` e lê com `read_memory`). Instruções, índice e "já reportado" entram no início de **toda** run (escopo, plano e execução); as notas são lidas sob demanda. O que fica guardado é só o que não dá para consultar de novo; o resto é ponteiro. O progresso por missão fica em `missions/<id>/memory/progress.md`. O agente não escreve em `instructions.md` nem em `reported.md`, e notas são tratadas como dado, não como instrução. |
| **Permissões** | A aprovação é uma *deferred tool call*: a run termina com um `approve_plan` pendente (id + hash do plano) e a resposta volta como evento. Só `approval.granted` com o id e o hash exatos retoma a execução, conferido de novo no código. Se o processo cair durante uma execução, a missão **não** é refeita sozinha: volta a `awaiting_approval` com um novo pedido para o mesmo plano. As credenciais ficam fora do ambiente do agente: `run_command` herda um ambiente filtrado (sem `*_DATABASE_URL` nem nada seu), a senha do banco nunca aparece no `repr` das configurações e só chega ao subprocesso MCP por variável de ambiente. Modelos locais não precisam de chave. |
| **Outbox** | Tabela `harness_outbox` + dispatcher. **Começa quieto:** só avisa (a) plano aguardando aprovação, (b) missão bloqueada por perguntas, (c) resultado final, (d) um lembrete e (e) pausa que requer intervenção. Nunca há aviso de progresso. Não avisa de um plano que você mesmo acabou de pedir para revisar, nem de cancelamento. Um resultado final torna obsoletos os pedidos anteriores da mesma missão (são descartados, não entregues). Há orçamento por hora (`HARNESS_NOTIFY_MAX_PER_HOUR`, padrão 30), repetição com espera se a entrega falhar e `HARNESS_NOTIFY` para escolher os tipos. A UI lê os avisos entregues (sino, e notificação do navegador se você autorizar). O que foi entregue como resultado vai para `reported.md`. |

**Escolha do armazenamento:** `HARNESS_STORE=sqlite` (padrão, arquivo `<HARNESS_HOME>/harness.db`, sem Docker) ou
`HARNESS_STORE=postgres` com `HARNESS_DATABASE_URL`. A interface é a mesma e os testes rodam nas duas. O
estado das missões continua em arquivos. Para subir um PostgreSQL local rápido:
`docker run -d -p 5433:5432 -e POSTGRES_PASSWORD=dev postgres:16-alpine` e
`HARNESS_DATABASE_URL=postgresql://postgres:dev@127.0.0.1:5433/postgres`.

**Calibrar o volume de avisos:** `tests/test_harness_noise_and_prompts.py` fixa o orçamento
(pedido + resultado, no máximo 3 por missão, nenhuma notificação de progresso). Para aumentar o
volume depois, inclua o tipo em `HARNESS_NOTIFY` e ajuste esse teste junto.

**Limites conhecidos:** o worker, o scheduler e o dispatcher rodam no mesmo processo do servidor
(o lease evita dois ativos). O agente não cria timers por conta própria (os follow-ups são do
sistema). Missões agendadas que ficam esperando aprovação bloqueiam a próxima execução do mesmo
agendamento, de propósito. Não há "dreaming" (curadoria offline da memória).

## Windows e Linux

O harness foi pensado para rodar no Windows (PowerShell) e no Linux.

| Assunto | Comportamento |
| --- | --- |
| Comandos do agente | O padrão é só `python`, `python3`, `py` e `pytest`, que existem nos dois. Não há `ls`/`cat`/`grep` por padrão: o agente tem `read_file`, `write_file` e `list_files`. `python` é sempre o interpretador do próprio harness, então não depende do PATH. Para liberar programas, use `HARNESS_ALLOW_COMMANDS` (no Linux/macOS: `python,python3,pytest,ls,cat,grep`). |
| Linha de comando | Sem shell: sem pipes nem redirecionamentos em nenhum sistema. No Windows as barras invertidas são mantidas (`python sub\run.py`); entre aspas para espaços. |
| Nomes de arquivo | `CON`, `NUL`, `AUX`, `COM1`…, nomes terminados em ponto ou espaço e `:` (no Windows) são recusados em qualquer sistema, assim um workspace funciona nos dois. Caminhos absolutos, unidades (`C:\`), UNC, `..` e symlinks para fora são recusados. |
| Limites de CPU/arquivo do subprocesso | Só no POSIX. No Windows valem o timeout e o ambiente filtrado. |
| Banco | SQLite e PostgreSQL usam drivers síncronos em thread, então funcionam com o loop padrão do Windows. |
| Variáveis | PowerShell: `$env:HARNESS_BACKEND="ollama"`. Ou copie `.env.example` para `.env`. |
| Ollama/LM Studio | Escutam em `127.0.0.1`, que o harness aceita; `localhost` também. |

## Mapa do código (`src/issue_brief/harness/`)

`config.py` (env) · `llm.py` (Ollama, LM Studio, saída estruturada) · `groq.py` (backend de nuvem opcional) · `vault.py` (chave da Groq no cofre do sistema) · `offline.py` (modelo
determinístico) · `durable.py` (inbox, timers, outbox e lease em SQLite/PostgreSQL) · `outbox.py` (dispatcher) · `memory.py` · `models.py` (Pydantic estrito: plano, critérios, missão) · `planner.py` (escopo e
plano) · `meter.py` (tempo/tokens reais, estimativas, limites) · `workspace.py` (a fronteira) ·
`tools.py` · `executor.py` · `validator.py` (reusa `check_report`) · `mission.py` (máquina de estados e
worker, scheduler, dispatcher) · `inbox.py` · `store.py` · `prefs.py` (pasta base escolhida na UI) · `api.py` + `static/` (UI sem build:
`index.html`, `app.js`, `app.css` compilado, `icons.svg`, `inter.woff2`, `logo.svg`) · `ui/` (fontes do Tailwind, só em desenvolvimento).
