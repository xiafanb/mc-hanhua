"""Whole-display proposals with verifiable segment coverage, not file edits."""
from __future__ import annotations

import json
import re
from collections import Counter
from functools import cache
from typing import NamedTuple

from .content_safety import book_figure_prefixes, book_paragraphs, book_step_reason, display_container_identity, numbered_prohibition_reason
from .glossary import Glossary
from .instruction_semantics import equivalent_exception, instruction_reason, is_instruction
from .models import GlossaryEntry, TextUnit, TranslationGroup, structured_locator

VERSION = "sentence-block-v5"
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
    if kind == "rules":
        # A later bullet can contain a valid prohibition of its own.
        target = re.sub(r"^\s*(?:规则\s*[:：]?\s*)?[•●▪*-]?\s*", "", target)
        target = re.split(r"[•●▪。！？]|\n\s*[-*]\s", target, maxsplit=1)[0]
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


def movable_term_runs(group: TranslationGroup) -> list[list[int]]:
    """Same-style, non-interactive static runs where lexical map terms may reorder.

    Never crosses block, color/style, interactive, element-color, or dynamic
    boundaries. Only multi-slot runs (len >= 2) inside sign/text-display/lore
    qualify; book pages and single slots stay strictly slot-bound.
    """
    if group.container_type not in {"sign", "text-display", "lore"}:
        return []
    runs: list[list[int]] = []
    for block in blocks(group):
        if len(block) < 2:
            continue
        current: list[int] = []
        current_style: str | None = None
        for index in block:
            unit = group.units[index - 1]
            context = str(unit.metadata.get("display_reading_context") or "")
            blocked = (
                bool(unit.metadata.get("component_interactive"))
                or bool(unit.metadata.get("lore_element_color"))
                or "[动态显示内容]" in context
            )
            if blocked:
                if len(current) >= 2:
                    runs.append(current)
                current = []
                current_style = None
                continue
            style = str(unit.metadata.get("component_style") or "")
            if current and style != current_style:
                if len(current) >= 2:
                    runs.append(current)
                current = [index]
                current_style = style
            else:
                current.append(index)
                current_style = style
        if len(current) >= 2:
            runs.append(current)
    return runs


def run_required_map_terms(run_units: list[TextUnit], glossary: Glossary) -> Counter[str]:
    """Exact multiset of expected targets across a movable run when movable auto terms exist.

    Uses ``Glossary.run_term_breakdown`` (same icon-first masking order as
    ``mask_terms_classified``) so model masking and transaction validation agree
    on icon boundaries. When a fixed glossary term shares the same target text
    as a movable auto term inside the same run (e.g. manual ``home->房屋`` +
    auto ``house->房屋``), its occupancy is included in the expected run total
    so valid runs are not rejected and dropped auto terms cannot hide behind
    fixed terms.
    """
    movable_counts: Counter[str] = Counter()
    fixed_counts: Counter[str] = Counter()
    for unit in run_units:
        effective = glossary.for_unit(unit)
        fixed_map, movable_map = effective.run_term_breakdown(unit.source_text)
        for target in movable_map.values():
            compact = re.sub(r"\s+", "", target)
            if compact:
                movable_counts[compact] += 1
        for target in fixed_map.values():
            compact = re.sub(r"\s+", "", target)
            if compact:
                fixed_counts[compact] += 1
    if not movable_counts:
        return Counter()
    expected = Counter(movable_counts)
    for term in list(expected):
        if fixed_counts[term]:
            expected[term] += fixed_counts[term]
    return expected


def slot_exempt_movable_terms(unit: TextUnit, run_expected: Counter[str], glossary: Glossary) -> frozenset[str]:
    """Terms a slot may defer to the enclosing movable-run transaction check.

    Excludes any term that this slot ALSO requires as a fixed glossary entry so
    slot-fixed terms never lose their per-slot enforcement.
    """
    if not run_expected:
        return frozenset()
    effective = glossary.for_unit(unit)
    fixed_map, _movable_map = effective.run_term_breakdown(unit.source_text)
    fixed_compact = {re.sub(r"\s+", "", t) for t in fixed_map.values() if re.sub(r"\s+", "", t)}
    return frozenset(term for term in run_expected if term not in fixed_compact)


def run_map_terms_match(combined_target: str, expected: Counter[str]) -> bool:
    """True when combined_target contains each required term the exact expected count.

    Consumes longer terms first so nested terms (e.g. '万能钥匙' and '钥匙')
    are counted without double-counting, while catching both 0-occurrence drops
    and >=2-occurrence cross-mixed duplicates.
    """
    if not expected:
        return True
    remaining = re.sub(r"\s+", "", combined_target)
    for term, count in sorted(expected.items(), key=lambda item: (-len(item[0]), item[0])):
        found = remaining.count(term)
        if found != count:
            return False
        remaining = remaining.replace(term, "\x00")
    return True


