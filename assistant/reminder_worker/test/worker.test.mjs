// node --test assistant/reminder_worker/test/worker.test.mjs   (needs Node 22.5+: uses the built-in SQLite in place of D1, and a fake Telegram)
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { beforeEach, test } from "node:test";

const src = readFileSync(new URL("../src/index.js", import.meta.url));
const worker = (await import("data:text/javascript;base64," + src.toString("base64"))).default;
const HOUR = 3600000;
let env, db, sent, telegramOk;

beforeEach(() => {
  db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const stmt = (sql, args = []) => ({ bind: (...a) => stmt(sql, a), first: async () => db.prepare(sql).get(...args) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...args) }), run: async () => db.prepare(sql).run(...args) });
  env = { DB: { prepare: (s) => stmt(s) }, SYNC_SECRET: "s", TELEGRAM_BOT_TOKEN: "t", TELEGRAM_CHAT_ID: "1" };
  sent = []; telegramOk = true;
  globalThis.fetch = async (url, o) => { sent.push(JSON.parse(o.body)); return { ok: telegramOk }; };
});

const add = (id, repeat, due) => db.prepare("INSERT INTO reminders VALUES (?,?,?,?,330,'pending',0,0,NULL)").run(id, "Water plants", due, repeat);
const row = (id) => db.prepare("SELECT * FROM reminders WHERE id=?").get(id);
const tick = async () => { let p; worker.scheduled({}, env, { waitUntil: (x) => (p = x) }); await p; };
const snooze = async (id, minutes) => (await worker.fetch(new Request(`https://w/reminders/${id}/snooze`, { method: "POST",
  headers: { authorization: "Bearer s" }, body: JSON.stringify({ minutes }) }), env)).json();

test("a reminder is sent with buttons that Telegram accepts", async () => {
  add("r00000001", "none", Date.now() - 1000); await tick();
  const all = sent[0].reply_markup.inline_keyboard.flat();
  assert.deepEqual(all.map((b) => b.callback_data), ["done", "15", "60", "180", "1440"].map((x) => `pa:${x}:r00000001`));
  assert.ok(all.every((b) => Buffer.byteLength(b.callback_data) <= 64));
  assert.equal(row("r00000001").status, "sent");
});

test("postponing a one-time reminder sends the same one again later", async () => {
  add("r00000001", "none", Date.now() - 1000); await tick();
  const out = await snooze("r00000001", 60);
  assert.equal(out.id, "r00000001"); assert.equal(row("r00000001").status, "pending");
  assert.ok(Math.abs(row("r00000001").due_ms - Date.now() - HOUR) < 5000);
});

test("postponing a daily reminder moves only today's, the series keeps its time", async () => {
  const due = Date.now() - 1000;
  add("r00000002", "daily", due); await tick();
  assert.equal(sent[0].reply_markup.inline_keyboard[0][0].callback_data, "pa:doneR:r00000002");
  const out = await snooze("r00000002", 60);
  assert.notEqual(out.id, "r00000002"); assert.equal(out.repeat, "none"); assert.equal(out.text, "Water plants");
  assert.equal(row("r00000002").due_ms, due + 24 * HOUR); assert.equal(row("r00000002").repeat, "daily");
});

test("a failed send is retried", async () => {
  add("r00000003", "none", Date.now() - 1000); telegramOk = false; await tick();
  assert.equal(row("r00000003").status, "pending"); assert.equal(row("r00000003").attempts, 1);
});

test("the morning message carries no buttons", async () => {
  db.prepare("INSERT INTO kv VALUES ('briefing', ?)").run(JSON.stringify({ tasks: [], habits: [], extras: [], weekly: null, inbox_new: 0, time: "00:00", off: 330, updated_ms: Date.now() }));
  await tick(); assert.equal(sent.length, 1); assert.equal(sent[0].reply_markup, undefined);
});
