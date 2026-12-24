"""LLM Gateway with OpenRouter + multi-key Gemini rotation, budget guard, and offline deterministic fallback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings

# Approximate per-1M-token USD pricing used only when provider omits exact `usage.cost`
MODEL_RATES_PER_1M: dict[str, tuple[float, float]] = {
    "google/gemini-2.5-flash-lite": (0.10, 0.40),
    "openai/gpt-4o-mini": (0.15, 0.60),
    "gemini-2.5-flash-lite": (0.00, 0.00),  # free tier estimate
    "offline-deterministic": (0.00, 0.00),
}


@dataclass
class LLMResult:
    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    used_live_api: bool


class BudgetExceededError(RuntimeError):
    """Raised when cumulative LLM spend would exceed SIMHOURS_BUDGET_USD."""


class LLMGateway:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.total_cost_usd: float = 0.0
        self.daily_cost_usd: dict[int, float] = {}
        self._gemini_idx = 0

    def reset_day(self, day: int) -> None:
        self.daily_cost_usd.setdefault(day, 0.0)

    def spend_for_day(self, day: int) -> float:
        return self.daily_cost_usd.get(day, 0.0)

    def _record(self, day: int, cost: float) -> None:
        self.total_cost_usd += cost
        self.daily_cost_usd[day] = self.daily_cost_usd.get(day, 0.0) + cost

    def _estimate_cost(self, model: str, pt: int, ct: int) -> float:
        in_rate, out_rate = MODEL_RATES_PER_1M.get(model, (0.15, 0.60))
        return (pt * in_rate + ct * out_rate) / 1_000_000.0

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        preferred_model: str,
        sim_day: int,
        fallback_text: str,
        max_tokens: int = 512,
    ) -> LLMResult:
        if self.total_cost_usd >= self.settings.budget_usd:
            raise BudgetExceededError(
                f"LLM budget exceeded: ${self.total_cost_usd:.4f} >= ${self.settings.budget_usd:.2f}"
            )

        mode = self.settings.llm_mode
        has_live_key = bool(self.settings.openrouter_api_key or self.settings.gemini_keys)
        if mode == "offline" or (mode == "auto" and not has_live_key):
            pt = max(1, (len(system_prompt) + len(user_prompt)) // 4)
            ct = max(1, len(fallback_text) // 4)
            return LLMResult(
                text=fallback_text,
                model="offline-deterministic",
                prompt_tokens=pt,
                completion_tokens=ct,
                cost_usd=0.0,
                used_live_api=False,
            )

        # Try OpenRouter first (with fallback chain)
        if self.settings.openrouter_api_key:
            candidates = [preferred_model, self.settings.openrouter_model, *self.settings.openrouter_fallbacks]
            seen: list[str] = []
            for m in candidates:
                if m and m not in seen:
                    seen.append(m)
            for model in seen:
                try:
                    res = self._call_openrouter(model, system_prompt, user_prompt, max_tokens)
                    self._record(sim_day, res.cost_usd)
                    return res
                except Exception:
                    continue

        # Try direct Gemini key rotation
        if self.settings.gemini_keys:
            for _ in range(len(self.settings.gemini_keys)):
                key = self.settings.gemini_keys[self._gemini_idx % len(self.settings.gemini_keys)]
                self._gemini_idx += 1
                try:
                    res = self._call_gemini(key, self.settings.gemini_model, system_prompt, user_prompt, max_tokens)
                    self._record(sim_day, res.cost_usd)
                    return res
                except Exception:
                    continue

        # Safe fallback so simulations never crash on transient provider outages
        pt = max(1, (len(system_prompt) + len(user_prompt)) // 4)
        ct = max(1, len(fallback_text) // 4)
        return LLMResult(
            text=fallback_text,
            model="offline-deterministic-fallback",
            prompt_tokens=pt,
            completion_tokens=ct,
            cost_usd=0.0,
            used_live_api=False,
        )

    def _call_openrouter(self, model: str, system_prompt: str, user_prompt: str, max_tokens: int) -> LLMResult:
        url = f"{self.settings.openrouter_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.settings.openrouter_api_key}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        text = data["choices"][0]["message"]["content"].strip()
        usage = data.get("usage") or {}
        pt = int(usage.get("prompt_tokens", 0))
        ct = int(usage.get("completion_tokens", 0))
        cost = float(usage.get("cost")) if usage.get("cost") is not None else self._estimate_cost(model, pt, ct)
        return LLMResult(text=text, model=model, prompt_tokens=pt, completion_tokens=ct, cost_usd=cost, used_live_api=True)

    def _call_gemini(self, api_key: str, model: str, system_prompt: str, user_prompt: str, max_tokens: int) -> LLMResult:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.2},
        }
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(url, params={"key": api_key}, json=payload)
            resp.raise_for_status()
            data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        usage = data.get("usageMetadata") or {}
        pt = int(usage.get("promptTokenCount", 0))
        ct = int(usage.get("candidatesTokenCount", 0))
        cost = self._estimate_cost(model, pt, ct)
        return LLMResult(text=text, model=model, prompt_tokens=pt, completion_tokens=ct, cost_usd=cost, used_live_api=True)
