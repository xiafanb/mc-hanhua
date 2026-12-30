"""Phase 2 modern modpack books & quests localization: Patchouli + FTB Quests.

Design invariants (verified against Astra red-team & code review):
- Strictly read-only on input JARs, kubejs/, resourcepacks/, and config/ftbquests/.
- Structural-path + node-type whitelisting only (never bare field-name matching),
  for both Patchouli JSON and FTB Quests (inline AND 1.21+ ``lang/`` mode).
- True dual-layer byte-exact span patching for FTB Quests inline SNBT and
  embedded JSON text components (mapping JSON leaf spans back to exact raw SNBT
  character ranges so non-text escapes like ``\\u0023`` or ``\\/`` survive
  byte-for-byte untouched).
- Strict fail-closed FTB SNBT parser: enforces separators, typed array element
  types, duplicate-key rejection, nesting depth limit, UTF-16 surrogate-pair
  decoding (rejecting lone surrogates), and BOM preservation with absolute offsets.
- Incremental merge for pre-existing FTB Quests ``lang/zh_cn*.snbt`` files
  (including empty/whitespace files) so existing keys, unknown keys, comments,
  and BOM are never lost on install.
- Ordered control-sequence validation for Patchouli ``$(...)`` macros and FTB
  Quests ``&`` color codes / ``{@pagebreak}`` / ``{image:...}`` / ``{key}`` refs
  chained strictly *after* ``quality.validate_reuse`` (never weakens global gates).
- Independent read-back audits verify exact allowed diffs, non-whitelisted
  field/byte immutability, pre-existing key preservation, and absence of
  unauthorized extra files.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any

from .models import RiskLevel, TextUnit
from .policy import apply_unit_policy
from .text_components import (
    COMPONENT_RECURSIVE_KEYS,
    TEXT_COMPONENT_KEYS,
    component_document,
    escape_pointer_part,
)
from .translator import TranslationPaused
from .utils import detect_risk, looks_like_chinese_translation, looks_translatable, stable_id

FORMAT_PATCHOULI_JSON = "patchouli-json"
FORMAT_FTBQUESTS_SNBT = "ftbquests-snbt"
GENERATED_PACK_MARKER_FILE = "mc-hanhua.meta.json"

# Patchouli paths inside JARs / kubejs / resourcepacks:
# assets/<modid>/patchouli_books/<book>/<locale>/(categories|entries)/.../*.json
PATCHOULI_PATH_RE = re.compile(
    r"^assets/([^/]+)/patchouli_books/([^/]+)/(en_us|zh_cn)/(categories|entries)/(.+\.json)$",
    re.IGNORECASE,
)

# Whitelisted display keys per Patchouli JSON structure
_PATCHOULI_CATEGORY_KEYS = frozenset({"name", "description"})
_PATCHOULI_ENTRY_ROOT_KEYS = frozenset({"name"})
_PATCHOULI_PAGE_KEYS = frozenset(
    {"title", "text", "header", "footer", "subtitle", "link_text", "text2", "title2"}
)

# Whitelisted FTB Quests 1.21+ lang/ TranslationKey patterns (strict single-segment IDs,
# never allowing extra dot-separated segments like "quest.Q1.internal.title").
_FTB_LANG_STRING_KEY_RE = re.compile(
    r"^(?:file\.(?:title|lock_message)"
    r"|(?:file|chapter_group|chapter|quest|task|reward|reward_table)\.[A-Za-z0-9_-]+\."
    r"(?:title|quest_subtitle|chapter_subtitle|subtitle|lock_message))$"
)
_FTB_LANG_LIST_KEY_RE = re.compile(
    r"^(?:quest\.[A-Za-z0-9_-]+\.(?:quest_desc|description)"
    r"|chapter\.[A-Za-z0-9_-]+\.(?:chapter_subtitle|subtitle)"
    r"|image\.[A-Za-z0-9_-]+\.hover)$"
)

# Ordered Patchouli macro tokenizer: captures $(...) including $() reset, $(br),
# $(2), $(#rrggbb), $(l:target), $(t:tooltip), $(k:keybind), $(item), $(thing), etc.
PATCHOULI_MACRO_RE = re.compile(r"\$\([^)]*\)")

# Ordered FTB Quests rich-text control tokens:
# - &0-9a-fk-or / &#RRGGBB color & formatting codes
# - {@pagebreak}
# - {image:...}
# - {translation.key} references (dotted lowercase/identifier keys)
FTBQUEST_CONTROL_RE = re.compile(
    r"&#[0-9a-fA-F]{6}"
    r"|&[0-9a-fk-orA-FK-OR]"
    r"|\{@pagebreak\}"
    r"|\{image:[^}]+\}"
    r"|\{[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_-]+)+\}"
)
_FTBQUEST_KEY_REF_RE = re.compile(r"^\{[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_-]+)+\}$")


def is_self_generated_resourcepack_zip(zip_path: Path, expected_names: set[str] | None = None) -> bool:
    """Return True only when *zip_path* carries our explicit generator marker file.

    Never excludes third-party user resource packs solely by filename.
    """

    if expected_names is not None and zip_path.name not in expected_names:
        return False
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if GENERATED_PACK_MARKER_FILE not in zf.namelist():
                return False
            meta = json.loads(zf.read(GENERATED_PACK_MARKER_FILE).decode("utf-8"))
            return isinstance(meta, dict) and meta.get("generator") == "mc-hanhua"
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return False


# ---------------------------------------------------------------------------
# Additive Ordered Control-Token Gates
# ---------------------------------------------------------------------------


def validate_patchouli_macros(source: str, target: str) -> str | None:
    """Reject candidates that drop, add, alter, or reorder Patchouli ``$(...)`` macros."""

    if PATCHOULI_MACRO_RE.findall(source) != PATCHOULI_MACRO_RE.findall(target):
        return "patchouli_macro"
    return None


def validate_ftbquest_tokens(source: str, target: str) -> str | None:
    """Reject candidates that drop, add, alter, or reorder FTB Quests control tokens."""

    if FTBQUEST_CONTROL_RE.findall(source) != FTBQUEST_CONTROL_RE.findall(target):
        return "ftbquest_format_token"
    return None


def _is_translatable_ftbquest_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped == "{@pagebreak}" or _FTBQUEST_KEY_REF_RE.fullmatch(stripped):
        return False
    without_ctrl = FTBQUEST_CONTROL_RE.sub("", stripped).strip()
    if not without_ctrl:
        return False
    return looks_translatable(without_ctrl)


def _is_translatable_patchouli_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    without_macros = PATCHOULI_MACRO_RE.sub("", stripped).strip()
    if not without_macros:
        return False
    if re.fullmatch(r"#[A-Za-z0-9_]+#", without_macros):
        return False
    return looks_translatable(without_macros)


# ---------------------------------------------------------------------------
# Strict Fail-Closed FTB Library SNBT Parser & Byte-Exact Span Patcher
# ---------------------------------------------------------------------------


class SnbtParseError(ValueError):
    """Raised when an SNBT file contains unrecognized or malformed syntax."""


@dataclass(slots=True)
class SnbtString:
    value: str
    start: int
    end: int
    quote: str  # '"' or "'"


@dataclass(slots=True)
class SnbtScalar:
    raw: str
    start: int
    end: int


@dataclass(slots=True)
class SnbtList:
    items: list[Any]
    start: int
    end: int
    array_prefix: str = ""  # "", "I;", "L;", "B;"


@dataclass(slots=True)
class SnbtCompound:
    # Ordered list of (key, value_node, key_start, entry_end)
    entries: list[tuple[str, Any, int, int]]
    start: int
    end: int

    def get(self, key: str) -> Any | None:
        for k, val, _, _ in self.entries:
            if k == key:
                return val
        return None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v, _, _ in self.entries}


_SNBT_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_.\-+]+")
_SNBT_SCALAR_RE = re.compile(
    r"(?:true|false)(?![A-Za-z0-9_])"
    r"|[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?[bBsSlLfFdD]?(?![A-Za-z0-9_.])"
)
_TYPED_ARRAY_SCALAR_RE = {
    "I;": re.compile(r"^[+-]?\d+$"),
    "L;": re.compile(r"^[+-]?\d+[lL]?$"),
    "B;": re.compile(r"^(?:true|false|[+-]?\d+[bB]?)$"),
}
_SNBT_SIMPLE_ESCAPES = {
    '"': '"',
    "'": "'",
    "\\": "\\",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "/": "/",
}
_MAX_SNBT_DEPTH = 64


def decode_snbt_string_with_spans(text: str, start: int) -> tuple[str, int, str, list[tuple[int, int]]]:
    """Decode an SNBT quoted string starting at *start*, returning exact raw spans per char.

    Returns ``(decoded_value, end_offset, quote_char, char_spans)`` where
    ``char_spans[i] == (raw_start, raw_end)`` is the exact slice in *text* that
    produced ``decoded_value[i]``. Combines valid UTF-16 surrogate pairs
    (``\\uD83D\\uDE00`` -> ``😀``) and rejects lone surrogates fail-closed.
    """

    n = len(text)
    if start >= n or text[start] not in {'"', "'"}:
        raise SnbtParseError(f"Expected quoted SNBT string at offset {start}")
    quote = text[start]
    pos = start + 1
    out: list[str] = []
    spans: list[tuple[int, int]] = []
    while pos < n:
        ch = text[pos]
        if ch == quote:
            return "".join(out), pos + 1, quote, spans
        if ch == "\\":
            esc_start = pos
            pos += 1
            if pos >= n:
                raise SnbtParseError(f"Unterminated escape sequence at offset {pos}")
            esc = text[pos]
            if esc in _SNBT_SIMPLE_ESCAPES:
                out.append(_SNBT_SIMPLE_ESCAPES[esc])
                pos += 1
                spans.append((esc_start, pos))
            elif esc == "u":
                hex_str = text[pos + 1 : pos + 5]
                if len(hex_str) != 4 or not all(c in "0123456789abcdefABCDEF" for c in hex_str):
                    raise SnbtParseError(f"Invalid \\u escape at offset {pos}")
                code = int(hex_str, 16)
                pos += 5
                if 0xD800 <= code <= 0xDBFF:
                    # High surrogate: must pair with an immediately following \uXXXX low surrogate
                    if pos + 6 <= n and text[pos : pos + 2] == "\\u":
                        low_hex = text[pos + 2 : pos + 6]
                        if len(low_hex) == 4 and all(c in "0123456789abcdefABCDEF" for c in low_hex):
                            low = int(low_hex, 16)
                            if 0xDC00 <= low <= 0xDFFF:
                                pos += 6
                                combined = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                                out.append(chr(combined))
                                spans.append((esc_start, pos))
                                continue
                    raise SnbtParseError(f"Lone high Unicode surrogate \\u{hex_str} at offset {esc_start}")
                if 0xDC00 <= code <= 0xDFFF:
                    raise SnbtParseError(f"Lone low Unicode surrogate \\u{hex_str} at offset {esc_start}")
                out.append(chr(code))
                spans.append((esc_start, pos))
            else:
                raise SnbtParseError(f"Unsupported SNBT escape \\{esc} at offset {pos}")
        elif ch in "\r\n":
            raise SnbtParseError(f"Raw newline inside SNBT string at offset {pos}")
        else:
            if 0xD800 <= ord(ch) <= 0xDFFF:
                raise SnbtParseError(f"Lone surrogate character at offset {pos}")
            out.append(ch)
            spans.append((pos, pos + 1))
            pos += 1
    raise SnbtParseError(f"Unterminated SNBT string starting at offset {start}")


class _FtbSnbtParser:
    """Strict recursive-descent parser for FTB Library SNBT dialect.

    Preserves leading UTF-8 BOM without shifting character offsets, enforces
    explicit separators (comma or newline/comment) between sibling entries,
    validates typed array element types, rejects duplicate decoded keys and
    excessive nesting depth, and fails closed on any unexpected token.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 1 if text.startswith("\ufeff") else 0

    def _skip_ws_and_comments(self) -> bool:
        """Advance past whitespace and ``#`` comments; return True if a newline was crossed."""

        text = self.text
        n = self.n
        pos = self.pos
        saw_newline = False
        while pos < n:
            ch = text[pos]
            if ch in " \t\r":
                pos += 1
            elif ch == "\n":
                saw_newline = True
                pos += 1
            elif ch == "#":
                nl = text.find("\n", pos)
                if nl == -1:
                    pos = n
                else:
                    saw_newline = True
                    pos = nl + 1
            else:
                break
        self.pos = pos
        return saw_newline

    def parse_root(self) -> SnbtCompound:
        self._skip_ws_and_comments()
        if self.pos >= self.n or self.text[self.pos] != "{":
            raise SnbtParseError(f"Expected '{{' at offset {self.pos}")
        node = self._parse_compound(depth=0)
        self._skip_ws_and_comments()
        if self.pos != self.n:
            raise SnbtParseError(
                f"Unexpected trailing content at offset {self.pos}: {self.text[self.pos:self.pos + 24]!r}"
            )
        return node

    def _parse_value(self, depth: int) -> Any:
        self._skip_ws_and_comments()
        if self.pos >= self.n:
            raise SnbtParseError("Unexpected end of SNBT while expecting value")
        ch = self.text[self.pos]
        if ch == "{":
            return self._parse_compound(depth + 1)
        if ch == "[":
            return self._parse_list(depth + 1)
        if ch in {'"', "'"}:
            return self._parse_quoted_string()
        m = _SNBT_SCALAR_RE.match(self.text, self.pos)
        if m is not None:
            start, end = m.start(), m.end()
            self.pos = end
            return SnbtScalar(raw=m.group(0), start=start, end=end)
        raise SnbtParseError(
            f"Unexpected SNBT value token at offset {self.pos}: {self.text[self.pos:self.pos + 24]!r}"
        )

    def _parse_quoted_string(self) -> SnbtString:
        start = self.pos
        value, end, quote, _spans = decode_snbt_string_with_spans(self.text, start)
        self.pos = end
        return SnbtString(value=value, start=start, end=end, quote=quote)

    def _parse_key(self) -> tuple[str, int]:
        self._skip_ws_and_comments()
        if self.pos >= self.n:
            raise SnbtParseError("Unexpected end of SNBT while expecting compound key")
        ch = self.text[self.pos]
        if ch in {'"', "'"}:
            tok = self._parse_quoted_string()
            return tok.value, tok.start
        m = _SNBT_BARE_KEY_RE.match(self.text, self.pos)
        if m is None:
            raise SnbtParseError(
                f"Invalid SNBT key at offset {self.pos}: {self.text[self.pos:self.pos + 24]!r}"
            )
        self.pos = m.end()
        return m.group(0), m.start()

    def _parse_compound(self, depth: int) -> SnbtCompound:
        if depth > _MAX_SNBT_DEPTH:
            raise SnbtParseError(f"SNBT nesting depth exceeds {_MAX_SNBT_DEPTH}")
        start = self.pos
        assert self.text[start] == "{"
        self.pos += 1
        entries: list[tuple[str, Any, int, int]] = []
        seen_keys: set[str] = set()
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.n:
                raise SnbtParseError(f"Unterminated compound starting at offset {start}")
            if self.text[self.pos] == "}":
                self.pos += 1
                return SnbtCompound(entries=entries, start=start, end=self.pos)
            key, key_start = self._parse_key()
            if key in seen_keys:
                raise SnbtParseError(f"Duplicate SNBT key {key!r} at offset {key_start}")
            seen_keys.add(key)
            self._skip_ws_and_comments()
            if self.pos >= self.n or self.text[self.pos] != ":":
                raise SnbtParseError(f"Expected ':' after key {key!r} at offset {self.pos}")
            self.pos += 1
            val = self._parse_value(depth)
            entries.append((key, val, key_start, self.pos))
            # Enforce explicit separator (comma or newline) before another entry
            saw_nl = self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1
            elif self.pos < self.n and self.text[self.pos] != "}" and not saw_nl:
                raise SnbtParseError(f"Missing separator between compound entries at offset {self.pos}")

    def _parse_list(self, depth: int) -> SnbtList:
        if depth > _MAX_SNBT_DEPTH:
            raise SnbtParseError(f"SNBT nesting depth exceeds {_MAX_SNBT_DEPTH}")
        start = self.pos
        assert self.text[start] == "["
        self.pos += 1
        array_prefix = ""
        if self.pos + 1 < self.n and self.text[self.pos] in "ILB" and self.text[self.pos + 1] == ";":
            array_prefix = self.text[self.pos : self.pos + 2]
            self.pos += 2
        typed_re = _TYPED_ARRAY_SCALAR_RE.get(array_prefix)
        items: list[Any] = []
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.n:
                raise SnbtParseError(f"Unterminated list starting at offset {start}")
            if self.text[self.pos] == "]":
                self.pos += 1
                return SnbtList(items=items, start=start, end=self.pos, array_prefix=array_prefix)
            item = self._parse_value(depth)
            if typed_re is not None:
                if not isinstance(item, SnbtScalar) or not typed_re.fullmatch(item.raw):
                    raise SnbtParseError(
                        f"Invalid element in typed array [{array_prefix} ...] at offset {getattr(item, 'start', self.pos)}"
                    )
            items.append(item)
            saw_nl = self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1
            elif self.pos < self.n and self.text[self.pos] != "]" and not saw_nl:
                raise SnbtParseError(f"Missing separator between list items at offset {self.pos}")


