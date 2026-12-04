"""Source-bound checks for selected book instructions and item descriptions."""
from __future__ import annotations

import json
import re
from typing import NamedTuple

from .content_safety import numbered_book_steps
from .glossary import Glossary
from .models import TranslationGroup
from .sentence_protocol import blocks, known_relations

_INSTRUCTION = re.compile(r"\b(?:without|unless|never|do\s+not|don't)\b", re.IGNORECASE)
_MATERIAL = re.compile(r"\b(?:made|crafted|forged|built|fashioned)\s+(?:from|using|with|of|out of)\b", re.IGNORECASE)
_MATERIAL_CLAUSE = re.compile(r"(?:用|由|以)([^，。！？；]+?)(?:制成|制作|锻造|打造)")
_NEGATED_DISPOSAL = re.compile(r"(?:不要|不得|禁止|请勿|切勿|勿|别|不能)(?:把|将)")
_NEGATED_ACTION = re.compile(r"不要|不得|禁止|请勿|切勿|勿|别|不能|不可|避免|无需|不")
_FOLD = re.compile(r"\b(?:without\s+folding|(?:do\s+not|don't|never)\s+fold)\b", re.IGNORECASE)
_FOLD_TARGET = re.compile(r"折叠|对折|折起来|折起|翻折|叠起来|叠起|折")
_ITEM_WORDS = {
    "armor": re.compile(r"盔甲|铠甲|护甲|防具|甲胄|装甲|护具"),
    "weapon": re.compile(r"武器|兵器|枪械|利器"),
}


class Check(NamedTuple):
    block: int
    source: str
    step: str = ""
    kind: str = "material"


def checks_for(group: TranslationGroup) -> dict[str, Check]:
    if group.container_type not in {"book", "lore", "text-display"}:
        return {}
    checks = {}
    for index, run in enumerate(blocks(group)):
        separator = "" if group.container_type == "text-display" else " "
        source = separator.join(group.units[i - 1].source_text for i in run)
        if group.container_type == "book":
            for ordinal, (number, text) in enumerate(numbered_book_steps(source)):
                if _INSTRUCTION.search(text):
                    checks[f"{index + 1}.step.{ordinal + 1}"] = Check(index, text, number)
        else:
            if group.container_type == "lore" and _MATERIAL.search(source):
                checks[f"{index + 1}.material"] = Check(index, source)
            for kind in known_relations(group, run, source):
                checks[f"{index + 1}.{kind}"] = Check(index, source, kind=kind)
    return checks


def review_hint(checks: dict[str, Check]) -> str:
    roles = {
        "material": ("成品", "原料"), "key": ("碎片", "所属钥匙"), "key_gate": ("碎片", "能开门的整把钥匙"),
        "place": ("发现地点", "在该地发现的物品"), "element": ("着色元素词", "承载力量的物品"),
        "rules": ("禁止的具体行为", "该禁令限定的目的"),
    }
    review_sources = {
        key: {"source": check.source, "first": first, "second": second}
        for key, check in checks.items()
        for first, second in [("受限制的动作", "动作的对象") if check.step else roles[check.kind]]
    }
    return (
        "\n这是高风险语义审校。逐项读完整的原文和候选。发现动作、对象、否定、条件或成品与原料关系有错时，"
        "先修订译文，再从修订后的文字逐项给出证据。必须使用整句 JSON 格式并附 checks 对象。"
        "每个给定编号须返回 {\"verdict\":\"pass\" 或 \"uncertain\",\"source\":\"源句对应分句的连续原文\","
        "\"target\":\"最终译文对应分句的连续引文\",\"first\":\"目标动作或成品\",\"second\":\"目标对象或原料\"}。"
        "checks 每项必填 verdict、source、target、first、second。角色描述是理解提示，须从 target 引文逐字摘取实际文字。"
        "只有源操作未指定对象时 second 可以为空。"
        "步骤引用必须包含限制本身。first 只摘录受到限制的动作动词。‘不要将’是限制和介词，‘关闭’才是动作。"
        "制造关系的 first 始终是成品，second 始终是原料。"
        "钥匙关系的 first 是碎片，second 是所属钥匙。如果原文是钥匙打开门，要明确说钥匙能开门，别用‘它’指代。"
        "发现地点的 first 是地点，second 是发现的物品。"
        "元素强调的 first 是着色的元素词，second 是承载力量的物品。若三段顺序是物品、力量、着色元素，可分别填‘物品’、‘蕴含的力量：’、‘元素名’。"
        "规则的 first 是被禁止的行为（不要填‘禁止’），second 是禁止所限定的目的。用‘不得通过某行为达成某目的’表达范围。"
        "对书页和物品说明，每个要求的输出键都必须有文字。"
        "可用短片段维持自然语序，例如把‘请勿’、‘翻动’、‘开关。’分别放在相邻片段。"
        "保留原编号下的术语标记，不能转给别的编号。制造关系可先写成品，再写‘由原料制成’。"
        "full 只拼接可写的 segments，切勿把只读语境里的换行项目符号、属性数值或其他未编号的字补进 full 或 segments。"
        "从最终显示译文抄录目标引文，可保留其中的术语标记。无法确认忠实对应时填 uncertain。checks 使用以下精确编号 "
        + json.dumps(review_sources, ensure_ascii=False) + "\n"
    )


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def review_fields_complete(content: str, checks: dict[str, Check]) -> bool:
    evidence = json.loads(content).get("checks")
    return (
        isinstance(evidence, dict) and checks.keys() <= evidence.keys()
        and all(isinstance(evidence[key], dict) and all(isinstance(evidence[key].get(name), str)
                    for name in ("verdict", "source", "target", "first", "second")) for key in checks)
    )


