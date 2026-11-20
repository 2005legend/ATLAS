"""Chat-quality pilot: 20 read-only / chat messages through the live bot (Hermes one-shot), with timing.
Nothing here asks the bot to save anything. Run from the laptop:
    ssh <vm1> "python3 -" < benchmarks/chat_pilot.py > benchmarks/chat_pilot_<date>.txt"""
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

ENV = {**os.environ, "HERMES_HOME": "/data/hermes", "PATH": f"{Path.home()}/.local/bin:" + os.environ.get("PATH", "")}
QUESTIONS = [
    "hey bro how are u",
    "good morning! feeling lazy today",
    "I am nervous about my IELTS speaking test, any advice?",
    "what's the difference between RAM and storage, simply?",
    "can u explain what a transformer model is in 3 lines",
    "what's on my plate today?",
    "what reminders do I have?",
    "how much did I spend this month?",
    "how are my habits going",
    "suggest a quick 10 min workout I can do in my room",
    "I have 2 hours free, what should I work on?",
    "what should I pack for a one day business trip to Bangalore?",
    "give me a motivational line for studying tonight",
    "what's a good way to remember German articles der die das?",
    "summarise what you can do for me in 4 bullets",
    "why is the sky blue, short answer",
    "I feel stressed with deadlines, help me prioritise",
    "what's overdue?",
    "tell me a fun fact about space",
    "thanks bro, that helped",
]

print("start", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), flush=True)
for q in QUESTIONS:
    t = time.time()
    try:
        p = subprocess.run(["hermes", "chat", "--oneshot", "-Q", "-q", q], capture_output=True, text=True, env=ENV,
                           timeout=240, cwd="/tmp", stdin=subprocess.DEVNULL)
        out = p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        out = "TIMEOUT"
    ans = " ".join(l for l in out.splitlines() if l.strip() and not l.startswith("session_id"))
    print(f"[{time.time() - t:.0f}s] {q} => {ans[:260]}", flush=True)
print("end", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), flush=True)
