"""Narrow checks for complete, unambiguous map instructions."""

from __future__ import annotations

import re

_COLORS = {"red": "红", "blue": "蓝", "green": "绿", "yellow": "黄", "white": "白", "black": "黑"}
_COLOR = "|".join(_COLORS)
_COUNT = re.compile(
    r"(?:collect|gather|bring|find|obtain) (at least|at most|no more than|no fewer than|exactly) "
    r"([1-9][0-9]{0,2}) (?:red |blue |green |yellow |golden |white |black )?(?:crystals?|gems?|coins?|keys?|apples?|diamonds?|emeralds?|stars?|"
    r"blocks?|items?|tokens?|shards?|fragments?|gold ingots?|iron ingots?)"
)
_BUTTONS = re.compile(
    rf"(?:press|push|click) (?:the )?({_COLOR}) button (before|after) "
    rf"(?:(?:pressing|pushing|clicking) )?(?:the )?({_COLOR}) (?:one|button)"
)
_GATE = re.compile(r"(?:only open (?:the|this) (?:door|gate) after|open (?:the|this) (?:door|gate) only after) "
                   r"(?:defeating|killing) (?:the )?boss")
_KEY_REQUIRED = re.compile(
    r"(?:open (?:the|this) (?:door|gate|chest) only if you have (?:a|the) key"
    r"|only open (?:the|this) (?:door|gate|chest) if you have (?:a|the) key"
    r"|you (?:must have|need) (?:a|the) key to open (?:the|this) (?:door|gate|chest))"
)
_EXCEPT = re.compile(rf"(?:do not|don't|never) (?:break|destroy) (?:any )?blocks except ({_COLOR}) wool")
_MINIMUM = re.compile(r"至少|最少|不少于|不低于|以上|起步|或更多|及更多|≥|>=")
_MAXIMUM = re.compile(r"至多|最多|不多于|不超过|不得超过|不能超过|不高于|以内|以下|或更少|≤|<=")
_NUMERAL = re.compile(r"[0-9]+|[零〇一二两三四五六七八九十百千]+")


def _count_reason(bound: str, number: str, target: str) -> str | None:
    # Do not try to interpret ranges, arithmetic, multiple counts or unit conversions.
    if re.search(r"(?<![不未能得])(?:超过|多于|少于|大于|小于|高于|低于)|[<>](?!=)", target):
        return None  # A strict inequality can use a different but equivalent integer.
    numbers = _NUMERAL.findall(target)
    if len(numbers) != 1:
        return None
    actual = numbers[0]
    if actual.isdecimal():
        if actual.lstrip("0") != number:
            return "instruction_quantity"
    else:
        # Only compare canonical Chinese numerals up to 99.
        if not re.fullmatch(r"(?:[一二三四五六七八九]?十)?[一二两三四五六七八九]?", actual):
            return None
        tens, sep, ones = actual.replace("两", "二").partition("十")
        digits = "零一二三四五六七八九"
        value = (digits.index(tens or "一") * 10 + digits.index(ones)) if sep else digits.index(tens)
        if value != int(number):
            return "instruction_quantity"
    low, high = bool(_MINIMUM.search(target)), bool(_MAXIMUM.search(target))
    if low and high:
        return None
    if bound == "exactly":
        if low or high:
            return "instruction_quantity"
    elif bound in {"at least", "no fewer than"}:
        if high or (not low and _plain_count(target)):
            return "instruction_quantity"
    elif low or (not high and _plain_count(target)):
        return "instruction_quantity"
    return None


def _plain_count(text: str) -> bool:
    return bool(re.fullmatch(
        r"(?:请|需要|你需要)?(?:收集|搜集|获取|获得|带来|找到|寻找|拿到)"
        r"(?:[0-9]+|[一二两三四五六七八九十]+)[个颗块枚把片件根锭份]?"
        r"(?:水晶|宝石|金币|钥匙|苹果|钻石|绿宝石|星星|方块|物品|代币|碎片|金锭|铁锭)", text
    ))


