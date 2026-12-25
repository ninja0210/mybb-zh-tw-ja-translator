# -*- coding: utf-8 -*-
"""
Gemini REST API client for batched translation with:
- Configurable target language prompt & glossary (from targets/*.json)
- Explicit fallback model list (`GEMINI_FALLBACK_MODELS`)
- HTTP 503 / 5xx: retry current model up to `max_503_retries_per_model`, then switch to next fallback model
- HTTP 429 RPD (daily quota): mark current model exhausted for this run and immediately switch to next fallback model;
  stop safely only when all candidate models are exhausted
- HTTP 429 RPM/TPM (per-minute limit): wait and retry in place on current model without switching
- Localized status messages via `UILocalizer`
"""

from __future__ import annotations

import json
import re
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import requests


API_BASE = "https://generativelanguage.googleapis.com/v1beta"


class GeminiError(Exception):
    pass


class DailyQuotaExceededError(GeminiError):
    pass


class AuthConfigError(GeminiError):
    pass


def _build_system_instruction(
    base_instruction: str,
    glossary_header: str,
    terms: Dict[str, str],
) -> str:
    parts = [base_instruction.strip()]
    if terms:
        glossary_lines = "\n".join(f"- {k} -> {v}" for k, v in terms.items())
        header = glossary_header.strip() or "Glossary:"
        parts.append(f"\n{header}\n{glossary_lines}")
    return "\n".join(parts)


def _extract_json_array(text: str) -> List[Dict]:
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    data = json.loads(s)
    if not isinstance(data, list):
        raise ValueError("Gemini output is not a JSON list")
    return data


def _is_daily_quota_error(resp_text: str) -> bool:
    """
    Accurately distinguish daily quota exhaustion (RPD) from per-minute limits (RPM/TPM).
    Inspects structured Google RPC QuotaFailure details first, then falls back to text matching.
    """
    try:
        payload = json.loads(resp_text)
        err = payload.get("error", {})
        details = err.get("details", [])
        saw_minute = False
        saw_day = False
        for d in details:
            if not isinstance(d, dict):
                continue
            for v in d.get("violations", []):
                if not isinstance(v, dict):
                    continue
                qid = str(v.get("quotaId", "")).lower()
                qmetric = str(v.get("quotaMetric", "")).lower()
                qval = str(v.get("quotaValue", ""))
                combined = f"{qid} {qmetric}"
                if any(tok in combined for tok in ("perday", "per_day", "per day", "daily", "rpd")):
                    saw_day = True
                if qval == "0":
                    saw_day = True
                if any(tok in combined for tok in ("perminute", "per_minute", "per minute", "rpm", "tpm")):
                    saw_minute = True
        if saw_day:
            return True
        if saw_minute:
            return False
    except Exception:
        pass

    low = resp_text.lower()
    if any(m in low for m in ("perminute", "per minute", "requestsperminute", "tokensperminute", "rpm", "tpm")):
        if not any(m in low for m in ("perday", "per day", "requestsperday", "daily", "rpd")):
            return False
    return any(m in low for m in ("perday", "per day", "daily", "requestsperday", "rpd", "limit: 0"))


def _parse_retry_delay(resp_text: str, default_wait: float) -> float:
    m = re.search(r"retry\s+(?:in|after)\s+([0-9.]+)\s*s", resp_text, flags=re.IGNORECASE)
    if m:
        try:
            return max(2.0, min(float(m.group(1)) + 1.5, 180.0))
        except ValueError:
            pass
    m2 = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', resp_text)
    if m2:
        try:
            return max(2.0, min(float(m2.group(1)) + 1.5, 180.0))
        except ValueError:
            pass
    return default_wait


def parse_model_list(raw: str) -> List[str]:
    if not raw:
        return []
    items: List[str] = []
    seen: Set[str] = set()
    for part in raw.split(","):
        m = part.strip()
        if m and m not in seen:
            items.append(m)
            seen.add(m)
    return items


