"""Optional LLM/VLM client. Credentials come from the environment only."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

from dotenv import load_dotenv

load_dotenv()


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


class ModelClient:
    def __init__(self, tracer=None):
        self.tracer = tracer
        self.openai_key = _env("OPENAI_API_KEY")
        self.xai_key = _env("XAI_API_KEY") or _env("GROK_API_KEY")
        self.openai_base = _env("OPENAI_BASE_URL") or "https://api.openai.com/v1"
        self.xai_base = _env("XAI_BASE_URL") or "https://api.x.ai/v1"
        self.text_model = _env("MARKETING_LLM_MODEL") or (
            "grok-4-fast-reasoning" if self.xai_key else "gpt-4o-mini"
        )
        self.vision_model = _env("MARKETING_VLM_MODEL") or (
            "grok-2-vision-latest" if self.xai_key else "gpt-4o-mini"
        )
        if self.xai_key:
            self.provider = "xai"
            self.api_key = self.xai_key
            self.base_url = self.xai_base
        elif self.openai_key:
            self.provider = "openai"
            self.api_key = self.openai_key
            self.base_url = self.openai_base
        else:
            self.provider = None
            self.api_key = None
            self.base_url = None
        self.enabled = self.api_key is not None
        self.vision_enabled = self.enabled
        self.stats = {
            "provider": self.provider,
            "text_model": self.text_model if self.enabled else None,
            "vision_model": self.vision_model if self.vision_enabled else None,
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "errors": 0,
            "fallbacks": 0,
        }
        self.per_model: dict[str, dict[str, int]] = {}

    def missing_credentials_message(self) -> str:
        return (
            "No LLM/VLM credentials found. Set one of: OPENAI_API_KEY "
            "(optional OPENAI_BASE_URL, MARKETING_LLM_MODEL, MARKETING_VLM_MODEL) "
            "or XAI_API_KEY / GROK_API_KEY. The agent will keep using retrieved "
            "evidence, deterministic metrics, budget validation, copy/segment "
            "creative analysis, and structured fallback reasoning."
        )

    def _bump_model(self, model: str, usage: dict[str, Any]) -> None:
        bucket = self.per_model.setdefault(
            model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        )
        prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        total = int(usage.get("total_tokens") or (prompt + completion))
        bucket["calls"] += 1
        bucket["prompt_tokens"] += prompt
        bucket["completion_tokens"] += completion
        bucket["total_tokens"] += total
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += prompt
        self.stats["completion_tokens"] += completion
        self.stats["total_tokens"] += total

    def _post_chat(self, payload: dict[str, Any], timeout: int = 45) -> dict[str, Any] | None:
        if not self.enabled:
            self.stats["fallbacks"] += 1
            if self.tracer:
                self.tracer.fallback("llm_unavailable", self.missing_credentials_message())
            return None
        url = self.base_url.rstrip("/") + "/chat/completions"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        last_error = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                usage = data.get("usage") or {}
                self._bump_model(payload.get("model") or "unknown", usage)
                if self.tracer:
                    self.tracer.model_call(
                        {
                            "provider": self.provider,
                            "model": payload.get("model"),
                            "usage": usage,
                            "attempt": attempt + 1,
                        }
                    )
                return data
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}: {exc.read()[:300]!r}"
                if exc.code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                time.sleep(1.5 * (attempt + 1))
        self.stats["errors"] += 1
        self.stats["fallbacks"] += 1
        if self.tracer:
            self.tracer.error("model_call_failed", last_error)
            self.tracer.fallback("llm_error", last_error)
        return None

    def complete_json(
        self,
        system: str,
        user: str,
        *,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> dict[str, Any] | None:
        payload = {
            "model": model or self.text_model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        data = self._post_chat(payload)
        if not data:
            return None
        try:
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
        except Exception:  # noqa: BLE001
            self.stats["fallbacks"] += 1
            if self.tracer:
                self.tracer.fallback("json_parse_failed", None)
            return None

    def inspect_image(
        self,
        prompt: str,
        image_b64: str,
        mime: str = "image/jpeg",
    ) -> str | None:
        return self.inspect_images(
            prompt,
            [{"label": "image", "image_b64": image_b64, "mime": mime}],
        )

    def inspect_images(self, prompt: str, images: list[dict[str, Any]]) -> str | None:
        if not self.vision_enabled:
            self.stats["fallbacks"] += 1
            if self.tracer:
                self.tracer.fallback("vlm_unavailable", self.missing_credentials_message())
            return None
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for item in images:
            label = str(item.get("label") or "image")
            mime = str(item.get("mime") or "image/jpeg")
            image_b64 = item.get("image_b64")
            if not image_b64:
                continue
            content.append({"type": "text", "text": f"Source frame: {label}"})
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{image_b64}"},
            })
        if len(content) == 1:
            return None
        payload = {
            "model": self.vision_model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "user",
                    "content": content,
                }
            ],
        }
        data = self._post_chat(payload, timeout=60)
        if not data:
            return None
        try:
            return data["choices"][0]["message"]["content"]
        except Exception:  # noqa: BLE001
            return None

    def usage_report(self, n_requests: int) -> dict[str, Any]:
        n_requests = max(int(n_requests), 1)
        cost = self.estimate_cost()
        return {
            "provider": self.provider,
            "enabled": self.enabled,
            "stats": self.stats,
            "per_model": self.per_model,
            "n_requests": n_requests,
            "avg_tokens_per_request": round(self.stats["total_tokens"] / n_requests, 2),
            "estimated_total_cost_usd": cost,
            "estimated_cost_per_request_usd": round(cost / n_requests, 6),
        }

    def estimate_cost(self) -> float:
        """Rough published-list estimates; actual billing may differ."""
        total = 0.0
        rates = {
            "gpt-4o-mini": (0.15, 0.60),
            "gpt-4o": (2.50, 10.00),
            "grok-4-fast-reasoning": (0.20, 0.50),
            "grok-2-vision-latest": (2.00, 10.00),
        }
        for model, bucket in self.per_model.items():
            in_rate, out_rate = rates.get(model, (0.15, 0.60))
            total += bucket["prompt_tokens"] / 1_000_000 * in_rate
            total += bucket["completion_tokens"] / 1_000_000 * out_rate
        return round(total, 6)
