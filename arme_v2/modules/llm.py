"""Provider-agnostic LLM adapter for the Crew Strategist.

Uses httpx only (no extra SDKs). Supports Gemini Interactions API, OpenAI-compatible
chat completions (openai / xai / openrouter, plus Gemini when ARME_LLM_BASE_URL
contains ``/openai/``), and Anthropic Messages.

The Governance daily spend cap is checked *before* any HTTP request. When the cap
is reached, or a provider call fails, methods return ``None`` so the Strategist
can fall back to deterministic templates.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

import httpx

from ..config import Settings
from ..governance import GovernanceGate
from ..logging_utils import get_logger
from .crew import ALLOWED_TAGS, BANNED_PHRASES, FTC_DISCLOSURE_TEXT, GUIDE_CSS

log = get_logger("arme_v2.llm")

MIN_SPEND_USD = 0.0001
DEFAULT_GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
DEFAULT_BASE_URLS = {
    "gemini": DEFAULT_GEMINI_INTERACTIONS_URL,
    "openai": "https://api.openai.com/v1",
    "xai": "https://api.x.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "anthropic": "https://api.anthropic.com",
}

# Conservative USD per 1M tokens (input, output) used only for ledger estimates.
_TOKEN_RATES_USD_PER_MILLION: dict[str, tuple[float, float]] = {
    "gemini": (0.10, 0.40),
    "openai": (0.15, 0.60),
    "xai": (0.30, 0.50),
    "openrouter": (0.15, 0.60),
    "anthropic": (1.00, 5.00),
}

_FENCE_RE = re.compile(r"^```(?:html|HTML|xml)?\s*\n?(.*?)\n?```\s*$", re.DOTALL)


def strip_markdown_fences(text: str) -> str:
    """Remove wrapping markdown code fences from model HTML output."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    match = _FENCE_RE.match(cleaned)
    if match:
        return match.group(1).strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return cleaned