class GeminiTranslator:
    def __init__(
        self,
        api_key: str,
        model: str = "auto",
        fallback_models: Optional[List[str]] = None,
        system_instruction: str = "",
        user_prompt_prefix: str = "",
        glossary_header: str = "",
        terms: Optional[Dict[str, str]] = None,
        request_interval_sec: float = 4.5,
        max_retries: int = 6,
        max_503_retries_per_model: int = 2,
        log_fn: Optional[Callable[[str, dict], None]] = None,
    ) -> None:
        self.api_key = api_key.strip()
        if not self.api_key:
            raise AuthConfigError(
                "尚未設定 GEMINI_API_KEY！請先開啟 D:\\000\\MyBB\\python\\.env 填入你的 Gemini API Key。"
            )
        self.configured_model = (model or "auto").strip()
        self.configured_fallbacks = list(fallback_models or [])
        self.model = ""
        self.model_chain: List[str] = []
        self.exhausted_models: Set[str] = set()
        self.last_used_model = ""

        self.system_instruction = _build_system_instruction(
            system_instruction,
            glossary_header,
            terms or {},
        )
        self.user_prompt_prefix = user_prompt_prefix or (
            "Translate each text field in the JSON array (preserving all [[Pk]] tokens verbatim) "
            "and return ONLY the JSON array with matching ids:\n"
        )
        self.request_interval_sec = max(0.0, float(request_interval_sec))
        self.max_retries = max(1, int(max_retries))
        self.max_503_retries_per_model = max(0, int(max_503_retries_per_model))
        self._log_fn = log_fn
        self._last_call_ts = 0.0
        self._use_response_schema = True
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            }
        )

    def _emit(self, key: str, **kwargs) -> None:
        if self._log_fn:
            self._log_fn(key, kwargs)
        else:
            print(f"[{key}] {kwargs}")

    def list_generate_models(self) -> List[str]:
        url = f"{API_BASE}/models"
        resp = self.session.get(url, timeout=30)
        if resp.status_code in (401, 403):
            raise AuthConfigError(f"Gemini API Key verification failed ({resp.status_code}): {resp.text[:300]}")
        if resp.status_code != 200:
            raise GeminiError(f"Failed to list models ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        models = []
        for m in data.get("models", []):
            methods = m.get("supportedGenerationMethods", [])
            name = m.get("name", "")
            if name.startswith("models/"):
                name = name[len("models/") :]
            if "generateContent" in methods and "gemini" in name.lower():
                low = name.lower()
                if any(bad in low for bad in ("image", "tts", "audio", "embedding", "live", "veo", "imagen", "robotics")):
                    continue
                models.append(name)
        return models

    def _init_model_chain(self) -> None:
        if self.model_chain:
            return
        if self.configured_model.lower() == "auto":
            primary = self._auto_pick_model()
        else:
            primary = self.configured_model

        chain = [primary]
        for fb in self.configured_fallbacks:
            fb_clean = fb.strip()
            if fb_clean and fb_clean not in chain:
                chain.append(fb_clean)
        self.model_chain = chain
        self.model = chain[0]

    def _auto_pick_model(self) -> str:
        available = self.list_generate_models()
        if not available:
            raise GeminiError("No Gemini models supporting generateContent are available for this API key.")

        def _score(name: str) -> Tuple[int, int, int, float]:
            low = name.lower()
            is_flash = 1 if "flash" in low else 0
            is_lite = -1 if "lite" in low else 0
            is_stable = 0 if any(x in low for x in ("preview", "exp", "latest")) else 1
            vm = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
            ver = float(vm.group(1)) if vm else 0.0
            return (is_flash, is_lite, is_stable, ver)

        ranked = sorted(available, key=_score, reverse=True)
        return ranked[0]

    def resolve_model(self) -> str:
        self._init_model_chain()
        return self.model

    def get_model_chain(self) -> List[str]:
        self._init_model_chain()
        return list(self.model_chain)

    def _pick_next_model(self, excluded: Set[str]) -> Optional[str]:
        self._init_model_chain()
        # Start scanning after current model, then wrap around
        try:
            cur_idx = self.model_chain.index(self.model)
        except ValueError:
            cur_idx = -1
        n = len(self.model_chain)
        for offset in range(1, n + 1):
            cand = self.model_chain[(cur_idx + offset) % n]
            if cand not in excluded:
                return cand
        return None

    def _respect_interval(self) -> None:
        if self.request_interval_sec <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < self.request_interval_sec:
            time.sleep(self.request_interval_sec - elapsed)

    def _call_generate(self, items: List[Tuple[int, str]]) -> Dict[int, str]:
        self._init_model_chain()
        if self.model in self.exhausted_models:
            nxt = self._pick_next_model(self.exhausted_models)
            if not nxt:
                raise DailyQuotaExceededError(
                    f"All candidate models exhausted (429 RPD): {', '.join(self.model_chain)}"
                )
            self.model = nxt

        payload_items = [{"id": idx, "text": txt} for idx, txt in items]
        user_prompt = self.user_prompt_prefix + json.dumps(payload_items, ensure_ascii=False)

        gen_config: Dict = {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        }
        if self._use_response_schema:
            gen_config["responseSchema"] = {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "id": {"type": "INTEGER"},
                        "text": {"type": "STRING"},
                    },
                    "required": ["id", "text"],
                },
            }

        body = {
            "system_instruction": {"parts": [{"text": self.system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_config,
        }

        tried_server_err_models: Set[str] = set()
        server_attempts = 0
        rpm_attempts = 0
        net_attempts = 0
        backoff = 15.0

        while True:
            current_model = self.model
            url = f"{API_BASE}/models/{current_model}:generateContent"

            self._respect_interval()
            self._last_call_ts = time.monotonic()
            try:
                resp = self.session.post(url, json=body, timeout=120)
            except requests.RequestException as exc:
                net_attempts += 1
                if net_attempts >= self.max_retries:
                    raise GeminiError(f"Network error ({current_model}): {exc}") from exc
                wait = min(backoff, 60.0)
                self._emit(
                    "msg_net_retry",
                    err=str(exc),
                    wait=wait,
                    attempt=net_attempts,
                    max_retries=self.max_retries,
                )
                time.sleep(wait)
                backoff = min(backoff * 2, 120.0)
                continue

            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    raise GeminiError(f"Gemini returned no candidates: {json.dumps(data, ensure_ascii=False)[:300]}")
                parts = candidates[0].get("content", {}).get("parts", [])
                raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                arr = _extract_json_array(raw_text)
                out: Dict[int, str] = {}
                for obj in arr:
                    if isinstance(obj, dict) and "id" in obj and "text" in obj:
                        out[int(obj["id"])] = str(obj["text"])
                self.last_used_model = current_model
                return out

            resp_text = resp.text or ""
            if resp.status_code in (401, 403):
                raise AuthConfigError(f"Gemini API Key invalid or unauthorized ({resp.status_code}): {resp_text[:300]}")

            if (
                resp.status_code == 400
                and self._use_response_schema
                and "response" in resp_text.lower()
                and "schema" in resp_text.lower()
            ):
                self._use_response_schema = False
                body["generationConfig"].pop("responseSchema", None)
                continue

            if resp.status_code == 404:
                raise GeminiError(
                    f"Model '{current_model}' not found (404). Check GEMINI_MODEL / GEMINI_FALLBACK_MODELS in .env."
                )

            if resp.status_code == 429:
                if _is_daily_quota_error(resp_text):
                    self.exhausted_models.add(current_model)
                    nxt = self._pick_next_model(self.exhausted_models)
                    if nxt:
                        self._emit(
                            "msg_429_rpd_exhausted",
                            model=current_model,
                            new_model=nxt,
                        )
                        self.model = nxt
                        server_attempts = 0
                        rpm_attempts = 0
                        backoff = 15.0
                        continue
                    raise DailyQuotaExceededError(
                        f"All candidate models reached daily quota (429 RPD): {', '.join(self.model_chain)}"
                    )

                # RPM / TPM per-minute limit -> stay on current model, wait and retry!
                rpm_attempts += 1
                if rpm_attempts >= self.max_retries:
                    raise GeminiError(
                        f"Exceeded max 429 RPM/TPM retries on {current_model}: {resp_text[:250]}"
                    )
                wait = _parse_retry_delay(resp_text, backoff)
                self._emit(
                    "msg_429_rpm_wait",
                    model=current_model,
                    wait=wait,
                    attempt=rpm_attempts,
                    max_retries=self.max_retries,
                )
                time.sleep(wait)
                backoff = min(backoff * 2, 120.0)
                continue

            if resp.status_code in (500, 502, 503, 504):
                server_attempts += 1
                if server_attempts <= self.max_503_retries_per_model:
                    wait = min(backoff, 60.0)
                    self._emit(
                        "msg_503_retry",
                        code=resp.status_code,
                        model=current_model,
                        wait=wait,
                        attempt=server_attempts,
                        max_retries=self.max_503_retries_per_model,
                    )
                    time.sleep(wait)
                    backoff = min(backoff * 2, 90.0)
                    continue

                # Retries exhausted for this model -> switch to next unexhausted fallback model
                tried_server_err_models.add(current_model)
                nxt = self._pick_next_model(self.exhausted_models | tried_server_err_models)
                if nxt:
                    self._emit(
                        "msg_503_switch",
                        old_model=current_model,
                        code=resp.status_code,
                        new_model=nxt,
                    )
                    self.model = nxt
                    server_attempts = 0
                    rpm_attempts = 0
                    backoff = 15.0
                    continue

                raise GeminiError(
                    f"Server error ({resp.status_code}) on all available models: {resp_text[:250]}"
                )

            raise GeminiError(f"Gemini API error ({resp.status_code}, model={current_model}): {resp_text[:300]}")

    def translate_batch(self, texts: List[str]) -> Tuple[Dict[int, str], str]:
        """
        Translate a list of masked strings.
        Returns ({index: translated_masked_str}, used_model_name).
        Automatically splits batch in half if JSON parsing fails or all IDs are missing.
        """
        items = list(enumerate(texts))
        try:
            result = self._call_generate(items)
            used_model = self.last_used_model
            missing = [idx for idx, _ in items if idx not in result]
            if not missing:
                return result, used_model

            if len(missing) == len(items) and len(items) > 1:
                mid = len(items) // 2
                left, m_left = self.translate_batch([t for _, t in items[:mid]])
                right_raw, m_right = self.translate_batch([t for _, t in items[mid:]])
                merged = dict(left)
                for k, v in right_raw.items():
                    merged[mid + k] = v
                return merged, m_right or m_left

            sub_texts = [texts[idx] for idx in missing]
            sub_res = self._call_generate(list(enumerate(sub_texts)))
            used_model = self.last_used_model or used_model
            for sub_i, orig_i in enumerate(missing):
                if sub_i in sub_res:
                    result[orig_i] = sub_res[sub_i]
            return result, used_model
        except (DailyQuotaExceededError, AuthConfigError):
            raise
        except (ValueError, json.JSONDecodeError) as exc:
            if len(items) <= 1:
                raise GeminiError(f"Single-item JSON parse error: {exc}") from exc
            mid = len(items) // 2
            self._emit("msg_json_split", total=len(items), left=mid, right=len(items) - mid)
            left, m_left = self.translate_batch(texts[:mid])
            right_raw, m_right = self.translate_batch(texts[mid:])
            merged = dict(left)
            for k, v in right_raw.items():
                merged[mid + k] = v
            return merged, m_right or m_left
