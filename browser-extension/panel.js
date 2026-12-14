import { sutra } from "./common.js";

const $ = (id) => document.getElementById(id);
const page = chrome.devtools.inspectedWindow;
const MAX_NETWORK = 200;
const network = [];

/** Runs an expression in the inspected page and resolves with its value. */
function evalInPage(expression) {
  return new Promise((resolve, reject) => {
    page.eval(expression, (value, error) => (error ? reject(new Error(error.value || error.description || "eval failed")) : resolve(value)));
  });
}

// Keeps the last 50 console errors and warnings in the page, starting when DevTools opens.
const CONSOLE_HOOK = `(() => {
  if (window.__sutraConsole) return true;
  const store = (window.__sutraConsole = []);
  const fmt = (args) => args.map((a) => {
    try { return a instanceof Error ? (a.stack || a.message) : typeof a === "string" ? a : JSON.stringify(a); }
    catch { return String(a); }
  }).join(" ");
  const push = (level, text, source) => {
    text = String(text).slice(0, 4000);
    const last = store[store.length - 1];
    if (last && last.level === level && last.text === text) { last.count++; return; }
    store.push({ level, text, source: source ? String(source).slice(0, 500) : null, count: 1 });
    if (store.length > 50) store.shift();
  };
  for (const level of ["error", "warn"]) {
    const original = console[level];
    console[level] = function (...args) { try { push(level, fmt(args)); } catch {} return original.apply(this, args); };
  }
  addEventListener("error", (e) => push("error", e.message, e.filename ? e.filename + ":" + e.lineno + ":" + e.colno : null));
  addEventListener("unhandledrejection", (e) => push("error", "Unhandled promise rejection: " + fmt([e.reason])));
  return true;
})()`;

const STYLE_PROPS = [
  "display", "position", "top", "right", "bottom", "left", "z-index", "width", "height", "min-width", "max-width",
  "margin", "padding", "box-sizing", "flex-direction", "flex-wrap", "justify-content", "align-items", "gap",
  "grid-template-columns", "color", "background-color", "font-family", "font-size", "font-weight", "line-height",
  "text-align", "border", "border-radius", "box-shadow", "opacity", "overflow", "visibility", "transform",
  "transition", "pointer-events", "cursor",
];

const ELEMENT = `(() => {
  const el = $0;
  if (!el || el.nodeType !== 1) return null;
  const parts = [];
  for (let n = el; n && n.nodeType === 1 && parts.length < 6; n = n.parentElement) {
    let part = n.localName;
    if (n.id) { parts.unshift(part + "#" + CSS.escape(n.id)); break; }
    part += [...n.classList].slice(0, 2).map((c) => "." + CSS.escape(c)).join("");
    const parent = n.parentElement;
    if (parent) {
      const same = [...parent.children].filter((c) => c.localName === n.localName);
      if (same.length > 1) part += ":nth-of-type(" + (same.indexOf(n) + 1) + ")";
    }
    parts.unshift(part);
  }
  const cs = getComputedStyle(el);
  const css = {};
  for (const p of ${JSON.stringify(STYLE_PROPS)}) css[p] = cs.getPropertyValue(p);
  return { selector: parts.join(" > "), outer_html: el.outerHTML.slice(0, 20000), css };
})()`;

async function hookConsole() {
  try { await evalInPage(CONSOLE_HOOK); } catch { /* chrome:// pages can't be inspected */ }
}

async function refreshInfo() {
  try {
    const el = await evalInPage(ELEMENT);
    $("elementInfo").textContent = el ? `(${el.selector.slice(-80)})` : "(none selected)";
  } catch { $("elementInfo").textContent = "(this page can't be read)"; }
  try {
    const n = await evalInPage("(window.__sutraConsole || []).length");
    $("consoleInfo").textContent = n ? `${n} since DevTools opened` : "none since DevTools opened";
  } catch { /* ignore */ }
  $("networkInfo").textContent = $("useNetwork").checked
    ? `${network.length} recorded. Sutra also has to allow them in Settings.`
    : "off. Sutra also has to allow them in Settings.";
}

async function checkSutra() {
  try {
    const r = await sutra("/ping");
    $("dot").className = "dot ok";
    $("connText").textContent = r.network_logs ? "Connected (network logs allowed)" : "Connected";
  } catch (e) {
    $("dot").className = "dot err";
    $("connText").textContent = e.message;
  }
}

chrome.devtools.network.onRequestFinished.addListener((req) => {
  if (!$("useNetwork").checked) return;
  network.push({
    method: req.request.method,
    url: req.request.url.slice(0, 2000),
    status: req.response.status,
    ms: Math.max(0, Math.round(req.time || 0)),
    type: (req._resourceType || req.response.content.mimeType || "").slice(0, 40),
    size: Math.max(0, req.response.content.size || 0),
  });
  if (network.length > MAX_NETWORK) network.shift();
});

chrome.devtools.network.onNavigated.addListener(() => {
  network.length = 0;
  setTimeout(() => void hookConsole().then(refreshInfo), 300);
});
chrome.devtools.panels.elements.onSelectionChanged.addListener(() => void refreshInfo());

$("useNetwork").addEventListener("change", refreshInfo);
$("options").addEventListener("click", () => chrome.runtime.openOptionsPage());

$("send").addEventListener("click", async () => {
  const button = $("send");
  button.disabled = true;
  $("result").className = "status";
  $("result").textContent = "Sending…";
  try {
    const where = await evalInPage("({ url: location.href, title: document.title })");
    const body = { page_url: String(where.url).slice(0, 2000), title: String(where.title || "").slice(0, 500), note: $("note").value.slice(0, 2000), console: [], network: [] };
    if ($("useElement").checked) {
      const el = await evalInPage(ELEMENT);
      if (el) body.element = el;
    }
    if ($("useConsole").checked) body.console = ((await evalInPage("window.__sutraConsole || []")) || []).slice(-30);
    if ($("useNetwork").checked) body.network = network.slice(-MAX_NETWORK);
    const r = await sutra("/devtools", { method: "POST", body });
    $("result").className = "status ok";
    $("result").textContent =
      "Sent. Open the quick bar in Sutra to use it." +
      (r.masked_values ? ` ${r.masked_values} secret-looking value${r.masked_values === 1 ? " was" : "s were"} masked.` : "") +
      ($("useNetwork").checked && !r.network_kept && body.network.length ? " Sutra dropped the network log because it isn't allowed in Settings." : "");
    $("note").value = "";
  } catch (e) {
    $("result").className = "status err";
    $("result").textContent = e.message;
  } finally {
    button.disabled = false;
  }
});

void hookConsole().then(refreshInfo);
void checkSutra();
setInterval(checkSutra, 15000);
