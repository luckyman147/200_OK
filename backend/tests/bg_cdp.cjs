// Ask the reopened app window what it shows: the sessions in the sidebar that are marked as running.
// Usage: node tests/bg_cdp.cjs <debug port>
const http = require("http");
const get = (u) => new Promise((res, rej) => http.get(u, (r) => { let b = ""; r.on("data", (d) => (b += d)); r.on("end", () => res(JSON.parse(b))); }).on("error", rej));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  let page;
  for (let i = 0; i < 40 && !page; i++) {
    try { page = (await get(`http://127.0.0.1:${process.argv[2]}/json`)).find((t) => t.type === "page"); } catch { /* not ready */ }
    if (!page) await sleep(1000);
  }
  if (!page) { console.log(JSON.stringify({ error: "no window" })); process.exit(1); }
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((r) => (ws.onopen = r));
  let id = 0; const waiting = new Map();
  ws.onmessage = (m) => { const d = JSON.parse(m.data); if (waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); } };
  const ev = (expr) => new Promise((res) => { const my = ++id; waiting.set(my, res); ws.send(JSON.stringify({ id: my, method: "Runtime.evaluate", params: { expression: expr, returnByValue: true } })); }).then((d) => d.result.result.value);
  let out = null;
  for (let i = 0; i < 30; i++) {   // the sidebar refreshes the session list every few seconds
    out = await ev("({title: document.title, sessions: [...document.querySelectorAll('.sess')].map(s => ({name: s.querySelector('.sn')?.innerText.trim(), running: !!s.querySelector('.spin')}))})");
    if (out.sessions.some((s) => s.running)) break;
    await sleep(1000);
  }
  console.log(JSON.stringify(out));
  ws.close();
})();
