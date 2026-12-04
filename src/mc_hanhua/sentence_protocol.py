"""Whole-display proposals with verifiable segment coverage, not file edits."""
from __future__ import annotations

import json
import re
from functools import cache

from .content_safety import book_figure_prefixes, book_paragraphs, book_step_reason, display_container_identity
from .glossary import Glossary
from .models import TextUnit, TranslationGroup, structured_locator

VERSION = "sentence-block-v3"
STATIC_CONTAINERS = {"sign", "text-display", "book", "lore"}
_CONTINUATION_WORD = re.compile(r"(?i)\b(the|a|an|of|to|your|and|or|with|in|from|for|at|on|by|into)$")
_KEY_PART = re.compile(r"\b(?:piece|part|fragment) of (?:the |a |an )?key\b", re.IGNORECASE)
_KEY_OPENS = re.compile(r"\bkey\s+that\s+(?:will|can)\s+open\b", re.IGNORECASE)
_FOUND_LOCATION = re.compile(r"\bfound\s+in\s+\w", re.IGNORECASE)
_PURPOSE_RULE = re.compile(r"^\s*rules\s*:\s*[^\w]*no\s+[^.\r\n]{1,70}?\s+(?:for|to)\s+\w", re.IGNORECASE)
_ELEMENT_POWER = re.compile(r"(\{term\d+\})\s+(?:is\s+)?imbued\s+with\s+(?:the\s+)?power\s+of\s+(\{term\d+\})[.!]?", re.IGNORECASE)
_PIECE_OF_OPENER = re.compile(
    r"(?:a|one)\s+(?:piece|part|fragment)\s+of\s+(?:(?:a|an|the)\s+)?(\{term\d+\})"
    r"\s+that\s+(?:will|can)\s+open\s+(?:(?:a|an|the)\s+)?(\{term\d+\})[.!]?", re.IGNORECASE
)


def known_relations(group: TranslationGroup, run: list[int], source: str) -> tuple[str, ...]:
    if group.container_type == "lore":
        relations = []
        if _KEY_PART.search(source):
            relations.append("key_gate" if _KEY_OPENS.search(source) else "key")
        if _FOUND_LOCATION.search(source):
            relations.append("place")
        if any(group.units[i - 1].metadata.get("lore_element_color") for i in run):
            relations.append("element")
        return tuple(relations)
    if group.container_type == "text-display" and _PURPOSE_RULE.search(source):
        return ("rules",)
    return ()


def relation_reason(kind: str, target: str) -> str | None:
    target = re.sub(r"\s+", "", target)
    if kind in {"key", "key_gate"} and not (
        "钥匙" in target and re.search(r"碎片|残片|一部分|一截|一片", target)
    ):
        return "lore_relation"
    if kind == "key_gate" and not (
        re.search(r"钥匙(?:才|就|便)?(?:能|会|可|可以|能够|用来|用于)(?:打开|开启)", target)
        or re.search(r"(?:能|可|可以|能够|用来|用于)(?:打开|开启)[^，。！？；]{1,32}的钥匙(?:的|之)(?:一块|一片)?(?:碎片|残片|部分)", target)
    ):
        return "lore_relation"
    if kind == "place" and (re.search(r"在(?:中|里|内)(?:发现|找到|发掘)", target)
                            or not re.search(r"发现|找到|产自|出产|产于|来自|采自|发掘", target)):
        return "lore_relation"
    if kind == "element" and re.search(r"(?:的力量|的能量)(?:火焰|烈焰|火|寒冰|冰霜|闪电|雷电)", target):
        return "lore_relation"
    if kind == "rules" and not re.search(
        r"(?:禁止|严禁|不得|请勿|不要|不可|不许)(?:借助|利用|通过|为|以|用)", target
    ):
        return "rules_prohibition"
    return None


def _lore_position(unit: TextUnit) -> tuple[tuple, int] | None:
    locator = structured_locator(unit) or {}
    path = locator.get("path") or []
    for index, part in enumerate(path[:-1]):
        if str(part).lower() in {"lore", "minecraft:lore"} and isinstance(path[index + 1], int):
            owner = (unit.file_path, tuple(unit.metadata.get("archive_chain", ())), locator.get("chunk"), *path[:index + 1])
            return owner, path[index + 1]
    return None