def parse_ftb_snbt(text: str) -> SnbtCompound:
    """Strictly parse an FTB Quests SNBT document (preserving BOM absolute offsets)."""

    return _FtbSnbtParser(text).parse_root()


def encode_snbt_inner(text: str, quote: str = '"') -> str:
    """Escape *text* for placement inside an SNBT string delimited by *quote*."""

    q = "'" if quote == "'" else '"'
    out: list[str] = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == q:
            out.append("\\" + q)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        else:
            out.append(ch)
    return "".join(out)


def encode_snbt_string(text: str, quote: str = '"') -> str:
    """Encode *text* as an FTB SNBT quoted string literal using *quote*."""

    q = "'" if quote == "'" else '"'
    return q + encode_snbt_inner(text, q) + q


def encode_snbt_key(key: str) -> str:
    """Encode a compound key in FTB SNBT style (quote if contains dots/spaces/etc.)."""

    if re.fullmatch(r"[A-Za-z0-9_]+", key):
        return key
    return encode_snbt_string(key, '"')


# ---------------------------------------------------------------------------
# Second-Layer JSON Component Span Scanner & Dual-Layer Byte-Exact Patcher
# ---------------------------------------------------------------------------


def _scan_json_string_end(raw: str, start: int) -> int:
    pos = start + 1
    n = len(raw)
    while pos < n:
        ch = raw[pos]
        if ch == "\\":
            pos += 2
            continue
        if ch == '"':
            return pos + 1
        pos += 1
    raise ValueError(f"Unterminated JSON string at {start}")


