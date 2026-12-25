"""What the planner may see of the repository: a read-only snapshot on this machine (put there by laptop/sync-vm2-repo.ps1), cut down to the
parts that matter for one goal. Without a snapshot it returns "" and the plan says so."""
from __future__ import annotations

import ast
import math
import re
from pathlib import Path

ROUTE = re.compile(r"^@\w+\.(get|post|put|patch|delete)\(", re.M)
KINDS = {".py", ".js", ".sh", ".ps1", ".html", ".css", ".md", ".toml", ".yml"}
SKIP = {"the", "and", "for", "with", "add", "new", "not", "that", "this", "from", "its", "are", "was", "has", "app", "test", "tests", "file", "files", "assistant",
        "service", "return", "returns", "def", "self", "none", "true", "false", "str", "int", "dict", "list", "get", "post", "id", "in", "to", "of", "a", "it", "py"}


def words(text: str) -> set[str]:
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return {w[:-1] if w.endswith("s") and len(w) > 4 else w for w in re.findall(r"[a-z]{2,}", text.lower())} - SKIP


def _chunks(path: str, text: str) -> list[tuple[str, str]]:
    """(name, source) of each top-level definition, or blocks of lines where there is no Python to parse."""
    lines = text.splitlines()
    if path.endswith(".py"):
        try:
            out = []
            for n in ast.parse(text).body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    first = min([n.lineno] + [d.lineno for d in n.decorator_list])
                    out.append((n.name, "\n".join(lines[first - 1:n.end_lineno])))
                elif isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
                    out.append((n.targets[0].id, "\n".join(lines[n.lineno - 1:n.end_lineno])))
            return out
        except SyntaxError:
            pass
    return [(f"lines {i + 1}-{min(i + 40, len(lines))}", "\n".join(x[:300] for x in lines[i:i + 40])) for i in range(0, len(lines), 40)]


def excerpts(root: Path, goal: str, budget: int = 12000) -> str:
    try:
        files = {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8", errors="replace") for p in sorted(root.rglob("*"))
                 if p.is_file() and not p.is_symlink() and p.suffix in KINDS and p.stat().st_size < 300_000}
    except OSError:
        return ""
    if not files:
        return ""
    want, chunks = words(goal), {f: _chunks(f, t) for f, t in files.items()}
    every = [words(n + " " + s) for c in chunks.values() for n, s in c]
    rare = {w: math.log((len(every) + 1) / (1 + sum(w in e for e in every))) for w in want}

    def score(name, src):                                    # long functions mention everything: a compact match says more
        return (sum(rare[w] for w in want & words(src)) + 2 * sum(rare[w] for w in want & words(name))) / (1 + math.log(max(len(src), 400) / 400))
    routes = re.search(r"\b(endpoint|route|GET|POST|PATCH|DELETE)\b", goal)
    ranked = {f: sorted(((score(n, s), n, s) for n, s in c), key=lambda x: (-x[0], len(x[2]))) for f, c in chunks.items()}
    named = [f for f in files if f in goal]
    code_first = lambda f: sum(x[0] for x in ranked[f][:3]) * (.6 if f.endswith(".md") or "/test" in f else 1)  # noqa: E731
    chosen = (named or sorted((f for f in files if ranked[f]), key=code_first, reverse=True))[:3]
    out = []
    for f in chosen:
        share, by_name = budget // len(chosen), dict(chunks[f])
        head = "\n".join(x[:200] for x in files[f].splitlines() if re.match(r"(import|from) ", x))[:900] if f.endswith(".py") else ""
        names = ", ".join(n for n, _ in chunks[f])[:1200] if f.endswith(".py") else ""
        picked, room = [], share - len(head) - len(names)

        def take(name, src, most):
            nonlocal room
            if name not in [n for n, _ in picked] and len(src) <= min(room, most):
                picked.append((name, src))
                room -= len(src)
                return True
        tables = [t for t in re.findall(r"CREATE TABLE IF NOT EXISTS \w+\s*\(.*?\n?\s*\);?", files[f], re.S) if words(t.split("(")[0]) & want][:2] if f.endswith(".py") else []
        head += "".join("\n# table: " + " ".join(t.split())[:700] for t in tables)
        room -= sum(min(len(t), 700) for t in tables)
        examples = [x for x in ranked[f] if ROUTE.search(x[2]) and len(x[2]) < 1300][:3] if routes else []
        for points, name, src in examples + ranked[f][:12]:
            if points > 0 and take(name, src, 2500):
                for used in dict.fromkeys(re.findall(r"[A-Za-z_]\w*", src)):         # the helpers it relies on: database, login, local time
                    if used in by_name:
                        take(used, by_name[used], 900)
        order = [n for n, _ in chunks[f]]
        picked.sort(key=lambda x: order.index(x[0]))
        out.append(f"=== {f} ===\n" + (f"{head}\n" if head else "") + (f"# everything defined here: {names}\n" if names else "") + "\n\n".join(s for _, s in picked))
    return "\n\n".join(out)
