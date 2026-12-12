"use strict";

const PT = {
  "Checked": "Verificado",
  "Static check": "Verificação estática",
  "Not verified": "Não verificado",
  "Node.js unavailable": "Node.js indisponível",
  "Syntax check timed out": "Tempo de verificação esgotado",
  "Test": "Testar",
  "Browser startup": "Inicialização no navegador",
  "No startup errors detected": "Nenhum erro detectado na inicialização",
  "Browser check unavailable": "Teste no navegador indisponível",
  "Writing the summary": "Preparando o resumo final",
  "Finishing validation": "Finalizando a validação",
  "What was built": "O que foi feito",
  "How to use": "Como usar",
  "Notes and limitations": "Destaques e limitações",
  "Select Test below, or run this in the mission folder and open the local address.": "Clique em Testar abaixo ou execute este comando na pasta da missão e abra o endereço local.",
  "Stop the server with Ctrl+C.": "Encerre o servidor com Ctrl+C.",
  "Choose a file below or open the mission folder.": "Selecione um arquivo abaixo ou abra a pasta da missão.",
  "Open folder": "Abrir pasta",
  "New mission in another folder": "Nova missão em outra pasta",
  "View source": "Ver código",
  "Expand": "Ampliar",
  "Validation screenshot": "Captura da validação",
  "Screenshot unavailable. Check Playwright and Chromium.": "Captura indisponível. Confira o Playwright e o Chromium.",
  "Correcting failed checks": "Corrigindo as falhas da validação",
  "Retrying with feedback": "Pedindo uma correção ao modelo",
  "Preparing workspace": "Preparando a pasta da missão",
  "Revising plan": "Revisando o plano",
  "Reviewing answers": "Analisando suas respostas",
  "Used ": "Usou ",
  "New mission": "Nova missão",
  "Recent": "Recentes",
  "Settings": "Configurações",
  "Notifications": "Avisos",
  "Questions, approvals and mission results.": "Só o que pede você: plano, perguntas e resultado final.",
  "Browser notifications": "Avisos do navegador",
  "What would you like to accomplish?": "O que vamos resolver?",
  "Describe the result you want. Your local model will propose a plan and wait for your approval before it starts.": "Descreva o resultado que você quer. O modelo local tira dúvidas, propõe um plano, só executa depois do seu OK e confere o resultado no fim.",
  "Scope": "Escopo",
  "Fill in any gaps.": "Pergunta só o que falta.",
  "Plan": "Plano",
  "Approve or request changes.": "Você aprova ou pede ajuste.",
  "Execution": "Execução",
  "Work in an isolated folder.": "Em uma pasta isolada.",
  "Validation": "Validação",
  "Check each criterion.": "Critério por critério.",
  "Message": "Mensagem",
  "Model": "Modelo",
  "Model server": "Servidor do modelo",
  "Effort": "Esforço",
  "Higher effort allows more thinking time and more rounds per task.": "Mais esforço: mais tempo pensando e mais rodadas por tarefa.",
  "Folder": "Pasta",
  "Mission folders": "Pasta das missões",
  "Use this folder": "Usar esta pasta",
  "Restore default": "Voltar à padrão",
  "Instructions": "Instruções",
  "Recurring": "Recorrentes",
  "Diagnostics": "Diagnóstico",
  "The model reads these at the start of each phase, for every mission.": "Valem para todas as missões: o modelo lê no início de cada etapa.",
  "Standing instructions": "Instruções permanentes",
  "Save instructions": "Salvar instruções",
  "New recurring mission": "Nova missão recorrente",
  "Every (minutes)": "A cada (minutos)",
  "Schedule": "Agendar",
  "Scheduled": "Agendadas",
  "Local server configuration and troubleshooting details.": "Detalhes técnicos do servidor, para quando algo não funcionar como esperado.",
  "Missions": "Missões",
  "Close menu": "Fechar menu",
  "Recent missions": "Missões recentes",
  "Open missions menu": "Abrir menu de missões",
  "Switch between light and dark themes": "Alternar tema claro e escuro",
  "Toggle theme": "Alternar tema",
  "Time spent working on this mission": "Tempo de trabalho do modelo nesta missão",
  "Tokens used across all phases": "Tokens usados nesta missão, todas as etapas",
  "Model calls for this mission": "Chamadas ao modelo nesta missão",
  "Describe your mission…": "Descreva a missão…",
  "Model and effort": "Modelo e esforço",
  "Server default": "o padrão do servidor",
  "Where missions create files": "Pasta onde as missões criam arquivos",
  "Workspace": "Pasta de trabalho",
  "Send": "Enviar",
  "Send (Enter)": "Enviar (Enter)",
  "Stop mission": "Parar a missão",
  "Close": "Fechar",
  "For example, prefer Markdown and never delete files.": "Ex.: responda em português; prefira arquivos Markdown; nunca apague arquivos.",
  "What should happen on each run?": "O que fazer a cada rodada.",
  "Offline (test)": "Offline (teste)",
  "Low": "Baixo",
  "Medium": "Médio",
  "High": "Alto",
  "Assessing scope": "Avaliando o escopo",
  "Waiting for answers": "Esperando suas respostas",
  "Building the plan": "Montando o plano",
  "Awaiting approval": "Esperando sua aprovação",
  "Executing": "Executando",
  "Validating": "Validando",
  "Completed": "Concluída",
  "Failed": "Não concluída",
  "Cancelled": "Cancelada",
  "Check the fields and try again.": "Algum campo está fora do formato esperado. Confira o texto e tente de novo.",
  "Access denied. Reload the page.": "Acesso recusado. Recarregue a página.",
  "Harness error. Check the server log for details.": "O harness encontrou um erro. O detalhe está no log do servidor.",
  "Something went wrong. Try again.": "Não deu certo. Tente de novo.",
  "Cannot connect to My Harness. Is it running?": "Sem conexão com o harness. Ele está rodando?",
  " (default)": " (padrão)",
  "Built-in test model. No server needed.": "Modelo de teste embutido: não precisa de servidor.",
  "Looking for models…": "Procurando modelos…",
  "Cannot reach ": "Não encontrei o servidor do ",
  ". Is it running?": ". Ele está aberto?",
  "installed model": "modelo instalado",
  "installed models": "modelos instalados",
  ". Select one or type a name.": ". Digite ou escolha.",
  "Default": "Padrão",
  "Custom": "Personalizada",
  "Each mission gets its own folder at ": "Cada missão ganha a própria pasta: ",
  ". Enter an absolute path. Missing folders are created for future missions.": ". Cole o caminho completo; se não existir, ela é criada. Vale para as próximas missões.",
  "Model and effort · ": "Modelo e esforço · esforço ",
  "Set at mission start · ": "Definido no início desta missão: ",
  " · effort ": " · esforço ",
  "Mission folders · ": "Pasta das missões: ",
  "This mission’s folder · ": "Pasta desta missão: ",
  "Describe a new mission…": "Descreva uma nova missão…",
  "Request a change to the plan…": "Peça um ajuste no plano…",
  "Answer the questions above": "Responda às perguntas no cartão acima",
  "The model is working…": "O modelo está trabalhando…",
  "Request plan changes": "Pedir ajuste no plano",
  "Start mission": "Começar missão",
  "Change folder": "Trocar pasta",
  "Files go to ": "Os arquivos vão para ",
  "Enter sends feedback. Choose “Approve and run” on the plan to start.": "Enter envia o pedido de ajuste. Para executar, use “Aprovar e executar” no plano.",
  "Answer the questions in the card above.": "As respostas vão no cartão de perguntas, acima.",
  "You can stop anytime. Files already created stay in the mission folder.": "Pode parar quando quiser: o que já foi feito fica na pasta da missão.",
  "Model reasoning": "Raciocínio do modelo",
  "I understand the mission.": "Entendi a missão.",
  "Assumptions": "Vou assumir:",
  "I need a few details before planning.": "Antes de planejar, preciso de umas respostas.",
  "Ready to plan.": "Com isso já dá para planejar.",
  "Questions": "Perguntas",
  "Your input needed": "Esperando você",
  "Answered": "Respondidas",
  "Another answer": "Outra resposta",
  "Your answer": "Sua resposta",
  "Free text answer · ": "Resposta livre: ",
  "Submit answers": "Enviar respostas",
  "Answer every question.": "Responda todas as perguntas.",
  "Approved": "Aprovado",
  "Not approved": "Não aprovado",
  "Done when · ": "Pronta quando: ",
  "Why · ": "Por quê: ",
  "Details": "Detalhes",
  "Goal": "Objetivo",
  "Assumptions · ": "Premissas: ",
  "Completion criteria": "Como vou saber que terminou",
  "Safety limits · ": "Limites de segurança: ",
  " actions. Speed ": " ações. Velocidade ",
  "measured on this machine": "medida nesta máquina",
  "default": "padrão",
  "Approve and run": "Aprovar e executar",
  "Request changes": "Pedir ajuste",
  "Cancel mission": "Cancelar missão",
  "Describe what to change in the message box and press Enter.": "Escreva no campo de mensagem o que mudar no plano e aperte Enter.",
  "Review the plan. Execution starts only after you approve.": "Este é o plano. Nada roda antes do seu OK.",
  "Mission plan": "O plano:",
  "Repair · attempt ": "Correção · tentativa ",
  "Task ": "Tarefa ",
  "Fixing ": "Corrigindo ",
  "criterion": "critério",
  "criteria": "critérios",
  "action": "ação",
  "actions": "ações",
  "Thinking through the first step…": "Pensando no primeiro passo…",
  "Stopped · ": "Parou: ",
  "Result · ": "Resultado: ",
  "Validation · attempt ": "Validação · tentativa ",
  "Passed": "Aprovada",
  "Failed checks": "Reprovada",
  " criteria": " critérios",
  "Checked every completion criterion.": "Conferi cada critério de conclusão.",
  "Some criteria were not met.": "Conferi os critérios: nem todos foram cumpridos.",
  "Some checks failed. I’ll make corrections and check again.": "Alguns critérios falharam. Vou corrigir e conferir de novo.",
  "Mission completed": "Missão concluída",
  "Mission failed": "Missão não concluída",
  "Mission cancelled": "Missão cancelada",
  "All checks passed. Your files are ready in the mission folder.": "Tudo o que o plano prometia foi conferido e está na pasta da missão.",
  "You stopped this mission. Existing files remain in the folder.": "Você parou a missão. O que já tinha sido feito continua na pasta.",
  "Loading files…": "Carregando arquivos…",
  "Copy": "Copiar",
  "Copied": "Copiado",
  "Select and copy": "Selecione e copie",
  "Files": "Arquivos",
  "Mission folder": "Pasta da missão",
  "Model · ": "Modelo: ",
  " of work · ": " de trabalho · ",
  "This folder is empty.": "A pasta está vazia.",
  "Open ": "Abrir ",
  "Loading…": "Carregando…",
  "Queued while another mission uses the model": "Na fila: outra missão está usando o modelo",
  "Resuming…": "Retomando…",
  "The model returned an invalid ": "O modelo respondeu o ",
  ". Retrying with feedback.": " fora do formato. Mandei os erros de volta e pedi de novo.",
  "Previous plan (": "Plano anterior (",
  "), superseded by the revision.": "), substituído pelo ajuste.",
  "Plan approved. Starting execution.": "Você aprovou o plano. Começando a execução.",
  "Actions": "Ações",
  "My Harness restarted and resumed this mission.": "O harness reiniciou no meio do trabalho; a missão foi retomada.",
  "Paused for your answers": "Parado: esperando suas respostas",
  "Paused for plan approval": "Parado: esperando sua aprovação do plano",
  "Stopped before completion": "Parou sem concluir",
  "Thinking for ": "modelo respondendo há ",
  "No missions yet.": "Nenhuma missão ainda.",
  "You’re all caught up.": "Nada novo.",
  "Open": "Abrir",
  "Dismiss": "Dispensar",
  "Unsupported by this browser.": "Este navegador não suporta.",
  "Enabled": "Ativados",
  "Permission denied": "Permissão negada",
  "Uses the model selected in the message box · ": "Roda com o modelo escolhido no campo de mensagem: ",
  ". Allow at least ": ". Mínimo de ",
  " min between runs.": " min entre rodadas.",
  "No recurring missions.": "Nenhuma missão recorrente.",
  "Cancel": "Cancelar",
  "every ": "a cada ",
  " min · next run ": " min · próxima: ",
  "Default server": "Servidor padrão",
  "Default Ollama model": "Modelo Ollama padrão",
  "Default LM Studio model": "Modelo LM Studio padrão",
  "Default effort": "Esforço padrão",
  "State storage": "Estado salvo em",
  "active in this process": "ativo neste processo",
  "in another process": "em outro processo",
  "Allowed commands": "Comandos permitidos",
  "Issue tool": "Ferramenta de issues",
  "Notifications for": "Avisos para",
  "Default folder": "Pasta padrão",
  "Saved.": "Salvo.",
  "call": "chamada",
  "calls": "chamadas",
  "task": "tarefa",
  "tasks": "tarefas",
  " of ": " de ",
  "failed": "falhou",
  "none": "nenhum",
  "enabled": "ligada",
  "disabled": "desligada",
  "nothing": "nada",
  "Worker": "Processo de execução",
  "Interface language": "Idioma da interface",
  "Execution plan": "Plano de execução",
  "Delete mission?": "Excluir missão?",
  "Delete mission": "Excluir missão",
  "This permanently removes the history and notifications. Workspace files and schedules are kept.": "O histórico e os avisos serão excluídos permanentemente. Os arquivos da missão e os agendamentos serão mantidos.",
  "Thinking": "Pensando",
  "Done": "Feita",
  "Current": "Atual",
  "Pending": "Pendente",
  "Stopped": "Interrompida",
  "Stop the mission before deleting it.": "Pare a missão antes de excluir.",
  "scope": "escopo",
  "plan": "plano",
  "Approval reminder": "Lembrete de aprovação",
  "Approval required": "Aprovação necessária",
  "Answers needed": "Respostas necessárias",
  "Stop before deleting": "Pare antes de excluir",
  "Unavailable": "Indisponível",
  "Request failed. Try again.": "Falha na solicitação. Tente de novo."
};

