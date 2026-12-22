from __future__ import annotations

import math


def col(header: list[str], names: tuple[str, ...]) -> int | None:
    norm = {h.lower().replace("_", "").replace("-", "").replace(".", ""): i for i, h in enumerate(header)}
    for n in names:
        key = n.lower().replace("_", "").replace("-", "").replace(".", "")
        if key in norm:
            return norm[key]
    return None


def to_float(cell: str) -> float | None:
    try:
        value = float(cell)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * q
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(s) - 1)
    frac = pos - lo
    return s[lo] + (s[hi] - s[lo]) * frac


def truncate(text: str, n: int = 28) -> str:
    text = str(text)
    return text if len(text) <= n else text[: n - 1] + "…"
