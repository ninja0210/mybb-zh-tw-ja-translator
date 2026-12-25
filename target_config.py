# -*- coding: utf-8 -*-
"""
Loader for independent target language profiles stored in `targets/*.json`.
Each profile defines system instructions, glossary terms, post-replace rules,
default output subdirectory name, and MyBB `<pack>.php` metadata (`langinfo`).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple


TARGETS_DIR = Path(__file__).resolve().parent / "targets"


@dataclass
class TargetProfile:
    code: str
    name: str
    default_output_subdir: str
    env_output_key: str
    system_instruction: str
    user_prompt_prefix: str
    glossary_header: str
    langinfo: Dict[str, str] = field(default_factory=dict)
    terms: Dict[str, str] = field(default_factory=dict)
    post_replace: Dict[str, str] = field(default_factory=dict)

    def resolve_output_paths(self, output_root: Path) -> Tuple[Path, Path]:
        """
        Return (target_lang_dir, target_meta_php_path).
        Priority:
        1. Explicit per-target env var (e.g. OUTPUT_DIR_JA, OUTPUT_DIR_ZH_TW)
        2. Subfolder under `output_root` (e.g. D:\\000\\MyBB\\languages\\taiwan + taiwan.php)
        """
        if self.env_output_key:
            explicit = os.environ.get(self.env_output_key, "").strip()
            if explicit:
                lang_dir = Path(explicit)
                return lang_dir, lang_dir.parent / f"{lang_dir.name}.php"
        lang_dir = output_root / self.default_output_subdir
        meta_php = output_root / f"{self.default_output_subdir}.php"
        return lang_dir, meta_php


def _build_profile(path: Path, data: dict) -> TargetProfile:
    code = data.get("code", path.stem)
    return TargetProfile(
        code=code,
        name=data.get("name", path.stem),
        default_output_subdir=data.get("default_output_subdir", path.stem),
        env_output_key=data.get("env_output_key", ""),
        system_instruction=data.get("system_instruction", ""),
        user_prompt_prefix=data.get("user_prompt_prefix", ""),
        glossary_header=data.get("glossary_header", ""),
        langinfo=data.get("langinfo", {}),
        terms=data.get("terms", {}),
        post_replace=data.get("post_replace", {}),
    )


def available_targets() -> List[TargetProfile]:
    profiles: List[TargetProfile] = []
    if not TARGETS_DIR.exists():
        return profiles
    for path in sorted(TARGETS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        profiles.append(_build_profile(path, data))
    order = {"zh-TW": 0, "ja": 1}
    profiles.sort(key=lambda p: (order.get(p.code, 99), p.code))
    return profiles


def load_target_profile(code: str) -> TargetProfile:
    target_code = (code or "zh-TW").strip()
    path = TARGETS_DIR / f"{target_code}.json"
    if not path.exists():
        available = ", ".join(p.code for p in available_targets())
        raise FileNotFoundError(
            f"Target language config not found: {path} (available: {available})"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    return _build_profile(path, data)