// Bind only the original page, before inserting mission or model content.
let locale = "en";
try { if (localStorage.getItem("harness-language") === "pt-BR") locale = "pt-BR"; } catch {}
const T = (key) => locale === "pt-BR" && Object.hasOwn(PT, key) ? PT[key] : key;
const bindings = [];
for (const el of document.body.querySelectorAll("*")) {
  if (!el.childElementCount && Object.hasOwn(PT, el.textContent)) {
    const key = el.textContent;
    bindings.push(() => { el.textContent = T(key); });
  }
  for (const attr of ["title", "placeholder", "aria-label"]) {
    const key = el.getAttribute(attr);
    if (key && Object.hasOwn(PT, key)) bindings.push(() => el.setAttribute(attr, T(key)));
  }
}
function translatePage() {
  document.documentElement.lang = locale;
  document.getElementById("language").value = locale;
  for (const update of bindings) update();
}
translatePage();

function noticeTitle(kind) {
  return T({
    approval_needed: "Approval required", input_needed: "Answers needed",
    mission_done: "Mission completed", mission_failed: "Mission failed",
    approval_reminder: "Approval reminder",
  }[kind] || "Notifications");
}

// Older records and API responses carry human-readable strings. Only translate
// harness-owned fields, never mission text, filenames, tool output or model prose.
const messages = [
  [/^Algumas verificações/, "Some checks could not run."],
  [/^Não foi possível executar a validação/, "Browser validation could not run."],
  [/^Não foi possível abrir a pasta/, "Could not open this folder. Copy the path instead."],
  [/^Missão não encontrada/, "Mission not found."],
  [/^Pare a missão/, "Stop the mission before deleting it."],
  [/^A missão já terminou/, "This mission has already ended."],
  [/^Essa aprovação|^A missão mudou/, "The plan or phase changed. Reload the page."],
  [/^Responda todas/, "Answer every question."],
  [/^Cada resposta/, "Each answer must be 1–500 characters."],
  [/^Descreva a mudança/, "Use 1–500 characters for plan changes."],
  [/^Descreva a missão/, "Use 1–4,000 characters for your mission."],
  [/^O caminho passa de (\d+)/, "Path length limit · $1 characters."],
  [/^O caminho tem/, "The path contains invalid characters."],
  [/^Informe o caminho/, "Enter an absolute folder path."],
  [/^A raiz do disco/, "Choose a folder below the drive root."],
  [/^Essa pasta fica/, "Choose a folder outside the internal harness directory."],
  [/^Esse caminho é/, "This path points to a file. Choose a folder."],
  [/^Não consegui criar/, "Cannot create or write to this folder."],
  [/^O intervalo mínimo é de (\d+)/, "Minimum interval · $1 minutes."],
  [/^No máximo (\d+)/, "Active recurring mission limit · $1."],
  [/^Essa missão recorrente/, "This schedule no longer exists."],
  [/^Não consegui falar com o Ollama/, "Cannot reach Ollama. Is it running locally?"],
  [/^O Ollama não tem o modelo (.+)\. Baixe/, "Model missing. Run ollama pull $1"],
  [/^Não consegui falar com o LM Studio/, "Start the local server in LM Studio’s Developer tab."],
  [/^O LM Studio não tem/, "Load a model in LM Studio."],
  [/^O modelo local não conseguiu/, "Invalid model response after retry. Try higher effort or a larger model."],
  [/^O servidor do modelo/, "Local model error. Check the server log."],
  [/^Algo deu errado/, "Harness error. Check the server log for details."],
  [/^Interrompida/, "Interrupted by a harness restart."],
  [/^Alguns critérios/, "Some criteria still failed after corrections."],
];
function stopReason(value) {
  if (locale === "en") return value;
  return value.replace(/^time limit/, "limite de tempo").replace(/^token limit/, "limite de tokens")
    .replace(/^tool-call limit/, "limite de ações").replace(/^round limit/, "limite de rodadas")
    .replace(/^cancelled$/, "cancelada");
}
function serverMessage(text) {
  if (text.startsWith("Parou no limite de segurança: ")) {
    const reason = stopReason(text.slice(text.indexOf(":") + 2));
    return locale === "en" ? "Safety stop · " + reason : "Limite de segurança · " + reason;
  }
  for (const [pattern, english] of messages) {
    const match = text.match(pattern);
    if (match) return locale === "pt-BR" ? text : english.replace("$1", () => match[1]);
  }
  if (text.startsWith("No such file: ")) return locale === "en" ? text : "Arquivo não encontrado · " + text.slice(14);
  if (text.startsWith("File too large")) return locale === "en" ? text : "Arquivo grande demais para abrir.";
  return T("Request failed. Try again.");
}
function checkDetail(r) {
  const d = r.detail;
  if (r.kind === "browser_runtime" || r.kind === "static") return T(d);
  if (locale === "en") return d;
  if (d.startsWith("could not be judged:")) return "Não foi possível avaliar este critério.";
  if (d === "the judge gave no verdict") return "O modelo não deu um parecer.";
  if (r.kind === "judged") return d;
  if (d === "found") return "Encontrado";
  if (d.includes(" was not created")) return d.replace(/ was not created$/, " não foi criado");
  if (d.includes(" does not contain ")) return d.replace(" does not contain ", " não contém ");
  if (/^\d+ recommendation/.test(d)) return "Recomendações verificadas · " + d.split(" ")[0];
  if (d.startsWith("exit code ")) return d.replace("exit code ", "Código de saída ");
  if (d.startsWith("No such file: ")) return serverMessage(d);
  if (d.startsWith("Command timed out")) return "O comando excedeu o tempo limite.";
  if (d.startsWith("Command not found")) return "Comando indisponível · " + d.split(": ").pop();
  return "A verificação falhou. Confira os arquivos e os limites da missão.";
}
