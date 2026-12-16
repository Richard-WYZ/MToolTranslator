"""Select a small, varied set of apparently sound lines for a semantic spot check."""
from __future__ import annotations

import re
from collections import deque
from typing import Iterable

_RISKS = (
    ("否定", re.compile(r"ない|なく|ません|じゃな|わけが|ぬ[。！？]|嫌|いいえ|ううん")),
    ("条件与选择", re.compile(r"場合|なら|れば|たら|もし|選択|以上|以下|未満|条件|限[りる]|以外")),
    ("数值与时间", re.compile(r"\d|[一二三四五六七八九十]+[時間日分秒回個枚]|％|%")),
    ("人名与称呼", re.compile(r"さん|ちゃん|くん|先輩|先生|様|さま|殿|[ァ-ヺー]{4,}")),
    ("上下文", re.compile(r"[「『]|\n|それ|これ|彼[女ら]?|あいつ|この人|あの子|けれど|だから")),
)


def sample_rows(candidates: Iterable[tuple[int, str]], limit: int = 12) -> dict[int, list[str]]:
    """Rotate through risk groups so even menus full of numbers cannot dominate."""
    buckets = [deque() for _ in _RISKS]
    found: dict[int, list[str]] = {}
    for row, source in candidates:
        tags = []
        for index, (label, pattern) in enumerate(_RISKS):
            if pattern.search(source):
                tags.append(label)
                buckets[index].append(row)
        if tags:
            found[row] = tags
    ranked = [deque(sorted(bucket, key=lambda row: -len(found[row]))) for bucket in buckets]
    result = {}
    while len(result) < limit and any(ranked):
        for bucket in ranked:
            while bucket and bucket[0] in result:
                bucket.popleft()
            if bucket:
                row = bucket.popleft()
                result[row] = found[row]
                if len(result) >= limit:
                    break
    return result
