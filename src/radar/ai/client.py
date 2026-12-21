"""Optional DeepSeek OpenAI-compatible client with budget guard and translation cache."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import httpx

from radar.core.db import Database
from radar.core.timeutil import format_utc, now_utc

from .config import AiConfig

BATCH_SIZE = 40
TRANSLATION_SYSTEM_PROMPT = (
    "You are a precise technical translator. Translate each input text into Russian. "
    "Preserve product names, vendor names, version numbers, CLI commands, code tokens, "
    "URLs and standard abbreviations exactly as written. Do not add, remove or explain "
    "facts; keep the translation concise and natural. Return ONLY a JSON object with the "
    'same ids: {"translations": {"1": "..."}}.'
)


@dataclass(frozen=True, slots=True)
class TranslationOutcome:
    translations: dict[str, str]
    cached_count: int
    translated_count: int
    skipped_reason: str | None = None
    error: str | None = None


def _cache_key(model: str, target_lang: str, text: str) -> str:
    digest = hashlib.sha256(f"{model}|{target_lang}|{text}".encode()).hexdigest()
    return digest


def _extract_json_object(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    parsed: object = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("model response is not a JSON object")
    return parsed


def _parse_translations(content: str, expected_ids: set[str]) -> dict[str, str]:
    parsed = _extract_json_object(content)
    result: dict[str, str] = {}
    translations = parsed.get("translations")
    if isinstance(translations, dict):
        for key, value in translations.items():
            if str(key) in expected_ids and isinstance(value, str) and value.strip():
                result[str(key)] = value.strip()
        return result
    items = parsed.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id", ""))
            value = item.get("text") or item.get("title") or item.get("translation")
            if item_id in expected_ids and isinstance(value, str) and value.strip():
                result[item_id] = value.strip()
        return result
    raise ValueError("model response has no translations mapping")


class AiClient:
    """Thin async client for chat/completions; intentionally isolated from core."""

    def __init__(
        self,
        config: AiConfig,
        db: Database,
        *,
        module: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._db = db
        self._module = module
        self._transport = transport

    def _now(self, now: datetime | None) -> datetime:
        return now if now is not None else now_utc()

    def _month_start(self, now: datetime) -> str:
        utc_now = now.astimezone(UTC)
        start = utc_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return format_utc(start)

    def _day_start(self, now: datetime) -> str:
        utc_now = now.astimezone(UTC)
        start = utc_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return format_utc(start)

    def _spent(self, now: datetime) -> tuple[float, float]:
        try:
            with self._db.read() as conn:
                month_row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM mod_ai_calls "
                    "WHERE created_at >= ?",
                    (self._month_start(now),),
                ).fetchone()
                day_row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM mod_ai_calls "
                    "WHERE created_at >= ?",
                    (self._day_start(now),),
                ).fetchone()
        except sqlite3.Error as exc:
            raise RuntimeError(f"AI storage is not ready: {exc}") from exc
        return (
            float(month_row["total"]) if month_row is not None else 0.0,
            float(day_row["total"]) if day_row is not None else 0.0,
        )

    def _record_call(
        self,
        *,
        operation: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        ok: bool,
        error: str | None,
        now: datetime,
    ) -> None:
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO mod_ai_calls ("
                "module, operation, model, prompt_tokens, completion_tokens, cost_usd, ok, "
                "error, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self._module,
                    operation,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    round(cost_usd, 8),
                    1 if ok else 0,
                    error[:500] if error else None,
                    format_utc(now),
                ),
            )

    def _load_cache(
        self,
        keys: Sequence[str],
        *,
        model: str,
        target_lang: str,
    ) -> dict[str, str]:
        if not keys:
            return {}
        found: dict[str, str] = {}
        with self._db.read() as conn:
            for index in range(0, len(keys), 90):
                chunk = list(keys[index : index + 90])
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT cache_key, translated_text FROM mod_ai_translations "
                    f"WHERE cache_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    found[str(row["cache_key"])] = str(row["translated_text"])
        return found

    def _save_cache(
        self,
        entries: Sequence[tuple[str, str, str]],
        *,
        model: str,
        target_lang: str,
        now: datetime,
    ) -> None:
        with self._db.write() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO mod_ai_translations ("
                "cache_key, model, target_lang, source_text, translated_text, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (key, model, target_lang, source, translated, format_utc(now))
                    for key, source, translated in entries
                ],
            )

    async def _chat(
        self,
        *,
        model: str,
        system_prompt: str,
        user_content: str,
        api_key: str,
        session_id: str,
    ) -> tuple[str | None, int, int, str | None]:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0,
            "max_tokens": self._config.max_output_tokens,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": self._config.user_agent,
        }
        if self._config.session_header:
            headers[self._config.session_header] = session_id
        try:
            async with httpx.AsyncClient(
                timeout=self._config.timeout_seconds,
                transport=self._transport,
            ) as client:
                response = await client.post(
                    f"{self._config.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.HTTPError as exc:
            return None, 0, 0, f"HTTP error: {exc}"
        if response.status_code != 200:
            body = response.text[:300].replace("\n", " ")
            return None, 0, 0, f"HTTP {response.status_code}: {body}"
        try:
            parsed: object = response.json()
        except ValueError as exc:
            return None, 0, 0, f"invalid JSON response: {exc}"
        if not isinstance(parsed, dict):
            return None, 0, 0, "response is not a JSON object"
        usage = parsed.get("usage")
        prompt_tokens = 0
        completion_tokens = 0
        if isinstance(usage, dict):
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
        choices = parsed.get("choices")
        if not isinstance(choices, list) or not choices:
            return None, prompt_tokens, completion_tokens, "response has no choices"
        first = choices[0]
        if not isinstance(first, dict):
            return None, prompt_tokens, completion_tokens, "invalid choice"
        message = first.get("message")
        if not isinstance(message, dict):
            return None, prompt_tokens, completion_tokens, "choice has no message"
        content = message.get("content")
        if not isinstance(content, str):
            return None, prompt_tokens, completion_tokens, "choice has no text content"
        return content, prompt_tokens, completion_tokens, None

    def _cost(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> float:
        mode: Literal["fast", "strong"] = "strong" if model == self._config.strong_model else "fast"
        input_price, output_price = self._config.prices_for(mode)
        return (prompt_tokens * input_price + completion_tokens * output_price) / 1_000_000.0

    async def translate_texts(
        self,
        texts: Sequence[str],
        *,
        target_lang: str = "ru",
        operation: str = "translate",
        now: datetime | None = None,
    ) -> TranslationOutcome:
        now_dt = self._now(now)
        unique_inputs = [text for text in dict.fromkeys(texts) if text.strip()]
        if not unique_inputs:
            return TranslationOutcome({}, 0, 0)
        if not self._config.enabled:
            return TranslationOutcome({}, 0, 0, skipped_reason="disabled")
        api_key = self._config.api_key()
        if not api_key:
            return TranslationOutcome({}, 0, 0, skipped_reason="no_api_key")

        model = self._config.model_for("fast")
        try:
            month_spent, day_spent = self._spent(now_dt)
        except RuntimeError as exc:
            return TranslationOutcome({}, 0, 0, skipped_reason="storage_error", error=str(exc))
        if (
            month_spent >= self._config.monthly_budget_usd
            or day_spent >= self._config.daily_budget_usd
        ):
            return TranslationOutcome({}, 0, 0, skipped_reason="budget_exceeded")

        keys = {text: _cache_key(model, target_lang, text) for text in unique_inputs}
        try:
            cached = self._load_cache(
                list(keys.values()),
                model=model,
                target_lang=target_lang,
            )
        except sqlite3.Error as exc:
            return TranslationOutcome({}, 0, 0, skipped_reason="storage_error", error=str(exc))
        translations: dict[str, str] = {}
        cached_count = 0
        missing: list[str] = []
        for text in unique_inputs:
            hit = cached.get(keys[text])
            if hit is not None:
                translations[text] = hit
                cached_count += 1
            else:
                missing.append(text)
        if not missing:
            return TranslationOutcome(translations, cached_count, 0)

        translated_count = 0
        error: str | None = None
        skipped_reason: str | None = None
        session_id = f"radar-{self._module}-{uuid.uuid4().hex}"
        for chunk_index in range(0, len(missing), BATCH_SIZE):
            try:
                current_month, current_day = self._spent(now_dt)
            except RuntimeError as exc:
                error = str(exc)
                skipped_reason = "storage_error"
                break
            if (
                current_month >= self._config.monthly_budget_usd
                or current_day >= self._config.daily_budget_usd
            ):
                skipped_reason = "budget_exceeded"
                break
            chunk = missing[chunk_index : chunk_index + BATCH_SIZE]
            items = [{"id": str(index), "text": text} for index, text in enumerate(chunk)]
            user_content = json.dumps(
                {"target_language": target_lang, "items": items},
                ensure_ascii=False,
            )
            content, prompt_tokens, completion_tokens, call_error = await self._chat(
                model=model,
                system_prompt=TRANSLATION_SYSTEM_PROMPT,
                user_content=user_content,
                api_key=api_key,
                session_id=session_id,
            )
            cost = self._cost(model, prompt_tokens, completion_tokens)
            try:
                self._record_call(
                    operation=operation,
                    model=model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost,
                    ok=call_error is None,
                    error=call_error,
                    now=now_dt,
                )
            except sqlite3.Error as exc:
                error = f"cannot record AI call: {exc}"
                break
            if call_error is not None or content is None:
                error = call_error or "empty model response"
                break
            try:
                parsed = _parse_translations(content, {item["id"] for item in items})
            except (ValueError, json.JSONDecodeError) as exc:
                error = f"invalid translation JSON: {exc}"
                break
            cache_entries: list[tuple[str, str, str]] = []
            for index, source in enumerate(chunk):
                translated = parsed.get(str(index))
                if translated is None:
                    continue
                translations[source] = translated
                translated_count += 1
                cache_entries.append((keys[source], source, translated))
            if cache_entries:
                try:
                    self._save_cache(
                        cache_entries,
                        model=model,
                        target_lang=target_lang,
                        now=now_dt,
                    )
                except sqlite3.Error as exc:
                    error = f"cannot cache translations: {exc}"
        return TranslationOutcome(
            translations=translations,
            cached_count=cached_count,
            translated_count=translated_count,
            skipped_reason=skipped_reason,
            error=error,
        )
