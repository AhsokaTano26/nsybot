"""Frankfurter v2 区间接口：固定来源，单次请求批量读取观测。"""

from __future__ import annotations

import json
import math
from datetime import date

import httpx

from .core import Rate, RateUnavailable

MAX_RESPONSE_BYTES = 64 * 1024


class FrankfurterProvider:
    def __init__(self, name: str = "CFETS", *, transport: httpx.AsyncBaseTransport | None = None):
        self.name = name
        self.transport = transport

    async def fetch(self, start: date, end: date) -> list[Rate]:
        async with httpx.AsyncClient(transport=self.transport, timeout=15) as client:
            async with client.stream(
                "GET", "https://api.frankfurter.dev/v2/rates",
                params={"base": "JPY", "quotes": "CNY", "from": start.isoformat(),
                        "to": end.isoformat(), "providers": self.name},
                headers={"Accept-Encoding": "identity"},
            ) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise RateUnavailable("汇率响应超出大小限制")
                    body.extend(chunk)
        try:
            payload = json.loads(body)
            if not isinstance(payload, list) or not payload or len(payload) > (end - start).days + 1:
                raise ValueError("无有效历史记录")
            rates = {}
            for item in payload:
                observed = date.fromisoformat(item["date"])
                value = item["rate"]
                if (item["base"] != "JPY" or item["quote"] != "CNY"
                        or not start <= observed <= end or item["date"] != observed.isoformat()
                        or isinstance(value, bool) or not isinstance(value, (float, int))
                        or not math.isfinite(value) or value <= 0
                        or not math.isfinite(value * 100) or not math.isfinite(1 / value)
                        or observed in rates):
                    raise ValueError("币种、日期或数值不符合约定")
                rates[observed] = Rate(observed, float(value))
            return [rates[key] for key in sorted(rates)]
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise RateUnavailable("汇率接口返回无效数据") from exc