def _lore_continues(before: TextUnit, after: TextUnit) -> bool:
    if before.metadata.get("component_interactive") or after.metadata.get("component_interactive"):
        return False
    left, right = _lore_position(before), _lore_position(after)
    if left is None or right is None or left[0] != right[0]:
        return False
    end = str(before.metadata.get("display_reading_context") or before.source_text).rstrip()
    start = str(after.metadata.get("display_reading_context") or after.source_text).lstrip()
    if not end or not start or "[动态显示内容]" in end + start:
        return False
    if left[1] == right[1]:
        return display_container_identity(before) == display_container_identity(after)
    if left[1] + 1 != right[1]:
        return False
    return bool(not re.search(r"[.!?。！？:：;；]$", end)
                and not re.match(r"(?:[-+*•\d]|On\s+\w+\s*[:：])", start, re.IGNORECASE)
                and "\n\n" not in end + start
                and (start[:1].islower() or _CONTINUATION_WORD.search(end)))


def blocks(group: TranslationGroup) -> list[list[int]]:
    """Context neighbours never acquire each other's write ownership."""
    result: list[list[int]] = []
    previous = None
    for index, unit in enumerate(group.units, 1):
        key = display_container_identity(unit)
        if group.container_type == "sign":
            key = str(unit.metadata.get("layout_owner") or key or unit.id)
        elif group.container_type == "lore":
            key = unit.id
            if index > 1 and _lore_continues(group.units[index - 2], unit):
                key = previous
        if key is None:
            key = unit.id
        if result and key == previous:
            result[-1].append(index)
        else:
            result.append([index])
        previous = key
    return result


def style_runs(group: TranslationGroup) -> list[list[int]]:
    """Consecutive, equally styled, noninteractive lore slots within each block."""
    if group.container_type != "lore" or any(
        "component_style" not in unit.metadata or unit.metadata.get("component_interactive")
        or "[动态显示内容]" in str(unit.metadata.get("display_reading_context", ""))
        or any(char in unit.source_text for char in "\r\n§")
        for unit in group.units
    ):
        return []
    result: list[list[int]] = []
    for block in blocks(group):
        last_style = None
        for index in block:
            style = group.units[index - 1].metadata["component_style"]
            if style == last_style:
                result[-1].append(index)
            else:
                result.append([index])
            last_style = style
    return result if any(len(run) > 1 for run in result) else []


def style_run_hint(runs: list[list[int]], group: TranslationGroup, sources: dict) -> str:
    # Emit the actual grouped text so repeated terminology cannot be attached to a
    # neighbouring colour or to a read-only attribute prefix.
    schema = {}
    for index, run in enumerate(runs, 1):
        members = [group.units[j - 1] for j in run]
        row = {"segments": [str(j) for j in run],
               "source": [sources[unit.id][0] for unit in members],
               "tokens_by_segment": [list(sources[unit.id][1]) for unit in members]}
        if len(members) == 1 and members[0].metadata.get("lore_element_color"):
            row["must_copy_exactly"] = row["source"][0]
        schema[str(index)] = row
    return (
        "\n只返回 JSON 对象，顶层键为 runs 和 checks。不要返回 segments 或 full。"
        "此物品说明可按相同样式的连续片段成组，每个 runs 键对应下列一组编号，"
        "值是一段连续中文。包括 must_copy_exactly 在内的所有术语标记只出现于原组，不能重复或在译文里展开。"
        "组内术语还要归给 tokens_by_segment 标示的片段。有术语的首片段必须有空间容纳该标记及译文，"
        "避免把其成品名放在这组文字的末尾。"
        "程序会按原顺序拼接 runs，所以 runs 只包含可写文字。checks 的目标引文从拼接后的译文摘取。"
        "不同组之间不可搬移文字。组和值所对应的原文是：" + json.dumps(schema, ensure_ascii=False)
    )


