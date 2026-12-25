# -*- coding: utf-8 -*-
"""
Lightweight JSON-based UI localization (i18n) loader using `locales/*.json`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List


LOCALES_DIR = Path(__file__).resolve().parent / "locales"

UI_LANG_LABELS: Dict[str, str] = {
    "zh-TW": "繁體中文（台灣）",
    "ja": "日本語",
    "en": "English",
}


class UILocalizer:
    def __init__(self, lang: str = "zh-TW") -> None:
        self.lang = lang
        self._fallback = self._load_file("zh-TW")
        self._messages = self._load_file(lang) if lang != "zh-TW" else self._fallback
        if not self._messages:
            self.lang = "zh-TW"
            self._messages = self._fallback

    @staticmethod
    def _load_file(lang: str) -> Dict[str, str]:
        path = LOCALES_DIR / f"{lang}.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def available_langs() -> List[str]:
        if not LOCALES_DIR.exists():
            return ["zh-TW"]
        codes = sorted(p.stem for p in LOCALES_DIR.glob("*.json"))
        # Put common order: zh-TW, ja, en, then others
        order = {"zh-TW": 0, "ja": 1, "en": 2}
        codes.sort(key=lambda c: (order.get(c, 99), c))
        return codes

    @staticmethod
    def display_name(code: str) -> str:
        return UI_LANG_LABELS.get(code, code)

    def t(self, key: str, **kwargs) -> str:
        template = self._messages.get(key) or self._fallback.get(key) or key
        if kwargs:
            try:
                return template.format(**kwargs)
            except (KeyError, ValueError):
                return template
        return template
