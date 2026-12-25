"""Readable, timestamped, secret-redacted console logger for live Relay & front-door runs."""

from __future__ import annotations

import inspect
import json
from datetime import datetime
from pathlib import Path
from typing import Any

# Simple ANSI colors (readable on dark & light terminals)
_COLORS = {
    "RELAY": "\033[36m",   # cyan
    "DOOR": "\033[34m",    # blue
    "EVENT": "\033[35m",   # magenta
    "WORLD": "\033[33m",   # yellow
    "OK": "\033[32m",      # green
    "DUP": "\033[93m",     # bright yellow
    "ERR": "\033[31m",     # red
    "DIM": "\033[2m",
    "RESET": "\033[0m",
}


def _is_secret_key(key: str) -> bool:
    lk = key.lower()
    if lk in ("prompt_tokens", "completion_tokens", "total_tokens", "idempotency_key"):
        return False
    return any(w in lk for w in ("token", "secret", "api_key", "relay_key", "authorization", "password"))


def redact(obj: Any) -> Any:
    """Recursively mask secret values while keeping token-count metrics readable."""
    if isinstance(obj, dict):
        return {k: ("<REDACTED>" if _is_secret_key(k) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


def log_block(tag: str, title: str, data: Any = None, *, color: str | None = None) -> None:
    """Print a clean timestamped log line with caller file:line function() and optional indented JSON block."""
    ts = datetime.now().strftime("%H:%M:%S")
    c = _COLORS.get(color or tag, "")
    r = _COLORS["RESET"]
    dim = _COLORS["DIM"]
    # Automatically identify the exact caller file:line -> function()
    frame = inspect.currentframe()
    caller = frame.f_back if frame else None
    where = f"{Path(caller.f_code.co_filename).name}:{caller.f_lineno} {caller.f_code.co_name}()" if caller else ""
    del frame, caller
    print(f"{dim}{ts}{r} {c}[{tag:5}]{r} {dim}{where}{r}  {title}", flush=True)
    if data is not None:
        pretty = json.dumps(redact(data), indent=2, ensure_ascii=False)
        indented = "\n".join("         " + line for line in pretty.splitlines())
        print(f"{dim}{indented}{r}", flush=True)


def log_sep() -> None:
    print(f"{_COLORS['DIM']}{'─' * 72}{_COLORS['RESET']}", flush=True)