def estimate_spend_usd(provider: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = _TOKEN_RATES_USD_PER_MILLION.get(provider, (0.50, 1.50))
    cost = (max(0, int(input_tokens)) * in_rate + max(0, int(output_tokens)) * out_rate) / 1_000_000
    return max(MIN_SPEND_USD, round(cost, 6))


def _default_transport() -> httpx.BaseTransport | None:
    """None lets httpx use its real network transport (tests monkeypatch this)."""
    return None


def _join_url(base: str, suffix: str) -> str:
    cleaned = (base or "").rstrip("/")
    tail = suffix.lstrip("/")
    if cleaned.endswith("/" + tail) or cleaned.endswith(tail):
        return cleaned
    return f"{cleaned}/{tail}"


def _text_from_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("text"):
                    parts.append(str(item["text"]))
                elif item.get("type") == "text" and item.get("content"):
                    parts.append(str(item["content"]))
        return "".join(parts)
    if isinstance(content, dict) and content.get("text"):
        return str(content["text"])
    return ""


class LLMClient:
    def __init__(self, settings: Settings, governance: GovernanceGate) -> None:
        self.settings = settings
        self.governance = governance

    @property
    def provider(self) -> str:
        return self.settings.resolved_llm_provider

    @property
    def model(self) -> str:
        return self.settings.resolved_llm_model

    @property
    def configured(self) -> bool:
        return self.settings.llm_configured

    def _redact(self, value: Any) -> str:
        text = str(value)
        key = self.settings.llm_api_key
        if key:
            text = text.replace(key, "[REDACTED]")
        return text

    def _spend_cap_reached(self) -> bool:
        return self.governance.daily_spend_usd() >= float(self.settings.daily_spend_cap_usd)

    def _uses_gemini_openai_compat(self) -> bool:
        return self.provider == "gemini" and "/openai/" in (self.settings.llm_base_url or "")

    def _request_url(self) -> str:
        override = (self.settings.llm_base_url or "").strip()
        if self.provider == "gemini" and not self._uses_gemini_openai_compat():
            return override or DEFAULT_GEMINI_INTERACTIONS_URL
        if self.provider == "anthropic":
            base = override or DEFAULT_BASE_URLS["anthropic"]
            if base.rstrip("/").endswith("/messages"):
                return base.rstrip("/")
            if base.rstrip("/").endswith("/v1"):
                return _join_url(base, "messages")
            return _join_url(base, "v1/messages")
        if self._uses_gemini_openai_compat():
            return _join_url(override, "chat/completions")
        base = override or DEFAULT_BASE_URLS.get(self.provider, DEFAULT_BASE_URLS["openai"])
        return _join_url(base, "chat/completions")

    def _headers(self) -> dict[str, str]:
        key = self.settings.llm_api_key
        if self.provider == "gemini" and not self._uses_gemini_openai_compat():
            return {"x-goog-api-key": key, "Content-Type": "application/json"}
        if self.provider == "anthropic":
            return {
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        combined = f"{system_prompt.strip()}\n\n{user_prompt.strip()}".strip()
        if self.provider == "gemini" and not self._uses_gemini_openai_compat():
            return {"model": self.model, "input": combined}
        if self.provider == "anthropic":
            return {
                "model": self.model,
                "max_tokens": 4096,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }
        return {
            "model": self.model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

    def _parse_response(self, data: dict[str, Any]) -> tuple[str, int, int]:
        if self.provider == "gemini" and not self._uses_gemini_openai_compat():
            chunks: list[str] = []
            for step in data.get("steps") or []:
                if isinstance(step, dict) and step.get("type") == "model_output":
                    chunks.append(_text_from_content(step.get("content")))
                    if not chunks[-1] and step.get("text"):
                        chunks[-1] = str(step["text"])
            usage = data.get("usage") or {}
            return (
                "".join(chunks).strip(),
                int(usage.get("total_input_tokens") or 0),
                int(usage.get("total_output_tokens") or 0),
            )
        if self.provider == "anthropic":
            text = _text_from_content(data.get("content"))
            usage = data.get("usage") or {}
            return (
                text.strip(),
                int(usage.get("input_tokens") or 0),
                int(usage.get("output_tokens") or 0),
            )
        choices = data.get("choices") or []
        message = choices[0].get("message", {}) if choices else {}
        text = _text_from_content(message.get("content"))
        usage = data.get("usage") or {}
        return (
            text.strip(),
            int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
            int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
        )

    def complete(self, system_prompt: str, user_prompt: str, purpose: str = "strategist generation") -> str | None:
        """Call the configured provider. Returns None on cap, missing key, or error."""
        text = self._request_text(system_prompt, user_prompt, purpose)
        if text is None:
            return None
        cleaned = strip_markdown_fences(text)
        return cleaned or None

    def complete_text(self, system_prompt: str, user_prompt: str, purpose: str = "completion") -> str | None:
        """Call the provider and return raw text (JSON or prose) without requiring HTML."""
        text = self._request_text(system_prompt, user_prompt, purpose)
        if text is None:
            return None
        cleaned = strip_markdown_fences(text)
        return cleaned or None

    def _request_text(self, system_prompt: str, user_prompt: str, purpose: str) -> str | None:
        if not self.configured:
            return None
        if self._spend_cap_reached():
            log.warning(
                "Daily spend cap reached; skipping LLM call",
                extra={"extra_fields": {"provider": self.provider, "model": self.model}},
            )
            return None

        url = self._request_url()
        timeout = float(self.settings.llm_timeout_seconds or 45)
        response = None
        try:
            transport = _default_transport()
            if transport is not None:
                with httpx.Client(timeout=timeout, transport=transport) as client:
                    response = client.post(
                        url,
                        headers=self._headers(),
                        json=self._payload(system_prompt, user_prompt),
                    )
            else:
                response = httpx.post(
                    url,
                    headers=self._headers(),
                    json=self._payload(system_prompt, user_prompt),
                    timeout=timeout,
                )
        except Exception as exc:
            log.warning(
                "LLM request failed",
                extra={"extra_fields": {"provider": self.provider, "error": self._redact(exc)}},
            )
            return None

        try:
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("LLM response was not a JSON object")
            text, input_tokens, output_tokens = self._parse_response(data)
        except Exception as exc:
            body_preview = ""
            try:
                body_preview = self._redact(getattr(response, "text", "")[:300])
            except Exception:
                body_preview = ""
            log.warning(
                "LLM response could not be used",
                extra={
                    "extra_fields": {
                        "provider": self.provider,
                        "error": self._redact(exc),
                        "body": body_preview,
                    }
                },
            )
            # A completed HTTP call still consumed provider capacity.
            self._record_spend(0, 0, purpose)
            return None

        self._record_spend(input_tokens, output_tokens, purpose)
        return text

    def _record_spend(self, input_tokens: int, output_tokens: int, purpose: str = "strategist generation") -> None:
        amount = estimate_spend_usd(self.provider, input_tokens, output_tokens)
        self.governance.record_spend(
            "llm",
            f"{self.provider}:{self.model} {purpose}",
            amount,
        )

    def generate_guide_html(self, trade: str, context: dict[str, Any]) -> str | None:
        title = str(context.get("title") or f"Software comparison for {trade}")
        profile = context.get("profile") or {}
        programs = context.get("programs") or []
        program_lines = []
        slugs = []
        for item in programs:
            prog = item.get("program") or {}
            slug = str(item.get("slug") or "")
            if slug:
                slugs.append(slug)
            program_lines.append(
                {
                    "name": prog.get("name") or item.get("label") or slug,
                    "slug": slug,
                    "go_path": f"/go/{slug}" if slug else "",
                    "category": prog.get("category") or "",
                    "target_trade": prog.get("target_trade") or "",
                }
            )

        allowed = ", ".join(sorted(ALLOWED_TAGS))
        banned = ", ".join(BANNED_PHRASES)
        system_prompt = (
            "You write honest small-business software comparison and buying guides as clean, safe HTML.\n"
            "Output ONLY a complete HTML document. Do not wrap it in markdown. Do not add commentary.\n"
            "Requirements:\n"
            f"- Include this exact FTC affiliate disclosure banner near the top of <body>: "
            f'<div class="disclosure" data-affiliate-disclosure="true">{FTC_DISCLOSURE_TEXT}</div>\n'
            "- Include a comparison table with columns Software, Good fit for, Pros, Cons, and Link.\n"
            "- Every product CTA must use the exact internal path /go/{slug} listed in the user message. "
            "Never invent slugs, never use vendor homepages, never use external affiliate URLs.\n"
            f"- Use only these HTML tags: {allowed}.\n"
            "- No <script>, no inline event handlers, no javascript: URLs, no iframes.\n"
            "- No hype, no urgency tricks, no income or earnings claims, no guaranteed results.\n"
            f"- Never use these phrases: {banned}.\n"
            "- Do not invent prices, star ratings, customer counts, or commission amounts.\n"
            "- Keep the tone practical and specific to the trade.\n"
            f"- You may reuse this CSS inside a <style> tag:\n{GUIDE_CSS}"
        )
        user_prompt = (
            f"Trade key: {trade}\n"
            f"Guide title: {title}\n"
            f"Audience: {profile.get('label', trade)}\n"
            f"Buying criteria: {json.dumps(profile.get('criteria') or [])}\n"
            f"Required /go/ slugs (use each at least once): {json.dumps(slugs)}\n"
            f"Programs JSON: {json.dumps(program_lines)}\n"
            "Write the full HTML guide now."
        )
        return self.complete(system_prompt, user_prompt)

    def generate_copy(self, kind: str, context: dict[str, Any]) -> str | None:
        profile = context.get("profile") or {}
        banned = ", ".join(BANNED_PHRASES)
        system_prompt = (
            "You write short, honest marketing copy for local service businesses.\n"
            "Return plain text only. No markdown, no HTML, no hype, no income claims.\n"
            f"Never use these phrases: {banned}.\n"
            "Do not invent prices, ratings, or guaranteed results."
        )
        user_prompt = (
            f"Kind: {kind}\n"
            f"Business: {context.get('business_name')}\n"
            f"Location: {context.get('location')}\n"
            f"Trade: {context.get('trade')} ({profile.get('label', '')})\n"
            f"Offer: {context.get('offer') or ''}\n"
            "If kind is outreach, include the word draft so it stays review-only.\n"
            "Write one or two sentences."
        )
        return self.complete(system_prompt, user_prompt)

    def generate_shorts_script(self, context: dict[str, Any]) -> dict[str, Any] | None:
        source = context.get("source") or {}
        banned = ", ".join(BANNED_PHRASES)
        system_prompt = (
            "You write short-form video scripts for honest product comparisons.\n"
            "Return JSON only with keys script, storyboard, captions, cta_overlay.\n"
            "storyboard is a list of {scene, seconds, caption, visual}.\n"
            "Include an FTC affiliate disclosure and the exact tracked URL from the user message.\n"
            "No hype, no income claims, no urgency tricks.\n"
            f"Never use these phrases: {banned}."
        )
        user_prompt = (
            f"Title: {source.get('title')}\n"
            f"Summary: {source.get('summary')}\n"
            f"Tracked URL: {context.get('utm_url')}\n"
            f"Affiliate slug: {context.get('affiliate_slug')}\n"
            "Write the JSON now."
        )
        raw = self.complete(system_prompt, user_prompt)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict) or not parsed.get("script"):
            return None
        return parsed

    def make_shorts_hook(self) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
        def _hook(context: dict[str, Any]) -> dict[str, Any] | None:
            try:
                return self.generate_shorts_script(context)
            except Exception as exc:
                log.warning(
                    "Shorts LLM hook failed",
                    extra={"extra_fields": {"error": self._redact(exc)}},
                )
                return None

        return _hook

    def make_copywriter_hook(self) -> Callable[[str, dict[str, Any]], str | None]:
        def _hook(kind: str, context: dict[str, Any]) -> str | None:
            try:
                return self.generate_copy(kind, context)
            except Exception as exc:
                log.warning(
                    "Copywriter LLM hook failed",
                    extra={"extra_fields": {"error": self._redact(exc)}},
                )
                return None

        return _hook

    def make_strategist_hook(self) -> Callable[[str, dict[str, Any]], str | None]:
        """Return a CrewService-compatible hook: (trade, context) -> html | None."""

        def _hook(trade: str, context: dict[str, Any]) -> str | None:
            try:
                return self.generate_guide_html(trade, context)
            except Exception as exc:
                log.warning(
                    "Strategist LLM hook failed",
                    extra={"extra_fields": {"error": self._redact(exc)}},
                )
                return None

        return _hook