def _button_reason(first: str, second: str, text: str) -> str | None:
    if first == second or text.count(first) != 1 or text.count(second) != 1:
        return None
    if re.search(r"不|别|勿|禁止|严禁|避免|红石|白金|绿宝石", text):
        return None
    # A 前先 B and A 后再 B describe opposite actions despite identical color order.
    left, right = sorted((text.index(first), text.index(second)))
    between = text[left + 1:right]
    if re.search(r"(?:之|以)?前[，,]?(?:请|要|必须)?先", between):
        reversed_order = True
    elif re.search(r"(?:之|以)?后[，,]?(?:再|接着|然后|才)|再按|再点|然后|接着|→", between):
        reversed_order = False
    else:
        return None
    if (text[left] == first) == reversed_order:
        return "instruction_order"
    return None


def _english(source: str) -> str:
    return " ".join(source.lower().split()).rstrip(".!")


def is_instruction(source: str) -> bool:
    if len(source) > 180:
        return False
    english = _english(source)
    return any(rule.fullmatch(english) for rule in (_COUNT, _BUTTONS, _GATE, _KEY_REQUIRED, _EXCEPT))


def equivalent_exception(source: str, target: str) -> bool:
    """An exclusive permission can express the exact same prohibition."""
    match = _EXCEPT.fullmatch(_english(source))
    return bool(match and re.fullmatch(
        rf"(?:你)?(?:只能|只允许|仅允许|仅可|只可)(?:破坏|打破|摧毁|拆除){_COLORS[match[1]]}色?羊毛",
        "".join(target.split()).rstrip("。.!！"),
    ))


def instruction_reason(source: str, target: str) -> str | None:
    """Return a concrete contradiction or narrowly defined omission, else abstain."""
    if len(source) > 180 or len(target) > 180 or not re.search(r"[一-鿿]", target):
        return None
    english = _english(source)
    text = "".join(target.split()).rstrip("。.!！")
    if match := _COUNT.fullmatch(english):
        return _count_reason(*match.groups(), text)
    if match := _BUTTONS.fullmatch(english):
        a, when, b = match.groups()
        return _button_reason(_COLORS[a if when == "before" else b], _COLORS[b if when == "before" else a], text)
    if _GATE.fullmatch(english):
        if re.search(r"不|别|勿|未|禁止|严禁|无法", text):
            return None
        door = re.search(r"(?:打开|开启|开)(?:这扇|这道|大|这扇大)?门", text)
        boss = re.search(r"击败|打败|消灭|击杀|杀死|战胜|打倒|干掉|杀掉", text)
        if door and boss:
            if door.start() < boss.start() and re.search(r"后|再|然后", text[door.end():boss.start()]):
                return "instruction_condition"
            if boss.start() < door.start() and re.search(r"(?:之|以)?前[，,]?(?:先)?$", text[boss.end():door.start()]):
                return "instruction_condition"
        if re.fullmatch(r"(?:请|直接)?(?:打开|开启|开)(?:这扇|这道|大)?门", text):
            return "instruction_condition"
    if _KEY_REQUIRED.fullmatch(english):
        if re.fullmatch(r"(?:即使|就算)?(?:没有|没带|没拿到|无需|不需要|不用|无)钥匙(?:也|就)?(?:能|可|可以|照样能)?(?:打开|开启|开)(?:这扇|这道|这个|大)?(?:门|箱子|宝箱)", text):
            return "instruction_condition"
        if re.fullmatch(r"(?:请|直接)?(?:打开|开启|开)(?:这扇|这道|这个|大)?(?:门|箱子|宝箱)", text):
            return "instruction_condition"
    if match := _EXCEPT.fullmatch(english):
        if re.fullmatch(r"(?:请)?(?:不要|不得|严禁|禁止|别|不能|不可|勿)(?:破坏|打破|摧毁|拆除)(?:任何)?(?:[红蓝绿黄白黑]色?羊毛|方块)", text):
            return "instruction_exception"
        if color := re.fullmatch(r"(?:你)?(?:只能|只允许|仅允许|仅可|只可)(?:破坏|打破|摧毁|拆除)([红蓝绿黄白黑])色?羊毛", text):
            if color[1] != _COLORS[match[1]]:
                return "instruction_exception"
        if color := re.search(r"(?:除(?:了)?([红蓝绿黄白黑])色?羊毛|([红蓝绿黄白黑])色?羊毛除外)", text):
            if (color[1] or color[2]) != _COLORS[match[1]]:
                return "instruction_exception"
    return None
