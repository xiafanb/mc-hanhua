"""Offline token scenarios and per-attempt monetary reservations."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


def parse_cap(value) -> Decimal | None:
    if value is None or value == "":
        return None
    if not re.fullmatch(r"[0-9]{1,9}(?:[.][0-9]{1,6})?", str(value)):
        raise ValueError("金额上限请填非负数，最多 9 位整数、6 位小数，留空不限。")
    return Decimal(str(value))


@dataclass(frozen=True)
class Rates:
    incoming: Decimal
    outgoing: Decimal
    currency: str

    @classmethod
    def read(cls, price):
        try:
            incoming = Decimal(str(price["input_per_m"]))
            outgoing = Decimal(str(price["output_per_m"]))
            currency = price.get("currency", "CNY")
            if (incoming.is_finite() and outgoing.is_finite() and incoming >= 0 and outgoing >= 0
                    and incoming + outgoing > 0 and currency in ("CNY", "USD")):
                return cls(incoming, outgoing, currency)
        except (KeyError, TypeError, InvalidOperation):
            pass
        raise ValueError("请为当前模型填写完整的输入和输出单价，至少一项大于 0。")

    def amount(self, prompt, completion):
        return (self.incoming * prompt + self.outgoing * completion) / 1_000_000


class SpendingLimit:
    """All balance mutations run under the owning RunCostLedger lock."""

    def __init__(self, limit, model, price):
        self.limit = parse_cap(limit)
        if self.limit is None:
            raise ValueError("缺少金额上限。")
        self.model = model
        self.rates = Rates.read(price) if self.limit else None
        self.charged = Decimal(0)
        self.problem = ""

    def summary(self):
        return {"limit": str(self.limit), "accounted": format(self.charged, "f"),
                "currency": self.rates.currency if self.rates else "", "warning": self.problem}

    def quote(self, model, payload):
        if not self.rates or model != self.model:
            return None
        # Byte-level upper estimate plus a margin for chat framing. Never
        # assume a prompt cache hit. Preserve explicit glossary output bounds.
        size = len(json.dumps(payload, ensure_ascii=False).encode("utf8"))
        output = payload.get("max_completion_tokens", payload.get("max_tokens"))
        if type(output) is not int or output <= 0:
            return None
        return self.rates.amount(size + 256 + 32 * len(payload.get("messages", [])), output)

    def settle(self, reserved, usage):
        if not usage or "prompt_tokens" not in usage or "completion_tokens" not in usage:
            self.problem = "接口未返回完整 Token 用量，保留预留金额，暂停后续请求。"
            return
        prompt, completion = usage["prompt_tokens"], usage["completion_tokens"]
        if (prompt + completion == 0 or usage.get("total_tokens", prompt + completion) != prompt + completion
                or usage.get("reasoning_tokens", 0) > completion or usage.get("cached_tokens", 0) > prompt):
            self.problem = "接口用量不完整，暂停后续请求。"
            return
        actual = self.rates.amount(prompt, completion)
        self.charged += actual - reserved
        if actual > reserved:
            self.problem = "接口回报费用高于本地预留，暂停后续请求，请核对账单。"


def scan_forecast(units, mt):
    """Two cold-cache scenarios, grouped using the production container rules."""
    from .quality import build_translation_groups

    low_in = high_in = low_out = high_out = 0
    for group in build_translation_groups(units):
        n = len(group.units)
        calls = n if mt else 1 + int(group.requires_review)
        size = sum(len(u.source_text.encode("utf8")) for u in group.units)
        # Variable instructions, context and labels; review also sees drafts.
        low_in += (calls * 40 if mt else 300) + size // 4 + 4 * n
        high_in += calls * (450 if mt else 2400) + (1 if mt else 3) * (size + 48 * n)
        low_out += max(n, size // 8)
        high_out += (1 if mt else calls) * (size + 24 * n)
    return low_in, high_in, low_out, high_out


def forecast_text(tokens, price):
    if tokens is None:
        return "请重新扫描以更新估算。"
    a, b, c, d = tokens
    if not b:
        return "扫描范围内没有需要送翻的正文。"
    try:
        rates = Rates.read(price)
        cost = f"{rates.amount(a, c):.6f}–{rates.amount(b, d):.6f} {rates.currency}"
    except ValueError:
        cost = "请补全模型单价"
    return (f"正文冷缓存粗估 {cost} · 输入 {a:,}–{b:,}，输出 {c:,}–{d:,} Token。"
            "仅计已扫描文本，低值按草稿，高值含常规审校。未计自动术语、额外整句、重试和缓存减免。")