def validate_movable_term_run(
    run_units: list[TextUnit],
    candidates_by_id: dict[str, str],
    glossary: Glossary,
    *,
    allow_layout_slot: bool = True,
    member_validator=None,
) -> tuple[dict[str, str] | None, str | None]:
    """Transactionally validate a movable-term run: per-slot grammar + run-level terms."""
    from .quality import validate_reuse

    expected = run_required_map_terms(run_units, glossary)
    normalized: dict[str, str] = {}
    for unit in run_units:
        candidate = candidates_by_id.get(unit.id)
        if candidate is None:
            return None, "missing_run_member"
        exempt = slot_exempt_movable_terms(unit, expected, glossary)
        if member_validator is not None:
            value, reason = member_validator(unit, candidate, exempt)
        else:
            result = validate_reuse(unit, candidate, allow_layout_slot=allow_layout_slot, exempt_map_terms=exempt)
            value, reason = result.normalized, result.reason
        if value is None or reason is not None:
            return None, reason or "validation_failed"
        normalized[unit.id] = value
    if expected and not run_map_terms_match("".join(normalized[u.id] for u in run_units), expected):
        return None, "map_term_conflict"
    return normalized, None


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
        + ("告示牌中文更紧凑时可自然排在前几槽、余槽填\"\"，不要将单个标点符号孤立留在末槽。\n"
           if group.container_type == "sign" else "")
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
    content: str, group: TranslationGroup, *, style_sources: dict | None = None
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
                if isinstance(segment, list):
                    if len(segment) == 1 and isinstance(segment[0], str) and len(book_paragraphs(segment[0])) == count:
                        segments[key] = segment[0]
                    elif (len(segment) != count
                            or any(not isinstance(part, str) or len(book_paragraphs(part)) != 1 for part in segment)):
                        return None
                    else:
                        segments[key] = "\n\n".join(part.strip() for part in segment)
                elif isinstance(segment, str):
                    if len(book_paragraphs(segment)) != count:
                        return None
                else:
                    return None
            elif isinstance(segment, list):
                if (group.container_type == "book" and len(segment) == 1
                        and isinstance(segment[0], str) and len(book_paragraphs(segment[0])) == 1):
                    segments[key] = segment[0]
                else:
                    return None
            elif not isinstance(segment, str):
                return None
        runs = blocks(group)
        if styled and "full" not in data:
            full = ["".join(segments[str(i)] for i in run) for run in runs]
        if not isinstance(full, list) or len(full) != len(runs) or not all(isinstance(s, str) for s in full):
            return None
        def flat(s):
            return re.sub(r"\s+", "", s)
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


def instruction_blocks(group: TranslationGroup):
    """Only multi-leaf static instructions need a separate audit and cache scope."""
    if group.container_type not in STATIC_CONTAINERS:
        return
    separator = "" if group.container_type == "text-display" else " "
    for run in blocks(group):
        if len(run) > 1:
            members = [group.units[i - 1] for i in run]
            source = separator.join(unit.source_text for unit in members)
            if is_instruction(source):
                yield source, members


def content_reason(group: TranslationGroup, targets: dict[str, str]) -> str | None:
    """Bounded complete-block checks; does not claim general semantic proof."""
    for run in blocks(group):
        separator = "" if group.container_type == "text-display" else " "
        source = separator.join(group.units[i - 1].source_text for i in run)
        target = "".join(targets.get(group.units[i - 1].id, "") for i in run)
        if source != target and re.search(r"[\u4e00-\u9fff]", target):
            if reason := instruction_reason(source, target):
                return reason
            if reason := numbered_prohibition_reason(source, target):
                return reason
            for kind in known_relations(group, run, source):
                if reason := relation_reason(kind, target):
                    return reason
        if group.container_type == "book":
            reason = book_step_reason(source, target)
            if reason:
                return reason
        if re.search(r"[\u4e00-\u9fff]", target) and re.search(r"(?i)\b(not|nothing|never|without)\b", source):
            if not equivalent_exception(source, target) and not re.search(r"不|没|未|无|勿|别|禁止|严禁|切忌|避免|以免|免得|免于|防止|杜绝|并非|绝非", target):
                return "instruction_negation"
    return None


class SplitTerm(NamedTuple):
    members: tuple[int, ...]
    source: str
    target: str


def _confirmed(glossary: Glossary) -> Glossary:
    return Glossary([e for e in glossary.entries if e.note.startswith("auto:")
                     and glossary.exact.get(e.source.lower()) == e.target])


def _run_terms(group: TranslationGroup, run: list[int], auto: Glossary):
    separator = " " if group.container_type in {"sign", "lore"} else ""
    parts = [group.units[i - 1].source_text for i in run]
    if separator:
        # Layout rows often already include padding at the split.
        parts = [text.strip(" \t") for text in parts]
    source = separator.join(parts)
    bounds = []
    cursor = 0
    for i, text in zip(run, parts, strict=True):
        bounds.append((i, cursor, cursor + len(text)))
        cursor += len(text) + len(separator)
    for start, end, entry in auto.term_spans(source):
        members = tuple(i for i, left, right in bounds if left < end and start < right)
        yield SplitTerm(members, entry.source, entry.target)