def _allocate_style_run(text: str, slots: list[str]) -> list[str] | None:
    from .quality import _break_rank, _token_spans, structural_tokens_match

    if len(slots) == 1:
        return [text] if text.strip() and structural_tokens_match(slots[0], text) else None
    if not text.strip() or len(text) > 320 or len(slots) > 12 or "\n" in text or "\r" in text:
        return None
    spans = _token_spans(text)
    boundaries = [(index, rank) for index in range(1, len(text))
                  if (rank := _break_rank(text, index, spans)) is not None]

    @cache
    def split(start: int, slot: int) -> tuple[str, ...] | None:
        if slot == len(slots) - 1:
            tail = text[start:]
            return (tail,) if tail.strip() and structural_tokens_match(slots[slot], tail) else None
        ideal = start + (len(text) - start) / (len(slots) - slot)
        candidates = sorted(
            ((index, rank) for index, rank in boundaries if start < index < len(text)),
            key=lambda pair: (pair[1], abs(pair[0] - ideal)),
        )
        for end, _ in candidates:
            piece = text[start:end]
            if piece.strip() and structural_tokens_match(slots[slot], piece):
                if rest := split(end, slot + 1):
                    return (piece, *rest)
        return None

    result = split(0, 0)
    return list(result) if result else None


def _parse_style_runs(data: dict, group: TranslationGroup, visible: dict) -> dict[str, str] | None:
    runs = style_runs(group)
    contents = data["runs"]
    if not runs or not isinstance(contents, dict) or set(contents) != {str(i) for i in range(1, len(runs) + 1)}:
        return None
    result = {}
    for number, run in enumerate(runs, 1):
        text = contents[str(number)]
        if not isinstance(text, str):
            return None
        pieces = _allocate_style_run(text, [visible[group.units[i - 1].id][0] for i in run])
        if pieces is None:
            return None
        result.update(zip(map(str, run), pieces, strict=True))
    return result


def fixed_lore_relation(group: TranslationGroup, sources: dict) -> dict[int, str] | None:
    """Render two unambiguous relations over terminology-bound nouns."""
    runs = style_runs(group)
    if not runs or len(blocks(group)) != 1:
        return None
    source = reference_sources(group, sources)[0].strip()
    if (len(runs) == 2 and len(runs[1]) == 1
            and group.units[runs[1][0] - 1].metadata.get("lore_element_color")
            and (power := _ELEMENT_POWER.fullmatch(source))):
        output = {"1": power[1] + "蕴含的力量：", "2": power[2]}
    elif len(runs) == 1 and (opener := _PIECE_OF_OPENER.fullmatch(source)):
        original = " ".join(unit.source_text for unit in group.units)
        if "key_gate" not in known_relations(group, runs[0], original):
            return None
        output = {"1": "这是" + opener[1] + "的一块碎片。完整的钥匙能打开" + opener[2] + "。"}
    else:
        return None
    return parse(json.dumps({"runs": output}), group, style_sources=sources)


def hint(group: TranslationGroup) -> str:
    if group.container_type not in STATIC_CONTAINERS:
        return ""
    paragraphs = {str(i): len(book_paragraphs(unit.source_text)) for i, unit in enumerate(group.units, 1)
                  if group.container_type == "book" and len(book_paragraphs(unit.source_text)) > 1}
    return (
        "\n整句协议：下列 blocks 各是一组独立显示文字，邻块仅供语境，不得跨块搬字。"
        "逐块先理解完整句义，再联合生成完整译文和编号片段；普通排版折行不能逐行硬译。"
        "保留每个片段的强调/事件语义和术语标记，不按英文长度机械切中文。"
        "返回 JSON 对象，格式为 {\"segments\":{\"1\":\"译文\"},\"full\":[\"块1完整译文\"]}。"
        "segments 必须包含全部编号且只出现一次，full 与 blocks 一一对应。"
        "每块按编号拼接的片段必须与完整译文相同（只允许排版空白不同）。"
        "不要输出页标签、解释或代码围栏。blocks="
        + json.dumps(blocks(group)) + "\n"
        + ("这些编号的 segments 值必须为按原顺序逐段翻译的字符串数组，每个源段落对应一个非空元素；"
           "full 中用空行连接这些段落。编号及段落数=" + json.dumps(paragraphs) + "\n" if paragraphs else "")
    )


def mask_book_figure(source: str) -> tuple[str, dict[str, str]]:
    prefixes = book_figure_prefixes(source)
    if not prefixes:
        return source, {}
    lines = source.splitlines(keepends=True)
    mapping = {}
    ordinal = 0
    for index, prefix in prefixes.items():
        while f"{{figure{ordinal}}}" in source:
            ordinal += 1
        token = f"{{figure{ordinal}}}"
        ordinal += 1
        mapping[token] = prefix
        lines[index] = token + lines[index][len(prefix):]
    return "".join(lines), mapping


