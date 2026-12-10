"""Chinese numerals as used in legal numbering (第一百二十三条), both directions."""

from __future__ import annotations

DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
UNITS = {"十": 10, "百": 100, "千": 1000}
CHARS = "".join(DIGITS) + "".join(UNITS) + "万"


def cn2int(s: str) -> int:
    """Parse a Chinese numeral below 100 000 000. Raises ValueError on anything else."""
    if not s:
        raise ValueError("empty numeral")
    if s.isdigit():
        return int(s)
    if "万" in s:
        high, _, low = s.partition("万")
        return cn2int(high) * 10000 + (cn2int(low) if low else 0)
    total, digit = 0, None
    for ch in s:
        if ch in DIGITS:
            digit = DIGITS[ch]
        elif ch in UNITS:
            total += (1 if digit is None else digit) * UNITS[ch]
            digit = None
        else:
            raise ValueError(f"not a Chinese numeral: {s!r}")
    return total + (digit or 0)


_D = "零一二三四五六七八九"


def int2cn(n: int, _inner: bool = False) -> str:
    """Write n (1..99 999 999) the way statutes number articles: 十, 十一, 二十, 一百零五, 一千零一."""
    if n <= 0 or n >= 100_000_000:
        raise ValueError(n)
    if n >= 10000:
        high, low = divmod(n, 10000)
        out = int2cn(high) + "万"
        if low:
            out += ("零" if low < 1000 else "") + int2cn(low, True)
        return out
    parts, zero = [], False
    for value, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        d, n = divmod(n, value)
        if d:
            if zero:
                parts.append("零")
                zero = False
            parts.append(_D[d] + unit)
        elif parts:
            zero = True
    out = "".join(parts)
    return out[1:] if out.startswith("一十") and not _inner else out
