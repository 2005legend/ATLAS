"use strict";
/* The pixel office. Everything it shows comes from live data: who is working, on what, who is paused, and real handoffs. */
const SPRITE = ["..XXXXXXX..", ".XXXXXXXXX.", ".XWWXXXWWX.", ".XWKXXXWKX.", ".XXXXXXXXX.", ".XXXXXXXXX.", "..XXXXXXX..", ".XXXXXXXXX."];
const LEGS = [[".X.X.X.X.X.", ".X.X.X.X.X.", "X..X...X..X"], ["..X.X.X.X..", ".X..X.X..X.", ".X.X...X.X."]];
function drawSprite(g, x, y, px, color, frame = 0, sleepy = false) {
  [...SPRITE, ...LEGS[frame]].forEach((row, j) => [...row].forEach((ch, i) => {
    if (ch === ".") return;
    if (sleepy && (ch === "W" || ch === "K")) ch = j === 3 ? "K" : "X";
    g.fillStyle = ch === "X" ? color : ch === "W" ? "#fff" : "#0a0f1e";
    g.fillRect(Math.round(x) + i * px, Math.round(y) + j * px, px + .45, px + .45);        // a hair of overlap hides seams when scaled
  }));
}
const Office = (() => {
  const W = 960, H = 424, GAP = 12, S = 200, L = 324, T = 200;
  const rooms = {};
  const place = (row, list) => { let x = 0; for (const [key, w] of list) { rooms[key] = { x, y: row * (T + GAP) + 6, w, h: T }; x += w + GAP; } };
  place(0, [["scout", S], ["atlas", L], ["argus", S], ["pulse", S]]);
  place(1, [["sage", S], ["compass", S], ["forge", L], ["quill", S]]);
  let team = [], canvas, raf, packets = [], atlasAt = null, atlasTo = null, still = false, last = 0;
  const mix = (hex, a) => hex + Math.round(a * 255).toString(16).padStart(2, "0");

  function furniture(g, k, r, c, t, on) {
    const { x, y, w, h } = r, f = (a, X, Y, W2, H2) => { g.fillStyle = mix(c, a); g.fillRect(x + X, y + Y, W2, H2); };
    const line = (a, X, Y, W2, H2) => { g.strokeStyle = mix(c, a); g.lineWidth = 1.5; g.strokeRect(x + X + .5, y + Y + .5, W2, H2); };
    const screen = (X, Y, W2 = 46, H2 = 30) => { g.fillStyle = "#060b18"; g.fillRect(x + X, y + Y, W2, H2); line(on ? .95 : .4, X, Y, W2, H2);
      for (let i = 0; i < 3; i++) f(on ? .8 : .25, X + 6, Y + 7 + i * 7, 10 + ((i * 13 + (on ? Math.floor(t / 400) * 7 : 0)) % (W2 - 20)), 2); };
    g.strokeStyle = mix(c, .07); g.lineWidth = 1;
    for (let i = 20; i < w; i += 20) { g.beginPath(); g.moveTo(x + i, y); g.lineTo(x + i, y + h); g.stroke(); }
    for (let j = 20; j < h; j += 20) { g.beginPath(); g.moveTo(x, y + j); g.lineTo(x + w, y + j); g.stroke(); }
    f(.2, 24, 142, w - 48, 9); f(.12, 34, 151, 8, 26); f(.12, w - 42, 151, 8, 26);           // the desk
    if (k === "scout") { screen(28, 111); f(.6, 118, 34, 44, 10); f(.85, 156, 30, 14, 18); f(.35, 136, 44, 5, 34); for (const [a, b] of [[24, 34], [52, 46], [80, 32], [66, 62], [36, 66]]) f(.9, a, b, 2, 2); }
    if (k === "atlas") { [58, 139, 220].forEach(X => screen(X, 108)); for (let i = 0; i < 5; i++) line(.6, 40 + i * 50, 26, 40, 20); for (let j = 0; j < 5; j++) { f(on && (t / 300 + j) % 5 < 1 ? 1 : .4, 14, 58 + j * 13, 6, 4); f(.4, w - 20, 58 + j * 13, 6, 4); } }
    if (k === "argus") { screen(34, 111); line(.6, 122, 30, 26, 26); f(.6, 146, 56, 14, 5); [0, 1, 2].forEach(i => { line(.5, 26, 32 + i * 16, 10, 10); f(.35, 42, 36 + i * 16, 44, 3); f(.95, 28, 35 + i * 16, 6, 3); }); }
    if (k === "pulse") { for (let i = 0; i < 3; i++) { line(.55, 24 + i * 34, 30, 26, 66); for (let j = 0; j < 5; j++) f((t / 260 + i * 2 + j) % 7 < 2 ? 1 : .3, 29 + i * 34, 37 + j * 11, 12, 4); } screen(134, 111); }
    if (k === "sage") { [0, 1, 2, 3].forEach(i => f(.3 + i * .15, 22, 32 + i * 15, 12, 12)); line(.5, 48, 30, 88, 46); for (let i = 0; i < 4; i++) f(.55, 56, 38 + i * 9, 34 + (i * 17) % 38, 3); f(.7, 40, 124, 9, 18); f(.45, 53, 130, 9, 12); screen(76, 111); }
    if (k === "compass") { line(.6, 24, 30, 98, 56); for (let i = 1; i < 6; i++) f(.3, 24 + i * 16, 30, 1, 56); for (let j = 1; j < 4; j++) f(.3, 24, 30 + j * 14, 98, 1); f(.9, 42, 46, 12, 9); f(.6, 74, 60, 12, 9); screen(32, 111); }
    if (k === "forge") { for (let i = 0; i < 6; i++) { f(.4, 26 + i * 15, 30, 3, 20); f(.6, 23 + i * 15, 28, 9, 6); } line(.5, 136, 28, 156, 54); if (on) for (let i = 0; i < 4; i++) f(.8, 146, 38 + i * 10, 30 + ((i * 37 + Math.floor(t / 250) * 11) % 100), 3); screen(56, 111); screen(222, 111); }
    if (k === "quill") { line(.55, 28, 30, 48, 58); f(.35, 36, 38, 32, 24); f(.55, 126, 34, 5, 40); f(.8, 117, 28, 23, 9); screen(34, 111); }
  }
  function label(g, text, x, y, color, max) {
    g.font = "12px ui-monospace, Consolas, monospace";
    while (g.measureText(text).width > max - 14 && text.length > 4) text = text.slice(0, -2).trimEnd().replace(/…$/, "") + "…";
    const w = g.measureText(text).width + 14;
    x = Math.max(3, Math.min(W - w - 3, x - w / 2));
    g.fillStyle = "#070c1cee"; g.fillRect(x, y, w, 20); g.strokeStyle = mix(color, .75); g.lineWidth = 1; g.strokeRect(x + .5, y + .5, w - 1, 19);
    g.fillStyle = "#e6edf9"; g.fillText(text, x + 7, y + 14);
  }
  const seat = r => ({ x: r.x + r.w / 2 - 22, y: r.y + r.h - 62 });
  function frame(t) {
    raf = 0;
    if (!canvas || !canvas.isConnected) return;
    if (still || t - last > 45) { last = t; paint(still ? 0 : t); }
    if (!still) raf = requestAnimationFrame(frame);
  }
  function paint(t) {
    const scale = canvas.clientWidth / W * devicePixelRatio, w = Math.round(W * scale), h = Math.round(H * scale), g = canvas.getContext("2d");
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    g.setTransform(scale, 0, 0, scale, 0, 0); g.fillStyle = "#050914"; g.fillRect(0, 0, W, H);
    for (const a of team) {
      const r = rooms[a.key], on = a.state === "working" || a.key === "atlas" || a.key === "pulse", dim = a.paused || !on && a.state === "idle";
      g.globalAlpha = 1; g.fillStyle = "#070b18"; g.fillRect(r.x, r.y, r.w, r.h); g.fillStyle = mix(a.color, a.state === "working" ? .17 : dim ? .05 : .1); g.fillRect(r.x, r.y, r.w, r.h);
      g.globalAlpha = dim ? .55 : 1; furniture(g, a.key, r, a.color, t, a.state === "working");
      g.strokeStyle = mix(a.color, a.state === "working" ? 1 : .5); g.lineWidth = 2; g.strokeRect(r.x + 1, r.y + 1, r.w - 2, r.h - 2);
      g.globalAlpha = 1; g.font = "600 11px ui-monospace, Consolas, monospace"; g.fillStyle = mix(a.color, .95); g.fillText(a.room.toUpperCase(), r.x + 10, r.y + 17);
    }
    for (const a of team) {
      const r = rooms[a.key], s = seat(r), work = a.state === "working", n = Math.max(1, Math.min(3, a.now.length));
      for (let i = 0; i < n; i++) {
        let x = s.x + (i - (n - 1) / 2) * 56, y = s.y, walking = false;
        if (a.key === "atlas" && !work) ({ x, y, walking } = stroll(t, s));
        else if (!work && !a.paused && a.state === "idle") x += Math.sin(t / 2600 + r.x) * 26;
        const step = still ? 0 : Math.floor(t / (work || walking ? 170 : 620) + i) % 2;
        drawSprite(g, x, y - (work ? step * 2 : 0), 4, a.paused ? "#5b6a86" : a.color, step, a.paused || a.state === "waiting");
        if (i === 0) {
          const text = a.paused ? "paused" : work ? a.now[0].step || a.now[0].task : a.state === "waiting" ? "waiting" : a.queued ? `${a.queued} queued` : "";
          g.font = "12px ui-monospace, Consolas, monospace"; g.fillStyle = "#c4d2ec"; const nm = a.name + (n > 1 ? ` x${a.now.length}` : "");
          g.fillText(nm, s.x + 22 - g.measureText(nm).width / 2 + (a.key === "atlas" ? x - s.x : 0), y + 57);
          if (text) label(g, text, a.key === "atlas" ? x + 22 : s.x + 22, y - 25, a.color, a.key === "atlas" ? 300 : r.w - 8);
        }
      }
    }
    packets = packets.filter(p => t - p.t0 < 1500 || !p.t0);
    for (const p of packets) {
      if (!p.t0) p.t0 = t;
      const k = Math.min(1, (t - p.t0) / 1400), e = k * k * (3 - 2 * k), a = seat(rooms[p.from]), b = seat(rooms[p.to]);
      const x = a.x + 22 + (b.x - a.x) * e, y = a.y + (b.y - a.y) * e - Math.sin(k * Math.PI) * 50;
      g.fillStyle = "#fff"; g.fillRect(x - 9, y - 6, 18, 12); g.strokeStyle = p.color; g.lineWidth = 2; g.strokeRect(x - 9, y - 6, 18, 12);
      g.beginPath(); g.moveTo(x - 9, y - 6); g.lineTo(x, y + 1); g.lineTo(x + 9, y - 6); g.stroke();
    }
  }
  function stroll(t, home) {          // Atlas visits whoever just received a handoff, then goes back to the desk
    atlasAt = atlasAt || { ...home };
    const goal = atlasTo && t < atlasTo.until ? atlasTo : home, dx = goal.x - atlasAt.x, dy = goal.y - atlasAt.y, d = Math.hypot(dx, dy);
    if (d > 4) { atlasAt.x += dx / d * 4; atlasAt.y += dy / d * 4; }
    return { ...atlasAt, walking: d > 4 };
  }
  return {
    mount(c, onPick) {
      canvas = c; still = matchMedia("(prefers-reduced-motion: reduce)").matches; c.style.aspectRatio = `${W} / ${H}`;
      const hit = e => { const b = c.getBoundingClientRect(), x = (e.clientX - b.left) / b.width * W, y = (e.clientY - b.top) / b.height * H;
        return Object.keys(rooms).find(k => { const r = rooms[k]; return x >= r.x && x <= r.x + r.w && y >= r.y && y <= r.y + r.h; }); };
      c.onclick = e => { const k = hit(e); if (k) onPick(k); };
      if (!raf) raf = requestAnimationFrame(frame);
    },
    update(t) { team = t; if (canvas && canvas.isConnected && (still || document.hidden) && !raf) raf = requestAnimationFrame(frame); },
    handoff(from, to) {
      if (still || !rooms[from] || !canvas || !canvas.isConnected || packets.length > 6) return;
      const dest = rooms[to] ? to : "scout"; if (from === dest) return;
      packets.push({ from, to: dest, color: (team.find(a => a.key === from) || {}).color || "#fff" });
      if (dest !== "atlas") { const s = seat(rooms[dest]); atlasTo = { x: s.x + 50, y: s.y + 4, until: performance.now() + 6000 }; }
    },
  };
})();