def parse(
    content: str, group: TranslationGroup, expected_full: list[str] | None = None, *, style_sources: dict | None = None
) -> dict[int, str] | None:
    """Reject missing/duplicate IDs and sentence/segment divergence atomically."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        data = json.loads(content, object_pairs_hook=unique)
        styled = style_sources is not None and "runs" in data and "segments" not in data
        if styled:
            segments = _parse_style_runs(data, group, style_sources)
        else:
            segments = data["segments"]
        full = data.get("full") if styled else data["full"]
        expected = {str(i) for i in range(1, len(group.units) + 1)}
        if not isinstance(segments, dict) or set(segments) != expected:
            return None
        for index, unit in enumerate(group.units, 1):
            key = str(index)
            segment = segments[key]
            count = len(book_paragraphs(unit.source_text)) if group.container_type == "book" else 0
            if count > 1:
                if (not isinstance(segment, list) or len(segment) != count
                        or any(not isinstance(part, str) or len(book_paragraphs(part)) != 1 for part in segment)):
                    return None
                segments[key] = "\n\n".join(part.strip() for part in segment)
            elif not isinstance(segment, str):
                return None
        runs = blocks(group)
        if styled and "full" not in data:
            full = ["".join(segments[str(i)] for i in run) for run in runs]
        if not isinstance(full, list) or len(full) != len(runs) or not all(isinstance(s, str) for s in full):
            return None
        def flat(s):
            return re.sub(r"\s+", "", s)
        if expected_full is not None and (len(full) != len(expected_full) or
                any(flat(a) != flat(b) for a, b in zip(full, expected_full, strict=True))):
            return None
        if any(flat("".join(segments[str(i)] for i in run)) != flat(sentence)
               for run, sentence in zip(runs, full, strict=True)):
            return None
        return {int(k): v for k, v in segments.items()}
    except (ValueError, TypeError, KeyError):
        return None


def reference_sources(group: TranslationGroup, masked: dict) -> list[str]:
    """Present sentences without original leaf boundaries to the first pass."""
    separator = " " if group.container_type in {"sign", "lore"} else ""
    return [separator.join(masked[group.units[i - 1].id][0] for i in run) for run in blocks(group)]


def parse_reference(content: str, sources: list[str]) -> list[str] | None:
    from .content_safety import candidate_content_reason
    from .quality import structural_tokens_match
    try:
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate key")
                result[key] = value
            return result
        full = json.loads(content, object_pairs_hook=unique)["full"]
        if not isinstance(full, list) or len(full) != len(sources):
            return None
        if any(not isinstance(t, str) or not t.strip() or not structural_tokens_match(s, t)
               or candidate_content_reason(s, t) for s, t in zip(sources, full, strict=True)):
            return None
        return full
    except (ValueError, TypeError, KeyError):
        return None


def content_reason(group: TranslationGroup, targets: dict[str, str]) -> str | None:
    """Bounded complete-block checks; does not claim general semantic proof."""
    for run in blocks(group):
        separator = "" if group.container_type == "text-display" else " "
        source = separator.join(group.units[i - 1].source_text for i in run)
        target = "".join(targets.get(group.units[i - 1].id, "") for i in run)
        if source != target and re.search(r"[\u4e00-\u9fff]", target):
            for kind in known_relations(group, run, source):
                if reason := relation_reason(kind, target):
                    return reason
        if group.container_type == "book":
            reason = book_step_reason(source, target)
            if reason:
                return reason
        if re.search(r"[\u4e00-\u9fff]", target) and re.search(r"(?i)\b(not|nothing|never|without)\b", source):
            if not re.search(r"不|没|未|无|勿|别|禁止|避免", target):
                return "instruction_negation"
    return None


def term_reason(group: TranslationGroup, targets: dict[str, str], glossary: Glossary) -> str | None:
    """Enforce confirmed global names even when split across static leaves."""
    auto = Glossary([e for e in glossary.entries if e.note.startswith("auto:")
                     and glossary.exact.get(e.source.lower()) == e.target])
    for run in blocks(group):
        separator = " " if group.container_type in {"sign", "lore"} else ""
        source = separator.join(group.units[i - 1].source_text for i in run)
        _, mapping = auto._mask_glossary(source)
        target = re.sub(r"\s+", "", "".join(targets.get(group.units[i - 1].id, "") for i in run))
        if any(re.sub(r"\s+", "", value) not in target for value in mapping.values()):
            return "map_term_conflict"
    return None
