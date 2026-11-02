"""Whole-display proposals with verifiable segment coverage, not file edits."""
from __future__ import annotations

import json
import re

from .content_safety import display_container_identity
from .glossary import Glossary
from .models import TranslationGroup

VERSION = "sentence-block-v2"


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
            # Join only an evidenced continuation inside this one lore array.
            # A bullet, blank row or completed sentence remains independent.
            if index > 1:
                before = group.units[index - 2].source_text.rstrip()
                after = unit.source_text.lstrip()
                if (before and after and not re.search(r"[.!?。！？:：;；]$", before)
                        and not re.match(r"[-*•\d]", after)
                        and "\n\n" not in before + after
                        and (after[:1].islower() or re.search(r"(?i)\b(the|a|an|of|to|your|and|or|with)$", before))):
                    key = previous
        if key is None:
            key = unit.id
        if result and key == previous:
            result[-1].append(index)
        else:
            result.append([index])
        previous = key
    return result


def hint(group: TranslationGroup) -> str:
    if group.container_type not in {"sign", "text-display", "book", "lore"}:
        return ""
    return (
        "\n整句协议：下列 blocks 各是一组独立显示文字，邻块仅供语境，不得跨块搬字。"
        "逐块先理解完整句义，再联合生成完整译文和编号片段；普通排版折行不能逐行硬译。"
        "保留每个片段的强调/事件语义和术语标记，不按英文长度机械切中文。"
        "返回 JSON 对象，格式为 {\"segments\":{\"1\":\"译文\"},\"full\":[\"块1完整译文\"]}。"
        "segments 必须包含全部编号且只出现一次，full 与 blocks 一一对应。"
        "每块按编号拼接的片段必须与完整译文相同（只允许排版空白不同）。"
        "不要输出页标签、解释或代码围栏。本条 JSON 格式替代前面的 @@ 输出格式。blocks="
        + json.dumps(blocks(group)) + "\n"
    )


def parse(content: str, group: TranslationGroup) -> dict[int, str] | None:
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
        segments, full = data["segments"], data["full"]
        expected = {str(i) for i in range(1, len(group.units) + 1)}
        if not isinstance(segments, dict) or set(segments) != expected:
            return None
        if not all(isinstance(v, str) for v in segments.values()):
            return None
        runs = blocks(group)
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


def content_reason(group: TranslationGroup, targets: dict[str, str]) -> str | None:
    """Bounded complete-block checks; does not claim general semantic proof."""
    for run in blocks(group):
        source = " ".join(group.units[i - 1].source_text for i in run)
        target = "".join(targets.get(group.units[i - 1].id, "") for i in run)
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
