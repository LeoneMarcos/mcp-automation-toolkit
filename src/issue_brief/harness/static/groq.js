// Settings → Groq key. The key travels to the server once and is kept in the operating system's
// vault; the page never gets it back, only whether one is saved (/config: groq_stored, groq_configured).
function renderGroqKey() {
  const c = S.cfg;
  $("groqRemove").hidden = !c.groq_stored;
  $("groqState").textContent = c.groq_stored ? T("A key is saved in the Windows vault.")
    : c.groq_configured ? T("Using the GROQ_API_KEY environment variable.") : T("No key saved.");
}
async function refreshGroq() {
  S.cfg = await api("/config");
  renderGroqKey();
  if (chosen("backend") === "groq") loadModels();
}
$("groqSave").onclick = async () => {
  const input = $("groqKey"), key = input.value.trim();
  $("groqErr").textContent = "";
  if (!key) return;
  try {
    const r = await api("/groq-key", "PUT", { key });
    await refreshGroq();
    $("groqState").textContent = T("Valid key, saved in the Windows vault. Models available: ") + r.models;
  } catch (e) { $("groqErr").textContent = e.message; }
  input.value = ""; // cleared from the page either way
};
$("groqRemove").onclick = async () => {
  $("groqErr").textContent = "";
  try { await api("/groq-key", "DELETE"); await refreshGroq(); }
  catch (e) { $("groqErr").textContent = e.message; }
};
