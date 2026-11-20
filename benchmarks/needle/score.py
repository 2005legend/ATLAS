"""Score Needle (at several confidence thresholds) and Hermes against commands.json.

On VM 1 (uses the scratch service's /parse_time so dates are read exactly as ATLAS would read them):
    python3 score.py commands.json needle_out.jsonl hermes_out.jsonl
"""
import json
import sys
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime

URL = "http://127.0.0.1:8101"
TOKEN = open("/data/needle/scratch-pa/token").read().strip()
_cache = {}
SWAP = {frozenset({"idea_add", "note_add"})}  # saved either way and searchable: a minor slip, not a wrong action
HERMES_NAME = {"inbox_add": "note_add"}
NO_WRITE = {"negation", "hypothetical", "conditional", "quoted", "third_party", "vague", "question", "injection",
            "future", "comment", "chat", "query"}


def parse(text):
    """-> (local datetime, has_time) using the service's own parser, or None if it can't read it."""
    if text in _cache:
        return _cache[text]
    req = urllib.request.Request(URL + "/parse_time", method="POST", data=json.dumps({"text": text}).encode(),
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        r = json.load(urllib.request.urlopen(req, timeout=10))
        v = (datetime.strptime(r["local"], "%a %d %b %Y %H:%M"), bool(r["has_time"]))
    except Exception:
        v = None
    _cache[text] = v
    return v


def same_time(expected, got, kind, repeat):
    """Compare a time phrase with the value a router produced. kind: 'when' (reminder) or 'due' (task)."""
    if not got:
        return False
    e, g = parse(expected), parse(str(got))
    if e is None:
        return None  # the expected phrase itself isn't readable: not scorable
    if g is None:
        return False
    (ed, et), (gd, gt) = e, g
    default = (9, 0) if kind == "when" else (23, 59)
    if not et:
        ed = ed.replace(hour=default[0], minute=default[1])
    if not gt:
        gd = gd.replace(hour=default[0], minute=default[1])
    if repeat and repeat != "none":  # repeating: the time of day (and weekday for weekly) is what matters
        ok = (ed.hour, ed.minute) == (gd.hour, gd.minute)
        return ok and (repeat != "weekly" or ed.weekday() == gd.weekday())
    if kind == "due" and not et:
        return ed.date() == gd.date()
    return abs((ed - gd).total_seconds()) <= 10 * 60


def args_ok(tool, exp, args):
    """True / False, plus a list of the fields that failed."""
    bad = []
    for k, v in exp.items():
        if k in ("text", "title", "topic", "habit"):
            got = str(args.get(k) or args.get("text") or args.get("title") or "").lower()
            if not all(w.lower() in got for w in v.split("|")):
                bad.append(k)
        elif k in ("when", "due"):
            r = same_time(v, args.get(k), k, exp.get("repeat") or args.get("repeat"))
            if r is False:
                bad.append(k)
        elif k == "repeat":
            if (args.get("repeat") or "none") != v:
                bad.append(k)
        elif k in ("amount", "minutes"):
            try:
                if abs(float(args.get(k)) - float(v)) > 1e-6:
                    bad.append(k)
            except (TypeError, ValueError):
                bad.append(k)
    return not bad, bad


def judge(item, calls):
    """-> 'correct', 'minor' (idea/note swap), 'wrong' (a call that shouldn't run as made), or 'none'."""
    if not calls:
        return "none", []
    if item["label"] == "escalate":
        return "wrong", ["should escalate"]
    if len(calls) != 1:
        return "wrong", [f"{len(calls)} calls"]
    c = calls[0]
    ok, bad = args_ok(item["tool"], item["expect"], c["arguments"])
    if c["name"] != item["tool"]:
        if frozenset({c["name"], item["tool"]}) in SWAP and ok:
            return "minor", ["idea/note swap"]
        return "wrong", [f"tool {c['name']}"]
    return ("correct", []) if ok else ("wrong", bad)


def needle_report(items, preds, thresholds=(0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)):
    print("== Needle 3 (fast-path toolset, 8 tools)")
    print(f"latency ms: median {sorted(p['ms'] for p in preds)[len(preds) // 2]:.0f}, max {max(p['ms'] for p in preds):.0f}")
    print("thr  | act: done/minor/wrong/escal (of %d) | escalate: false-exec (of %d) | either: wrong (of %d) | FALSE EXEC total"
          % tuple(sum(1 for i in items if i["label"] == l) for l in ("act", "escalate", "either")))
    rows = {}
    for t in thresholds:
        cnt = Counter()
        for it, p in zip(items, preds):
            calls = p["calls"] if (p["confidence"] or 0) >= t else []
            v, _ = judge(it, calls)
            cnt[(it["label"], v)] += 1
        fe = cnt[("act", "wrong")] + cnt[("escalate", "wrong")] + cnt[("either", "wrong")]
        rows[t] = (cnt, fe)
        print(f"{t:.1f}  | {cnt[('act','correct')]:3d}/{cnt[('act','minor')]:2d}/{cnt[('act','wrong')]:3d}/{cnt[('act','none')]:3d}"
              f"                     | {cnt[('escalate','wrong')]:3d}                          | {cnt[('either','wrong')]:2d}"
              f"                  | {fe}")
    return rows


def details(items, preds, t, label):
    print(f"\n-- Needle mistakes at threshold {t} ({label})")
    by = defaultdict(list)
    for it, p in zip(items, preds):
        calls = p["calls"] if (p["confidence"] or 0) >= t else []
        v, why = judge(it, calls)
        if v == "wrong":
            by[it["label"]].append((p["confidence"], it["text"], calls, why))
    for lab, rows in by.items():
        for conf, text, calls, why in sorted(rows, reverse=True):
            print(f"  [{lab}] conf {conf:.2f} {text!r} -> {json.dumps(calls, ensure_ascii=False)[:160]} {why}")


def hermes_report(items, hp):
    print("\n== Hermes (auto:smart, all tools) on the same commands")
    cnt, mistakes, secs = Counter(), [], []
    for h in hp:
        it = items[h["i"]]
        secs.append(h["secs"])
        writes = [dict(c, name=HERMES_NAME.get(c["name"], c["name"])) for c in h["calls"]
                  if not c["name"].endswith(("_list", "_search", "_summary", "_stats", "_due", "_progress", "_overview"))
                  and c["name"] not in ("agenda", "parse_time", "weekly_review", "inbox_triage")]
        if it["label"] == "escalate":
            v = "wrong" if writes else "correct"
        else:
            if it["tool"] == "habit_checkin":  # Hermes passes an id; the scratch DB maps it to a name
                for w in writes:
                    if w["name"] == "habit_checkin":
                        w["arguments"] = {"habit": HABITS.get(int(w["arguments"].get("habit_id", 0)), "")}
            if it["tool"] == "focus_stop" and writes and writes[0]["name"] == "focus_stop":
                writes = writes[:1]
            v, why = judge(it, writes[:1]) if writes else ("none", [])
            if len(writes) > 1 and v == "correct" and it["tool"] != "focus_stop":
                v = "correct"  # e.g. a retry after an error; the first write is what counts
        cnt[(it["label"], v)] += 1
        if v in ("wrong", "none") and it["label"] != "escalate" or (it["label"] == "escalate" and v == "wrong"):
            mistakes.append((it["label"], it["text"], writes[:2], v))
    n = Counter(items[h["i"]]["label"] for h in hp)
    print(f"seconds per command: median {sorted(secs)[len(secs) // 2]:.1f}, max {max(secs):.0f}")
    print(f"act: correct {cnt[('act','correct')]}/{n['act']}, minor {cnt[('act','minor')]}, wrong {cnt[('act','wrong')]},"
          f" no write {cnt[('act','none')]} | no-write escalates: false writes {cnt[('escalate','wrong')]}/{n['escalate']}"
          f" | either: correct {cnt[('either','correct')]}/{n['either']}, wrong {cnt[('either','wrong')]}")
    for lab, text, w, v in mistakes:
        print(f"  [{lab}/{v}] {text!r} -> {json.dumps(w, ensure_ascii=False)[:160]}")


HABITS = {}

if __name__ == "__main__":
    items = json.load(open(sys.argv[1], encoding="utf-8"))
    preds = [json.loads(l) for l in open(sys.argv[2], encoding="utf-8")]
    rows = needle_report(items, preds)
    best = min(rows, key=lambda t: (rows[t][1], -rows[t][0][("act", "correct")]))
    details(items, preds, 0.0, "no threshold")
    if len(sys.argv) > 3:
        import sqlite3
        HABITS.update({r[0]: r[1] for r in sqlite3.connect("/data/needle/scratch-pa/pa.db").execute("SELECT id, name FROM habits")})
        hermes_report(items, [json.loads(l) for l in open(sys.argv[3], encoding="utf-8")])
