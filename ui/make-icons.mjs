// Builds static/icons.svg: one <symbol> per Lucide icon the UI uses (ISC license, see NOTICE.md).
// Lucide icons use stroke="currentColor", so they follow the text color of the page.
import { readFileSync, writeFileSync } from "node:fs";

const NAMES = [
  "arrow-up",
  "ban",
  "bell",
  "brain",
  "calendar-clock",
  "check",
  "chevron-down",
  "circle-alert",
  "circle-check",
  "circle-pause",
  "circle-x",
  "clock",
  "coins",
  "copy",
  "cpu",
  "external-link",
  "file-text",
  "folder",
  "folder-open",
  "hourglass",
  "info",
  "list-checks",
  "loader-circle",
  "menu",
  "message-square-plus",
  "moon",
  "panel-left",
  "pencil",
  "plus",
  "rotate-ccw",
  "settings",
  "shield-check",
  "sliders-horizontal",
  "square",
  "sun",
  "terminal",
  "trash-2",
  "x",
];

const symbols = NAMES.map((name) => {
  const svg = readFileSync(`node_modules/lucide-static/icons/${name}.svg`, "utf8");
  const inner = svg.replace(/^[\s\S]*?<svg[^>]*>/, "").replace(/<\/svg>\s*$/, "").trim();
  return `<symbol id="${name}" viewBox="0 0 24 24">${inner.replace(/\s+/g, " ")}</symbol>`;
});

const out =
  `<svg xmlns="http://www.w3.org/2000/svg" fill="none" stroke="currentColor" stroke-width="2" ` +
  `stroke-linecap="round" stroke-linejoin="round">\n${symbols.join("\n")}\n</svg>\n`;
writeFileSync("../src/issue_brief/harness/static/icons.svg", out);
console.log(`icons.svg: ${NAMES.length} icons, ${out.length} bytes`);
