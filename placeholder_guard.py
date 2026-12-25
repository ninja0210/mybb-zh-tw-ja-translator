# -*- coding: utf-8 -*-
"""
Protects MyBB placeholders, PHP escape sequences, PHP variables, HTML tags/attributes,
HTML entities, printf tokens, and BBCode tags during machine/LLM translation.

Tokens are replaced with unique pure-ASCII markers [[P0]], [[P1]], ... before sending
to Gemini, validated strictly upon return, and restored safely without double-escaping.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


# Ordered from most specific/outermost to simplest so inner pieces (like {1} inside <a href="{1}">)
# are captured together inside one atomic marker.
_TOKEN_PATTERNS_DQ = [
    # 1. HTML comments & tags (including attributes containing {1} or quotes)
    r"<!--[\s\S]*?-->",
    r"</?[A-Za-z][A-Za-z0-9:-]*(?:\s+(?:[^>'\"`]|\"[^\"]*\"|'[^']*')*)?/?>",
    # 2. PHP interpolated variables in double-quoted strings: {$foo->bar['baz']} or $var
    r"\{\$[A-Za-z_][A-Za-z0-9_\[\]'\"->]*\}",
    # 3. Escaped PHP sequences kept raw by php_lang_parser (including lone backslash like \- or \' in DQ)
    r"\\\\",
    r"\\\$",
    r"\\n",
    r"\\r",
    r"\\t",
    r"\\",
    # 4. Bare PHP variables (must not match escaped \$ since step 3 catches it first)
    r"\$[A-Za-z_][A-Za-z0-9_]*",
    # 5. MyBB positional placeholders {1}, {2}, ...
    r"\{\d+\}",
    # 6. Named curly placeholders like {username} (but keep short single-word tokens)
    r"\{[A-Za-z_][A-Za-z0-9_]{0,30}\}",
    # 7. printf placeholders (%s, %d, %1$s, %0.2f, %%)
    r"%%|%(?:\d+\$)?[+-]?(?:\d+)?(?:\.\d+)?[bcdeEfFgGosuxX]",
    # 8. HTML entities (&amp;, &quot;, &nbsp;, &laquo;, &#123;, &#x1F;)
    r"&(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]{1,15});",
    # 9. Common BBCode tags
    r"\[/?(?:b|i|u|s|url|img|quote|code|php|color|size|font|align|list|email|spoiler)(?:=[^\]\n]*)?\]",
]

_TOKEN_PATTERNS_SQ = [
    r"<!--[\s\S]*?-->",
    r"</?[A-Za-z][A-Za-z0-9:-]*(?:\s+(?:[^>'\"`]|\"[^\"]*\"|'[^']*')*)?/?>",
    r"\\\\",
    r"\\",
    r"\{\d+\}",
    r"\{[A-Za-z_][A-Za-z0-9_]{0,30}\}",
    r"%%|%(?:\d+\$)?[+-]?(?:\d+)?(?:\.\d+)?[bcdeEfFgGosuxX]",
    r"&(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]{1,15});",
    r"\[/?(?:b|i|u|s|url|img|quote|code|php|color|size|font|align|list|email|spoiler)(?:=[^\]\n]*)?\]",
]

_DQ_RE = re.compile("|".join(f"(?:{p})" for p in _TOKEN_PATTERNS_DQ))
_SQ_RE = re.compile("|".join(f"(?:{p})" for p in _TOKEN_PATTERNS_SQ))
_MARKER_RE = re.compile(r"\[\[P(\d+)\]\]")


@dataclass
class MaskedText:
    masked: str
    tokens: List[str]  # index k corresponds to [[Pk]]
    quote: str


def mask_text(decoded_for_guard: str, quote: str) -> MaskedText:
    pattern = _DQ_RE if quote == '"' else _SQ_RE
    tokens: List[str] = []

    def _repl(match: re.Match) -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"[[P{idx}]]"

    masked = pattern.sub(_repl, decoded_for_guard)
    return MaskedText(masked=masked, tokens=tokens, quote=quote)


def has_translatable_content_after_mask(masked: str) -> bool:
    """Return False if nothing translatable remains after stripping [[Pk]] markers."""
    stripped = _MARKER_RE.sub("", masked).strip()
    return bool(re.search(r"[A-Za-z]", stripped))


def validate_markers(masked_result: str, expected_count: int) -> Tuple[bool, str]:
    """
    Verify that every [[P0]]..[[P{n-1}]] appears exactly once in masked_result
    and no unexpected marker exists.
    """
    found = [int(m.group(1)) for m in _MARKER_RE.finditer(masked_result)]
    expected = list(range(expected_count))
    if sorted(found) != expected:
        return False, f"expected={expected}, found={sorted(found)}"
    return True, "ok"


def apply_post_replace_safe(masked_result: str, post_replace: Dict[str, str]) -> str:
    """
    Apply deterministic China-to-Taiwan terminology cleanup strictly to text segments
    OUTSIDE [[Pk]] markers. Longer keys are applied first.
    """
    if not post_replace:
        return masked_result

    keys = sorted(post_replace.keys(), key=len, reverse=True)
    parts = re.split(r"(\[\[P\d+\]\])", masked_result)
    for idx in range(0, len(parts), 2):
        seg = parts[idx]
        for src in keys:
            if src in seg:
                seg = seg.replace(src, post_replace[src])
        parts[idx] = seg
    return "".join(parts)


def restore_and_escape_php(
    masked_result: str,
    tokens: List[str],
    quote: str,
    escape_fn,
) -> str:
    """
    Split translated string on [[Pk]] markers:
    - Escape every plain-text segment via `escape_fn(seg, quote)`.
    - Restore each [[Pk]] directly as its original token while re-escaping the
      enclosing quote character (e.g. " -> \\" in DQ HTML tags like <a href="{1}">).
      PHP escape sequences (\\n, \\r, \\t, \\\\, \\$) and {$var} are preserved untouched.
    """
    parts = re.split(r"(\[\[P\d+\]\])", masked_result)
    out: List[str] = []
    for part in parts:
        m = _MARKER_RE.fullmatch(part)
        if m:
            idx = int(m.group(1))
            if 0 <= idx < len(tokens):
                tok = tokens[idx]
                if quote == '"' and not (tok.startswith("{$") and tok.endswith("}")):
                    tok = tok.replace('"', '\\"')
                elif quote == "'" and not (tok.startswith("{$") and tok.endswith("}")):
                    tok = tok.replace("'", "\\'")
                out.append(tok)
            else:
                out.append(escape_fn(part, quote))
        else:
            out.append(escape_fn(part, quote))
    return "".join(out)


def restore_plain(masked_result: str, tokens: List[str]) -> str:
    """Restore [[Pk]] markers without PHP escaping (for human-readable inspection/reports)."""
    def _repl(m: re.Match) -> str:
        idx = int(m.group(1))
        if 0 <= idx < len(tokens):
            return tokens[idx]
        return m.group(0)
    return _MARKER_RE.sub(_repl, masked_result)
