# -*- coding: utf-8 -*-
"""
Safe character-level parser and writer for MyBB PHP language files (*.lang.php).

Design:
- Skips PHP comments (//, #, /* ... */) and preserves everything outside literal values.
- Parses $l['key'] = "value"; and $l["key"] = 'value'; including multiline strings.
- Flags complex assignments (e.g., string concatenation with '.') as skipped instead of corrupting them.
- Uses exact offset replacement to reconstruct valid UTF-8 (without BOM) PHP files, preserving original line endings.
- Leaves escape sequences (\\n, \\r, \\t, \\\\, \\$) intact for placeholder_guard and safely escapes fresh quotes/backslashes/PHP vars introduced by translation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple


# Internal sentinels for PHP escapes we want to preserve intact inside decoded text.
# Note: Only \" (in DQ) and \' (in SQ) are decoded to raw quote characters so the translator
# sees natural quotes; other escapes stay as two-character tokens protected by placeholder_guard.
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass
class LangEntry:
    key: str
    quote: str                # '"' or "'"
    content_start: int        # Offset right after opening quote in original text
    content_end: int          # Offset of closing quote in original text
    raw_literal: str          # Original text between quotes (still PHP-escaped)
    decoded_for_guard: str    # Quote-unescaped string ready for placeholder_guard
    is_complex: bool = False  # True if concatenation or non-literal expression


@dataclass
class ParsedLangFile:
    original_text: str
    had_bom: bool
    line_ending: str          # "\r\n" or "\n"
    entries: List[LangEntry]
    skipped_complex: List[Tuple[str, int]]  # (key, line_no)


def _line_number_at(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _skip_ws_and_comments(text: str, i: int) -> int:
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
        elif ch == "#":
            nl = text.find("\n", i + 1)
            i = n if nl == -1 else nl + 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            break
    return i


def _scan_php_string(text: str, start_quote_idx: int) -> Tuple[int, str]:
    """
    Given index of opening quote (' or "), returns (closing_quote_idx, raw_interior).
    Raises ValueError if unterminated.
    """
    quote = text[start_quote_idx]
    n = len(text)
    i = start_quote_idx + 1
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i, text[start_quote_idx + 1 : i]
        i += 1
    raise ValueError(f"Unterminated string starting at line {_line_number_at(text, start_quote_idx)}")


def _decode_for_guard(raw_literal: str, quote: str) -> str:
    """
    Unescape only the enclosing quote character (\\" for DQ, \\' for SQ) so the
    translator sees natural text without losing escape sequences like \\n, \\t, \\\\, \\$.
    We handle \\\\ pairs carefully so \\\\" is decoded as \\\\ followed by closing quote logic.
    """
    target_esc = '\\"' if quote == '"' else "\\'"
    out: List[str] = []
    i = 0
    n = len(raw_literal)
    while i < n:
        if raw_literal[i] == "\\" and i + 1 < n:
            pair = raw_literal[i : i + 2]
            if pair == target_esc:
                out.append(quote)
            else:
                # Keep \\, \n, \r, \t, \$, etc. intact for placeholder_guard
                out.append(pair)
            i += 2
        else:
            out.append(raw_literal[i])
            i += 1
    return "".join(out)


def encode_new_text_fragment(text: str, quote: str) -> str:
    """
    Escape freshly translated plain text (NOT containing restored original PHP escape tokens)
    so it is strictly safe inside a PHP string literal delimited by `quote`.
    """
    if quote == '"':
        # Escape backslashes, double quotes, and unescaped $var patterns that would interpolate in PHP
        text = text.replace("\\", "\\\\")
        text = text.replace('"', '\\"')
        # Escape $ if followed by identifier start or { to avoid accidental PHP variable interpolation
        text = re.sub(r"\$(?=[A-Za-z_{])", r"\\$", text)
        return text
    else:
        text = text.replace("\\", "\\\\")
        text = text.replace("'", "\\'")
        return text


def parse_lang_file(raw_bytes: bytes) -> ParsedLangFile:
    had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    if had_bom:
        raw_bytes = raw_bytes[3:]
    text = raw_bytes.decode("utf-8", errors="strict")
    line_ending = "\r\n" if "\r\n" in text else "\n"

    entries: List[LangEntry] = []
    skipped_complex: List[Tuple[str, int]] = []

    n = len(text)
    i = 0
    in_php = False

    while i < n:
        if not in_php:
            php_open = text.find("<?", i)
            if php_open == -1:
                break
            in_php = True
            i = php_open + 2
            # Skip "php" tag name if present
            if text[i : i + 3].lower() == "php":
                i += 3
            continue

        i = _skip_ws_and_comments(text, i)
        if i >= n:
            break

        # Closing PHP tag
        if text.startswith("?>", i):
            in_php = False
            i += 2
            continue

        # Skip unrelated strings so $l[ inside strings isn't misread
        if text[i] in ('"', "'"):
            try:
                end_q, _ = _scan_php_string(text, i)
                i = end_q + 1
            except ValueError:
                break
            continue

        # Look for $l[
        if text.startswith("$l", i):
            after_l = i + 2
            if after_l < n and (text[after_l].isalnum() or text[after_l] == "_"):
                i += 2
                continue
            j = _skip_ws_and_comments(text, after_l)
            if j < n and text[j] == "[":
                k_start = _skip_ws_and_comments(text, j + 1)
                if k_start < n and text[k_start] in ("'", '"'):
                    try:
                        k_end_q, raw_key = _scan_php_string(text, k_start)
                    except ValueError:
                        i += 2
                        continue
                    after_k = _skip_ws_and_comments(text, k_end_q + 1)
                    if after_k < n and text[after_k] == "]":
                        eq_idx = _skip_ws_and_comments(text, after_k + 1)
                        if eq_idx < n and text[eq_idx] == "=":
                            val_start = _skip_ws_and_comments(text, eq_idx + 1)
                            if val_start < n and text[val_start] in ('"', "'"):
                                try:
                                    val_end_q, raw_val = _scan_php_string(text, val_start)
                                except ValueError:
                                    skipped_complex.append((raw_key, _line_number_at(text, i)))
                                    i = val_start + 1
                                    continue
                                after_val = _skip_ws_and_comments(text, val_end_q + 1)
                                if after_val < n and text[after_val] == ";":
                                    quote = text[val_start]
                                    entries.append(
                                        LangEntry(
                                            key=raw_key,
                                            quote=quote,
                                            content_start=val_start + 1,
                                            content_end=val_end_q,
                                            raw_literal=raw_val,
                                            decoded_for_guard=_decode_for_guard(raw_val, quote),
                                            is_complex=False,
                                        )
                                    )
                                    i = after_val + 1
                                    continue
                                else:
                                    # Concatenation (.) or other expression
                                    skipped_complex.append((raw_key, _line_number_at(text, i)))
                                    semi = text.find(";", val_end_q + 1)
                                    i = n if semi == -1 else semi + 1
                                    continue
                            else:
                                # Heredoc, variable assignment, function call, etc.
                                skipped_complex.append((raw_key, _line_number_at(text, i)))
                                semi = text.find(";", val_start)
                                i = n if semi == -1 else semi + 1
                                continue

        i += 1

    return ParsedLangFile(
        original_text=text,
        had_bom=had_bom,
        line_ending=line_ending,
        entries=entries,
        skipped_complex=skipped_complex,
    )


def render_lang_file(parsed: ParsedLangFile, replacements: List[Tuple[int, int, str]]) -> bytes:
    """
    Apply (start, end, new_php_escaped_interior) replacements onto original_text
    and encode as UTF-8 without BOM, preserving original line endings.
    """
    text = parsed.original_text
    # Sort descending so earlier offsets never shift
    for start, end, new_content in sorted(replacements, key=lambda x: x[0], reverse=True):
        text = text[:start] + new_content + text[end:]
    # Normalize line endings to match source file
    if parsed.line_ending == "\r\n":
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    return text.encode("utf-8")


def is_translatable_text(decoded_text: str) -> bool:
    """
    Return False for empty strings, pure punctuation, numbers, whitespace,
    or strings containing no ASCII alphabetic letters (outside placeholders).
    """
    s = decoded_text.strip()
    if not s:
        return False
    return bool(re.search(r"[A-Za-z]", s))
