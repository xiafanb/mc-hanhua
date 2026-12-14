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


def glossary_forecast(units):
    """Cold scenarios, not reservations. Model-selected term density is unknown at scan time."""
    from .auto_glossary import _batches, _discovery_records, _short_records, collect_evidence

    rows = _discovery_records(collect_evidence(units))
    if not rows:
        return None
    calls = size = 0
    for part in (rows, _short_records(rows)):
        for batch in _batches(part):
            calls += 1
            size += len(json.dumps(batch, ensure_ascii=False).encode("utf8"))
    # Discovery and coverage, then sparse/dense candidates through definition,
    # review, repair and alignment. Long records may contain several distinct names.
    volume = sum(1 + len(row["text"]) // 180 for row in rows)
    sparse, dense = max(1, volume // 10), max(1, (volume + 1) // 2)
    return (size // 4 + calls * 400 + sparse * 250, size // 2 + calls * 900 + dense * 900,
            sparse * 90, dense * 240)


def forecast_text(tokens, price, *, glossary=False):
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
    if glossary:
        return (f"自动术语冷缓存粗估 {cost} · 输入 {a:,}–{b:,}，输出 {c:,}–{d:,} Token。"
                "按术语稀疏至密集估算，未扣缓存，未计重试。")
    return (f"正文冷缓存粗估 {cost} · 输入 {a:,}–{b:,}，输出 {c:,}–{d:,} Token。"
            "仅计已扫描文本，低值按草稿，高值含常规审校。不含术语、额外整句、重试和缓存减免。")