def scan_json_component_leaf_spans(raw_json: str) -> list[tuple[str, str, int, int]]:
    """Return ``(json_pointer, decoded_text, start, end)`` for authorized display leaves.

    Path authorization (``path_allowed``) is tracked strictly independently of
    ``obfuscated`` so an inner ``"obfuscated": false`` inside an unauthorized
    subtree (such as ``clickEvent`` or ``custom_data``) can never re-enable
    capture.
    """

    if component_document(raw_json) is None:
        return []
    n = len(raw_json)
    pos = 0
    results: list[tuple[str, str, int, int]] = []

    def skip_ws() -> None:
        nonlocal pos
        while pos < n and raw_json[pos] in " \t\r\n":
            pos += 1

    def skip_primitive() -> None:
        nonlocal pos
        skip_ws()
        while pos < n and raw_json[pos] not in " \t\r\n,]}":
            pos += 1

    def walk(pointer: str, *, path_allowed: bool, capture: bool, obfuscated: bool) -> None:
        nonlocal pos
        skip_ws()
        if pos >= n:
            return
        ch = raw_json[pos]
        if ch == '"':
            start = pos
            end = _scan_json_string_end(raw_json, start)
            pos = end
            if path_allowed and capture and not obfuscated:
                decoded = json.loads(raw_json[start:end])
                results.append((pointer, decoded, start, end))
            return
        if ch == "{":
            obj_start = pos
            obj_obf = obfuscated
            if path_allowed:
                decoded_obj, _ = json.JSONDecoder().raw_decode(raw_json, obj_start)
                if isinstance(decoded_obj, dict):
                    flag = decoded_obj.get("obfuscated")
                    if isinstance(flag, bool):
                        obj_obf = flag
                    elif isinstance(flag, int) and flag in (0, 1):
                        obj_obf = bool(flag)
            pos += 1
            while True:
                skip_ws()
                if pos >= n or raw_json[pos] == "}":
                    if pos < n:
                        pos += 1
                    return
                k_start = pos
                k_end = _scan_json_string_end(raw_json, k_start)
                key = json.loads(raw_json[k_start:k_end])
                pos = k_end
                skip_ws()
                if pos < n and raw_json[pos] == ":":
                    pos += 1
                child_ptr = f"{pointer}/{escape_pointer_part(str(key))}"
                if path_allowed and key in TEXT_COMPONENT_KEYS:
                    walk(child_ptr, path_allowed=True, capture=True, obfuscated=obj_obf)
                elif path_allowed and key in COMPONENT_RECURSIVE_KEYS:
                    walk(child_ptr, path_allowed=True, capture=False, obfuscated=obj_obf)
                else:
                    # Unauthorized subtree: path_allowed=False permanently blocks descendants
                    walk(child_ptr, path_allowed=False, capture=False, obfuscated=True)
                skip_ws()
                if pos < n and raw_json[pos] == ",":
                    pos += 1
        if ch == "[":
            pos += 1
            idx = 0
            while True:
                skip_ws()
                if pos >= n or raw_json[pos] == "]":
                    if pos < n:
                        pos += 1
                    return
                walk(f"{pointer}/{idx}", path_allowed=path_allowed, capture=capture, obfuscated=obfuscated)
                idx += 1
                skip_ws()
                if pos < n and raw_json[pos] == ",":
                    pos += 1
        skip_primitive()

    walk("", path_allowed=True, capture=False, obfuscated=False)
    return results


def patch_json_component_leaves(raw_json: str, replacements: dict[str, str]) -> str:
    """Byte-exact patch of authorized display leaves inside *raw_json*."""

    if not replacements:
        return raw_json
    leaves = scan_json_component_leaf_spans(raw_json)
    edits: list[tuple[int, int, str]] = []
    for ptr, _decoded, start, end in leaves:
        if ptr in replacements:
            edits.append((start, end, json.dumps(replacements[ptr], ensure_ascii=False)))
    if not edits:
        return raw_json
    edits.sort(key=lambda item: item[0])
    pieces: list[str] = []
    cursor = 0
    for start, end, repl in edits:
        if start < cursor:
            raise ValueError("Overlapping JSON component leaf edits")
        pieces.append(raw_json[cursor:start])
        pieces.append(repl)
        cursor = end
    pieces.append(raw_json[cursor:])
    patched = "".join(pieces)
    json.loads(patched)
    return patched


def build_dual_layer_snbt_json_edits(
    snbt_text: str,
    snbt_start: int,
    replacements: dict[str, str],
) -> list[tuple[int, int, str]]:
    """Map JSON leaf replacements to exact raw SNBT character spans inside *snbt_text*.

    Preserves every non-text escape (e.g. ``\\u0023``, ``\\/``), surrogate pair,
    and whitespace byte outside the authorized JSON display leaves.
    """

    if not replacements:
        return []
    decoded_json, _end, quote, char_spans = decode_snbt_string_with_spans(snbt_text, snbt_start)
    leaves = scan_json_component_leaf_spans(decoded_json)
    edits: list[tuple[int, int, str]] = []
    for ptr, _leaf_text, j_start, j_end in leaves:
        if ptr not in replacements:
            continue
        if j_start < 0 or j_end <= j_start or j_end > len(char_spans):
            raise ValueError(f"JSON leaf span out of SNBT char range: {(j_start, j_end)}")
        raw_start = char_spans[j_start][0]
        raw_end = char_spans[j_end - 1][1]
        new_json_literal = json.dumps(replacements[ptr], ensure_ascii=False)
        new_snbt_inner = encode_snbt_inner(new_json_literal, quote)
        edits.append((raw_start, raw_end, new_snbt_inner))
    return edits


def apply_snbt_span_patches(original_text: str, span_edits: list[tuple[int, int, str]]) -> str:
    """Apply non-overlapping ``(start, end, replacement_literal)`` edits cleanly."""

    if not span_edits:
        return original_text
    ordered = sorted(span_edits, key=lambda item: item[0])
    pieces: list[str] = []
    cursor = 0
    for start, end, repl in ordered:
        if start < cursor or end < start or end > len(original_text):
            raise ValueError(f"Invalid or overlapping SNBT span edit: {(start, end)}")
        pieces.append(original_text[cursor:start])
        pieces.append(repl)
        cursor = end
    pieces.append(original_text[cursor:])
    return "".join(pieces)


def snbt_non_patched_bytes_match(
    original_text: str,
    patched_text: str,
    span_edits: list[tuple[int, int, str]],
) -> bool:
    """Verify every byte outside authorized *span_edits* is 100% identical."""

    try:
        expected = apply_snbt_span_patches(original_text, span_edits)
    except ValueError:
        return False
    return patched_text == expected


# ---------------------------------------------------------------------------
# Incremental Merge for FTB Quests 1.21+ lang/zh_cn*.snbt
# ---------------------------------------------------------------------------


def _format_snbt_lang_entry(key: str, value: str | list[str], indent: str = "\t") -> str:
    enc_key = encode_snbt_key(key)
    if isinstance(value, str):
        return f"{indent}{enc_key}: {encode_snbt_string(value)}"
    if not value:
        return f"{indent}{enc_key}: [ ]"
    lines = [f"{indent}{enc_key}: ["]
    for item in value:
        lines.append(f"{indent}{indent}{encode_snbt_string(item)}")
    lines.append(f"{indent}]")
    return "\n".join(lines)


def merge_ftb_lang_snbt(
    existing_zh_text: str | None,
    new_entries: dict[str, str | list[str]],
) -> str:
    """Build or incrementally merge an FTB Quests ``lang/zh_cn*.snbt`` file.

    Preserves BOM, every pre-existing key, unknown key, and comment verbatim by
    inserting only keys not already present immediately before the root
    compound's closing ``}``.
    """

    bom = "\ufeff" if (existing_zh_text and existing_zh_text.startswith("\ufeff")) else ""
    stripped = (existing_zh_text[1:] if bom else (existing_zh_text or "")).strip()
    if not stripped:
        body = "\n".join(
            _format_snbt_lang_entry(key, new_entries[key])
            for key in sorted(new_entries.keys())
        )
        return bom + "{\n" + body + ("\n" if body else "") + "}\n"

    assert existing_zh_text is not None
    root = parse_ftb_snbt(existing_zh_text)
    existing_keys = {k for k, _, _, _ in root.entries}
    additions = {k: v for k, v in new_entries.items() if k not in existing_keys}
    if not additions:
        return existing_zh_text

    newline = "\r\n" if "\r\n" in existing_zh_text else "\n"
    close_idx = root.end - 1
    assert existing_zh_text[close_idx] == "}"
    prefix = existing_zh_text[:close_idx]
    suffix = existing_zh_text[close_idx:]
    sep = "" if (not prefix or prefix.endswith(("\n", "\r\n"))) else newline
    formatted_block = newline.join(
        _format_snbt_lang_entry(k, additions[k]).replace("\n", newline)
        for k in sorted(additions.keys())
    )
    merged = prefix + sep + formatted_block + newline + suffix
    parse_ftb_snbt(merged)
    return merged


def _snbt_node_to_plain(node: Any) -> Any:
    """Convert an SnbtNode tree to plain Python objects for structural audit."""

    if isinstance(node, SnbtString):
        return ("str", node.value)
    if isinstance(node, SnbtScalar):
        return ("scalar", node.raw)
    if isinstance(node, SnbtList):
        return ("list", node.array_prefix, [_snbt_node_to_plain(item) for item in node.items])
    if isinstance(node, SnbtCompound):
        return ("compound", [(k, _snbt_node_to_plain(v)) for k, v, _, _ in node.entries])
    return ("unknown", repr(node))


def _plain_from_lang_value(val: str | list[str]) -> Any:
    if isinstance(val, str):
        return ("str", val)
    return ("list", "", [("str", item) for item in val])


# ---------------------------------------------------------------------------
# Patchouli Inventory & Scanning
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class PatchouliDocRecord:
    modid: str
    book: str
    kind: str  # "categories" | "entries"
    rel_under_kind: str
    source_path: str
    zh_target_path: str
    raw_json: str
    data: dict[str, Any]
    protected: bool = False
    units: list[TextUnit] = field(default_factory=list)


