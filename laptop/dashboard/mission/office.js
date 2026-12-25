"use strict";
/* The pixel office. Who works, on what, who is paused and every delivery come from real events (or a labelled replay of them). */
const SPRITE = ["..XXXXXXX..", ".XXXXXXXXX.", ".XWWXXXWWX.", ".XWKXXXWKX.", ".XXXXXXXXX.", ".XXXXXXXXX.", "..XXXXXXX..", ".XXXXXXXXX."];
const LEGS = [[".X.X.X.X.X.", ".X.X.X.X.X.", "X..X...X..X"], ["..X.X.X.X..", ".X..X.X..X.", ".X.X...X.X."]];
function drawSprite(g, x, y, px, color, frame = 0, face = "open") {
  if (face === true) face = "shut";
  [...SPRITE, ...LEGS[frame]].forEach((row, j) => [...row].forEach((ch, i) => {
    if (ch === ".") return;
    const eye = ch === "W" || ch === "K";
    if (eye && face === "shut") ch = j === 3 ? "K" : "X";
    if (eye && face === "happy") ch = j === 2 ? "K" : "X";                                   // closed, smiling
    if (eye && face === "left") ch = i === 2 || i === 7 ? (j === 3 ? "K" : "W") : "W";
    g.fillStyle = ch === "X" ? color : ch === "W" ? "#fff" : "#0a0f1e";
    g.fillRect(Math.round(x) + i * px, Math.round(y) + j * px, px + .45, px + .45);        // a hair of overlap hides seams when scaled
  }));
}
const Office = (() => {
  let W, H;
  const GAP = 12, S = 200, L = 324, T = 200, SPEED = 230;      // SPEED: walking, in pixels per second
  const rooms = {};
  const place = (row, list) => { let x = 0; for (const [key, w] of list) { rooms[key] = { x, y: row * (T + GAP) + 6, w, h: T }; x += w + GAP; } };
  const phone = matchMedia("(max-width: 760px)"), M = (L + S) / 2;
  function arrange() {                                       // a phone gets two rooms per row, so the whole office fits on one screen
    const rows = phone.matches ? [[["atlas", L], ["scout", S]], [["sage", M], ["compass", M]], [["quill", M], ["argus", M]], [["pulse", S], ["forge", L]]]
      : [[["scout", S], ["atlas", L], ["argus", S], ["pulse", S]], [["sage", S], ["compass", S], ["forge", L], ["quill", S]]];
    W = phone.matches ? L + S + GAP : 960; H = rows.length * (T + GAP); rows.forEach((list, i) => place(i, list));
    if (canvas) canvas.style.aspectRatio = `${W} / ${H}`;
  }
  let team = [], replay = null, canvas, raf, still = false, last = 0, clock = 0;
  let trips = [], queue = [], bits = [], moods = {};
  const mix = (hex, a) => hex + Math.round(Math.max(0, Math.min(1, a)) * 255).toString(16).padStart(2, "0");
  const colorOf = k => (team.find(a => a.key === k) || {}).color || "#8ea1c4";
  const seat = r => ({ x: r.x + r.w / 2 - 22, y: r.y + r.h - 62 });
  const people = () => replay ? team.map(a => ({ ...a, paused: false, queued: 0, state: replay[a.key] ? "working" : "idle", now: replay[a.key] || [] })) : team;
  const saw = (t, ms) => (t % ms) / ms;

  // ---------- rooms: `on` means this agent is working right now, and brings its tools to life ----------
  function furniture(g, k, r, c, t, on) {
    const { x, y, w, h } = r, f = (a, X, Y, W2, H2, col) => { g.fillStyle = mix(col || c, a); g.fillRect(x + X, y + Y, W2, H2); };
    const line = (a, X, Y, W2, H2) => { g.strokeStyle = mix(c, a); g.lineWidth = 1.5; g.strokeRect(x + X + .5, y + Y + .5, W2, H2); };
    const path = (a, pts, wide = 2, col) => { g.strokeStyle = mix(col || c, a); g.lineWidth = wide; g.beginPath(); pts.forEach(([X, Y], i) => i ? g.lineTo(x + X, y + Y) : g.moveTo(x + X, y + Y)); g.stroke(); };
    const screen = (X, Y, W2 = 46, H2 = 30) => { g.fillStyle = "#060b18"; g.fillRect(x + X, y + Y, W2, H2); line(on ? .95 : .4, X, Y, W2, H2);
      for (let i = 0; i < 3; i++) f(on ? .85 : .25, X + 6, Y + 7 + i * 7, on ? 6 + (Math.floor(t / 90) + i * 11) % (W2 - 16) : 12 + i * 5, 2); };
    g.strokeStyle = mix(c, .07); g.lineWidth = 1;
    for (let i = 20; i < w; i += 20) { g.beginPath(); g.moveTo(x + i, y); g.lineTo(x + i, y + h); g.stroke(); }
    for (let j = 20; j < h; j += 20) { g.beginPath(); g.moveTo(x, y + j); g.lineTo(x + w, y + j); g.stroke(); }
    f(.2, 24, 142, w - 48, 9); f(.12, 34, 151, 8, 26); f(.12, w - 42, 151, 8, 26);           // the desk

    if (k === "scout") {                                   // telescope sweeps the sky, stars twinkle, a find lights up
      const stars = [[24, 34], [52, 46], [80, 32], [66, 62], [36, 66], [96, 54]], hit = Math.floor(t / 900) % stars.length;
      stars.forEach(([a, b], i) => { const s = on && i === hit ? 4 : 2; f(on ? .45 + .55 * Math.abs(Math.sin(t / 300 + i * 2)) : .7, a - s / 2, b - s / 2, s, s); });
      if (on) { const [a, b] = stars[hit], q = saw(t, 900); g.fillStyle = mix(c, .16); g.beginPath(); g.moveTo(x + 122, y + 40); g.lineTo(x + a - 11, y + b - 9); g.lineTo(x + a + 11, y + b + 9); g.fill();
        g.strokeStyle = mix(c, 1 - q); g.lineWidth = 1.5; g.beginPath(); g.arc(x + a, y + b, 3 + q * 12, 0, 7); g.stroke(); }
      f(.6, 118, 34, 44, 10); f(.85, 156, 30, 14, 18); f(.35, 136, 44, 5, 34); screen(28, 111);
    }
    if (k === "atlas") {                                   // the wall of screens runs through, lights chase
      for (let i = 0; i < 5; i++) { line(.6, 40 + i * 50, 26, 40, 20); if (on) f(.15 + .6 * Math.max(0, Math.sin(t / 220 - i * .9)), 43 + i * 50, 29, 34, 14); }
      for (let j = 0; j < 5; j++) { const lit = on && Math.floor(t / 140) % 5 === j; f(lit ? 1 : .4, 14, 58 + j * 13, 6, 4); f(lit ? 1 : .4, w - 20, 58 + (4 - j) * 13, 6, 4); }
      [58, 139, 220].forEach(X => screen(X, 108));
    }
    if (k === "argus") {                                   // ticks the list off, then a magnifier runs over the page
      const done = on ? Math.floor(t / 600) % 5 : 3;
      [0, 1, 2].forEach(i => { line(.5, 26, 32 + i * 16, 10, 10); f(.35, 42, 36 + i * 16, 44, 3); if (i < done) path(1, [[28, 37 + i * 16], [31, 40 + i * 16], [36, 33 + i * 16]], 2); });
      line(.4, 112, 26, 56, 46); for (let i = 0; i < 4; i++) f(.35, 119, 34 + i * 9, 40 - (i % 2) * 10, 3);
      const a = on ? 128 + Math.sin(t / 500) * 18 : 150, b = on ? 46 + Math.cos(t / 330) * 10 : 56; g.strokeStyle = mix(c, .95); g.lineWidth = 2.5; g.beginPath(); g.arc(x + a, y + b, 9, 0, 7); g.stroke(); path(.95, [[a + 7, b + 7], [a + 15, b + 15]], 3.5);
      screen(34, 111);
    }
    if (k === "pulse") {                                   // a heartbeat on the monitor: always beating while the service runs
      for (let i = 0; i < 3; i++) { line(.55, 24 + i * 30, 30, 23, 66); for (let j = 0; j < 5; j++) f((t / 260 + i * 2 + j) % 7 < 2 ? 1 : .3, 28 + i * 30, 37 + j * 11, 11, 4); }
      g.fillStyle = "#060b18"; g.fillRect(x + 118, y + 34, 64, 40); line(.8, 118, 34, 64, 40);
      const pts = []; for (let i = 0; i <= 56; i += 2) { const p = (i / 56 * 2 + t / 900) % 1; pts.push([122 + i, 56 - (p > .42 && p < .48 ? 15 : p >= .48 && p < .54 ? -9 : 0)]); } path(1, pts, 1.8); screen(134, 111);
    }
    if (k === "sage") {                                    // flasks bubble, the graph redraws itself
      [0, 1, 2, 3].forEach(i => f(.3 + i * .15, 22, 32 + i * 15, 12, 12)); line(.5, 48, 30, 88, 46);
      const n = on ? 2 + Math.floor(t / 130) % 11 : 12, ys = [66, 58, 62, 50, 54, 44, 49, 41, 45, 38, 42, 36]; path(on ? 1 : .5, ys.slice(0, n).map((v, i) => [54 + i * 7, v + 2]), 2);
      const boil = on ? Math.sin(t / 160) * 3 : 0; f(.75, 40, 124 - boil, 9, 18 + boil); f(.5, 53, 130 + boil, 9, 12 - boil); line(.8, 38, 116, 13, 26); line(.8, 51, 122, 13, 20);
      if (on) for (let i = 0; i < 6; i++) { const q = saw(t + i * 260, 1500); g.strokeStyle = mix(c, 1 - q); g.lineWidth = 1.5; g.beginPath(); g.arc(x + 44 + (i % 2) * 13 + Math.sin(q * 9 + i) * 4, y + 114 - q * 40, 1.5 + q * 3.5, 0, 7); g.stroke(); }
      screen(76, 111);
    }
    if (k === "compass") {                                 // plots a route across the map, needle swings
      line(.6, 24, 30, 98, 56); for (let i = 1; i < 6; i++) f(.25, 24 + i * 16, 30, 1, 56); for (let j = 1; j < 4; j++) f(.25, 24, 30 + j * 14, 98, 1);
      const way = [[32, 76], [46, 62], [60, 66], [74, 48], [92, 54], [112, 38]], q = on ? saw(t, 3200) * 6 : 6; way.forEach(([a, b], i) => { if (i < q) f(.95, a - 2, b - 2, 5, 5); }); path(on ? .9 : .4, way.slice(0, Math.max(1, Math.ceil(q))), 2);
      const an = on ? t / 420 + Math.sin(t / 170) * .5 : .8; g.strokeStyle = mix(c, .8); g.lineWidth = 2; g.beginPath(); g.arc(x + 156, y + 56, 17, 0, 7); g.stroke(); path(1, [[156 - Math.cos(an) * 12, 56 - Math.sin(an) * 12], [156 + Math.cos(an) * 12, 56 + Math.sin(an) * 12]], 3);
      screen(32, 111);
    }
    if (k === "forge") {                                   // hammer, sparks and scrolling code
      for (let i = 0; i < 6; i++) { f(.4, 26 + i * 15, 30, 3, 20); f(.6, 23 + i * 15, 28, 9, 6); } line(.5, 136, 28, 156, 54);
      if (on) for (let i = 0; i < 5; i++) f(.8, 146 + (i * 7 + Math.floor(t / 500)) % 3 * 8, 36 + i * 9, 24 + ((i + Math.floor(t / 500)) * 37) % 96, 3);
      f(.55, 106, 130, 34, 7); f(.55, 115, 137, 16, 6);
      const q = saw(t, 520), up = on ? (q < .6 ? q / .6 : 1 - (q - .6) / .12) : .15, an = -Math.max(0, Math.min(1, up)) * 1.25; g.save(); g.translate(x + 92, y + 124); g.rotate(an); g.fillStyle = mix("#d7a86e", 1); g.fillRect(0, -2, 30, 4); g.fillStyle = mix(c, 1); g.fillRect(25, -9, 11, 18); g.restore();
      if (on && q > .7) for (let i = 0; i < 9; i++) { const d = (q - .7) / .3, a = -Math.PI * (i + .5) / 9; f(1 - d, 123 + Math.cos(a) * d * 34, 126 + Math.sin(a) * d * 26, 3, 3, i % 2 ? "#ffffff" : "#ffd45e"); }
      screen(52, 111, 38); screen(222, 111);
    }
    if (k === "quill") {                                   // the page fills line by line under a moving feather
      line(.55, 28, 26, 62, 66); const q = on ? saw(t, 4200) * 6 : 6; for (let i = 0; i < 6; i++) { const p = Math.max(0, Math.min(1, q - i)); f(.75, 35, 35 + i * 9, p * (i % 3 === 2 ? 30 : 47), 3); }
      const i = Math.min(5, Math.floor(q)), a = on ? 35 + (q - i) * (i % 3 === 2 ? 30 : 47) : 104, b = on ? 36 + i * 9 + Math.sin(t / 45) * 1.5 : 74; g.save(); g.translate(x + a, y + b); g.rotate(-.75); g.fillStyle = "#fff"; g.fillRect(0, -1, 7, 2); g.fillStyle = mix(c, 1); g.beginPath(); g.ellipse(18, 0, 13, 4.5, 0, 0, 7); g.fill(); g.restore();
      f(.55, 126, 34, 5, 40); f(.8, 117, 28, 23, 9); if (on) f(.12, 104, 37, 50, 40); screen(34, 111);
    }
  }

  // ---------- little things that fly around ----------
  const spawn = (x, y, kind, n, color) => { if (!still) for (let i = 0; i < n; i++) bits.push({ x, y, kind, color: color || ["#ffd45e", "#ff6fb5", "#22e0a1", "#4d8dff", "#ffffff", "#a855f7"][i % 6], t0: clock, vx: (Math.random() - .5) * (kind === "confetti" ? 260 : 90), vy: -Math.random() * (kind === "confetti" ? 210 : 70) - 25, life: kind === "confetti" ? 2300 : 1000 }); if (bits.length > 260) bits.splice(0, bits.length - 260); };
  function drawBits(g, t) {
    bits = bits.filter(b => t - b.t0 < b.life);
    for (const b of bits) { const s = (t - b.t0) / 1000, a = 1 - (t - b.t0) / b.life, x = b.x + b.vx * s, y = b.y + b.vy * s + (b.kind === "confetti" ? 150 : 40) * s * s; g.globalAlpha = Math.max(0, a); g.fillStyle = b.color;
      if (b.kind === "heart") { [[1, 0], [3, 0], [0, 1], [1, 1], [2, 1], [3, 1], [4, 1], [1, 2], [2, 2], [3, 2], [2, 3]].forEach(([i, j]) => g.fillRect(x + i * 2.4, y + j * 2.4, 2.5, 2.5)); }
      else if (b.kind === "star") { g.fillRect(x - 1, y - 5, 2, 10); g.fillRect(x - 5, y - 1, 10, 2); } else g.fillRect(x, y, 5, 3 + Math.abs(Math.sin(s * 9)) * 3); }
    g.globalAlpha = 1;
  }
  function label(g, text, x, y, color, max) {
    g.font = "12px ui-monospace, Consolas, monospace";
    while (g.measureText(text).width > max - 14 && text.length > 4) text = text.slice(0, -2).trimEnd().replace(/…$/, "") + "…";
    const w = g.measureText(text).width + 14;
    x = Math.max(3, Math.min(W - w - 3, x - w / 2)); y = Math.max(2, y);
    g.fillStyle = "#070c1cee"; g.fillRect(x, y, w, 20); g.strokeStyle = mix(color, .75); g.lineWidth = 1; g.strokeRect(x + .5, y + .5, w - 1, 19);
    g.fillStyle = "#e6edf9"; g.fillText(text, x + 7, y + 14);
  }
  function envelope(g, x, y, color, tilt = 0) {
    g.save(); g.translate(x, y); g.rotate(tilt); g.fillStyle = "#fff"; g.fillRect(-13, -9, 26, 18); g.strokeStyle = color; g.lineWidth = 2; g.strokeRect(-13, -9, 26, 18);
    g.beginPath(); g.moveTo(-13, -9); g.lineTo(0, 2); g.lineTo(13, -9); g.stroke(); g.fillStyle = color; g.fillRect(-3, 0, 6, 6); g.restore();
  }

  // ---------- deliveries: the sender walks over, hands it across, and walks home ----------
  function startTrips(t) {
    for (let i = 0; i < queue.length && trips.length < 3; i++) {
      const q = queue[i]; if (trips.some(p => p.from === q.from || p.to === q.to)) continue;
      queue.splice(i--, 1); const a = seat(rooms[q.from]), b = seat(rooms[q.to]), side = a.x <= b.x ? -1 : 1, end = { x: b.x + side * 52, y: b.y };
      trips.push({ ...q, a, b: end, side, t0: t, go: Math.max(700, Math.hypot(end.x - a.x, end.y - a.y) / SPEED * 1000) });
    }
  }
  function drawTrips(g, t) {
    trips = trips.filter(p => t - p.t0 < p.go * 2 + 1150);
    for (const p of trips) {
      const s = t - p.t0, there = s >= p.go, back = s >= p.go + 1150, k = !there ? s / p.go : back ? 1 - (s - p.go - 1150) / p.go : 1, e = k * k * (3 - 2 * k);
      const walking = !there || back, x = p.a.x + (p.b.x - p.a.x) * e, y = p.a.y + (p.b.y - p.a.y) * e - (walking ? Math.abs(Math.sin(s / 95)) * 7 : 0), color = colorOf(p.from);
      if (walking && Math.floor(s / 190) !== p.step) { p.step = Math.floor(s / 190); bits.push({ x: x + 20, y: y + 42, kind: "dust", color: mix(color, 1), t0: t, vx: 0, vy: -8, life: 700 }); }
      if (there && !p.given) { p.given = true; moods[p.to] = { face: "happy", until: t + 1500, hop: true }; spawn((x + p.b.x) / 2 + 22 - p.side * 26, y + 4, "star", 7, "#ffd45e"); spawn(p.b.x + 22 - p.side * 52, y - 12, "heart", 3, "#ff6fb5"); }
      const hop = there && !back ? Math.abs(Math.sin((s - p.go) / 140)) * 9 : 0;
      drawSprite(g, x, y - hop, 4, color, walking ? Math.floor(s / 95) % 2 : 0, there ? "happy" : "open");
      if (!there) envelope(g, x + 22, y - 11, color, Math.sin(s / 95) * .16);
      else if (!back) { const q = Math.min(1, (s - p.go) / 420); envelope(g, x + 22 - p.side * 52 * q, y - 11 - Math.sin(q * Math.PI) * 20 - hop * (1 - q), color); }
      if (there && !back) label(g, "for you!", x + 22, y - 48, color, 120);
    }
  }

  function frame(t) {
    raf = 0;
    if (!canvas || !canvas.isConnected) return;
    if (still || t - last > 32) { last = t; paint(still ? 0 : t); }
    if (!still) raf = requestAnimationFrame(frame);
  }
  function paint(t) {
    clock = t;
    const scale = canvas.clientWidth / W * devicePixelRatio, w = Math.round(W * scale), h = Math.round(H * scale), g = canvas.getContext("2d");
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    g.setTransform(scale, 0, 0, scale, 0, 0); g.fillStyle = "#050914"; g.fillRect(0, 0, W, H);
    startTrips(t); const now = people(), away = new Set(trips.map(p => p.from));
    for (const a of now) {
      const r = rooms[a.key], on = a.state === "working", dim = a.paused || !on && a.state === "idle" && a.key !== "atlas" && a.key !== "pulse", glow = on ? .15 + .05 * Math.sin(t / 380) : dim ? .05 : .1;
      g.save(); g.beginPath(); g.rect(r.x, r.y, r.w, r.h); g.clip();
      g.fillStyle = "#070b18"; g.fillRect(r.x, r.y, r.w, r.h); g.fillStyle = mix(a.color, glow); g.fillRect(r.x, r.y, r.w, r.h);
      g.globalAlpha = dim ? .55 : 1; furniture(g, a.key, r, a.color, t, on); g.globalAlpha = 1; g.restore();
      g.strokeStyle = mix(a.color, on ? .75 + .25 * Math.sin(t / 380) : .5); g.lineWidth = on ? 3 : 2; g.strokeRect(r.x + 1, r.y + 1, r.w - 2, r.h - 2);
      g.font = "600 11px ui-monospace, Consolas, monospace"; g.fillStyle = mix(a.color, .95); g.fillText(a.room.toUpperCase(), r.x + 10, r.y + 17);
    }
    for (const a of now) {
      const r = rooms[a.key], s = seat(r), on = a.state === "working", n = Math.max(1, Math.min(3, a.now.length)), mood = moods[a.key] && moods[a.key].until > t ? moods[a.key] : null, asleep = a.paused || a.state === "waiting" && !replay;
      const label1 = a.name + (n > 1 ? ` x${a.now.length}` : ""); g.font = "12px ui-monospace, Consolas, monospace"; g.fillStyle = "#c4d2ec"; g.fillText(label1, s.x + 22 - g.measureText(label1).width / 2, s.y + 57);
      for (let i = 0; i < n; i++) {
        if (i === 0 && away.has(a.key)) continue;                     // out on a delivery
        let x = s.x + (i - (n - 1) / 2) * 56, y = s.y, fr = still ? 0 : Math.floor(t / (on ? 130 : 640) + i) % 2, face = "open";
        if (on) { y -= Math.abs(Math.sin(t / 150 + i)) * 3; x += Math.sin(t / 420 + i * 2) * 3; if ((t + i * 700) % 3400 < 130) face = "shut"; }
        else if (!asleep) { x += Math.sin(t / 2600 + r.x) * 24; if ((t + r.x * 9) % 4100 < 150) face = "shut"; else if (Math.cos(t / 2600 + r.x) < -.2) face = "left"; }
        if (asleep) face = "shut";
        if (mood) { face = mood.face; if (mood.hop) y -= Math.abs(Math.sin(t / 120)) * 11; }
        drawSprite(g, x, y, 4, a.paused ? "#5b6a86" : a.color, fr, face);
        if (on && !mood) { const q = Math.floor(t / 110 + i) % 2; g.fillStyle = a.color; g.fillRect(x - 3, y + 24 + q * 4, 6, 5); g.fillRect(x + 41, y + 28 - q * 4, 6, 5); }       // busy tentacles
        if (asleep) for (let z = 0; z < 3; z++) { const q = saw(t + z * 700, 2100); g.globalAlpha = 1 - q; g.fillStyle = "#c4d2ec"; g.font = `${9 + q * 6}px ui-monospace, monospace`; g.fillText("z", x + 40 + q * 16, y - 2 - q * 26); g.globalAlpha = 1; }
        if (mood && mood.cloud) { g.fillStyle = "#8ea1c4"; [[6, -18, 30, 9], [12, -24, 18, 8]].forEach(([X, Y, w2, h2]) => g.fillRect(x + X, y + Y, w2, h2)); g.fillStyle = "#4d8dff"; for (let d = 0; d < 4; d++) g.fillRect(x + 10 + d * 7, y - 8 + saw(t + d * 170, 600) * 14, 2, 5); }
        if (i === 0) {
          const text = mood && mood.say ? mood.say : a.paused ? "paused" : on ? a.now[0].step || a.now[0].task : a.state === "waiting" && !replay ? "waiting" : a.queued ? `${a.queued} queued` : "";
          if (text && !(mood && mood.cloud && !mood.say)) label(g, text, s.x + 22, s.y - (mood && mood.cloud ? 52 : 32), a.color, r.w - 8);
        }
      }
    }
    drawTrips(g, t); drawBits(g, t);
    if (replay) { g.font = "600 11px ui-monospace, Consolas, monospace"; const s = "REPLAY OF A FINISHED GOAL"; g.fillStyle = "#fbbf24"; const r = rooms.atlas; g.fillRect(r.x + r.w - 194, r.y + 4, 188, 16); g.fillStyle = "#1b1300"; g.fillText(s, r.x + r.w - 188, r.y + 16); }
  }
  const kick = () => { if (canvas && canvas.isConnected && !raf) raf = requestAnimationFrame(frame); };
  const mood = (k, o, ms = 1800) => { if (rooms[k]) moods[k] = { face: "happy", ...o, until: clock + ms }; };
  phone.addEventListener("change", () => { trips = []; queue = []; bits = []; arrange(); kick(); });
  return {
    mount(c, onPick) {
      canvas = c; still = matchMedia("(prefers-reduced-motion: reduce)").matches; arrange();
      const hit = e => { const b = c.getBoundingClientRect(), x = (e.clientX - b.left) / b.width * W, y = (e.clientY - b.top) / b.height * H;
        return Object.keys(rooms).find(k => { const r = rooms[k]; return x >= r.x && x <= r.x + r.w && y >= r.y && y <= r.y + r.h; }); };
      c.onclick = e => { const k = hit(e); if (k) onPick(k); };
      trips = []; queue = []; bits = []; kick();
    },
    update(t) { team = t; kick(); },
    /* one real event: deliveries, celebrations, oops */
    event(e, receiver) {
      if (still || !canvas || !canvas.isConnected) return;
      const p = e.payload || {};
      if (e.type === "handoff.accepted") { const to = rooms[p.to] ? p.to : receiver; if (rooms[e.actor] && rooms[to] && to !== e.actor && queue.length < 8) queue.push({ from: e.actor, to }); }
      else if (e.type === "goal.done") { Object.keys(rooms).forEach(k => mood(k, { hop: true }, 2600)); const s = seat(rooms.atlas); mood("atlas", { hop: true, say: "all done!" }, 3600); for (let i = 0; i < 5; i++) spawn(W * (.12 + i * .19), 60 + (i % 2) * 120, "confetti", 26); spawn(s.x + 22, s.y, "heart", 6, "#ff6fb5"); }
      else if (e.type === "task.failed") mood(e.actor, { face: "shut", cloud: true, say: "oops" }, 3200);
      else if (e.type === "approval.requested") mood(e.actor, { hop: true, say: "needs you!" }, 3600);
      else if (e.type === "source.added") { const r = rooms.scout; spawn(r.x + 110, r.y + 60, "star", 2, "#ffffff"); }
    },
    setReplay(r) { replay = r; kick(); },
    busy: () => trips.length + queue.length,
  };
})();
