"""Human record numbers (ADR-031, ADR-069): CASE-0000-0151 / PRB-0000-0007 from a per-prefix
monotonic counter. Incremented under `select_for_update` so concurrent creators can't collide (a
no-op on sqlite, which serializes writes anyway). Gaps are fine — ServiceNow-style.

The number is eight digits in two groups of four. People say the last group ("case one fifty-one");
the first group keeps the number unique once the counter passes 9,999. Past 99,999,999 the first
group simply grows: nothing caps the counter."""
from django.db import transaction

from .models import RecordCounter

PREFIXES = ("CASE", "PRB")


def format_number(prefix: str, value: int) -> str:
    """`format_number("CASE", 151)` → `CASE-0000-0151`."""
    high, low = divmod(int(value), 10_000)
    return f"{prefix}-{high:04d}-{low:04d}"


def canonical(text: str) -> str | None:
    """The stored form of a number someone typed, or None if it isn't one. Forgiving:
    case-insensitive, with or without the group dash or the zeros, so `case-151`, `CASE-0151`,
    `CASE-00000151` and `CASE-0000-0151` are all `CASE-0000-0151`."""
    prefix, _, rest = (text or "").strip().upper().partition("-")
    digits = rest.replace("-", "").strip()
    if prefix not in PREFIXES or not digits.isdigit():
        return None
    return format_number(prefix, int(digits))


def next_number(prefix: str) -> str:
    with transaction.atomic():
        counter, _ = RecordCounter.objects.select_for_update().get_or_create(prefix=prefix)
        counter.value += 1
        counter.save(update_fields=["value"])
    return format_number(prefix, counter.value)
