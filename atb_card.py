"""The shopping list card: an MCP Apps page (SEP-1865) that Claude Desktop and other apps draw inside the chat.

The page keeps only what the user picked. It takes the tool's arguments from the app, asks check_shopping_list for
prices itself (some apps strip structuredContent from the result they hand over), recounts locally on every tap and
writes the cart through manage_cart. Everything it needs is inlined except product pictures (ATB) and the font the app offers.
"""

CARD_URI = "ui://atb-mcp/shopping-list.html"
CARD_MIME = "text/html;profile=mcp-app"
CARD_META = {
    "ui": {
        # ATB's product pictures, and the host's own font.
        "csp": {"resourceDomains": ["https://src.zakaz.atbmarket.com", "https://assets.claude.ai"]},
        "prefersBorder": False,  # the card draws its own
    }
}

CARD_HTML = r"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light dark">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Список АТБ</title>
<style>
/* Claude's own values as fallbacks; an app that sends its style variables gets its own look. */
:root{--bg:var(--color-background-primary,light-dark(#fff,#30302e));--soft:var(--color-background-secondary,light-dark(#f5f4ed,#262624));
--text:var(--color-text-primary,light-dark(#141413,#faf9f5));--dim:var(--color-text-tertiary,light-dark(#73726c,#9c9a92));
--line:var(--color-border-tertiary,light-dark(#1f1e1d26,#dedcd126));--edge:var(--color-border-secondary,light-dark(#1f1e1d4d,#dedcd14d));
--good:var(--color-text-success,light-dark(#265b19,#7ab948));--bad:var(--color-text-danger,light-dark(#7f2c28,#ee8884));
--hair:var(--border-width-regular,.5px);--r:var(--border-radius-md,8px)}
*{box-sizing:border-box}
html,body{margin:0;background:transparent}
body{color:var(--text);font:14px/1.4 var(--font-sans,system-ui,sans-serif);-webkit-font-smoothing:antialiased}
#card{display:flex;flex-direction:column;background:var(--bg);border:var(--hair) solid var(--line);border-radius:var(--border-radius-xl,12px);overflow:hidden}
header,footer{display:flex;align-items:center;gap:8px;padding:12px 16px;flex:none}
header b{font-weight:600}
#shop{margin-left:auto;text-align:right}
#shop,#count,.sub,#note{color:var(--dim);font-size:12px}
ul{list-style:none;margin:0;padding:0;overflow-y:auto;min-height:0}
li{display:grid;grid-template-columns:40px minmax(0,1fr) auto 68px;gap:2px 12px;align-items:center;padding:10px 16px;border-top:var(--hair) solid var(--line)}
.pic{width:40px;height:40px;border-radius:var(--r);background:#fff;object-fit:contain;padding:2px}
.wait .pic{background:var(--soft)}img.none{visibility:hidden}
.name{overflow-wrap:anywhere}
.sub s{margin-left:4px}
.warn{color:var(--bad)}
.sum{grid-column:4;text-align:right;font-weight:600}
.sum,.qty output,#total{font-variant-numeric:tabular-nums}
button{display:inline-flex;align-items:center;justify-content:center;gap:6px;margin:0;font:inherit;color:inherit;background:none;border:0;border-radius:var(--r);cursor:pointer}
button:focus-visible{outline:2px solid var(--color-ring-primary,currentColor);outline-offset:-2px}
svg{width:16px;height:16px;flex:none;fill:none;stroke:currentColor;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round}
.qty{display:flex;align-items:center;border:var(--hair) solid var(--edge);border-radius:var(--r)}
.qty button{width:32px;height:32px;padding:0;color:var(--dim)}
.qty button:hover{background:var(--soft);color:var(--text)}
.qty output{min-width:46px;text-align:center}
.offers{grid-column:2/-1;display:flex;flex-wrap:wrap;gap:6px;padding-top:6px}
.offers:empty{display:none}
.offers button{background:var(--soft);padding:6px 10px;font-size:12px;text-align:left}
.offers button:hover{box-shadow:inset 0 0 0 1px var(--edge)}
.offers svg{width:14px;height:14px;color:var(--dim)}
.offers b{font-weight:600;color:var(--good)}
.off .name,.off .sum{color:var(--dim)}
.off .pic{opacity:.5}
footer{justify-content:space-between;border-top:var(--hair) solid var(--line)}
#total{font-size:20px;line-height:1.25;font-weight:600}
#note.good{color:var(--good)}#note.bad{color:var(--bad)}
#go{background:var(--color-background-inverse,light-dark(#141413,#faf9f5));color:var(--color-text-inverse,light-dark(#fff,#141413));min-height:36px;padding:0 14px;font-weight:600;white-space:nowrap}
#go:hover{opacity:.9}#go[aria-busy=true]{opacity:.55;cursor:progress}
#wide{width:28px;height:28px;margin:-4px -6px -4px 0;color:var(--dim)}#wide:hover{background:var(--soft);color:var(--text)}
.wait .name,.wait .sub{background:var(--soft);border-radius:4px;color:transparent}
.wait .name{width:70%}.wait .sub{width:35%;margin-top:4px}
[hidden]{display:none!important}
@media(max-width:470px){li{grid-template-columns:40px minmax(0,1fr) auto}.sum{grid-column:3;grid-row:1}.qty{grid-column:2/-1;justify-self:start;margin-top:6px}.name-box{grid-column:2}}
@media(pointer:coarse){.qty button{width:44px;height:44px}.offers button,#go{min-height:44px}#wide{width:44px;height:44px;margin:-12px -14px -12px 0}}
</style>
</head>
<body>
<svg hidden><symbol id="i-minus" viewBox="0 0 16 16"><path d="M3.5 8h9"/></symbol><symbol id="i-plus" viewBox="0 0 16 16"><path d="M8 3.5v9M3.5 8h9"/></symbol><symbol id="i-swap" viewBox="0 0 16 16"><path d="M10.5 2.5 13 5l-2.5 2.5M13 5H3M5.5 8.5 3 11l2.5 2.5M3 11h10"/></symbol><symbol id="i-undo" viewBox="0 0 16 16"><path d="M5.5 3 2.5 6l3 3M2.5 6h7a3.5 3.5 0 0 1 0 7H7"/></symbol><symbol id="i-wide" viewBox="0 0 16 16"><path d="M9.5 2.5h4v4M13.5 2.5 9 7M6.5 13.5h-4v-4M2.5 13.5 7 9"/></symbol></svg>
<div id="card">
<header><b>Список АТБ</b><span id="count"></span><span id="shop"></span><button id="wide" aria-label="Відкрити весь список" hidden><svg aria-hidden="true"><use href="#i-wide"/></svg></button></header>
<ul id="list"></ul>
<footer><div><div id="total">Рахую…</div><div id="note" aria-live="polite" aria-atomic="true">&nbsp;</div></div><button id="go" hidden>У кошик</button></footer>
</div>
<script>
"use strict";
// --- talking to the app: JSON-RPC over postMessage ---
let nextId = 1;
const waiting = new Map(), on = {};
const post = m => window.parent.postMessage({jsonrpc: "2.0", ...m}, "*");
const notify = (method, params = {}) => post({method, params});
function request(method, params, ms = 60000) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    const timer = setTimeout(() => { waiting.delete(id); reject(new Error("Застосунок не відповів.")); }, ms);
    waiting.set(id, m => { clearTimeout(timer); m.error ? reject(new Error(m.error.message || "Застосунок відмовив.")) : resolve(m.result); });
    post({id, method, params});
  });
}
window.addEventListener("message", e => {
  const m = e.data;
  if (e.source !== window.parent || !m || m.jsonrpc !== "2.0") return;
  if (m.method) {
    if (on[m.method]) on[m.method](m.params || {});
    if (m.id !== undefined) post({id: m.id, result: {}});
  } else if (waiting.has(m.id)) {
    waiting.get(m.id)(m); waiting.delete(m.id);
  }
});
async function callTool(name, args) {
  const res = await request("tools/call", {name, arguments: args});
  const text = (res.content || []).filter(c => c.type === "text").map(c => c.text).join("\n");
  try { return {data: JSON.parse(text)}; } catch { return {problem: text || "АТБ не відповів."}; }
}

// --- the list ---
const $ = id => document.getElementById(id);
const r2 = x => Math.round((x + Number.EPSILON) * 100) / 100, r3 = x => Math.round(x * 1000) / 1000;
const uah = x => x.toFixed(2).replace(".", ","), num = x => String(r3(x)).replace(".", ",");
const goods = n => n + (n % 10 === 1 && n % 100 !== 11 ? " товар" : [2, 3, 4].includes(n % 10) && ![12, 13, 14].includes(n % 100) ? " товари" : " товарів");
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
function icon(name) {
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg"), use = document.createElementNS(ns, "use");
  svg.setAttribute("aria-hidden", "true"); use.setAttribute("href", "#i-" + name); svg.append(use);
  return svg;
}
let args = null, budget = null, rows = [], sent = new Map(), step = "add", told = null;

const onShelf = p => p && p.price != null && p.stock > 0;
const cost = (p, q) => onShelf(p) ? r2(p.price * q) : 0;
const total = () => r2(rows.reduce((t, r) => t + cost(r.now, r.qty), 0));

/** The fewest cheaper swaps that bring the list back under the budget, biggest saving first. */
function neededSwaps() {
  let over = budget ? r2(total() - budget) : 0;
  const picked = new Set();
  if (over <= 0) return picked;
  rows.filter(r => r.cheaper && r.now === r.first && onShelf(r.now) && r.qty > 0 && r.qty <= r.cheaper.stock)
    .map(r => ({r, saving: r2(cost(r.now, r.qty) - cost(r.cheaper, r.qty))}))
    .filter(x => x.saving > 0).sort((a, b) => b.saving - a.saving)
    .forEach(x => { if (over > 0) { picked.add(x.r); over = r2(over - x.saving); } });
  return picked;
}

function skeleton(n) {
  $("list").replaceChildren(...Array.from({length: n}, () => {
    const li = el("li", "wait"), box = el("div", "name-box");
    box.append(el("div", "name", "."), el("div", "sub", "."));
    li.append(el("div", "pic none"), box, el("div", "qty"), el("div", "sum"));
    return li;
  }));
}

function build(line) {
  const r = {code: line.code, first: line.product, now: line.product, qty: line.quantity, cheaper: line.cheaper, substitutes: line.substitutes, error: line.error, refused: null, li: el("li")};
  const box = el("div", "name-box"), minus = el("button"), plus = el("button");
  minus.append(icon("minus")); plus.append(icon("plus"));
  r.pic = el("img", "pic"); r.pic.alt = ""; r.pic.onerror = () => { r.pic.removeAttribute("src"); r.pic.classList.add("none"); };
  r.name = el("div", "name"); r.sub = el("div", "sub"); r.sum = el("div", "sum"); r.out = el("output"); r.offers = el("div", "offers");
  r.steps = el("div", "qty"); r.steps.append(minus, r.out, plus); r.minus = minus; r.plus = plus;
  minus.onclick = () => { const q = r3(r.qty - r.now.step); change(r, {qty: q < r.now.step - 1e-9 ? 0 : q}); };
  plus.onclick = () => change(r, {qty: Math.max(r.qty, Math.min(r3(r.qty + r.now.step), r.now.stock))});
  box.append(r.name, r.sub); r.li.append(r.pic, box, r.steps, r.sum, r.offers);
  return r;
}

function change(r, what) {
  Object.assign(r, what, {refused: null});
  if (step === "done") step = "add";
  draw(); tellClaude();
}

function offer(r, product, label, saving = "") {
  const b = el("button"), text = el("span", "", label);
  if (saving) text.append(" ", el("b", "", saving));
  b.append(icon(product === r.first ? "undo" : "swap"), text);
  b.onclick = () => change(r, {now: product});
  return b;
}

function draw() {
  const swaps = neededSwaps();
  for (const r of rows) {
    const p = r.now;
    if (!p) { r.name.textContent = "Код " + r.code; r.sub.replaceChildren(el("span", "warn", (r.error || "не знайдено").replace(/^HTTP \d+: /, ""))); r.steps.hidden = true; r.pic.classList.add("none"); r.li.className = "off"; continue; }
    r.name.textContent = p.title;
    if (r.shown !== p) { r.shown = p; r.pic.classList.toggle("none", !p.image); p.image ? r.pic.src = p.image : r.pic.removeAttribute("src"); }
    r.minus.setAttribute("aria-label", "Менше: " + p.title); r.plus.setAttribute("aria-label", "Більше: " + p.title);
    r.sub.replaceChildren(p.price == null ? "" : uah(p.price) + (p.unit === "кг" ? " грн/кг" : " грн"));
    if (p.was_price) r.sub.append(el("s", "", uah(p.was_price)));
    const trouble = r.refused ? "АТБ не прийняв: " + r.refused : !onShelf(p) ? "немає в наявності" : r.qty > p.stock ? "є лише " + num(p.stock) + " " + p.unit : r.qty >= p.stock ? "більше немає" : "";
    if (trouble) r.sub.append(r.sub.textContent ? ", " : "", el("span", r.refused || r.qty > p.stock || !onShelf(p) ? "warn" : "", trouble));
    r.steps.hidden = !onShelf(p);
    r.out.textContent = num(r.qty) + " " + p.unit;
    r.sum.textContent = onShelf(p) ? uah(cost(p, r.qty)) : "—";
    r.li.className = onShelf(p) && r.qty > 0 ? "" : "off";
    const offers = [];
    if (r.now !== r.first) offers.push(offer(r, r.first, "Повернути " + r.first.title));
    else if (!onShelf(p) || r.qty > p.stock) offers.push(...r.substitutes.map(s => offer(r, s, `Взяти ${s.title} за ${uah(s.price)}`)));
    else if (swaps.has(r)) offers.push(offer(r, r.cheaper, r.cheaper.title, "дешевше на " + uah(cost(p, r.qty) - cost(r.cheaper, r.qty))));
    r.offers.replaceChildren(...offers);
  }
  const sum = total(), gone = rows.filter(r => r.qty > 0 && !onShelf(r.now)).length;
  $("total").textContent = uah(sum) + " грн";
  const bits = [];
  if (budget) bits.push(sum > budget ? `на ${uah(sum - budget)} більше за ліміт ${num(budget)}` : `у ліміт ${num(budget)} влазить, лишається ${uah(budget - sum)}`);
  if (gone) bits.push(`без товарів, яких немає: ${gone}`);
  const text = bits.join(", ");
  say(text && text[0].toUpperCase() + text.slice(1), budget ? (sum > budget ? "bad" : "good") : "");
  $("go").hidden = !rows.some(r => r.now) || (sum === 0 && !sent.size);
  $("go").textContent = {add: sent.size ? "Оновити кошик" : "У кошик", login: "Увійти в АТБ", retry: "Готово, у кошик", done: "У кошику"}[step];
}
function say(text, cls = "") { const n = $("note"); if (n.textContent !== text) n.textContent = text || "\u00a0"; n.className = cls; }

/** What should be in the cart, by code: a swap can land on something another line already has. */
function wanted() {
  const m = new Map();
  for (const {now, qty} of rows) if (qty > 0 && onShelf(now)) m.set(now.code, {now, qty: r3(qty + (m.has(now.code) ? m.get(now.code).qty : 0))});
  return m;
}

/** Claude only saw the first version of the list, so keep it posted; it reads this with the user's next message. */
function tellClaude(extra = "") {
  clearTimeout(told);
  told = setTimeout(() => {
    const lines = [...wanted().values()].map(r => `- ${r.now.title}, код ${r.now.code}, ${r3(r.qty)} ${r.now.unit}, ${uah(cost(r.now, r.qty))} грн`);
    const text = `Користувач змінив список АТБ у картці. Зараз у ньому на ${uah(total())} грн:\n${lines.join("\n") || "- порожньо"}${extra && "\n" + extra}`;
    request("ui/update-model-context", {content: [{type: "text", text}]}).catch(() => {});
  }, extra ? 0 : 400);
}

async function toCart() {
  const go = $("go");
  if (go.getAttribute("aria-busy") === "true" || step === "done") return;
  go.setAttribute("aria-busy", "true");
  try {
    if (step === "login") {
      const {problem} = await callTool("account_login", {action: "login"});
      step = "retry"; draw();
      const url = (problem || "").match(/http:\/\/127\.0\.0\.1\S+/);
      say(url ? "Сторінка входу відкрилась у браузері. Введи там номер і код з SMS." : problem || "");
      return;
    }
    go.textContent = "Кладу…";
    const now = wanted(), items = [...now].map(([code, r]) => ({productCode: code, quantity: r.qty}));
    for (const code of sent.keys()) if (!now.has(code)) items.push({productCode: code, quantity: 0});
    const cart = {action: "set", items, format: "json"};
    if (args.shop_id) cart.shop_id = args.shop_id;
    const {data, problem} = await callTool("manage_cart", cart);
    if (problem) {
      const login = problem.includes("account_login");
      step = login ? "login" : "add"; draw();
      say(login ? "Щоб покласти в кошик, увійди в АТБ." : problem, login ? "" : "bad");
      return;
    }
    const refused = new Map((data.not_added || []).map(x => [String(x.code), x.reason]));
    sent = new Map([...now].filter(([code]) => !refused.has(code)).map(([code, r]) => [code, r.qty]));
    step = refused.size ? "add" : "done";
    for (const r of rows) r.refused = (r.now && refused.get(r.now.code)) || null;
    draw();
    const inCart = Number((data.summary || {}).totalSum);
    const sum = Number.isFinite(inCart) ? `у кошику АТБ зараз ${uah(inCart)} грн` : "список у кошику АТБ";
    say(refused.size ? `Лягло не все, ${sum}` : sum[0].toUpperCase() + sum.slice(1), refused.size ? "bad" : "good");
    tellClaude(`Користувач сам поклав це в кошик кнопкою в картці, ${sum}.` + (refused.size ? ` АТБ не прийняв коди: ${[...refused.keys()].join(", ")}.` : ""));
  } catch (e) {
    draw(); say(e.message, "bad");
  } finally {
    go.removeAttribute("aria-busy");
  }
}

async function load() {
  skeleton(Math.min((args.items || []).length || 1, 60));
  $("go").hidden = true; $("total").textContent = "Рахую…"; say("");
  let problem;
  try {
    const res = await callTool("check_shopping_list", {...args, format: "json"});
    problem = res.problem;
    if (res.data) {
      budget = res.data.budget; $("shop").textContent = res.data.shop;
      rows = res.data.lines.map(build); $("list").replaceChildren(...rows.map(r => r.li)); $("count").textContent = goods(rows.length);
      $("go").onclick = toCart; draw();
      return;
    }
  } catch (e) { problem = e.message; }
  $("list").replaceChildren(); $("total").textContent = "Не вийшло порахувати";
  say(problem.includes("find_shops") ? "Спершу обери магазин: напиши в чаті місто й вулицю." : problem, "bad");
  $("go").hidden = false; $("go").textContent = "Ще раз"; $("go").onclick = load;
}

// --- start ---
const host = {}, fonts = document.createElement("style");
function look(ctx) {
  Object.assign(host, ctx);
  if (ctx.theme) document.documentElement.style.colorScheme = ctx.theme;
  const {variables, css} = ctx.styles || {};
  for (const [k, v] of Object.entries(variables || {})) if (v) document.documentElement.style.setProperty(k, v);
  if (css && css.fonts && fonts.textContent !== css.fonts) { fonts.textContent = css.fonts; document.head.append(fonts); }
  const {top = 0, right = 0, bottom = 0, left = 0} = host.safeAreaInsets || {};
  document.body.style.padding = `${top}px ${right}px ${bottom}px ${left}px`;
  // Apps cut a card off at their own height limit, so past it the goods scroll and the total and the cart button stay.
  const {height, maxHeight} = host.containerDimensions || {}, room = (height || maxHeight || 0) - top - bottom;
  $("card").style.maxHeight = room > 200 ? room + "px" : "";
  resized();
}
function resized() {
  const list = $("list"), inline = host.displayMode !== "fullscreen";
  $("wide").hidden = !(inline && (host.availableDisplayModes || []).includes("fullscreen") && list.scrollHeight > list.clientHeight + 1);
  const h = Math.ceil(document.body.getBoundingClientRect().height);
  if (h !== height) { height = h; notify("ui/notifications/size-changed", {width: window.innerWidth, height: h}); }
}
let height = 0;
$("wide").onclick = () => request("ui/request-display-mode", {mode: "fullscreen"}).then(r => look({displayMode: r.mode})).catch(() => {});
on["ui/notifications/host-context-changed"] = look;
on["ui/notifications/tool-input"] = p => { if (!args) { args = p.arguments || {}; load(); } };
on["ui/notifications/tool-cancelled"] = () => { if (!rows.length) { $("list").replaceChildren(); $("total").textContent = "Скасовано"; } };
const watch = new ResizeObserver(resized);
watch.observe(document.body); watch.observe($("list"));
request("ui/initialize", {protocolVersion: "2026-01-26", appInfo: {name: "atb-shopping-list", version: "1"}, appCapabilities: {availableDisplayModes: ["inline", "fullscreen"]}})
  .then(r => { look(r.hostContext || {}); notify("ui/notifications/initialized"); })
  .catch(e => { $("total").textContent = "Картка не відкрилась"; say(e.message, "bad"); });
</script>
</body>
</html>
"""
