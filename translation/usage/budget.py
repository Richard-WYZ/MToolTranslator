"""Per-run admission control shared by all physical inference requests."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable, Mapping
from typing import Any


class BudgetExceeded(RuntimeError):
    """An intentional stop before sending the next request."""

    retryable = False
    configuration_error = True
    budget_exceeded = True


def normalize_budget(budget: Mapping[str, Any] | None) -> dict[str, int | float]:
    """Validate limits. Prices and maximum cost use the same user-selected currency."""
    if budget is None:
        return {}
    if not isinstance(budget, Mapping):
        raise ValueError("任务预算格式无效")
    fields = {"max_requests", "max_tokens", "max_cost", "input_price", "output_price"}
    if set(budget) - fields:
        raise ValueError("任务预算包含未知选项")
    result: dict[str, int | float] = {}
    for key, raw in budget.items():
        if raw is None or raw == "":
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("预算和单价必须是非负数字") from None
        if isinstance(raw, bool) or not math.isfinite(value) or value < 0 or value > 1e15:
            raise ValueError("预算和单价必须是合理的非负数字")
        if key in {"max_tokens", "max_requests"}:
            if not value.is_integer():
                raise ValueError("请求次数和 Token 上限必须是整数")
            value = int(value)
        if value:
            result[key] = value
    if result.get("max_cost") and not (result.get("input_price") and result.get("output_price")):
        raise ValueError("使用费用上限时，请填写每百万 Token 的输入和输出单价")
    return result


def _reservation(payload: dict[str, Any], *, enforce_limit: bool) -> tuple[int, int]:
    # A conservative byte-based bound covers common byte-level tokenizers
    # without installing model-specific dictionaries. Provider-added context,
    # reasoning and special token rules can still differ from this estimate.
    fields = ("input", "instructions", "messages", "system", "prompt", "format", "response_format", "text")
    body = {key: payload[key] for key in fields if key in payload}
    encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    prompt = len(encoded) + 16
    if "prompt" in payload:
        params, key = payload.get("options", {}), "num_predict"
    else:
        params = payload
        key = "max_output_tokens" if "input" in payload else "max_tokens"
    limit = int(params.get(key) or 0)
    if limit <= 0:
        limit = 2048
        if enforce_limit:
            params[key] = limit
            if key == "num_predict":
                payload["options"] = params
    return prompt, limit


class RunBudget:
    """Reserve all in-flight calls before dispatch. Settle from response usage."""

    def __init__(self, limits: dict[str, int | float]) -> None:
        self.limits = limits
        self._changed = threading.Condition()
        self._requests = self._tokens = self._estimated = self._inflight = 0
        self._cost = self._reserved_cost = 0.0
        self._reason = ""

    def _price(self, prompt: int, completion: int, unknown: int = 0) -> float:
        input_price = self.limits.get("input_price", 0)
        output_price = self.limits.get("output_price", 0)
        return (prompt * input_price + completion * output_price + unknown * max(input_price, output_price)) / 1e6

    def _block(self, reason: str) -> None:
        self._reason = reason + "，可调整预算后继续。"
        self._changed.notify_all()
        raise BudgetExceeded(self._reason)

    def reserve(
        self, payload: dict[str, Any], check_cancelled: Callable[[], None] | None,
    ) -> tuple[int, int]:
        limits = self.limits
        estimate = _reservation(payload, enforce_limit=bool(limits.get("max_tokens") or limits.get("max_cost")))
        size = sum(estimate)
        price = self._price(*estimate)
        while True:
            # A paused task may wait here. Let in-flight requests settle and
            # observers read their progress without contending on that pause.
            if check_cancelled:
                check_cancelled()
            with self._changed:
                if self._reason:
                    raise BudgetExceeded(self._reason)
                if limits.get("max_requests") and self._requests >= limits["max_requests"]:
                    self._block(f"本轮已达 {self._requests:,} 次请求上限")
                if limits.get("max_tokens") and self._tokens + size > limits["max_tokens"]:
                    self._block(f"本轮剩余 Token 不足，下一次请求预计需预留 {size:,} Token")
                if limits.get("max_cost") and self._cost + price > limits["max_cost"]:
                    self._block(f"本轮剩余费用不足，下一次请求预计需预留 {price:.6g}")
                # A reserved request may use only a fraction of its cap. Wait
                # for its receipt before deciding the next batch cannot fit.
                if (
                    (limits.get("max_tokens") and self._tokens + size + self._inflight > limits["max_tokens"])
                    or (limits.get("max_cost") and self._cost + price + self._reserved_cost > limits["max_cost"])
                ):
                    self._changed.wait(timeout=0.25)
                    continue
                self._requests += 1
                self._inflight += size
                self._reserved_cost += price
                return estimate

    def settle(self, estimate: tuple[int, int], usage: tuple[int, int, int]) -> None:
        with self._changed:
            self._inflight -= sum(estimate)
            self._reserved_cost = max(0.0, self._reserved_cost - self._price(*estimate))
            prompt, completion, total = usage
            if not total:
                # Missing usage or failed connections are uncertain. Do not
                # turn them into free requests or add them to provider totals.
                prompt, completion = estimate
                total = prompt + completion
                self._estimated += total
            self._tokens += total
            self._cost += self._price(prompt, completion, max(0, total - prompt - completion))
            self._changed.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._changed:
            priced = bool(self.limits.get("input_price") and self.limits.get("output_price"))
            return {
                **self.limits, "accounted_tokens": self._tokens,
                "estimated_tokens": self._estimated, "inflight_tokens": self._inflight,
                "estimated_cost": round(self._cost, 10) if priced else None,
                "blocked": bool(self._reason), "reason": self._reason,
            }
