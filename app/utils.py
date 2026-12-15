"""Small shared helpers: ids, time, hashing, money formatting."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

UTC = timezone.utc


def utcnow() -> datetime:
    """Naive UTC 'now' used everywhere inside the app (SQLite stores naive)."""
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        v = value.strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        dt = datetime.fromisoformat(v)
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.replace(microsecond=0)


def new_id(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:24]


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def jdump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def jhash(obj) -> str:
    return sha256(jdump(obj))


def money_str(minor: int) -> str:
    """Integer cents -> decimal string without thousands separators (API form)."""
    sign = "-" if minor < 0 else ""
    minor = abs(int(minor))
    return f"{sign}{minor // 100}.{minor % 100:02d}"


def money_display(minor: int, currency: str = "USD") -> str:
    sign = "-" if minor < 0 else ""
    minor = abs(int(minor))
    return f"{currency} {sign}{minor // 100:,}.{minor % 100:02d}"


def round_half_up_div(numerator: int, denominator: int) -> int:
    """Integer division rounding half up (for non-negative monetary amounts)."""
    q = Decimal(numerator) / Decimal(denominator)
    return int(q.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def digits_only(s: str) -> str:
    return re.sub(r"[^\d]", "", s)


def normalize_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def parse_quantity(text: str) -> int | None:
    d = digits_only(text)
    if not d or len(d) > 9:
        return None
    return int(d)
