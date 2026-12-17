"""Stdlib-only cron expressions: parse a 5-field spec, find the next fire time.

Supported syntax per field (minute hour day-of-month month day-of-week):
``*``, ``a``, ``a-b``, ``*/n``, ``a-b/n``, and comma lists of those. Month
and weekday accept three-letter English names (``jan``, ``mon``); weekday 7
means Sunday. As in classic cron, when both day-of-month and day-of-week are
restricted a day matches if *either* matches. ``@hourly``, ``@daily``,
``@weekly``, ``@monthly`` and ``@yearly`` aliases are accepted.
"""

from datetime import UTC, datetime, timedelta
from dataclasses import dataclass

_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
_MONTHS = {
    n: i
    for i, n in enumerate(
        "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1
    )
}
_DAYS = {n: i for i, n in enumerate("sun mon tue wed thu fri sat".split())}

#: Give up looking for a next fire after this many days (e.g. ``0 0 31 2 *``).
_HORIZON_DAYS = 366 * 8


@dataclass(frozen=True)
class CronSchedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    days_restricted: bool
    weekdays_restricted: bool

    def day_matches(self, when: datetime) -> bool:
        if when.month not in self.months:
            return False
        dom = when.day in self.days
        dow = ((when.weekday() + 1) % 7) in self.weekdays
        if self.days_restricted and self.weekdays_restricted:
            return dom or dow
        return dom and dow

    def next_after(self, after: datetime) -> datetime | None:
        """First matching minute strictly after ``after`` (same tzinfo).

        With a timezone-aware ``after`` the search is over real instants:
        wall-clock times skipped by a DST jump never match, and a time that
        occurs twice (clocks going back) fires at each occurrence. A naive
        ``after`` is treated as plain wall-clock time.

        Returns ``None`` when nothing matches within ~8 years.
        """
        hours = sorted(self.hours)
        minutes = sorted(self.minutes)
        day = after.replace(hour=0, minute=0, second=0, microsecond=0)
        for _ in range(_HORIZON_DAYS):
            if self.day_matches(day):
                best: datetime | None = None
                for hour in hours:
                    for minute in minutes:
                        for candidate in _instants(day, hour, minute):
                            if instant_key(candidate) > instant_key(after) and (
                                best is None
                                or instant_key(candidate) < instant_key(best)
                            ):
                                best = candidate
                if best is not None:
                    return best
            day = (day + timedelta(days=1)).replace(hour=0, minute=0)
        return None


def instant_key(moment: datetime) -> float:
    """Orderable value: the real instant for aware datetimes.

    Same-zone aware datetimes compare by wall clock (ignoring ``fold``), which
    misorders the repeated DST hour; ``timestamp()`` does not.
    """
    return (
        moment.timestamp()
        if moment.tzinfo is not None
        else moment.replace(tzinfo=UTC).timestamp()
    )


def _instants(day: datetime, hour: int, minute: int) -> list[datetime]:
    """Real instants at which the wall clock reads ``day`` ``hour:minute``.

    Naive input yields the one wall-clock value. For an aware ``day``: none
    when that time falls in a DST gap, two when it falls in the repeated hour.
    """
    naive = day.replace(hour=hour, minute=minute, tzinfo=None)
    if day.tzinfo is None:
        return [naive]
    found: list[datetime] = []
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=day.tzinfo, fold=fold)
        roundtrip = candidate.astimezone(UTC).astimezone(day.tzinfo)
        if roundtrip.replace(tzinfo=None) != naive:
            continue  # nonexistent wall time (spring-forward gap)
        if all(candidate.utcoffset() != other.utcoffset() for other in found):
            found.append(candidate)
    return found


def _value(token: str, names: dict[str, int], lo: int, hi: int, label: str) -> int:
    text = token.strip().lower()
    if text in names:
        return names[text]
    try:
        number = int(text)
    except ValueError:
        raise ValueError(f"cron {label}: invalid value {token!r}") from None
    if not lo <= number <= hi:
        raise ValueError(f"cron {label}: {number} is outside {lo}-{hi}")
    return number


def _field(
    text: str, lo: int, hi: int, label: str, names: dict[str, int] | None = None
) -> tuple[frozenset[int], bool]:
    """Parse one field; returns (values, restricted)."""
    names = names or {}
    values: set[int] = set()
    restricted = False
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"cron {label}: empty list item")
        base, slash, step_text = part.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) < 1:
                raise ValueError(f"cron {label}: invalid step {step_text!r}")
            step = int(step_text)
        if base == "*":
            start, end = lo, hi
            if step == 1:
                values.update(range(lo, hi + 1))
                continue
        elif "-" in base:
            left, _, right = base.partition("-")
            start = _value(left, names, lo, hi, label)
            end = _value(right, names, lo, hi, label)
            if start > end:
                raise ValueError(f"cron {label}: range {base!r} is reversed")
        else:
            start = _value(base, names, lo, hi, label)
            end = hi if slash else start
        restricted = True
        values.update(range(start, end + 1, step))
    return frozenset(values), restricted


def parse_cron(expression: str) -> CronSchedule:
    """Parse a 5-field cron expression (or an ``@alias``).

    Raises:
        ValueError: Wrong field count or an out-of-range/invalid token.
    """
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("cron expression must be a non-empty string")
    text = _ALIASES.get(expression.strip().lower(), expression.strip())
    fields = text.split()
    if len(fields) != 5:
        raise ValueError(
            "cron expression needs 5 fields: minute hour day-of-month month "
            f"day-of-week (got {len(fields)})"
        )
    minutes, _ = _field(fields[0], 0, 59, "minute")
    hours, _ = _field(fields[1], 0, 23, "hour")
    days, days_restricted = _field(fields[2], 1, 31, "day-of-month")
    months, _ = _field(fields[3], 1, 12, "month", _MONTHS)
    weekdays, weekdays_restricted = _field(fields[4], 0, 7, "day-of-week", _DAYS)
    if 7 in weekdays:
        weekdays = frozenset((weekdays - {7}) | {0})
    return CronSchedule(
        minutes,
        hours,
        days,
        months,
        weekdays,
        days_restricted,
        weekdays_restricted,
    )
