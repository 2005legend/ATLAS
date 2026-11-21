"""One process-wide ENG_ROOT for every test module.

The service reads ENG_ROOT and the token at import time, so this file must run before any test
imports `app`. test_app.py reuses the value instead of creating its own root.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_root = Path(os.environ.get("ENG_ROOT") or tempfile.mkdtemp(prefix="eng-m2-tests-"))
_root.mkdir(parents=True, exist_ok=True)
(_root / "token").write_text("eng-test-token\n")
(_root / "artifacts").mkdir(exist_ok=True)
os.environ["ENG_ROOT"] = str(_root)