def _is_split(group: TranslationGroup, term: SplitTerm) -> bool:
    if len(term.members) < 2:
        return False
    for i in term.members:
        unit = group.units[i - 1]
        meta = unit.metadata
        context = str(meta.get("display_reading_context", ""))
        # A color-anchored element must remain the final independent word.
        if meta.get("lore_element_color") or meta.get("component_interactive") or "[动态显示内容]" in context:
            return False
        if context and group.container_type in {"book", "text-display"} and term.source.lower() not in context.lower():
            # Filtering a non-writable leaf can create a spurious adjacency.
            return False
    return True


def _scoped_splits(group: TranslationGroup, run: list[int], glossary: Glossary):
    """A local decision must be the winning choice on every contributing leaf."""
    scopes = {}
    entries = {}
    for i in run:
        unit = group.units[i - 1]
        rows = unit.metadata.get("map_glossary_entries")
        if not rows:
            continue
        effective = glossary.for_unit(unit)
        for row in rows:
            entry = GlossaryEntry(**row)
            key = (entry.source.lower(), entry.target)
            if (not entry.note.startswith("auto:") or effective.exact.get(key[0]) != entry.target
                    or glossary.exact.get(key[0]) == entry.target):
                continue
            entries[key] = entry
            scopes.setdefault(key, set()).add(i)
    for key, members in scopes.items():
        if len(members) < 2:
            continue
        for term in _run_terms(group, run, Glossary([entries[key]])):
            if _is_split(group, term) and members.issuperset(term.members):
                yield term


def split_terms(group: TranslationGroup, glossary: Glossary) -> list[SplitTerm]:
    if group.container_type not in STATIC_CONTAINERS or len(group.units) < 2:
        return []
    auto = _confirmed(glossary)
    result = []
    for run in blocks(group):
        if len(run) < 2:
            continue
        result.extend(term for term in _run_terms(group, run, auto) if _is_split(group, term))
        result.extend(_scoped_splits(group, run, glossary))
    return result


def joint_hint(group: TranslationGroup, glossary: Glossary) -> str:
    """Give the first draft the same relation and name constraints as validation."""
    advice = {
        "place": "found in 后是发现地点，先连读地名再分行。可先写物品，再写‘发现于某地’，地名标记留在原编号，后半句只译一次。",
        "key_gate": "物品是钥匙碎片，能开门的是完整的钥匙，不能写成碎片本身可以开门。",
        "rules": "先写禁止的行为和限定目的，再写下一条规则。可写‘禁止通过…获取…’。动作引文应为具体行为，不能只引‘禁止’；不要添加原文没有的项目符号。",
    }
    lines = []
    for run in blocks(group):
        separator = "" if group.container_type == "text-display" else " "
        source = separator.join(group.units[i - 1].source_text for i in run)
        for kind in known_relations(group, run, source):
            if kind in advice:
                lines.append(f"片段{run}：" + advice[kind])
    terms = split_terms(group, glossary)
    if terms:
        lines.append("以下名称跨片段，按所列编号合读，译名须在这些编号内连续出现；保留各自标记、样式和事件。"
                     + json.dumps(terms, ensure_ascii=False))
    return "".join(line + "\n" for line in lines)


def split_names_present(terms: list[SplitTerm], targets: dict[int, str]) -> bool:
    """Each occurrence needs its own translation inside the contributing slots."""
    required = Counter((term.members, re.sub(r"\s+", "", term.target)) for term in terms)
    for (members, value), count in required.items():
        local = "".join(targets.get(i, "") for i in members)
        if re.sub(r"\s+", "", local).count(value) < count:
            return False
    return True


def term_reason(group: TranslationGroup, targets: dict[str, str], glossary: Glossary) -> str | None:
    """Enforce global names in their own block and split names at their occurrence."""
    auto = _confirmed(glossary)
    for run in blocks(group):
        terms = list(_run_terms(group, run, auto))
        terms.extend(_scoped_splits(group, run, glossary))
        if not terms:
            continue
        local = [term for term in terms if _is_split(group, term)]
        values = {i: targets.get(group.units[i - 1].id, "") for i in run}
        if not split_names_present(local, values):
            return "map_term_conflict"
        split = {re.sub(r"\s+", "", term.target) for term in local}
        required = Counter(re.sub(r"\s+", "", term.target) for term in terms)
        target = re.sub(r"\s+", "", "".join(values.values()))
        if any(target.count(value) < (count if value in split else 1) for value, count in required.items()):
            return "map_term_conflict"
    return None
