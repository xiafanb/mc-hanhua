"""Content checks shared by extraction, reuse and publication.

These are conservative, observable checks, not a proof of translation meaning.
Dense ciphertext is held for review; an ordinary uppercase label is not.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable

from .instruction_semantics import equivalent_exception, instruction_reason
from .models import TextUnit, structured_locator

_ARTIFACT_PATTERNS = (
    re.compile(r"\[动态显示内容\]"),
    re.compile(r"@@(?:\d+|OK)@@"),
    re.compile(r"\[page=(?:\d+|未知)\]"),
    re.compile(r"```"),
    re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__"),
)
_ACTION_VERBS = r"(?:press|click|push|pull|open|close|break|destroy|place|enter|leave|use|touch|activate)"
_NUMBERED_PROHIBITION = re.compile(
    r"(?<![\w.])([0-9]{1,3})[.)]\s+(?:please\s+)?"
    r"(?:do\s+not|don['’]t|never|you\s+(?:may|must)\s+not)\s+"
    rf"(?:{_ACTION_VERBS}|modify|change)\b",
    re.IGNORECASE,
)
_RULE_LABEL = re.compile(r"(?<![0-9.])([0-9]{1,3})[.．、)）](?![0-9])")
_NEGATIVE_ACTION = re.compile(
    r"^\s*(?:please\s+)?(?:do\s+not|don't|never)\s+"
    rf"{_ACTION_VERBS}\b",
    re.IGNORECASE,
)
_CHINESE_NEGATIVE = re.compile(r"不|勿|别|禁止|严禁|切忌|避免|以免|免得|免于|防止|杜绝|无需|不能|并非|绝非")
_CONSONANT_RUN = re.compile(r"[B-DF-HJ-NP-TV-Z]{5,}")
_PARAGRAPH_BREAK = re.compile(r"\r?\n(?:[ \t]*\r?\n)+")
_FIGURE_ROW = re.compile(r"[ \t\[\]{}()/\\|+_=.<>\-Xx\u2500-\u257f\u23af]+")
_FIGURE_EDGE = re.compile(r"[\[\]/\\|+\u2500-\u257f\u23af]")
_FIGURE_LABEL = re.compile(r"([ \t]*[\[\]/\\|+\u2500-\u257f\u23af]+[ \t]{2,})(?=\w)")
_SOURCE_STEP = re.compile(r"\bStep[ \t]+([0-9]+)[ \t]*[:：]", re.IGNORECASE)
_TARGET_STEP = re.compile(r"(?:第[ \t]*([0-9]+)[ \t]*步|步骤[ \t]*([0-9]+))[ \t]*[:：]")
_STEP_NEGATION = re.compile(r"\b(?:without|never|do\s+not|don't)\b", re.IGNORECASE)
_LORE_CONTROL = re.compile(r"^\s*On[ \t]+(Punch|Use)[ \t]*[:：]", re.IGNORECASE)
_CONTROL_TRANSLATIONS = {
    "punch": re.compile(r"^\s*(?:攻击|出拳|挥拳|挥击|按(?:下)?攻击键|左键(?:点击)?)(?:时)?[ \t]*[:：]"),
    "use": re.compile(r"^\s*(?:使用|按(?:下)?使用键|右键(?:点击)?)(?:时)?[ \t]*[:：]"),
}
_LORE_ELEMENTS = {
    "fire": ("火焰", "烈焰", "火"),
    "ice": ("寒冰", "冰霜", "冰"),
    "lightning": ("闪电", "雷电", "雷霆"),
}


def lore_element_labels(unit: TextUnit) -> tuple[str, ...]:
    return _LORE_ELEMENTS.get(unit.source_text.strip().lower(), ()) if unit.metadata.get("lore_element_color") else ()


def lore_element_reason(unit: TextUnit, target: str) -> str | None:
    labels = lore_element_labels(unit)
    if labels and target != unit.source_text and target.strip() not in labels:
        return "lore_element_color"
    return None


def mark_lore_element_colors(parts: list[tuple[str, dict]], complete: str | None) -> None:
    """Mark a final element word in a static, contrasting-color power phrase."""
    if not complete or "\n" in complete or len(parts) < 2 or any(
        "component_style" not in attrs or attrs.get("component_interactive") for _, attrs in parts
    ):
        return
    last_text, last_attrs = parts[-1]
    element = last_text.strip().lower()
    if element not in _LORE_ELEMENTS or not re.search(rf"\b(?:the )?power of\s+{element}[.!]?\s*$", complete, re.IGNORECASE):
        return
    color = json.loads(last_attrs["component_style"]).get("color")
    if color and any(json.loads(attrs["component_style"]).get("color") != color for _, attrs in parts[:-1]):
        last_attrs["lore_element_color"] = True


def book_paragraphs(text: str) -> list[str]:
    return [part for part in _PARAGRAPH_BREAK.split(text.strip()) if part.strip()]


def book_figure_prefixes(text: str) -> dict[int, str]:
    """Recognize multi-row drawings, with optional labels after fixed padding."""
    lines = text.splitlines()
    rows = {index: line for index, line in enumerate(lines)
            if _FIGURE_ROW.fullmatch(line) and _FIGURE_EDGE.search(line)}
    if len(rows) < 3 or not any(i + 1 in rows and i + 2 in rows for i in rows):
        return {}
    for index in range(min(rows), min(len(lines), max(rows) + 2)):
        label = _FIGURE_LABEL.match(lines[index])
        if index not in rows and label:
            rows[index] = label[1]
            following = index + 1
            if following < len(lines) and following not in rows:
                indent = re.match(r"[ \t]+", lines[following])
                if indent and len(indent[0]) >= len(label[1]) and lines[following].strip():
                    rows[following] = indent[0]
    return rows


def book_content_reason(source: str, target: str) -> str | None:
    if source == target:
        return None
    figure = book_figure_prefixes(source)
    if figure:
        original = source.splitlines()
        actual = target.splitlines()
        if len(actual) != len(original) or any(
            actual[i] != prefix if original[i] == prefix
            else not actual[i].startswith(prefix) or not actual[i][len(prefix):].strip()
            for i, prefix in figure.items()
        ):
            return "book_figure"
    paragraphs = book_paragraphs(source)
    if len(paragraphs) > 1 and len(paragraphs) != len(book_paragraphs(target)):
        return "book_paragraphs"
    return book_step_reason(source, target)


def book_step_reason(source: str, target: str) -> str | None:
    """Compare numbered instructions at the same position, including split leaves."""
    if source == target:
        return None
    original = list(_SOURCE_STEP.finditer(source))
    if not original:
        return None
    actual = list(_TARGET_STEP.finditer(target))
    if [step[1] for step in original] != [step[1] or step[2] for step in actual]:
        return "book_steps"
    for index, (before, after) in enumerate(zip(original, actual, strict=True)):
        source_end = original[index + 1].start() if index + 1 < len(original) else len(source)
        target_end = actual[index + 1].start() if index + 1 < len(actual) else len(target)
        instruction = target[after.end():target_end]
        if (_STEP_NEGATION.search(source, before.end(), source_end)
                and re.search(r"[\u4e00-\u9fff]", instruction)
                and not _CHINESE_NEGATIVE.search(instruction)):
            return "instruction_negation"
    return None


def numbered_book_steps(text: str, *, translated: bool = False) -> list[tuple[str, str]]:
    pattern = _TARGET_STEP if translated else _SOURCE_STEP
    matches = list(pattern.finditer(text))
    return [
        (next(number for number in match.groups() if number),
         text[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(text)].strip())
        for index, match in enumerate(matches)
    ]


def lore_control_reason(source: str, target: str) -> str | None:
    label = _LORE_CONTROL.match(source)
    if label and source != target and not _CONTROL_TRANSLATIONS[label[1].lower()].match(target):
        return "lore_control"
    return None


def complete_component_context(raw: str) -> str | None:
    """Read every display leaf, including filtered articles, without granting writes."""
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None

    def read(node):
        if isinstance(node, str):
            return node
        if isinstance(node, list):
            return "".join(read(child) for child in node)
        if not isinstance(node, dict):
            return ""
        body = read(node.get("text", node.get("fallback", "")))
        if any(key in node for key in ("score", "selector", "nbt", "keybind", "translate")):
            body += "[动态显示内容]"
        return body + read(node.get("extra", []))

    text = read(value)
    return text if text and len(text) <= 12000 else None


def component_attributes(raw: str, pointer: str) -> dict:
    """Resolve inherited style/interaction on a JSON leaf, for bounded grouping."""
    style = {}
    interaction = False
    try:
        node = json.loads(raw)
        parts = [] if not pointer else pointer.lstrip("/").split("/")
        for part in [*parts, None]:
            if isinstance(node, dict):
                for key in ("color", "font", "bold", "italic", "underlined", "strikethrough", "obfuscated", "shadow_color"):
                    if key in node:
                        if node[key] is None:
                            return {}
                        style[key] = node[key]
                interaction |= any(key in node for key in ("clickEvent", "click_event", "hoverEvent", "hover_event", "insertion"))
            if part is None:
                break
            part = part.replace("~1", "/").replace("~0", "~")
            node = node[int(part)] if isinstance(node, list) else node[part]
        return {"component_style": json.dumps(style, sort_keys=True), "component_interactive": interaction}
    except (ValueError, TypeError, KeyError, IndexError):
        return {}


def numbered_prohibition_reason(source: str, target: str) -> str | None:
    """A later rule or sentence cannot supply the missing prohibition."""
    if source == target or not re.search(r"[\u4e00-\u9fff]", target):
        return None
    rules = list(_NUMBERED_PROHIBITION.finditer(source))
    if not rules:
        return None
    labels = list(_RULE_LABEL.finditer(target))
    sections = defaultdict(list)
    for i, label in enumerate(labels):
        end = labels[i + 1].start() if i + 1 < len(labels) else len(target)
        sections[label[1]].append(target[label.end():end])
    for rule in rules:
        matches = sections[rule[1]]
        if not matches:
            # A standalone instruction can be translated without its list marker.
            if labels or len(rules) != 1 or source[:rule.start()].strip():
                return "instruction_negation"
            matches = [target]
        for section in matches:
            sentence = re.split(r"[。！？!?；;]|[.]($|\s)", section.strip(), maxsplit=1)[0]
            if not _CHINESE_NEGATIVE.search(sentence) and not _NUMBERED_PROHIBITION.match(
                f"{rule[1]}. {sentence}"
            ):
                return "instruction_negation"
    return None


def candidate_content_reason(source: str, target: str) -> str | None:
    """Reject introduced protocol/Markdown wrappers and lost action negation."""

    if source == target:
        return None
    for pattern in _ARTIFACT_PATTERNS:
        # Emphasis contents may translate; only the wrapper count is relevant.
        before = len(pattern.findall(source))
        after = len(pattern.findall(target))
        if after > before:
            return "model_scaffolding"
    if reason := instruction_reason(source, target):
        return reason
    if reason := numbered_prohibition_reason(source, target):
        return reason
    if _NEGATIVE_ACTION.search(source) and re.search(r"[\u4e00-\u9fff]", target):
        if not _CHINESE_NEGATIVE.search(target) and not equivalent_exception(source, target):
            return "instruction_negation"
    return None


def display_container_identity(unit: TextUnit) -> str | None:
    """Locate one display payload, including command, chunk and archive identity."""

    if unit.format in {"json-lang", "legacy-lang"}:
        return None
    try:
        locator = json.loads(unit.locator)
    except (TypeError, ValueError):
        return None
    if not isinstance(locator, dict):
        return None
    command = locator.get("command")
    own_path = locator.get("path")
    identity: list[object] = [unit.file_path, unit.format, unit.metadata.get("archive_chain", []),
                              locator.get("chunk"), own_path, locator.get("line")]
    if isinstance(command, dict):
        if command.get("kind") not in {"json", "snbt", "wrapped"}:
            return None
        pointer = str(command.get("pointer") or command.get("json") or "")
        # Hover text and translation arguments are not concatenated with the body.
        scope = re.search(r"/(?:hoverEvent|hover_event|with)(?:/[^/]+)?", pointer)
        identity.extend([command.get("kind"), command.get("json_start"),
                         command.get("snbt_path"), command.get("snbt_index"),
                         scope.group(0) if scope else ""])
    elif isinstance(own_path, list) and "json" in locator:
        identity.append("component")
    else:
        return None
    return json.dumps(identity, ensure_ascii=False, sort_keys=True)


def grouped_display_units(units: Iterable[TextUnit]) -> dict[str, list[TextUnit]]:
    groups: dict[str, list[TextUnit]] = defaultdict(list)
    for unit in units:
        key = display_container_identity(unit)
        if key is not None:
            groups[key].append(unit)
    return {key: sorted(members, key=component_reading_order) for key, members in groups.items()}


def component_reading_order(unit: TextUnit) -> tuple[tuple[int, int], ...]:
    """Component root text renders before extra, independently of JSON key order."""
    locator = structured_locator(unit) or {}
    command = locator.get("command") or {}
    pointer = str(locator.get("json") or command.get("pointer") or command.get("json") or "")
    parts = pointer.strip("/").split("/")
    order: list[tuple[int, int]] = []
    for index, part in enumerate(parts):
        if part == "extra" and index + 1 < len(parts) and parts[index + 1].isdigit():
            order.append((1, int(parts[index + 1])))
        elif part.isdigit() and (index == 0 or parts[index - 1] != "extra"):
            order.append((1, int(part)))
        elif part in {"text", "fallback"}:
            order.append((0, 0))
    return tuple(order)


def suspected_cipher_units(units: Iterable[TextUnit]) -> set[str]:
    """Find dense, fragmented uppercase code; never infer from one short label.

    Multiple independent signals are required: substantial letter content,
    many distinct tokens, almost entirely uppercase Latin, and repeated long
    consonant runs. This deliberately returns a review requirement, not a
    claim that every uppercase string is a puzzle.
    """

    units = list(units)
    protected: set[str] = {
        unit.id for unit in units
        if display_container_identity(unit) is not None and len(re.findall(r"(?m)^[a-z]:[ \t]+[.\-]+[ \t]*$", unit.source_text)) >= 6
    }
    for members in grouped_display_units(units).values():
        if len(members) < 8:
            continue
        text = " ".join(unit.source_text for unit in members)
        letters = re.findall(r"[A-Za-z]", text)
        words = re.findall(r"\b[A-Z]{6,}\b", text)
        if len(letters) < 160 or not letters or sum(letter.isupper() for letter in letters) / len(letters) < 0.95:
            continue
        if len(set(words)) < 8 or len({word for word in words if _CONSONANT_RUN.search(word)}) < 4:
            continue
        protected.update(unit.id for unit in members)
    # A short key on another page of this same book is still puzzle content.
    # Never propagate to another book, block, command or archive.
    books = {_book_identity(unit) for unit in units if unit.id in protected} - {None}
    protected.update(unit.id for unit in units if _book_identity(unit) in books)
    return protected


def _book_identity(unit: TextUnit) -> str | None:
    identity = display_container_identity(unit)
    if identity is None:
        return None
    locator = structured_locator(unit)
    if locator is None:
        return None
    path = list(locator.get("path") or [])
    command = locator.get("command") or {}
    if command.get("kind") == "snbt" and "pages" in command.get("snbt_path", []):
        owner = [unit.file_path, unit.format, unit.metadata.get("archive_chain", []), locator.get("chunk"), path,
                 locator.get("line"), command.get("snbt_path")]
    elif "pages" in path:
        owner = [unit.file_path, unit.format, unit.metadata.get("archive_chain", []), locator.get("chunk"), path[:path.index("pages") + 1]]
    else:
        return None
    return json.dumps(owner, ensure_ascii=False, sort_keys=True)


def stamp_content_context(units: list[TextUnit]) -> set[str]:
    protected = suspected_cipher_units(units)
    for members in grouped_display_units(units).values():
        if len(members) > 1:
            reading = "".join(unit.source_text for unit in members)
            if len(reading) <= 12000:
                for unit in members:
                    unit.metadata.setdefault("display_reading_context", reading)
        for unit in members:
            if unit.id in protected:
                unit.metadata["content_preservation"] = {"reason": "suspected_cipher", "origin": "container_analysis"}
    return protected
