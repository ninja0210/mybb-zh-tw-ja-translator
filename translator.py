# -*- coding: utf-8 -*-
"""
MyBB 英文語言包多國語言翻譯主程式 (Gemini API + PHP-CLI 語法檢查)

目錄結構（預設 SOURCE_DIR / OUTPUT_DIR = D:\\000\\MyBB\\languages）：
- 來源：languages\\english\\（含 admin\\）與 languages\\english.php
- 輸出：
  * zh-TW -> languages\\taiwan\\（含 index.html、admin\\index.html）與 languages\\taiwan.php
  * ja    -> languages\\japanese\\（含 index.html、admin\\index.html）與 languages\\japanese.php
- 互動選單切換 TARGET_LANG / UI_LANG 時會自動寫回 .env，下次啟動直接沿用。
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

from cache_store import CacheStore, resolve_cache_db_path
from gemini_client import (
    AuthConfigError,
    DailyQuotaExceededError,
    GeminiError,
    GeminiTranslator,
    parse_model_list,
)
from i18n import UILocalizer
from php_lang_parser import (
    LangEntry,
    ParsedLangFile,
    encode_new_text_fragment,
    is_translatable_text,
    parse_lang_file,
    render_lang_file,
)
from placeholder_guard import (
    apply_post_replace_safe,
    has_translatable_content_after_mask,
    mask_text,
    restore_and_escape_php,
    restore_plain,
    validate_markers,
)
from target_config import TargetProfile, available_targets, load_target_profile


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
CACHE_DIR = BASE_DIR / "cache"
REPORTS_DIR = BASE_DIR / "reports"


def _load_env_fallback(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def update_env_value(env_path: Path, key: str, value: str) -> None:
    """
    Safely update (or append) KEY=VALUE in `.env`, preserving all comments,
    blank lines, ordering, line endings, and unrelated keys verbatim.
    """
    if env_path.exists():
        raw = env_path.read_bytes()
        has_crlf = b"\r\n" in raw
        nl = "\r\n" if has_crlf else "\n"
        text = raw.decode("utf-8")
        lines = text.splitlines()
    else:
        nl = "\r\n" if os.name == "nt" else "\n"
        lines = []

    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    replaced = False
    new_lines: List[str] = []
    for line in lines:
        if pattern.match(line):
            new_lines.append(f"{key}={value}")
            replaced = True
        else:
            new_lines.append(line)

    if not replaced:
        new_lines.append(f"{key}={value}")

    env_path.write_bytes((nl.join(new_lines) + nl).encode("utf-8"))
    os.environ[key] = value


def load_config() -> Dict[str, str]:
    if load_dotenv is not None and ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=False)
    else:
        _load_env_fallback(ENV_PATH)

    default_root = r"D:\000\MyBB\languages"
    return {
        "api_key": os.environ.get("GEMINI_API_KEY", "").strip(),
        "model": os.environ.get("GEMINI_MODEL", "auto").strip() or "auto",
        "fallback_models": os.environ.get("GEMINI_FALLBACK_MODELS", "").strip(),
        "max_503_retries_per_model": os.environ.get("MAX_503_RETRIES_PER_MODEL", "2").strip() or "2",
        "batch_max_items": os.environ.get("BATCH_MAX_ITEMS", "20").strip() or "20",
        "batch_max_chars": os.environ.get("BATCH_MAX_CHARS", "2000").strip() or "2000",
        "request_interval_sec": os.environ.get("REQUEST_INTERVAL_SEC", "6").strip() or "6",
        "max_retries": os.environ.get("MAX_RETRIES", "6").strip() or "6",
        "source_dir": os.environ.get("SOURCE_DIR", default_root).strip() or default_root,
        "output_dir": os.environ.get("OUTPUT_DIR", default_root).strip() or default_root,
        "php_exe": os.environ.get("PHP_EXE", r"D:\000\MyBB\php\php.exe").strip(),
        "target_lang": os.environ.get("TARGET_LANG", "zh-TW").strip() or "zh-TW",
        "ui_lang": os.environ.get("UI_LANG", "zh-TW").strip() or "zh-TW",
    }


def resolve_source_paths(cfg: Dict[str, str]) -> Tuple[Path, Path]:
    """
    Return (english_lang_dir, english_meta_php_path).
    Supports SOURCE_DIR pointing to `languages\\` (preferred) or directly to `english\\`.
    """
    src_root = Path(cfg["source_dir"])
    if (src_root / "english").is_dir():
        return src_root / "english", src_root / "english.php"
    return src_root, src_root.parent / "english.php"


def resolve_output_paths(cfg: Dict[str, str], target: TargetProfile) -> Tuple[Path, Path]:
    """Return (target_lang_dir, target_meta_php_path)."""
    out_root = Path(cfg["output_dir"])
    return target.resolve_output_paths(out_root)


def open_target_cache(target_code: str, ui: UILocalizer) -> CacheStore:
    db_path, migration_info = resolve_cache_db_path(CACHE_DIR, target_code)
    if migration_info:
        print(ui.t("msg_cache_migrated", new_path=migration_info[0], count=migration_info[1]))
    return CacheStore(str(db_path))


def copy_index_html_files(lang_source_dir: Path, target_lang_dir: Path) -> int:
    """
    Copy every `index.html` from `english/` (including `admin/index.html`)
    into the matching relative path under `target_lang_dir`.
    """
    copied = 0
    if not lang_source_dir.exists():
        return 0
    for src_html in sorted(lang_source_dir.rglob("index.html")):
        if not src_html.is_file():
            continue
        rel = src_html.relative_to(lang_source_dir)
        dst_html = target_lang_dir / rel
        dst_html.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_html, dst_html)
        copied += 1
    return copied


def _escape_php_dq(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"')


def generate_language_meta_php(
    english_php_path: Path,
    target_meta_php: Path,
    target: TargetProfile,
    php_exe: str,
    ui: UILocalizer,
) -> Tuple[bool, str]:
    """
    Copy `languages/english.php`, updating ONLY uncommented assignments for
    $langinfo['name'], $langinfo['author'], and $langinfo['htmllang'],
    leaving every other line untouched, saved as UTF-8 without BOM.
    """
    if not english_php_path.exists():
        print(ui.t("meta_php_missing_src", path=english_php_path))
        return False, "missing_src"

    raw = english_php_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    has_crlf = b"\r\n" in raw
    nl = "\r\n" if has_crlf else "\n"
    text = raw.decode("utf-8", errors="strict")

    updates = {
        k: v
        for k, v in target.langinfo.items()
        if k in ("name", "author", "htmllang") and isinstance(v, str)
    }

    out_lines: List[str] = []
    for line in text.splitlines():
        new_line = line
        stripped = line.lstrip()
        if not stripped.startswith("//") and not stripped.startswith("#") and not stripped.startswith("/*"):
            for field_name, new_val in updates.items():
                pat = re.compile(
                    rf"^(\s*\$langinfo\[(['\"]){re.escape(field_name)}\2\]\s*=\s*)([\"'])(?:\\.|[^\"'\\])*\3(\s*;.*)$"
                )
                m = pat.match(line)
                if m:
                    prefix, _kq, _vq, suffix = m.groups()
                    esc_val = _escape_php_dq(new_val)
                    new_line = f'{prefix}"{esc_val}"{suffix}'
                    break
        out_lines.append(new_line)

    target_meta_php.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_meta_php.with_suffix(target_meta_php.suffix + ".tmp")
    rendered = nl.join(out_lines) + (nl if text.endswith(("\n", "\r\n")) else "")
    tmp_path.write_bytes(rendered.encode("utf-8"))

    lint_status, lint_msg = php_lint(php_exe, tmp_path)
    if lint_status == "fail":
        print(ui.t("meta_php_lint_fail", path=target_meta_php, msg=lint_msg[:200]))
        tmp_path.unlink(missing_ok=True)
        return False, "fail"

    os.replace(tmp_path, target_meta_php)
    print(ui.t("meta_php_generated", path=target_meta_php, lint=lint_status))
    return True, lint_status


def discover_lang_files(source_dir: Path, scope: str = "all", single_file: Optional[str] = None) -> List[Tuple[str, str, Path]]:
    results: List[Tuple[str, str, Path]] = []
    if not source_dir.exists():
        raise FileNotFoundError(f"Source directory not found: {source_dir}")

    norm_single = single_file.replace("/", "\\").lower() if single_file else None

    for root, dirs, files in os.walk(source_dir):
        dirs.sort()
        files.sort()
        for fname in files:
            if not fname.endswith(".lang.php"):
                continue
            full_path = Path(root) / fname
            rel_path = str(full_path.relative_to(source_dir))
            parts_lower = [p.lower() for p in Path(rel_path).parts]
            f_scope = "admin" if parts_lower and parts_lower[0] == "admin" else "frontend"

            if scope != "all" and f_scope != scope:
                continue
            if norm_single and rel_path.replace("/", "\\").lower() != norm_single:
                continue
            results.append((rel_path, f_scope, full_path))

    results.sort(key=lambda item: (0 if item[1] == "frontend" else 1, item[0].lower()))
    return results


def php_lint(php_exe: str, file_path: Path) -> Tuple[str, str]:
    php_path = Path(php_exe)
    if not php_path.exists():
        return "missing_php", f"php.exe not found: {php_exe}"
    try:
        proc = subprocess.run(
            [str(php_path), "-l", str(file_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        out = (proc.stdout + " " + proc.stderr).strip()
        if proc.returncode == 0 and "No syntax errors" in out:
            return "ok", out
        return "fail", out
    except Exception as exc:
        return "fail", str(exc)


def make_source_key(entry: LangEntry) -> str:
    return f"{entry.quote}::{entry.decoded_for_guard}"


def chunk_batches(items: List[Tuple[str, str]], max_items: int, max_chars: int) -> List[List[Tuple[str, str]]]:
    batches: List[List[Tuple[str, str]]] = []
    cur: List[Tuple[str, str]] = []
    cur_chars = 0
    for item in items:
        item_len = len(item[1])
        if cur and (len(cur) >= max_items or cur_chars + item_len > max_chars):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(item)
        cur_chars += item_len
    if cur:
        batches.append(cur)
    return batches


def export_progress_csv(cache: CacheStore, target_code: str) -> Path:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"progress_{target_code}.csv"
    rows = cache.get_all_file_states()
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "scope",
                "rel_path",
                "status",
                "total_keys",
                "translatable_keys",
                "translated_keys",
                "skipped_complex",
                "output_written",
                "php_lint_status",
                "updated_at",
            ],
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return out_path


def _write_verify_csv(warn_rows: List[Dict], target_code: str) -> Optional[Path]:
    if not warn_rows:
        return None
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"verify_report_{target_code}.csv"
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["rel_path", "key", "issue", "detail", "source", "translated"])
        writer.writeheader()
        writer.writerows(warn_rows)
    return out_path


def _write_verified_file(
    cfg: Dict[str, str],
    target: TargetProfile,
    rel_path: str,
    parsed: ParsedLangFile,
    cache_map: Dict[str, Tuple[str, str]],
    warn_rows: List[Dict],
) -> Tuple[bool, str]:
    target_lang_dir, _meta_php = resolve_output_paths(cfg, target)
    failed_dir = REPORTS_DIR / "failed_php" / target.code
    out_path = target_lang_dir / rel_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")

    replacements: List[Tuple[int, int, str]] = []
    for e in parsed.entries:
        if not is_translatable_text(e.decoded_for_guard):
            continue
        m = mask_text(e.decoded_for_guard, e.quote)
        if not has_translatable_content_after_mask(m.masked):
            continue
        sk = make_source_key(e)
        if sk not in cache_map:
            continue
        translated_masked, _st = cache_map[sk]
        ok, detail = validate_markers(translated_masked, len(m.tokens))
        if not ok:
            warn_rows.append(
                {
                    "rel_path": rel_path,
                    "key": e.key,
                    "issue": "placeholder_mismatch",
                    "detail": detail,
                    "source": e.decoded_for_guard[:180],
                    "translated": restore_plain(translated_masked, m.tokens)[:180],
                }
            )
            continue

        cleaned = apply_post_replace_safe(translated_masked, target.post_replace)
        php_interior = restore_and_escape_php(cleaned, m.tokens, e.quote, encode_new_text_fragment)
        replacements.append((e.content_start, e.content_end, php_interior))

    out_bytes = render_lang_file(parsed, replacements)
    tmp_path.write_bytes(out_bytes)

    lint_status, lint_msg = php_lint(cfg["php_exe"], tmp_path)
    if lint_status == "fail":
        failed_dir.mkdir(parents=True, exist_ok=True)
        bad_path = failed_dir / Path(rel_path).name
        shutil.move(str(tmp_path), str(bad_path))
        warn_rows.append(
            {
                "rel_path": rel_path,
                "key": "(file)",
                "issue": "php_lint_failed",
                "detail": lint_msg[:240],
                "source": "",
                "translated": str(bad_path),
            }
        )
        return False, "fail"

    os.replace(tmp_path, out_path)
    return True, lint_status


def run_dry_run(
    cfg: Dict[str, str],
    target: TargetProfile,
    cache: CacheStore,
    ui: UILocalizer,
    scope: str = "all",
    single_file: Optional[str] = None,
) -> None:
    lang_source_dir, _eng_php = resolve_source_paths(cfg)
    files = discover_lang_files(lang_source_dir, scope=scope, single_file=single_file)
    print("\n" + ui.t("dryrun_header", target=f"{target.name} ({target.code})", scope=scope, count=len(files)))

    stats = {
        "frontend": {"files": 0, "total_keys": 0, "translatable": 0, "complex": 0, "chars": 0, "unique": set(), "cached": set()},
        "admin": {"files": 0, "total_keys": 0, "translatable": 0, "complex": 0, "chars": 0, "unique": set(), "cached": set()},
    }
    all_unique_keys: Dict[str, str] = {}
    parse_errors: List[Tuple[str, str]] = []

    for rel_path, f_scope, full_path in files:
        try:
            parsed = parse_lang_file(full_path.read_bytes())
        except Exception as exc:
            parse_errors.append((rel_path, str(exc)))
            continue

        s = stats[f_scope]
        s["files"] += 1
        s["total_keys"] += len(parsed.entries) + len(parsed.skipped_complex)
        s["complex"] += len(parsed.skipped_complex)
        file_keys: List[str] = []

        for e in parsed.entries:
            if not is_translatable_text(e.decoded_for_guard):
                continue
            m = mask_text(e.decoded_for_guard, e.quote)
            if not has_translatable_content_after_mask(m.masked):
                continue
            sk = make_source_key(e)
            s["translatable"] += 1
            s["chars"] += len(m.masked)
            s["unique"].add(sk)
            file_keys.append(sk)
            all_unique_keys.setdefault(sk, m.masked)

        cached = cache.get_many(file_keys)
        for sk in file_keys:
            if sk in cached:
                s["cached"].add(sk)

    all_cached = cache.get_many(list(all_unique_keys.keys()))
    remaining_chars = sum(len(v) for k, v in all_unique_keys.items() if k not in all_cached)
    total_unique_chars = sum(len(v) for v in all_unique_keys.values())

    print("-" * 74)
    for sc in ("frontend", "admin"):
        s = stats[sc]
        if s["files"] == 0:
            continue
        label = ui.t("scope_frontend") if sc == "frontend" else ui.t("scope_admin")
        print(
            ui.t(
                "dryrun_row",
                label=label,
                files=s["files"],
                total=s["total_keys"],
                translatable=s["translatable"],
                unique=len(s["unique"]),
                cached=len(s["cached"]),
                complex=s["complex"],
            )
        )
    print("-" * 74)
    print(ui.t("dryrun_total_unique", count=len(all_unique_keys), chars=total_unique_chars))
    print(ui.t("dryrun_total_cached", count=len(all_cached)))
    print(ui.t("dryrun_total_remain", count=len(all_unique_keys) - len(all_cached), chars=remaining_chars))
    if parse_errors:
        print(ui.t("dryrun_parse_warn", count=len(parse_errors)))
        for rp, err in parse_errors:
            print(f"    - {rp}: {err}")
    print()


def run_verify(cfg: Dict[str, str], target: TargetProfile, ui: UILocalizer, scope: str = "all") -> None:
    lang_source_dir, _eng_php = resolve_source_paths(cfg)
    target_lang_dir, target_meta_php = resolve_output_paths(cfg, target)
    files = discover_lang_files(lang_source_dir, scope=scope)
    print("\n" + ui.t("verify_header", target=f"{target.name} ({target.code})", scope=scope, count=len(files)))

    missing_files = 0
    lint_ok = 0
    lint_fail = 0
    lint_skip = 0
    key_mismatch = 0
    issues: List[Dict] = []

    for rel_path, _f_scope, src_path in files:
        out_path = target_lang_dir / rel_path
        if not out_path.exists():
            missing_files += 1
            continue

        st, msg = php_lint(cfg["php_exe"], out_path)
        if st == "ok":
            lint_ok += 1
        elif st == "missing_php":
            lint_skip += 1
        else:
            lint_fail += 1
            issues.append(
                {
                    "rel_path": rel_path,
                    "key": "(file)",
                    "issue": "php_lint_failed",
                    "detail": msg[:240],
                    "source": "",
                    "translated": str(out_path),
                }
            )
            continue

        out_bytes = out_path.read_bytes()
        if out_bytes.startswith(b"\xef\xbb\xbf"):
            issues.append(
                {
                    "rel_path": rel_path,
                    "key": "(encoding)",
                    "issue": "has_utf8_bom",
                    "detail": "File contains UTF-8 BOM",
                    "source": "",
                    "translated": "",
                }
            )
        src_parsed = parse_lang_file(src_path.read_bytes())
        out_parsed = parse_lang_file(out_bytes)
        src_keys = {e.key for e in src_parsed.entries}
        out_keys = {e.key for e in out_parsed.entries}
        diff_missing = sorted(src_keys - out_keys)
        if diff_missing:
            key_mismatch += 1
            issues.append(
                {
                    "rel_path": rel_path,
                    "key": ",".join(diff_missing[:10]),
                    "issue": "missing_keys",
                    "detail": f"missing {len(diff_missing)} keys",
                    "source": "",
                    "translated": "",
                }
            )

        src_map = {e.key: e for e in src_parsed.entries}
        out_map = {e.key: e for e in out_parsed.entries}
        for k, se in src_map.items():
            oe = out_map.get(k)
            if not oe:
                continue
            sm = mask_text(se.decoded_for_guard, se.quote)
            if not sm.tokens:
                continue
            for tok in sm.tokens:
                if tok not in oe.decoded_for_guard:
                    issues.append(
                        {
                            "rel_path": rel_path,
                            "key": k,
                            "issue": "token_missing",
                            "detail": f"missing token {tok}",
                            "source": se.decoded_for_guard[:160],
                            "translated": oe.decoded_for_guard[:160],
                        }
                    )
                    break

    # Verify metadata PHP
    meta_msg_key = "verify_meta_missing"
    if target_meta_php.exists():
        mst, mmsg = php_lint(cfg["php_exe"], target_meta_php)
        if mst == "fail":
            meta_msg_key = "verify_meta_fail"
            issues.append(
                {
                    "rel_path": target_meta_php.name,
                    "key": "(meta)",
                    "issue": "php_lint_failed",
                    "detail": mmsg[:240],
                    "source": "",
                    "translated": str(target_meta_php),
                }
            )
        else:
            meta_msg_key = "verify_meta_ok"
            if target_meta_php.read_bytes().startswith(b"\xef\xbb\xbf"):
                issues.append(
                    {
                        "rel_path": target_meta_php.name,
                        "key": "(encoding)",
                        "issue": "has_utf8_bom",
                        "detail": "File contains UTF-8 BOM",
                        "source": "",
                        "translated": "",
                    }
                )

    # Verify index.html files
    src_htmls = [p for p in sorted(lang_source_dir.rglob("index.html")) if p.is_file()]
    present_htmls = sum(1 for p in src_htmls if (target_lang_dir / p.relative_to(lang_source_dir)).exists())

    print("-" * 60)
    print(ui.t("verify_missing", count=missing_files))
    print(ui.t("verify_lint_ok", count=lint_ok))
    print(ui.t("verify_lint_fail", count=lint_fail))
    if lint_skip:
        print(ui.t("verify_lint_skip", count=lint_skip))
    print(ui.t("verify_key_mismatch", count=key_mismatch))
    print(ui.t(meta_msg_key, path=target_meta_php))
    print(ui.t("verify_index_ok", present=present_htmls, total=len(src_htmls)))
    print(ui.t("verify_total_warn", count=len(issues)))
    report_path = _write_verify_csv(issues, target.code)
    if report_path:
        print(ui.t("verify_report_saved", path=report_path))
    print("-" * 60 + "\n")


def run_translate(
    cfg: Dict[str, str],
    target: TargetProfile,
    cache: CacheStore,
    ui: UILocalizer,
    scope: str,
    single_file: Optional[str] = None,
    max_chars_budget: Optional[int] = None,
    retranslate_file: bool = False,
) -> None:
    def _log_msg(msg_key: str, kwargs: dict) -> None:
        print(ui.t(msg_key, **kwargs))

    lang_source_dir, english_php_path = resolve_source_paths(cfg)
    target_lang_dir, target_meta_php = resolve_output_paths(cfg, target)
    failed_dir = REPORTS_DIR / "failed_php" / target.code

    files = discover_lang_files(lang_source_dir, scope=scope, single_file=single_file)
    if not files:
        print(ui.t("translate_no_files"))
        return

    # Always copy index.html files and ensure <pack>.php metadata file is generated
    copied_html_count = copy_index_html_files(lang_source_dir, target_lang_dir)
    if copied_html_count:
        print("\n" + ui.t("index_html_copied", count=copied_html_count, output_dir=target_lang_dir))
    generate_language_meta_php(english_php_path, target_meta_php, target, cfg["php_exe"], ui)

    fallbacks = parse_model_list(cfg.get("fallback_models", ""))
    translator: Optional[GeminiTranslator] = None

    # Check if we actually need API calls before enforcing API key
    need_api = False
    for _rel, _sc, fp in files:
        parsed_probe = parse_lang_file(fp.read_bytes())
        probe_keys = []
        for e in parsed_probe.entries:
            if not is_translatable_text(e.decoded_for_guard):
                continue
            m = mask_text(e.decoded_for_guard, e.quote)
            if has_translatable_content_after_mask(m.masked):
                probe_keys.append(make_source_key(e))
        if retranslate_file and single_file:
            need_api = True
            break
        cached_probe = cache.get_many(probe_keys)
        if any(k not in cached_probe for k in probe_keys):
            need_api = True
            break

    if need_api:
        translator = GeminiTranslator(
            api_key=cfg["api_key"],
            model=cfg["model"],
            fallback_models=fallbacks,
            system_instruction=target.system_instruction,
            user_prompt_prefix=target.user_prompt_prefix,
            glossary_header=target.glossary_header,
            terms=target.terms,
            request_interval_sec=float(cfg["request_interval_sec"]),
            max_retries=int(cfg["max_retries"]),
            max_503_retries_per_model=int(cfg["max_503_retries_per_model"]),
            log_fn=_log_msg,
        )
        try:
            model_chain = translator.get_model_chain()
        except (AuthConfigError, GeminiError) as exc:
            print("\n" + ui.t("error_prefix", err=exc) + "\n")
            return
        primary_model = model_chain[0]
        fb_display = ", ".join(model_chain[1:]) if len(model_chain) > 1 else ui.t("translate_no_fallback")
    else:
        primary_model = "(cache only)"
        fb_display = ui.t("translate_no_fallback")

    max_items = int(cfg["batch_max_items"])
    max_chars = int(cfg["batch_max_chars"])

    print("\n" + ui.t("translate_start", target=f"{target.name} ({target.code})", scope=scope, count=len(files)))
    print(ui.t("translate_models", primary=primary_model, fallbacks=fb_display))
    print(ui.t("translate_batch_info", items=max_items, chars=max_chars, interval=cfg["request_interval_sec"]))
    if max_chars_budget:
        print(ui.t("translate_budget_info", budget=max_chars_budget))
    print(ui.t("translate_ctrl_c_hint") + "\n")

    session_chars_sent = 0
    files_completed = 0
    files_partial = 0
    files_failed_lint = 0
    warn_rows: List[Dict] = []
    stopped_reason = ""

    try:
        for file_idx, (rel_path, f_scope, full_path) in enumerate(files, start=1):
            parsed = parse_lang_file(full_path.read_bytes())
            if parsed.had_bom:
                print(ui.t("translate_bom_warn", rel_path=rel_path))

            translatable_entries: List[Tuple[str, LangEntry, str, List[str]]] = []
            for e in parsed.entries:
                if not is_translatable_text(e.decoded_for_guard):
                    continue
                m = mask_text(e.decoded_for_guard, e.quote)
                if not has_translatable_content_after_mask(m.masked):
                    continue
                sk = make_source_key(e)
                translatable_entries.append((sk, e, m.masked, m.tokens))

            all_keys = [sk for sk, _, _, _ in translatable_entries]
            if retranslate_file and single_file:
                cache.delete_keys(list(dict.fromkeys(all_keys)))

            cached = cache.get_many(all_keys)
            missing_map: Dict[str, Tuple[str, List[str]]] = {}
            for sk, _e, masked, tokens in translatable_entries:
                if sk not in cached and sk not in missing_map:
                    missing_map[sk] = (masked, tokens)

            total_t_keys = len(translatable_entries)
            already_done = sum(1 for sk in all_keys if sk in cached)

            if not missing_map:
                out_ok, lint_st = _write_verified_file(cfg, target, rel_path, parsed, cached, warn_rows)
                st = "completed" if out_ok else "lint_failed"
                if out_ok:
                    files_completed += 1
                else:
                    files_failed_lint += 1
                cache.save_file_state(
                    rel_path=rel_path,
                    scope=f_scope,
                    total_keys=len(parsed.entries) + len(parsed.skipped_complex),
                    translatable_keys=total_t_keys,
                    translated_keys=already_done,
                    skipped_complex=len(parsed.skipped_complex),
                    output_written=out_ok,
                    php_lint_status=lint_st,
                    status=st,
                )
                print(ui.t("translate_cached_done", idx=file_idx, total=len(files), rel_path=rel_path, lint=lint_st))
                continue

            assert translator is not None
            print(
                ui.t(
                    "translate_file_start",
                    idx=file_idx,
                    total=len(files),
                    rel_path=rel_path,
                    total_keys=total_t_keys,
                    missing=len(missing_map),
                )
            )
            missing_items = [(sk, pair[0]) for sk, pair in missing_map.items()]
            batches = chunk_batches(missing_items, max_items=max_items, max_chars=max_chars)

            hit_limit = False
            for b_idx, batch in enumerate(batches, start=1):
                batch_chars = sum(len(t) for _, t in batch)
                if max_chars_budget and session_chars_sent > 0 and session_chars_sent + batch_chars > max_chars_budget:
                    stopped_reason = ui.t("translate_stop_budget", budget=max_chars_budget)
                    hit_limit = True
                    break

                texts_to_send = [t for _, t in batch]
                res_map, used_model = translator.translate_batch(texts_to_send)
                session_chars_sent += batch_chars

                to_store: List[Tuple[str, str, str, str]] = []
                retry_single: List[Tuple[str, str, List[str]]] = []

                for i, (sk, masked_src) in enumerate(batch):
                    if i not in res_map:
                        retry_single.append((sk, masked_src, missing_map[sk][1]))
                        continue
                    trans_masked = res_map[i]
                    tokens = missing_map[sk][1]
                    ok, _detail = validate_markers(trans_masked, len(tokens))
                    if ok:
                        to_store.append((sk, trans_masked, used_model, "ok"))
                    else:
                        retry_single.append((sk, masked_src, tokens))

                for sk, masked_src, tokens in retry_single:
                    try:
                        s_res, s_model = translator.translate_batch([masked_src])
                        session_chars_sent += len(masked_src)
                        cand = s_res.get(0, "")
                        ok, detail = validate_markers(cand, len(tokens))
                        if ok:
                            to_store.append((sk, cand, s_model, "ok"))
                        else:
                            to_store.append((sk, cand, s_model, "placeholder_warn"))
                            warn_rows.append(
                                {
                                    "rel_path": rel_path,
                                    "key": sk[:60],
                                    "issue": "placeholder_mismatch",
                                    "detail": detail,
                                    "source": masked_src[:160],
                                    "translated": cand[:160],
                                }
                            )
                    except (DailyQuotaExceededError, AuthConfigError):
                        raise
                    except GeminiError as exc:
                        print(ui.t("translate_skip_single", err=exc))

                if to_store:
                    cache.put_many(to_store)
                    for sk, tm, _m, st in to_store:
                        cached[sk] = (tm, st)

                print(
                    ui.t(
                        "translate_batch_saved",
                        b_idx=b_idx,
                        b_total=len(batches),
                        saved=len(to_store),
                        size=len(batch),
                        model=used_model,
                        chars=session_chars_sent,
                    )
                )

            done_now = sum(1 for sk in all_keys if sk in cached)
            if done_now >= total_t_keys and not hit_limit:
                out_ok, lint_st = _write_verified_file(cfg, target, rel_path, parsed, cached, warn_rows)
                st = "completed" if out_ok else "lint_failed"
                if out_ok:
                    files_completed += 1
                    print(ui.t("translate_file_done", output_dir=target_lang_dir, rel_path=rel_path, lint=lint_st))
                else:
                    files_failed_lint += 1
                    print(ui.t("translate_file_lint_fail", failed_dir=failed_dir))
                cache.save_file_state(
                    rel_path=rel_path,
                    scope=f_scope,
                    total_keys=len(parsed.entries) + len(parsed.skipped_complex),
                    translatable_keys=total_t_keys,
                    translated_keys=done_now,
                    skipped_complex=len(parsed.skipped_complex),
                    output_written=out_ok,
                    php_lint_status=lint_st,
                    status=st,
                )
            else:
                files_partial += 1
                cache.save_file_state(
                    rel_path=rel_path,
                    scope=f_scope,
                    total_keys=len(parsed.entries) + len(parsed.skipped_complex),
                    translatable_keys=total_t_keys,
                    translated_keys=done_now,
                    skipped_complex=len(parsed.skipped_complex),
                    output_written=False,
                    php_lint_status="pending",
                    status="partial",
                )

            if hit_limit:
                break

    except KeyboardInterrupt:
        stopped_reason = ui.t("translate_stop_ctrl_c")
    except DailyQuotaExceededError:
        models_str = ", ".join(translator.model_chain) if translator else ""
        stopped_reason = ui.t("msg_429_rpd_all_done", models=models_str)
    except AuthConfigError as exc:
        stopped_reason = str(exc)
    except GeminiError as exc:
        stopped_reason = ui.t("translate_stop_api_err", err=exc)

    progress_path = export_progress_csv(cache, target.code)
    verify_path = _write_verify_csv(warn_rows, target.code)

    print("\n" + "=" * 64)
    if stopped_reason:
        print(ui.t("summary_stopped", reason=stopped_reason))
    else:
        print(ui.t("summary_done"))
    print(ui.t("summary_chars", chars=session_chars_sent))
    print(ui.t("summary_completed", count=files_completed))
    print(ui.t("summary_partial", count=files_partial))
    print(ui.t("summary_lint_fail", count=files_failed_lint))
    if translator and translator.exhausted_models:
        print(ui.t("summary_exhausted", models=", ".join(sorted(translator.exhausted_models))))
    print(ui.t("summary_progress_path", path=progress_path))
    if verify_path:
        print(ui.t("summary_verify_path", path=verify_path))
    print("=" * 64 + "\n")


def show_available_models(cfg: Dict[str, str], ui: UILocalizer) -> None:
    try:
        translator = GeminiTranslator(api_key=cfg["api_key"], model="auto")
        models = translator.list_generate_models()
        auto_pick = translator.resolve_model()
        print("\n" + ui.t("models_header"))
        for m in models:
            mark = ui.t("models_auto_mark") if m == auto_pick else ""
            print(f"  - {m}{mark}")
        print()
    except Exception as exc:
        print("\n" + ui.t("error_prefix", err=exc) + "\n")


def _select_target_interactive(cfg: Dict[str, str], current: TargetProfile, ui: UILocalizer) -> TargetProfile:
    targets = available_targets()
    print("\n" + ui.t("switch_target_header"))
    for idx, t in enumerate(targets, start=1):
        out_dir, meta_php = resolve_output_paths(cfg, t)
        print(f"  {idx}. {t.name} ({t.code}) -> {out_dir} (+ {meta_php.name})")
    choice = input(ui.t("switch_target_prompt")).strip()
    if not choice:
        return current
    if choice.isdigit():
        i = int(choice) - 1
        if 0 <= i < len(targets):
            selected = targets[i]
            out_dir, _meta_php = resolve_output_paths(cfg, selected)
            update_env_value(ENV_PATH, "TARGET_LANG", selected.code)
            cfg["target_lang"] = selected.code
            print(
                ui.t(
                    "switch_target_done",
                    name=selected.name,
                    code=selected.code,
                    output_dir=out_dir,
                )
            )
            print(ui.t("env_saved", key="TARGET_LANG", value=selected.code) + "\n")
            return selected
    print(ui.t("invalid_choice") + "\n")
    return current


def _select_ui_interactive(cfg: Dict[str, str], current_ui: UILocalizer) -> UILocalizer:
    langs = UILocalizer.available_langs()
    print("\n" + current_ui.t("switch_ui_header"))
    for idx, code in enumerate(langs, start=1):
        print(f"  {idx}. {UILocalizer.display_name(code)} ({code})")
    choice = input(current_ui.t("switch_ui_prompt")).strip()
    if not choice:
        return current_ui
    if choice.isdigit():
        i = int(choice) - 1
        if 0 <= i < len(langs):
            new_ui = UILocalizer(langs[i])
            update_env_value(ENV_PATH, "UI_LANG", langs[i])
            cfg["ui_lang"] = langs[i]
            print(
                new_ui.t(
                    "switch_ui_done",
                    name=UILocalizer.display_name(langs[i]),
                    code=langs[i],
                )
            )
            print(new_ui.t("env_saved", key="UI_LANG", value=langs[i]) + "\n")
            return new_ui
    print(current_ui.t("invalid_choice") + "\n")
    return current_ui


def interactive_menu(cfg: Dict[str, str], target: TargetProfile, ui: UILocalizer) -> None:
    cache = open_target_cache(target.code, ui)
    try:
        while True:
            lang_source_dir, _eng_php = resolve_source_paths(cfg)
            target_lang_dir, target_meta_php = resolve_output_paths(cfg, target)
            php_status = ui.t("status_php_ready") if Path(cfg["php_exe"]).exists() else ui.t("status_php_missing")
            cached_count = cache.count_translations()
            key_status = ui.t("status_key_set") if cfg["api_key"] else ui.t("status_key_missing")
            fallbacks = parse_model_list(cfg.get("fallback_models", ""))
            model_chain_display = " -> ".join([cfg["model"]] + [m for m in fallbacks if m != cfg["model"]])

            print("=" * 68)
            print(f"  {ui.t('app_title')}")
            print("=" * 68)
            print(f"  {ui.t('label_source_dir'):<12}: {lang_source_dir}")
            print(f"  {ui.t('label_output_dir'):<12}: {target_lang_dir} (+ {target_meta_php.name})")
            print(f"  {ui.t('label_target_lang'):<12}: {target.name} ({target.code})")
            print(f"  {ui.t('label_ui_lang'):<12}: {UILocalizer.display_name(ui.lang)} ({ui.lang})")
            print(f"  {ui.t('label_php_cli'):<12}: {cfg['php_exe']} [{php_status}]")
            print(f"  {ui.t('label_api_key'):<12}: {key_status}")
            print(f"  {ui.t('label_model_chain'):<12}: {model_chain_display}")
            print(f"  {ui.t('label_cache_count'):<12}: {cached_count:,} {ui.t('unit_entries')}")
            print("-" * 68)
            print("  " + ui.t("menu_prompt_header"))
            print("  " + ui.t("menu_1"))
            print("  " + ui.t("menu_2"))
            print("  " + ui.t("menu_3"))
            print("  " + ui.t("menu_4"))
            print("  " + ui.t("menu_5"))
            print("  " + ui.t("menu_6"))
            print("  " + ui.t("menu_7", target=f"{target.name} ({target.code})"))
            print("  " + ui.t("menu_8", ui=f"{UILocalizer.display_name(ui.lang)} ({ui.lang})"))
            print("  " + ui.t("menu_0"))
            print("=" * 68)

            choice = input(ui.t("input_choice")).strip()
            if choice == "0":
                print(ui.t("bye"))
                break
            elif choice == "1":
                run_translate(cfg, target, cache, ui, scope="frontend")
            elif choice == "2":
                run_translate(cfg, target, cache, ui, scope="admin")
            elif choice == "3":
                run_translate(cfg, target, cache, ui, scope="all")
            elif choice == "4":
                run_dry_run(cfg, target, cache, ui, scope="all")
            elif choice == "5":
                run_verify(cfg, target, ui, scope="all")
            elif choice == "6":
                show_available_models(cfg, ui)
            elif choice == "7":
                new_target = _select_target_interactive(cfg, target, ui)
                if new_target.code != target.code:
                    cache.close()
                    target = new_target
                    cache = open_target_cache(target.code, ui)
            elif choice == "8":
                ui = _select_ui_interactive(cfg, ui)
            else:
                print(ui.t("invalid_choice") + "\n")
    finally:
        cache.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="MyBB English Language Pack Translator (Gemini API)")
    parser.add_argument("--target", type=str, help="Target language code in targets/ (e.g. zh-TW, ja)")
    parser.add_argument("--ui-lang", type=str, help="UI language code in locales/ (e.g. zh-TW, ja, en)")
    parser.add_argument("--scope", choices=["frontend", "admin", "all"], help="Scope: frontend / admin / all")
    parser.add_argument("--dry-run", action="store_true", help="Show stats and cache progress without calling API")
    parser.add_argument("--verify", action="store_true", help="Verify output keys, placeholders, BOM, and php -l")
    parser.add_argument("--file", type=str, help="Single relative file path")
    parser.add_argument("--retranslate-file", action="store_true", help="Clear cache for --file and retranslate")
    parser.add_argument("--max-chars", type=int, help="Maximum chars to send in this session")
    parser.add_argument("--models", action="store_true", help="List available Gemini models")
    args = parser.parse_args()

    cfg = load_config()
    ui = UILocalizer(args.ui_lang or cfg["ui_lang"])
    target = load_target_profile(args.target or cfg["target_lang"])

    if args.models:
        show_available_models(cfg, ui)
        return 0
    if args.verify:
        run_verify(cfg, target, ui, scope=args.scope or "all")
        return 0

    if args.dry_run or args.scope or args.file:
        cache = open_target_cache(target.code, ui)
        try:
            if args.dry_run:
                run_dry_run(cfg, target, cache, ui, scope=args.scope or "all", single_file=args.file)
            else:
                run_translate(
                    cfg,
                    target,
                    cache,
                    ui,
                    scope=args.scope or "all",
                    single_file=args.file,
                    max_chars_budget=args.max_chars,
                    retranslate_file=args.retranslate_file,
                )
        finally:
            cache.close()
        return 0

    interactive_menu(cfg, target, ui)
    return 0


if __name__ == "__main__":
    sys.exit(main())