def _action_matches(source: str, quote: str, action: str, obj: str) -> bool:
    if _FOLD.search(source):
        matches = _FOLD_TARGET.findall(quote)
        if len(matches) != 1:
            return False
        action = matches[0]
        if obj and (action in obj or obj in action):
            return False
    for clause in re.split(r"[，。！？；,;]", quote):
        restriction = _NEGATED_ACTION.search(clause)
        if not restriction and re.search(r"\bunless\b", source, re.IGNORECASE):
            restriction = re.search(r"除非|只有", clause)
        if not restriction or action not in clause[restriction.end():] or (obj and obj not in clause):
            continue
        disposal = _NEGATED_DISPOSAL.match(clause, restriction.start())
        if disposal:
            action_at = clause.find(action, disposal.end())
            object_at = clause.find(obj, disposal.end()) if obj else -1
            if not 0 <= object_at < action_at:
                continue
        return True
    return False


def review_passed(
    content: str,
    checks: dict[str, Check],
    group: TranslationGroup,
    targets: dict[str, str],
    terms: dict[str, str],
    masked_sources: dict,
) -> bool:
    # The sentence parser has already rejected malformed JSON and duplicate keys.
    evidence = json.loads(content).get("checks")
    if not isinstance(evidence, dict) or not checks.keys() <= evidence.keys():
        return False
    layout = blocks(group)
    translated = ["".join(targets[group.units[i - 1].id] for i in run) for run in layout]
    separator = "" if group.container_type == "text-display" else " "
    masked = [separator.join(masked_sources[group.units[i - 1].id][0] for i in run) for run in layout]
    for key, check in checks.items():
        item = evidence[key]
        if not isinstance(item, dict) or item.get("verdict") != "pass":
            return False
        quotes = [item.get(name) for name in ("source", "target", "first", "second")]
        if not all(isinstance(quote, str) for quote in quotes):
            return False
        source = _compact(quotes[0])
        target, first, second = [_compact(Glossary.restore_terms(quote, terms)) for quote in quotes[1:]]
        masked_scope = masked[check.block]
        if check.step:
            masked_scope = next((body for number, body in numbered_book_steps(masked_scope) if number == check.step), "")
        if not source or (source not in _compact(check.source) and source not in _compact(masked_scope)):
            return False
        if not target or not first or first not in target:
            return False
        if second and (second not in target or first in second or second in first):
            return False
        scope = translated[check.block]
        if check.step:
            matching = [body for number, body in numbered_book_steps(scope, translated=True) if number == check.step]
            if len(matching) != 1 or target not in _compact(matching[0]) or not _INSTRUCTION.search(item["source"]):
                return False
            if not _action_matches(item["source"], target, first, second):
                return False
        elif check.kind == "material":
            production = _MATERIAL.search(item["source"])
            if target not in _compact(scope) or not second or production is None:
                return False
            original_production = _MATERIAL.search(check.source)
            product = check.source[:original_production.start()].strip().split() if original_production else []
            if product and (expected := _ITEM_WORDS.get(product[-1].lower())) and not expected.search(first):
                return False
            for clause in _MATERIAL_CLAUSE.finditer(_compact(scope)):
                if first in clause[1] and second not in clause[1]:
                    return False
        elif not second or target not in _compact(scope):
            return False
        elif check.kind in {"key", "key_gate"} and not (re.search(r"碎片|残片|部分|一截|一片", first) and "钥匙" in second):
            return False
        elif check.kind == "rules" and (
            not re.search(r"(?:禁止|严禁|不得|请勿|不要|不可|不许)(?:借助|利用|通过|为|以|用)", target)
            or any(role in {"禁止", "严禁", "不得", "不许"} for role in (first, second))
        ):
            return False
        elif check.kind == "element" and not any(
            group.units[i - 1].metadata.get("lore_element_color") and _compact(targets[group.units[i - 1].id]) == first
            for i in layout[check.block]
        ):
            return False
    return True