@dataclass(slots=True)
class PatchouliInventory:
    docs: dict[str, PatchouliDocRecord] = field(default_factory=dict)
    fingerprint_entries: list[tuple[str, bytes]] = field(default_factory=list)
    protected_files: int = 0
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)


def _iter_jar_patchouli_files(
    zf: zipfile.ZipFile,
    jar_label: str,
    *,
    depth: int,
    max_depth: int,
    out_files: list[tuple[str, str, str, str, str, str, bytes]],
    warnings: list[str],
    cancel_event: Event | None = None,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TranslationPaused("已取消 Patchouli 手册扫描。")
    for name in sorted(zf.namelist()):
        if cancel_event is not None and cancel_event.is_set():
            raise TranslationPaused("已取消 Patchouli 手册扫描。")
        m = PATCHOULI_PATH_RE.match(name)
        if m:
            modid, book, locale, kind, rel_sub = (
                m.group(1),
                m.group(2),
                m.group(3).lower(),
                m.group(4).lower(),
                m.group(5),
            )
            try:
                raw = zf.read(name)
            except (OSError, KeyError, zipfile.BadZipFile) as exc:
                warnings.append(f"读取 Patchouli 文件失败：{jar_label}!/{name} ({exc})")
                continue
            out_files.append((f"{jar_label}!/{name}", modid, book, locale, kind, rel_sub, raw))
        elif depth < max_depth and name.lower().startswith("meta-inf/jars/") and name.lower().endswith(".jar"):
            try:
                nested = zf.read(name)
                with zipfile.ZipFile(io.BytesIO(nested)) as nested_zf:
                    _iter_jar_patchouli_files(
                        nested_zf,
                        f"{jar_label}!/{name}",
                        depth=depth + 1,
                        max_depth=max_depth,
                        out_files=out_files,
                        warnings=warnings,
                        cancel_event=cancel_event,
                    )
            except (OSError, zipfile.BadZipFile, KeyError):
                continue


def scan_patchouli_books(
    root: Path,
    *,
    is_instance: bool,
    exclude_output: Path | None = None,
    exclude_self_generated_names: set[str] | None = None,
    cancel_event: Event | None = None,
) -> PatchouliInventory:
    """Read-only scan of Patchouli ``en_us`` / ``zh_cn`` JSON books across mods/kubejs/resourcepacks."""

    root = root.resolve()
    mods_dir = (root / "mods") if is_instance else root
    raw_files: list[tuple[str, str, str, str, str, str, bytes]] = []
    inv = PatchouliInventory()

    if mods_dir.is_dir():
        for jar_path in sorted(p for p in mods_dir.iterdir() if p.is_file() and p.suffix.lower() == ".jar"):
            rel_label = jar_path.relative_to(root).as_posix() if jar_path.is_relative_to(root) else jar_path.name
            try:
                with zipfile.ZipFile(jar_path) as zf:
                    _iter_jar_patchouli_files(
                        zf,
                        rel_label,
                        depth=0,
                        max_depth=2,
                        out_files=raw_files,
                        warnings=inv.warnings,
                        cancel_event=cancel_event,
                    )
            except (OSError, zipfile.BadZipFile):
                continue

    if is_instance:
        kubejs_assets = root / "kubejs" / "assets"
        if kubejs_assets.is_dir():
            for jf in sorted(kubejs_assets.rglob("*.json")):
                rel_assets = "assets/" + jf.relative_to(kubejs_assets).as_posix()
                m = PATCHOULI_PATH_RE.match(rel_assets)
                if m:
                    try:
                        raw_files.append(
                            (
                                jf.relative_to(root).as_posix(),
                                m.group(1),
                                m.group(2),
                                m.group(3).lower(),
                                m.group(4).lower(),
                                m.group(5),
                                jf.read_bytes(),
                            )
                        )
                    except OSError:
                        continue

        rp_dir = root / "resourcepacks"
        excluded_resolved = exclude_output.resolve() if exclude_output is not None else None
        if rp_dir.is_dir():
            for rp in sorted(rp_dir.iterdir()):
                if excluded_resolved is not None and rp.resolve() == excluded_resolved:
                    continue
                if rp.is_file() and rp.suffix.lower() == ".zip" and zipfile.is_zipfile(rp):
                    if is_self_generated_resourcepack_zip(rp, exclude_self_generated_names):
                        continue
                    rel_rp = rp.relative_to(root).as_posix()
                    try:
                        with zipfile.ZipFile(rp) as zf:
                            for name in sorted(zf.namelist()):
                                m = PATCHOULI_PATH_RE.match(name)
                                if m and m.group(3).lower() == "zh_cn":
                                    raw_files.append(
                                        (
                                            f"{rel_rp}!/{name}",
                                            m.group(1),
                                            m.group(2),
                                            "zh_cn",
                                            m.group(4).lower(),
                                            m.group(5),
                                            zf.read(name),
                                        )
                                    )
                    except (OSError, zipfile.BadZipFile):
                        continue
                elif rp.is_dir():
                    for jf in sorted(rp.rglob("*.json")):
                        rel_inside = jf.relative_to(rp).as_posix()
                        m = PATCHOULI_PATH_RE.match(rel_inside)
                        if m and m.group(3).lower() == "zh_cn":
                            try:
                                raw_files.append(
                                    (
                                        jf.relative_to(root).as_posix(),
                                        m.group(1),
                                        m.group(2),
                                        "zh_cn",
                                        m.group(4).lower(),
                                        m.group(5),
                                        jf.read_bytes(),
                                    )
                                )
                            except OSError:
                                continue

    en_sources_by_key: dict[tuple[str, str, str, str], list[tuple[str, bytes]]] = defaultdict(list)
    zh_valid_keys: set[tuple[str, str, str, str]] = set()

    for src_label, modid, book, locale, kind, rel_sub, raw in raw_files:
        inv.fingerprint_entries.append((f"patchouli:{src_label}", raw))
        k = (modid, book, kind, rel_sub)
        if locale == "zh_cn":
            try:
                parsed = json.loads(raw.decode("utf-8-sig"))
                if isinstance(parsed, dict) and looks_like_chinese_translation(json.dumps(parsed, ensure_ascii=False)):
                    zh_valid_keys.add(k)
            except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
                pass
        else:
            en_sources_by_key[k].append((src_label, raw))

    for k in sorted(en_sources_by_key.keys()):
        modid, book, kind, rel_sub = k
        candidates = en_sources_by_key[k]
        # Skip conflicting multi-source en_us Patchouli files rather than silent overwrite
        distinct_payloads = {
            (r[3:] if r.startswith(b"\xef\xbb\xbf") else r).replace(b"\r\n", b"\n")
            for _, r in candidates
        }
        if len(distinct_payloads) > 1:
            srcs = ", ".join(s for s, _ in candidates[:3])
            inv.warnings.append(f"跳过多来源冲突的 Patchouli 英文文件：{modid}/{book}/{kind}/{rel_sub}（{srcs}）")
            continue
        src_label, raw = candidates[0]
        source_path = f"assets/{modid}/patchouli_books/{book}/en_us/{kind}/{rel_sub}"
        zh_path = f"assets/{modid}/patchouli_books/{book}/zh_cn/{kind}/{rel_sub}"
        try:
            raw_text = raw.decode("utf-8-sig")
            parsed = json.loads(raw_text)
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            inv.warnings.append(f"跳过损坏的 Patchouli JSON：{src_label} ({exc})")
            continue
        if not isinstance(parsed, dict):
            continue
        if k in zh_valid_keys:
            inv.protected_files += 1
            inv.docs[source_path] = PatchouliDocRecord(
                modid=modid,
                book=book,
                kind=kind,
                rel_under_kind=rel_sub,
                source_path=source_path,
                zh_target_path=zh_path,
                raw_json=raw_text,
                data=parsed,
                protected=True,
            )
            continue

        extracted: list[tuple[str, str]] = []
        if kind == "categories":
            for field_name in ("name", "description"):
                val = parsed.get(field_name)
                if isinstance(val, str) and _is_translatable_patchouli_text(val):
                    extracted.append((f"/{field_name}", val))
        elif kind == "entries":
            name_val = parsed.get("name")
            if isinstance(name_val, str) and _is_translatable_patchouli_text(name_val):
                extracted.append(("/name", name_val))
            pages = parsed.get("pages")
            if isinstance(pages, list):
                for p_idx, page in enumerate(pages):
                    if not isinstance(page, dict):
                        continue
                    for p_key in ("title", "subtitle", "header", "text", "title2", "text2", "footer", "link_text"):
                        p_val = page.get(p_key)
                        if isinstance(p_val, str) and _is_translatable_patchouli_text(p_val):
                            extracted.append((f"/pages/{p_idx}/{p_key}", p_val))

        if not extracted:
            continue

        doc_context = f"patchouli:{modid}:{book}:{kind}/{rel_sub}"
        doc_units: list[TextUnit] = []
        for pointer, text in extracted:
            unit = apply_unit_policy(
                TextUnit(
                    id=stable_id(source_path, FORMAT_PATCHOULI_JSON, pointer, text),
                    source_text=text,
                    file_path=source_path,
                    format=FORMAT_PATCHOULI_JSON,
                    locator=pointer,
                    context=doc_context,
                    risk_level=RiskLevel(detect_risk(text, pointer)),
                    metadata={
                        "modid": modid,
                        "modpack_book_kind": "patchouli",
                        "patchouli_book": book,
                        "patchouli_zh_path": zh_path,
                    },
                )
            )
            doc_units.append(unit)

        inv.docs[source_path] = PatchouliDocRecord(
            modid=modid,
            book=book,
            kind=kind,
            rel_under_kind=rel_sub,
            source_path=source_path,
            zh_target_path=zh_path,
            raw_json=raw_text,
            data=parsed,
            protected=False,
            units=doc_units,
        )

    if inv.docs:
        active_docs = sum(1 for d in inv.docs.values() if not d.protected)
        total_units = sum(len(d.units) for d in inv.docs.values() if not d.protected)
        inv.infos.append(
            f"检测到 Patchouli 手册：可翻 {active_docs} 个文件（{total_units} 条文本），已有中文保护 {inv.protected_files} 个文件。"
        )
    return inv


def build_patchouli_zh_json(doc: PatchouliDocRecord) -> tuple[str, dict[str, Any]] | None:
    """Build mirrored ``zh_cn`` Patchouli JSON for *doc*, preserving all non-whitelisted fields."""

    changed = False
    out = json.loads(json.dumps(doc.data))
    root_allowed = _PATCHOULI_CATEGORY_KEYS if doc.kind == "categories" else _PATCHOULI_ENTRY_ROOT_KEYS
    for unit in doc.units:
        if unit.final_target is None or unit.final_target == unit.source_text:
            continue
        parts = [p for p in unit.locator.split("/") if p != ""]
        if len(parts) == 1 and parts[0] in root_allowed:
            out[parts[0]] = unit.final_target
            changed = True
        elif (
            doc.kind == "entries"
            and len(parts) == 3
            and parts[0] == "pages"
            and parts[1].isdigit()
            and parts[2] in _PATCHOULI_PAGE_KEYS
            and isinstance(out.get("pages"), list)
        ):
            idx = int(parts[1])
            if 0 <= idx < len(out["pages"]) and isinstance(out["pages"][idx], dict):
                out["pages"][idx][parts[2]] = unit.final_target
                changed = True
    if not changed:
        return None
    return doc.zh_target_path, out


# ---------------------------------------------------------------------------
# FTB Quests Scanner (1.21+ lang/ mode & Classic Inline mode) + Quest Graph
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FtbInlineSpanTarget:
    unit: TextUnit
    snbt_start: int
    snbt_end: int
    snbt_quote: str
    raw_snbt_value: str
    json_pointer: str = ""


@dataclass(slots=True)
class FtbLangEntryTarget:
    rel_zh_path: str
    lang_key: str
    is_list: bool
    list_len: int = 0
    list_index: int = -1
    original_list: list[str] = field(default_factory=list)
    raw_value: str = ""
    json_pointer: str = ""
    unit: TextUnit | None = None


@dataclass(slots=True)
class FtbQuestsInventory:
    present: bool = False
    mode: str = "none"  # "none" | "lang" | "inline"
    fingerprint_entries: list[tuple[str, bytes]] = field(default_factory=list)
    units: list[TextUnit] = field(default_factory=list)
    inline_files: dict[str, tuple[str, list[FtbInlineSpanTarget]]] = field(default_factory=dict)
    lang_existing_zh: dict[str, str | None] = field(default_factory=dict)
    lang_existing_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    lang_targets: list[FtbLangEntryTarget] = field(default_factory=list)
    quest_graph: dict[str, dict[str, Any]] = field(default_factory=dict)
    protected_keys: int = 0
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)


