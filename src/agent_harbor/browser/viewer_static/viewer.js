// Agent Harbor browser viewer (the design notes-7.5; task 0111 B3).
// The server decides the mode and refuses every input from a watch session; hiding the controls
// here is only cosmetic. No URL bar: the page can go back or reload, never to a new address.
// The session secret lives only in this page's memory (no cookie, no storage).
(function () {
  "use strict";
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = (id) => document.getElementById(id);
  const parts = location.pathname.split("/t/");
  const base = parts[0];
  const token = parts[1] || "";
  const initData = tg ? tg.initData : "";
  let secret = null, mode = null, ws = null, left = 0, frameUrl = null, ended = false;

  function status(text) { $("status").textContent = text; $("status").hidden = !text; }

  async function post(path, body) {
    const r = await fetch(base + path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), credentials: "omit", cache: "no-store",
    });
    let data = {};
    try { data = await r.json(); } catch (e) { data = {}; }
    return data;
  }

  function fmt(s) { const m = Math.floor(s / 60), r = s % 60; return m + ":" + String(r).padStart(2, "0"); }
  setInterval(() => { if (left > 0) { left -= 1; } $("left").textContent = secret ? fmt(left) + " left" : ""; }, 1000);

  function end(text) {
    ended = true; secret = null; status(text);
    $("takeover-tools").hidden = true; $("input").hidden = true;
    if (ws) { try { ws.close(); } catch (e) { /* closed */ } }
  }

  function send(msg) { if (ws && ws.readyState === 1 && mode === "takeover") ws.send(JSON.stringify(msg)); }

  function connect() {
    const proto = location.protocol === "https:" ? "wss://" : "ws://";
    ws = new WebSocket(proto + location.host + base + "/api/ws");
    ws.binaryType = "blob";
    ws.onopen = () => ws.send(JSON.stringify({ type: "auth", secret: secret, init_data: initData }));
    ws.onmessage = (ev) => {
      if (typeof ev.data !== "string") {
        const u = URL.createObjectURL(ev.data);
        $("screen").src = u;
        if (frameUrl) URL.revokeObjectURL(frameUrl);
        frameUrl = u; status("");
        return;
      }
      let m = {};
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.type === "state") { $("url").textContent = m.url || ""; if (typeof m.left === "number") left = m.left; }
      else if (m.type === "notice") status(m.text || "");
      else if (m.type === "ready") status("Loading the screen...");
    };
    ws.onclose = (ev) => {
      if (ended) return;
      const why = { 4001: "Session expired. Tap the button in Telegram again.", 4002: "The browser closed.",
                    4003: "Handed back.", 4004: "Opened somewhere else.", 4005: "Not allowed." }[ev.code];
      end(why || "Disconnected. Tap the button in Telegram again.");
    };
  }

  // taps and drags on the screen, as fractions of the shown frame (the server scales them)
  let down = null;
  const img = $("screen");
  function frac(ev) {
    const r = img.getBoundingClientRect();
    return [Math.min(1, Math.max(0, (ev.clientX - r.left) / r.width)),
            Math.min(1, Math.max(0, (ev.clientY - r.top) / r.height))];
  }
  img.addEventListener("pointerdown", (ev) => { if (ev.isPrimary) down = frac(ev); });
  img.addEventListener("pointerup", (ev) => {
    if (!down || !ev.isPrimary) return;
    const up = frac(ev), d = Math.hypot(up[0] - down[0], up[1] - down[1]);
    if (d < 0.01) send({ type: "tap", x: up[0], y: up[1] });
    else send({ type: "drag", x0: down[0], y0: down[1], x1: up[0], y1: up[1] });
    down = null;
  });

  let sy = null;
  $("scroll").addEventListener("pointerdown", (ev) => { sy = ev.clientY; });
  $("scroll").addEventListener("pointermove", (ev) => {
    if (sy === null) return;
    const dy = (sy - ev.clientY) * 4; sy = ev.clientY;
    if (Math.abs(dy) > 2) send({ type: "scroll", dy: dy });
  });
  window.addEventListener("pointerup", () => { sy = null; });

  $("send").addEventListener("click", () => {
    const t = $("text").value; if (!t) return;
    send({ type: "text", text: t }); $("text").value = "";
  });
  document.querySelectorAll("[data-key]").forEach((b) =>
    b.addEventListener("click", () => send({ type: "key", key: b.dataset.key })));

  async function action(name) {
    if (!secret || mode !== "takeover") return;
    const r = await post("/api/action", { secret: secret, init_data: initData, action: name });
    if (name === "hand_back" && r.ok) {
      end("Handed back.");
      if (tg) setTimeout(() => tg.close(), 800);
    } else if (name === "extend" && r.ok) {
      left = r.left; $("extend").hidden = true;
    } else if (!r.ok) {
      status(r.reason || "Not done.");
    }
  }
  $("back").addEventListener("click", () => action("back"));
  $("reload").addEventListener("click", () => action("reload"));
  $("extend").addEventListener("click", () => action("extend"));
  $("handback").addEventListener("click", () => action("hand_back"));
  $("close").addEventListener("click", () => { end("Closed."); if (tg) tg.close(); });

  async function start() {
    if (tg) { tg.ready(); tg.expand(); }
    if (!initData || !token) { end("Open this from the button in Telegram."); return; }
    const r = await post("/api/session", { token: token, init_data: initData });
    if (!r.ok) { end("Not allowed: " + (r.reason || "refused")); return; }
    secret = r.secret; mode = r.mode; left = r.left || 0;
    if (mode === "takeover") {
      $("takeover-tools").hidden = false; $("input").hidden = false;
      $("extend").hidden = !r.can_extend;
    }
    $("url").textContent = r.site || "";
    connect();
  }
  start();
})();
