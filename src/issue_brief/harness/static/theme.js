// Runs before first paint (loaded synchronously in <head>) so the page never flashes the wrong theme.
// No stored choice: follow the system. The toggle in the header stores "light" or "dark".
(function () {
  var media = window.matchMedia("(prefers-color-scheme: dark)");
  function stored() { try { return localStorage.getItem("harness-theme"); } catch (e) { return null; } }
  function apply() {
    var dark = (stored() || (media.matches ? "dark" : "light")) === "dark";
    document.documentElement.classList.toggle("dark", dark);
    document.documentElement.classList.toggle("light", !dark);
  }
  apply();
  media.addEventListener("change", apply);
  window.harnessTheme = {
    toggle: function () {
      var next = document.documentElement.classList.contains("dark") ? "light" : "dark";
      try { localStorage.setItem("harness-theme", next); } catch (e) { /* private mode: keep for this visit */ }
      apply();
      document.documentElement.classList.toggle("dark", next === "dark");
      document.documentElement.classList.toggle("light", next === "light");
    },
  };
})();