def _extract_item_id_from_snbt(node: Any) -> str:
    if isinstance(node, SnbtString):
        val = node.value.strip()
        return val if ":" in val else ""
    if isinstance(node, SnbtCompound):
        id_node = node.get("id")
        if isinstance(id_node, SnbtString) and ":" in id_node.value:
            return id_node.value.strip()
    return ""


def _parse_quest_graph_from_chapters(
    quests_root: Path,
    warnings: list[str],
    lang_en_lookup: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    graph: dict[str, dict[str, Any]] = {}
    chapters_dir = quests_root / "chapters"
    if not chapters_dir.is_dir():
        return graph

    for chap_file in sorted(chapters_dir.glob("*.snbt")):
        try:
            text = chap_file.read_bytes().decode("utf-8")
            root = parse_ftb_snbt(text)
        except (OSError, UnicodeDecodeError, SnbtParseError):
            continue
        chap_id_node = root.get("id")
        chap_id = chap_id_node.value if isinstance(chap_id_node, SnbtString) else chap_file.stem
        chap_title = ""
        ct_node = root.get("title")
        if isinstance(ct_node, SnbtString):
            chap_title = ct_node.value
        elif lang_en_lookup:
            chap_title = lang_en_lookup.get(f"chapter.{chap_id}.title", "")

        quests_node = root.get("quests")
        if not isinstance(quests_node, SnbtList):
            continue
        for q_node in quests_node.items:
            if not isinstance(q_node, SnbtCompound):
                continue
            qid_node = q_node.get("id")
            if not isinstance(qid_node, SnbtString) or not qid_node.value:
                continue
            qid = qid_node.value
            q_title = ""
            qt_node = q_node.get("title")
            if isinstance(qt_node, SnbtString):
                q_title = qt_node.value
            elif lang_en_lookup:
                q_title = lang_en_lookup.get(f"quest.{qid}.title", "")

            task_items: list[str] = []
            tasks_node = q_node.get("tasks")
            if isinstance(tasks_node, SnbtList):
                for t_node in tasks_node.items:
                    if isinstance(t_node, SnbtCompound):
                        iid = _extract_item_id_from_snbt(t_node.get("item"))
                        if iid and iid not in task_items:
                            task_items.append(iid)

            reward_items: list[str] = []
            rewards_node = q_node.get("rewards")
            if isinstance(rewards_node, SnbtList):
                for r_node in rewards_node.items:
                    if isinstance(r_node, SnbtCompound):
                        iid = _extract_item_id_from_snbt(r_node.get("item"))
                        if iid and iid not in reward_items:
                            reward_items.append(iid)

            deps: list[str] = []
            deps_node = q_node.get("dependencies")
            if isinstance(deps_node, SnbtList):
                for d_node in deps_node.items:
                    if isinstance(d_node, SnbtString) and d_node.value:
                        deps.append(d_node.value)

            graph[qid] = {
                "chapter": chap_title or chap_file.stem,
                "title": q_title,
                "task_items": task_items[:6],
                "reward_items": reward_items[:4],
                "deps": deps[:4],
            }
    return graph


def attach_quest_context_hints(
    ftb_inv: FtbQuestsInventory,
    item_id_to_zh: dict[str, str],
) -> None:
    """Stamp concise read-only quest context (task items, rewards, deps) onto quest units."""

    if not ftb_inv.units or not ftb_inv.quest_graph:
        return

    def _resolve_item(item_id: str) -> str:
        zh = item_id_to_zh.get(item_id)
        return f"{item_id}={zh}" if zh else item_id

    for unit in ftb_inv.units:
        qid = str(unit.metadata.get("ftb_quest_id") or "")
        if not qid or qid not in ftb_inv.quest_graph:
            continue
        info = ftb_inv.quest_graph[qid]
        parts: list[str] = []
        if info.get("chapter"):
            parts.append(f"章节:{info['chapter'][:32]}")
        if info.get("task_items"):
            parts.append("目标物品:" + "、".join(_resolve_item(i) for i in info["task_items"][:4]))
        if info.get("reward_items"):
            parts.append("奖励:" + "、".join(_resolve_item(i) for i in info["reward_items"][:3]))
        dep_titles: list[str] = []
        for dep_id in info.get("deps") or []:
            dep_info = ftb_inv.quest_graph.get(dep_id)
            if dep_info and dep_info.get("title"):
                dep_titles.append(dep_info["title"][:28])
        if dep_titles:
            parts.append("前置任务:" + "、".join(dep_titles[:3]))
        if parts:
            unit.metadata["quest_context_hint"] = "；".join(parts)[:220]


def _build_units_for_snbt_string(
    *,
    rel_file: str,
    base_locator: str,
    context: str,
    raw_value: str,
    quest_id: str = "",
) -> list[tuple[TextUnit, str]]:
    out: list[tuple[TextUnit, str]] = []
    if component_document(raw_value) is not None:
        leaves = scan_json_component_leaf_spans(raw_value)
        for ptr, leaf_text, _s, _e in leaves:
            if not _is_translatable_ftbquest_text(leaf_text):
                continue
            loc = f"{base_locator}|json:{ptr}"
            unit = apply_unit_policy(
                TextUnit(
                    id=stable_id(rel_file, FORMAT_FTBQUESTS_SNBT, loc, leaf_text),
                    source_text=leaf_text,
                    file_path=rel_file,
                    format=FORMAT_FTBQUESTS_SNBT,
                    locator=loc,
                    context=context,
                    risk_level=RiskLevel(detect_risk(leaf_text, loc)),
                    metadata={
                        "modpack_book_kind": "ftbquests",
                        "ftb_quest_id": quest_id,
                        "ftb_embedded_json": True,
                    },
                )
            )
            out.append((unit, ptr))
        return out

    if not _is_translatable_ftbquest_text(raw_value):
        return []
    unit = apply_unit_policy(
        TextUnit(
            id=stable_id(rel_file, FORMAT_FTBQUESTS_SNBT, base_locator, raw_value),
            source_text=raw_value,
            file_path=rel_file,
            format=FORMAT_FTBQUESTS_SNBT,
            locator=base_locator,
            context=context,
            risk_level=RiskLevel(detect_risk(raw_value, base_locator)),
            metadata={
                "modpack_book_kind": "ftbquests",
                "ftb_quest_id": quest_id,
            },
        )
    )
    out.append((unit, ""))
    return out


def _quest_id_from_lang_key(lang_key: str) -> str:
    m = re.match(r"^quest\.([A-Za-z0-9_]+)\.", lang_key)
    return m.group(1) if m else ""


def _scan_ftb_lang_mode(root: Path, quests_root: Path, inv: FtbQuestsInventory) -> None:
    lang_dir = quests_root / "lang"
    en_files: list[tuple[Path, Path]] = []
    top_en = lang_dir / "en_us.snbt"
    if top_en.is_file():
        en_files.append((top_en, lang_dir / "zh_cn.snbt"))
    en_sub = lang_dir / "en_us"
    if en_sub.is_dir():
        for sf in sorted(en_sub.rglob("*.snbt")):
            rel_under = sf.relative_to(en_sub)
            en_files.append((sf, lang_dir / "zh_cn" / rel_under))

    lang_en_lookup: dict[str, str] = {}

    for en_file, zh_file in en_files:
        rel_en = en_file.relative_to(root).as_posix()
        rel_zh = zh_file.relative_to(root).as_posix()
        try:
            en_text = en_file.read_bytes().decode("utf-8")
            en_root = parse_ftb_snbt(en_text)
        except (OSError, UnicodeDecodeError, SnbtParseError) as exc:
            inv.warnings.append(f"跳过无法解析的 FTB Quests 语言表：{rel_en} ({exc})")
            continue

        existing_zh_text: str | None = None
        existing_zh_keys: dict[str, Any] = {}
        if zh_file.is_file():
            try:
                raw_zh = zh_file.read_bytes().decode("utf-8")
                bom = "\ufeff" if raw_zh.startswith("\ufeff") else ""
                if not (raw_zh[1:] if bom else raw_zh).strip():
                    # Empty / whitespace-only zh_cn.snbt: treat as empty map so merge works cleanly
                    existing_zh_text = bom or None
                    existing_zh_keys = {}
                else:
                    zh_root = parse_ftb_snbt(raw_zh)
                    existing_zh_text = raw_zh
                    for k, v_node, _, _ in zh_root.entries:
                        existing_zh_keys[k] = _snbt_node_to_plain(v_node)
            except (OSError, UnicodeDecodeError, SnbtParseError) as exc:
                inv.warnings.append(f"已有中文任务语言表解析失败，跳过整个文件以避免覆盖丢失：{rel_zh} ({exc})")
                continue

        inv.lang_existing_zh[rel_zh] = existing_zh_text
        inv.lang_existing_map[rel_zh] = existing_zh_keys

        for k, v_node, _, _ in en_root.entries:
            if isinstance(v_node, SnbtString):
                lang_en_lookup[k] = v_node.value
            if k in existing_zh_keys:
                inv.protected_keys += 1
                continue
            qid = _quest_id_from_lang_key(k)
            ctx = f"ftbquest:{qid}" if qid else f"ftblang:{rel_en}"
            # Strict structural key-pattern + node-type whitelist (rejects arbitrary unknown keys)
            if isinstance(v_node, SnbtString) and (
                _FTB_LANG_STRING_KEY_RE.fullmatch(k) or _FTB_LANG_LIST_KEY_RE.fullmatch(k)
            ):
                for unit, ptr in _build_units_for_snbt_string(
                    rel_file=rel_en,
                    base_locator=f"key:{k}",
                    context=ctx,
                    raw_value=v_node.value,
                    quest_id=qid,
                ):
                    inv.units.append(unit)
                    inv.lang_targets.append(
                        FtbLangEntryTarget(
                            rel_zh_path=rel_zh,
                            lang_key=k,
                            is_list=False,
                            raw_value=v_node.value,
                            json_pointer=ptr,
                            unit=unit,
                        )
                    )
            elif (
                isinstance(v_node, SnbtList)
                and _FTB_LANG_LIST_KEY_RE.fullmatch(k)
                and all(isinstance(it, SnbtString) for it in v_node.items)
            ):
                orig_list = [it.value for it in v_node.items]
                for idx, item_node in enumerate(v_node.items):
                    for unit, ptr in _build_units_for_snbt_string(
                        rel_file=rel_en,
                        base_locator=f"key:{k}[{idx}]",
                        context=ctx,
                        raw_value=item_node.value,
                        quest_id=qid,
                    ):
                        inv.units.append(unit)
                        inv.lang_targets.append(
                            FtbLangEntryTarget(
                                rel_zh_path=rel_zh,
                                lang_key=k,
                                is_list=True,
                                list_len=len(orig_list),
                                list_index=idx,
                                original_list=orig_list,
                                raw_value=item_node.value,
                                json_pointer=ptr,
                                unit=unit,
                            )
                        )

    inv.quest_graph = _parse_quest_graph_from_chapters(quests_root, inv.warnings, lang_en_lookup=lang_en_lookup)

    residual_inline = 0
    chapters_dir = quests_root / "chapters"
    if chapters_dir.is_dir():
        for cf in sorted(chapters_dir.glob("*.snbt")):
            try:
                croot = parse_ftb_snbt(cf.read_bytes().decode("utf-8"))
            except (OSError, UnicodeDecodeError, SnbtParseError):
                continue
            qlist = croot.get("quests")
            if isinstance(qlist, SnbtList):
                for qn in qlist.items:
                    if not isinstance(qn, SnbtCompound):
                        continue
                    for fn in ("title", "subtitle"):
                        fv = qn.get(fn)
                        if isinstance(fv, SnbtString) and _is_translatable_ftbquest_text(fv.value):
                            residual_inline += 1
                    dv = qn.get("description")
                    if isinstance(dv, SnbtList):
                        for line_node in dv.items:
                            if isinstance(line_node, SnbtString) and _is_translatable_ftbquest_text(line_node.value):
                                residual_inline += 1
    if residual_inline:
        inv.infos.append(
            f"检测到 FTB Quests 原生 lang/ 模式中仍有 {residual_inline} 条内联英文文本残留在 chapters/*.snbt（按安全约定仅输出 lang/zh_cn，不自动双写）。"
        )


def _scan_ftb_inline_mode(root: Path, quests_root: Path, inv: FtbQuestsInventory) -> None:
    targets_to_scan: list[tuple[Path, str]] = []
    if (quests_root / "data.snbt").is_file():
        targets_to_scan.append((quests_root / "data.snbt", "data"))
    if (quests_root / "chapter_groups.snbt").is_file():
        targets_to_scan.append((quests_root / "chapter_groups.snbt", "chapter_groups"))
    if (quests_root / "chapters").is_dir():
        for p in sorted((quests_root / "chapters").glob("*.snbt")):
            targets_to_scan.append((p, "chapter"))
    if (quests_root / "reward_tables").is_dir():
        for p in sorted((quests_root / "reward_tables").glob("*.snbt")):
            targets_to_scan.append((p, "reward_table"))

    for file_path, kind in targets_to_scan:
        rel_file = file_path.relative_to(root).as_posix()
        try:
            # Preserve BOM verbatim so node.start/node.end match raw_text offsets exactly
            raw_text = file_path.read_bytes().decode("utf-8")
            parsed = parse_ftb_snbt(raw_text)
        except (OSError, UnicodeDecodeError, SnbtParseError) as exc:
            inv.warnings.append(f"跳过无法严格解析的 FTB Quests SNBT 文件：{rel_file} ({exc})")
            continue

        file_targets: list[FtbInlineSpanTarget] = []

        def _collect_str(node: Any, locator: str, context: str, quest_id: str = "") -> None:
            if not isinstance(node, SnbtString):
                return
            for unit, ptr in _build_units_for_snbt_string(
                rel_file=rel_file,
                base_locator=locator,
                context=context,
                raw_value=node.value,
                quest_id=quest_id,
            ):
                inv.units.append(unit)
                file_targets.append(
                    FtbInlineSpanTarget(
                        unit=unit,
                        snbt_start=node.start,
                        snbt_end=node.end,
                        snbt_quote=node.quote,
                        raw_snbt_value=node.value,
                        json_pointer=ptr,
                    )
                )

        if kind == "data":
            _collect_str(parsed.get("title"), "data.title", "ftbdata")
            _collect_str(parsed.get("lock_message"), "data.lock_message", "ftbdata")

        elif kind == "chapter_groups":
            groups_node = parsed.get("chapter_groups")
            if isinstance(groups_node, SnbtList):
                for idx, g_node in enumerate(groups_node.items):
                    if not isinstance(g_node, SnbtCompound):
                        continue
                    gid_node = g_node.get("id")
                    gid = gid_node.value if isinstance(gid_node, SnbtString) and gid_node.value else str(idx)
                    _collect_str(g_node.get("title"), f"chapter_group:{gid}.title", "ftbchapter_groups")

        elif kind == "reward_table":
            rt_id_node = parsed.get("id")
            rt_id = rt_id_node.value if isinstance(rt_id_node, SnbtString) and rt_id_node.value else file_path.stem
            _collect_str(parsed.get("title"), f"reward_table:{rt_id}.title", f"ftbreward:{rt_id}")

        elif kind == "chapter":
            chap_id_node = parsed.get("id")
            chap_id = chap_id_node.value if isinstance(chap_id_node, SnbtString) and chap_id_node.value else file_path.stem
            chap_ctx = f"ftbchapter:{chap_id}"
            _collect_str(parsed.get("title"), f"chapter:{chap_id}.title", chap_ctx)
            sub_node = parsed.get("subtitle")
            if isinstance(sub_node, SnbtString):
                _collect_str(sub_node, f"chapter:{chap_id}.subtitle", chap_ctx)
            elif isinstance(sub_node, SnbtList):
                for s_idx, item in enumerate(sub_node.items):
                    _collect_str(item, f"chapter:{chap_id}.subtitle[{s_idx}]", chap_ctx)

            images_node = parsed.get("images")
            if isinstance(images_node, SnbtList):
                for i_idx, img_node in enumerate(images_node.items):
                    if not isinstance(img_node, SnbtCompound):
                        continue
                    hover_node = img_node.get("hover")
                    if isinstance(hover_node, SnbtList):
                        for h_idx, h_item in enumerate(hover_node.items):
                            _collect_str(h_item, f"chapter:{chap_id}.image[{i_idx}].hover[{h_idx}]", chap_ctx)

            quests_node = parsed.get("quests")
            if isinstance(quests_node, SnbtList):
                for q_idx, q_node in enumerate(quests_node.items):
                    if not isinstance(q_node, SnbtCompound):
                        continue
                    qid_node = q_node.get("id")
                    qid = qid_node.value if isinstance(qid_node, SnbtString) and qid_node.value else f"idx{q_idx}"
                    q_ctx = f"ftbquest:{qid}"
                    _collect_str(q_node.get("title"), f"quest:{qid}.title", q_ctx, quest_id=qid)
                    _collect_str(q_node.get("subtitle"), f"quest:{qid}.subtitle", q_ctx, quest_id=qid)
                    desc_node = q_node.get("description")
                    if isinstance(desc_node, SnbtList):
                        for d_idx, d_item in enumerate(desc_node.items):
                            _collect_str(d_item, f"quest:{qid}.description[{d_idx}]", q_ctx, quest_id=qid)
                    tasks_node = q_node.get("tasks")
                    if isinstance(tasks_node, SnbtList):
                        for t_idx, t_node in enumerate(tasks_node.items):
                            if not isinstance(t_node, SnbtCompound):
                                continue
                            tid_node = t_node.get("id")
                            tid = tid_node.value if isinstance(tid_node, SnbtString) and tid_node.value else str(t_idx)
                            _collect_str(t_node.get("title"), f"quest:{qid}.task:{tid}.title", q_ctx, quest_id=qid)
                    rewards_node = q_node.get("rewards")
                    if isinstance(rewards_node, SnbtList):
                        for r_idx, r_node in enumerate(rewards_node.items):
                            if not isinstance(r_node, SnbtCompound):
                                continue
                            rid_node = r_node.get("id")
                            rid = rid_node.value if isinstance(rid_node, SnbtString) and rid_node.value else str(r_idx)
                            _collect_str(r_node.get("title"), f"quest:{qid}.reward:{rid}.title", q_ctx, quest_id=qid)

        if file_targets:
            inv.inline_files[rel_file] = (raw_text, file_targets)

    inv.quest_graph = _parse_quest_graph_from_chapters(quests_root, inv.warnings)


def detect_ftbquests_dir(root: Path) -> bool:
    """True when *root* contains an FTB Quests ``config/ftbquests/quests/`` directory."""

    quests_dir = Path(root) / "config" / "ftbquests" / "quests"
    return quests_dir.is_dir()


def scan_ftbquests(root: Path, *, cancel_event: Event | None = None) -> FtbQuestsInventory:
    """Read-only scan of ``config/ftbquests/quests/`` (1.21+ ``lang/`` or classic inline)."""

    root = root.resolve()
    quests_root = root / "config" / "ftbquests" / "quests"
    inv = FtbQuestsInventory()
    if not quests_root.is_dir():
        return inv

    inv.present = True
    for sf in sorted(quests_root.rglob("*.snbt")):
        if cancel_event is not None and cancel_event.is_set():
            raise TranslationPaused("已取消 FTB Quests 扫描。")
        if sf.is_file():
            try:
                inv.fingerprint_entries.append((f"ftb:{sf.relative_to(root).as_posix()}", sf.read_bytes()))
            except OSError:
                continue

    lang_dir = quests_root / "lang"
    has_lang_en = (lang_dir / "en_us.snbt").is_file() or (
        (lang_dir / "en_us").is_dir() and any((lang_dir / "en_us").rglob("*.snbt"))
    )
    if has_lang_en:
        inv.mode = "lang"
        _scan_ftb_lang_mode(root, quests_root, inv)
        inv.infos.append(
            f"检测到 FTB Quests 1.21+ 原生 lang/ 任务书：待译 {len(inv.units)} 条，已有中文保护 {inv.protected_keys} 键。"
        )
    else:
        inv.mode = "inline"
        _scan_ftb_inline_mode(root, quests_root, inv)
        inv.infos.append(
            f"检测到 FTB Quests 内联任务书：待译 {len(inv.units)} 条（{len(inv.inline_files)} 个 SNBT 文件）。"
        )
    return inv


# ---------------------------------------------------------------------------
# FTB Quests Output Builder + Independent Structural/Byte Audit
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FtbRenderedOutputs:
    files: dict[str, str] = field(default_factory=dict)
    inline_audit: dict[str, tuple[str, list[tuple[int, int, str]]]] = field(default_factory=dict)
    lang_audit: dict[str, dict[str, str | list[str]]] = field(default_factory=dict)
    written_units: list[TextUnit] = field(default_factory=list)


def build_ftbquests_outputs(inv: FtbQuestsInventory) -> FtbRenderedOutputs:
    """Render translated FTB Quests SNBT files (incremental lang merge OR dual-layer byte-exact span patch)."""

    rendered = FtbRenderedOutputs()
    if not inv.present:
        return rendered

    if inv.mode == "lang":
        grouped: dict[tuple[str, str], list[FtbLangEntryTarget]] = defaultdict(list)
        for t in inv.lang_targets:
            grouped[(t.rel_zh_path, t.lang_key)].append(t)

        entries_by_file: dict[str, dict[str, str | list[str]]] = defaultdict(dict)
        units_by_file: dict[str, list[TextUnit]] = defaultdict(list)

        for (rel_zh, lang_key), targets in sorted(grouped.items()):
            first = targets[0]
            if not first.is_list:
                active_repls: dict[str, str] = {}
                plain_target: str | None = None
                used_units: list[TextUnit] = []
                for t in targets:
                    u = t.unit
                    if u is None or u.final_target is None or u.final_target == u.source_text:
                        continue
                    used_units.append(u)
                    if t.json_pointer:
                        active_repls[t.json_pointer] = u.final_target
                    else:
                        plain_target = u.final_target
                if not used_units:
                    continue
                if active_repls:
                    entries_by_file[rel_zh][lang_key] = patch_json_component_leaves(first.raw_value, active_repls)
                elif plain_target is not None:
                    entries_by_file[rel_zh][lang_key] = plain_target
                units_by_file[rel_zh].extend(used_units)
            else:
                out_list = list(first.original_list)
                by_idx: dict[int, list[FtbLangEntryTarget]] = defaultdict(list)
                for t in targets:
                    by_idx[t.list_index].append(t)
                any_changed = False
                used_units = []
                for idx, idx_targets in sorted(by_idx.items()):
                    if idx < 0 or idx >= len(out_list):
                        continue
                    active_repls = {}
                    plain_target = None
                    for t in idx_targets:
                        u = t.unit
                        if u is None or u.final_target is None or u.final_target == u.source_text:
                            continue
                        used_units.append(u)
                        if t.json_pointer:
                            active_repls[t.json_pointer] = u.final_target
                        else:
                            plain_target = u.final_target
                    if active_repls:
                        out_list[idx] = patch_json_component_leaves(idx_targets[0].raw_value, active_repls)
                        any_changed = True
                    elif plain_target is not None:
                        out_list[idx] = plain_target
                        any_changed = True
                if any_changed:
                    entries_by_file[rel_zh][lang_key] = out_list
                    units_by_file[rel_zh].extend(used_units)

        for rel_zh, new_entries in sorted(entries_by_file.items()):
            if not new_entries:
                continue
            existing_text = inv.lang_existing_zh.get(rel_zh)
            merged_text = merge_ftb_lang_snbt(existing_text, new_entries)
            rendered.files[rel_zh] = merged_text
            rendered.lang_audit[rel_zh] = new_entries
            rendered.written_units.extend(units_by_file[rel_zh])
        return rendered

    if inv.mode == "inline":
        for rel_file, (orig_text, targets) in sorted(inv.inline_files.items()):
            by_span: dict[tuple[int, int, str], list[FtbInlineSpanTarget]] = defaultdict(list)
            for t in targets:
                by_span[(t.snbt_start, t.snbt_end, t.snbt_quote)].append(t)

            span_edits: list[tuple[int, int, str]] = []
            used_units: list[TextUnit] = []
            for (start, end, quote), span_targets in sorted(by_span.items()):
                json_repls: dict[str, str] = {}
                plain_val: str | None = None
                span_units: list[TextUnit] = []
                for t in span_targets:
                    u = t.unit
                    if u.final_target is None or u.final_target == u.source_text:
                        continue
                    span_units.append(u)
                    if t.json_pointer:
                        json_repls[t.json_pointer] = u.final_target
                    else:
                        plain_val = u.final_target
                if not span_units:
                    continue
                if json_repls:
                    # True dual-layer byte-exact edits: patch ONLY authorized JSON leaf raw ranges inside SNBT!
                    leaf_edits = build_dual_layer_snbt_json_edits(orig_text, start, json_repls)
                    if not leaf_edits:
                        continue
                    span_edits.extend(leaf_edits)
                elif plain_val is not None:
                    span_edits.append((start, end, encode_snbt_string(plain_val, quote)))
                else:
                    continue
                used_units.extend(span_units)

            if not span_edits:
                continue
            patched_text = apply_snbt_span_patches(orig_text, span_edits)
            rendered.files[rel_file] = patched_text
            rendered.inline_audit[rel_file] = (orig_text, span_edits)
            rendered.written_units.extend(used_units)
        return rendered

    return rendered


def _json_strict_equal(a: Any, b: Any) -> bool:
    """Recursive JSON equality enforcing strict types (so ``True != 1`` and ``False != 0``)."""

    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return False
        return all(_json_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(_json_strict_equal(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def audit_patchouli_in_zip(
    zf: zipfile.ZipFile,
    expected_patchouli: dict[str, dict[str, Any]],
    docs_by_zh_path: dict[str, PatchouliDocRecord],
    validate_fn: Any,
) -> tuple[list[dict[str, str]], int, int]:
    """Independent read-back audit of Patchouli ``zh_cn`` JSON files inside a resource pack ZIP."""

    errors: list[dict[str, str]] = []
    files_checked = 0
    keys_verified = 0
    names = set(zf.namelist())

    # Reject any unauthorized extra Patchouli files present in the ZIP
    for name in sorted(names):
        if PATCHOULI_PATH_RE.match(name) and name not in expected_patchouli:
            errors.append({"file": name, "category": "patchouli", "message": f"包含未授权的 Patchouli 文件：{name}"})

    for rel_zh, _expected_obj in sorted(expected_patchouli.items()):
        if rel_zh not in names:
            errors.append({"file": rel_zh, "category": "patchouli", "message": f"缺失预期 Patchouli 文件：{rel_zh}"})
            continue
        files_checked += 1
        try:
            actual = json.loads(zf.read(rel_zh).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            errors.append({"file": rel_zh, "category": "patchouli", "message": f"Patchouli JSON 损坏：{exc}"})
            continue
        doc = docs_by_zh_path.get(rel_zh)
        if doc is None:
            errors.append({"file": rel_zh, "category": "patchouli", "message": "包含未授权的 Patchouli 文件"})
            continue

        # Independently derive the exact allowed JSON from doc.data + validated authorized units
        recomputed = build_patchouli_zh_json(doc)
        if recomputed is None or not _json_strict_equal(actual, recomputed[1]):
            errors.append({"file": rel_zh, "category": "patchouli", "message": "Patchouli 输出 JSON 含未授权字段/类型改写或与预期不一致"})
            continue

        # Explicitly verify every non-whitelisted top-level and page-level field matches doc.data (type-strict)
        root_allowed = _PATCHOULI_CATEGORY_KEYS if doc.kind == "categories" else _PATCHOULI_ENTRY_ROOT_KEYS
        for key, orig_val in doc.data.items():
            if key == "pages" and isinstance(orig_val, list):
                actual_pages = actual.get("pages")
                if not isinstance(actual_pages, list) or len(actual_pages) != len(orig_val):
                    errors.append({"file": rel_zh, "category": "patchouli", "message": "Patchouli pages 数组长度被改写"})
                    continue
                for p_idx, (orig_p, act_p) in enumerate(zip(orig_val, actual_pages, strict=True)):
                    if isinstance(orig_p, dict) and isinstance(act_p, dict):
                        if set(act_p.keys()) != set(orig_p.keys()):
                            errors.append({"file": rel_zh, "category": "patchouli", "message": f"pages[{p_idx}] 字段集合被改动"})
                        for pk, pv in orig_p.items():
                            if pk not in _PATCHOULI_PAGE_KEYS and not _json_strict_equal(act_p.get(pk), pv):
                                errors.append({"file": rel_zh, "category": "patchouli", "message": f"pages[{p_idx}].{pk} 非白名单字段或类型被改动"})
                    elif not _json_strict_equal(act_p, orig_p):
                        errors.append({"file": rel_zh, "category": "patchouli", "message": f"pages[{p_idx}] 非对象项被改动"})
            elif key not in root_allowed and not _json_strict_equal(actual.get(key), orig_val):
                errors.append({"file": rel_zh, "category": "patchouli", "message": f"非白名单字段或类型被改动：{key}"})

        for unit in doc.units:
            if unit.final_target is None or unit.final_target == unit.source_text:
                continue
            validated, reason = validate_fn(unit, unit.final_target)
            if validated != unit.final_target or reason is not None:
                errors.append(
                    {
                        "file": rel_zh,
                        "category": "patchouli",
                        "message": f"{unit.locator} 未通过发布复验：{reason or 'mismatch'}",
                    }
                )
                continue
            keys_verified += 1
    return errors, files_checked, keys_verified


def audit_ftbquests_in_zip(
    zf: zipfile.ZipFile,
    ftb_inv: FtbQuestsInventory,
    rendered: FtbRenderedOutputs,
    validate_fn: Any,
) -> tuple[list[dict[str, str]], int, int]:
    """Independent read-back structural, byte-preservation & key-set audit of FTB Quests SNBT files.

    Re-derives the exact authorized file set, span edits, and lang additions
    directly from *ftb_inv* so caller-constructed *rendered* cannot authorize
    extra files or tampered values.
    """

    errors: list[dict[str, str]] = []
    files_checked = 0
    keys_verified = 0
    names = set(zf.namelist())

    # Independently derive authorized outputs from ftb_inv
    expected = build_ftbquests_outputs(ftb_inv)
    if set(rendered.files.keys()) != set(expected.files.keys()):
        errors.append({"file": "config/ftbquests/", "category": "ftbquests", "message": "声明写出的 FTB Quests 文件集合与授权推导不一致"})

    # Reject any unexpected extra files under config/ftbquests/
    for name in sorted(names):
        if name.lower().startswith("config/ftbquests/") and name not in expected.files:
            errors.append({"file": name, "category": "ftbquests", "message": f"包含未授权的 FTB Quests 输出文件：{name}"})

    for rel_path, expected_text in sorted(expected.files.items()):
        if rel_path not in names:
            errors.append({"file": rel_path, "category": "ftbquests", "message": f"缺失预期 FTB Quests 文件：{rel_path}"})
            continue
        files_checked += 1
        try:
            actual_text = zf.read(rel_path).decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append({"file": rel_path, "category": "ftbquests", "message": f"读取 SNBT 失败：{exc}"})
            continue
        if actual_text != expected_text:
            errors.append({"file": rel_path, "category": "ftbquests", "message": "输出 SNBT 与独立推导结果不一致"})
            continue
        try:
            parsed_actual = parse_ftb_snbt(actual_text)
        except SnbtParseError as exc:
            errors.append({"file": rel_path, "category": "ftbquests", "message": f"输出 SNBT 语法无效：{exc}"})
            continue

        if ftb_inv.mode == "inline":
            if rel_path not in expected.inline_audit:
                errors.append({"file": rel_path, "category": "ftbquests", "message": "缺少内联 SNBT 审计基线"})
                continue
            orig_text, span_edits = expected.inline_audit[rel_path]
            if not snbt_non_patched_bytes_match(orig_text, actual_text, span_edits):
                errors.append({"file": rel_path, "category": "ftbquests", "message": "授权区间外原始字节发生变动"})
            try:
                parsed_orig = parse_ftb_snbt(orig_text)
                if not _snbt_structure_compatible(parsed_orig, parsed_actual):
                    errors.append({"file": rel_path, "category": "ftbquests", "message": "SNBT 节点结构/类型/数组长度发生变化"})
            except SnbtParseError:
                errors.append({"file": rel_path, "category": "ftbquests", "message": "原 SNBT 复验解析失败"})
        elif ftb_inv.mode == "lang":
            if rel_path not in expected.lang_audit:
                errors.append({"file": rel_path, "category": "ftbquests", "message": "缺少 lang SNBT 审计基线"})
                continue
            actual_map = {k: _snbt_node_to_plain(v) for k, v, _, _ in parsed_actual.entries}
            existing_map = ftb_inv.lang_existing_map.get(rel_path, {})
            new_map = expected.lang_audit[rel_path]
            expected_keys = set(existing_map.keys()) | set(new_map.keys())
            if set(actual_map.keys()) != expected_keys:
                errors.append({"file": rel_path, "category": "ftbquests", "message": "语言表键集合与预期不一致"})
            for orig_k, orig_plain in existing_map.items():
                if actual_map.get(orig_k) != orig_plain:
                    errors.append(
                        {
                            "file": rel_path,
                            "category": "ftbquests",
                            "message": f"已有中文任务键被丢失或改写：{orig_k}",
                        }
                    )
            for new_k, new_val in new_map.items():
                if new_k in existing_map:
                    continue
                if actual_map.get(new_k) != _plain_from_lang_value(new_val):
                    errors.append(
                        {
                            "file": rel_path,
                            "category": "ftbquests",
                            "message": f"新增任务键写入值与预期不符：{new_k}",
                        }
                    )
        else:
            errors.append({"file": rel_path, "category": "ftbquests", "message": f"未知 FTB Quests 模式：{ftb_inv.mode}"})

    for unit in expected.written_units:
        validated, reason = validate_fn(unit, unit.final_target)
        if validated != unit.final_target or reason is not None:
            errors.append(
                {
                    "file": unit.file_path,
                    "category": "ftbquests",
                    "message": f"{unit.locator} 未通过发布复验：{reason or 'mismatch'}",
                }
            )
            continue
        keys_verified += 1

    return errors, files_checked, keys_verified


def _snbt_structure_compatible(a: Any, b: Any) -> bool:
    """True when two SNBT ASTs have identical node types, compound keys, and list lengths."""

    if type(a) is not type(b):
        return False
    if isinstance(a, SnbtScalar):
        return a.raw == b.raw
    if isinstance(a, SnbtString):
        return True
    if isinstance(a, SnbtList):
        if a.array_prefix != b.array_prefix or len(a.items) != len(b.items):
            return False
        return all(_snbt_structure_compatible(x, y) for x, y in zip(a.items, b.items, strict=True))
    if isinstance(a, SnbtCompound):
        if len(a.entries) != len(b.entries):
            return False
        return all(
            ka == kb and _snbt_structure_compatible(va, vb)
            for (ka, va, _, _), (kb, vb, _, _) in zip(a.entries, b.entries, strict=True)
        )
    return False
