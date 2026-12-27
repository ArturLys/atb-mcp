// Runs the card's own script on a pretend page and app. stdin: {html, list, taps}; stdout: what the user and the cart end up with.
import { readFileSync } from "node:fs";
const { html, list, taps } = JSON.parse(readFileSync(0, "utf8"));

class El {
  constructor(tag) { Object.assign(this, { tag, kids: [], attrs: {}, className: "", hidden: false, style: { setProperty() {} } }); }
  get classList() { return { add() {}, toggle() {} }; }
  get textContent() { return this.kids.map(k => (typeof k === "string" ? k : k.textContent)).join(""); }
  set textContent(t) { this.kids = [String(t)]; }
  append(...k) { this.kids.push(...k); }
  replaceChildren(...k) { this.kids = k; }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  getBoundingClientRect() { return { height: 100 }; }
  *buttons() { for (const k of this.kids) if (k instanceof El && !k.hidden) { if (k.tag === "button") yield k; yield* k.buttons(); } }
}
const ids = {}, cart = [], told = [], listeners = [];
globalThis.document = { getElementById: id => (ids[id] ??= new El(id === "go" ? "button" : "div")), createElement: t => new El(t), createElementNS: (_, t) => new El(t), head: new El("head"), documentElement: new El("html"), body: new El("body") };
globalThis.ResizeObserver = class { observe() {} };
const say = m => listeners.forEach(f => f({ source: parent, data: { jsonrpc: "2.0", ...m } }));
const parent = { postMessage(m) {
  if (m.method === "ui/notifications/initialized") return say({ method: "ui/notifications/tool-input", params: { arguments: { items: list.lines, budget: list.budget } } });
  if (m.id === undefined) return;
  const { name, arguments: a } = m.params;
  if (m.method === "ui/update-model-context") told.push(m.params.content[0].text);
  if (name === "manage_cart") cart.push(a);
  const data = name === "check_shopping_list" ? list : { summary: { totalSum: 1 }, not_added: [] };
  setImmediate(() => say({ id: m.id, result: m.method === "tools/call" ? { content: [{ type: "text", text: JSON.stringify(data) }] } : {} }));
} };
globalThis.window = { parent, innerWidth: 600, addEventListener: (_, f) => listeners.push(f) };

new Function(html.match(/<script>([\s\S]*)<\/script>/)[1])();
const settle = () => new Promise(r => setTimeout(r, 30));
await settle();
const totals = [ids.total.textContent];
for (const label of taps) {
  const b = label === "GO" ? ids.go : [...ids.list.buttons()].find(b => (b.attrs["aria-label"] || b.textContent).startsWith(label));
  if (!b) throw new Error(`no button "${label}" among: ${[...ids.list.buttons()].map(b => b.textContent).join(" | ")}`);
  await b.onclick(); await settle();
  totals.push(ids.total.textContent);
}
await new Promise(r => setTimeout(r, 450));
process.stdout.write(JSON.stringify({ totals, note: ids.note.textContent, cart, told: told.at(-1) }));
process.exit(0);
