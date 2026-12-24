"""Runtime configuration loaded from environment variables (no hard-coded secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
load_dotenv(ROOT_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    root_dir: Path
    registries_dir: Path
    market_dir: Path
    state_dir: Path
    traces_dir: Path
    memory_dir: Path
    evals_dir: Path
    harness_repo_path: Path
    llm_mode: str  # "auto" | "offline" | "live"
    openrouter_api_key: str
    openrouter_url: str
    openrouter_model: str
    openrouter_fallbacks: tuple[str, ...]
    gemini_keys: tuple[str, ...]
    gemini_model: str
    budget_usd: float
    signing_secret: str
    relay_url: str
    relay_key: str
    port: int

    @property
    def checkpoint_db(self) -> Path:
        return self.state_dir / "checkpoints.db"

    @property
    def memory_db(self) -> Path:
        return self.state_dir / "memory.db"

    @property
    def idempotency_db(self) -> Path:
        return self.state_dir / "idempotency.db"

    @property
    def kill_switch_file(self) -> Path:
        return self.state_dir / "kill_switch.json"


def load_settings(root_dir: Path | None = None, state_dir: Path | None = None) -> Settings:
    base = Path(root_dir).resolve() if root_dir else ROOT_DIR
    st = Path(state_dir).resolve() if state_dir else Path(os.getenv("OPERATOR_STATE_DIR", str(base / "data")))
    if not st.is_absolute():
        st = (base / st).resolve()

    harness_raw = os.getenv("HARNESS_REPO_PATH", "../Harness")
    harness_path = Path(harness_raw)
    if not harness_path.is_absolute():
        harness_path = (base / harness_path).resolve()

    gemini_keys: list[str] = []
    if os.getenv("GEMINI_API_KEY"):
        gemini_keys.append(os.environ["GEMINI_API_KEY"].strip())
    for i in range(1, 11):
        val = os.getenv(f"GEMINI_API_KEY_{i}", "").strip()
        if val and val not in gemini_keys:
            gemini_keys.append(val)

    fallbacks = tuple(
        m.strip()
        for m in os.getenv("OPENROUTER_FALLBACK_MODELS", "openai/gpt-4o-mini").split(",")
        if m.strip()
    )

    return Settings(
        root_dir=base,
        registries_dir=base / "registries",
        market_dir=base / "market",
        state_dir=st,
        traces_dir=base / "traces",
        memory_dir=base / "memory",
        evals_dir=base / "evals",
        harness_repo_path=harness_path,
        llm_mode=os.getenv("OPERATOR_LLM_MODE", "offline").strip().lower(),
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
        openrouter_url=os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1").rstrip("/"),
        openrouter_model=os.getenv("OPENROUTER_MODEL", "google/gemini-2.5-flash-lite").strip(),
        openrouter_fallbacks=fallbacks,
        gemini_keys=tuple(gemini_keys),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite").strip(),
        budget_usd=float(os.getenv("SIMHOURS_BUDGET_USD", "2.00")),
        signing_secret=os.getenv("SIMHOURS_SIGNING_SECRET", "").strip(),
        relay_url=os.getenv("RELAY_URL", "https://simhours.10academy.org/api/mcp/relay").rstrip("/"),
        relay_key=os.getenv("RELAY_KEY", "").strip(),
        port=int(os.getenv("PORT", "8788")),
    )
