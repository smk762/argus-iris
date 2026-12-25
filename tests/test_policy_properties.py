"""Property tests for the policy file's schedules (#110): ``Cron`` and ``parse_duration``.

The policy file is the operator's, loaded at start-up: a cron or duration it holds either builds or is refused with
``ValueError`` (which pydantic reports against the field), and a window is open exactly while its elapsed duration
since a matching minute has not run out, whatever the clocks did in between.

``Cron.matches`` is compared with croniter, a separate cron implementation (a dev dependency, tests only).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

import pytest
from croniter import croniter
from hypothesis import assume, example, given
from hypothesis import strategies as st

from vramstoker.broker.policy import Cron, parse_duration

RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))  # the test's own copy of the five fields' bounds


@st.composite
def cron_part(draw: st.DrawFn, lo: int, hi: int) -> str:
    """One comma-separated part of a field, in the grammar the policy module documents.

    Two spellings are left to tests of their own, because croniter reads them its own way. A range is never ``a-a``
    here: croniter takes that as the whole cycle, where cron (and ``Cron``) take the one value. And the weekday field
    has no open-ended ``a/n``: ``Cron`` runs it to 7 (Sunday, as ``a-7/n``), croniter stops at Saturday.
    """
    kinds = ["*", "n", "a-b", "*/n", "a-b/n"] + (["a/n"] if hi != 7 else [])
    kind = draw(st.sampled_from(kinds))
    a = draw(st.integers(lo, hi - 1))
    b = draw(st.integers(a + 1, hi))
    step = draw(st.integers(1, hi))
    return {
        "*": "*",
        "n": f"{a}",
        "a-b": f"{a}-{b}",
        "*/n": f"*/{step}",
        "a-b/n": f"{a}-{b}/{step}",
        "a/n": f"{a}/{step}",
    }[kind]


def cron_field(lo: int, hi: int) -> st.SearchStrategy[str]:
    return st.one_of(st.just("*"), st.lists(cron_part(lo, hi), min_size=1, max_size=3).map(",".join))


valid_crons = st.tuples(*(cron_field(lo, hi) for lo, hi in RANGES)).map(" ".join)


def _days_are_plain(expr: str) -> bool:
    """Neither day field names every day without being a plain ``*`` (``*/1``, ``0-6``, ``1-31``)."""
    parts, cron = expr.split(), Cron(expr)
    return (parts[2] == "*" or cron.dom != set(range(1, 32))) and (parts[4] == "*" or cron.dow != set(range(7)))


# What is compared with croniter. Cron implementations disagree on whether a day field that names every day another
# way than "*" counts as set (when both are set, either may match): croniter's answer depends on the other field,
# Cron's is always "set". Those expressions are left out of the comparison.
comparable_crons = valid_crons.filter(_days_are_plain)
# Anything five fields long: the grammar's own characters in any order, numbers out of range, and arbitrary text.
loose_field = st.one_of(
    st.text("0123456789*/,-", min_size=1, max_size=8),
    st.integers(-5, 10**6).map(str),
    st.text(st.characters(exclude_categories=["Z", "Cc", "Cs"]), min_size=1, max_size=6),
)
loose_crons = st.one_of(st.lists(loose_field, min_size=5, max_size=5).map(" ".join), st.text(max_size=40), valid_crons)
# Quarter seconds: exact as floats and as timedeltas, so the test and the code agree on where a window ends.
durations = st.integers(0, 36 * 3600 * 4).map(lambda quarters: quarters / 4)
minutes = st.datetimes(datetime(2000, 1, 1), datetime(2040, 1, 1)).map(lambda t: t.replace(second=0, microsecond=0))

# Zones whose clocks change in different ways: an hour, half an hour (Lord Howe), southern summer, none at all.
ZONES = ("UTC", "America/Los_Angeles", "Europe/London", "Australia/Lord_Howe", "America/Sao_Paulo", "Asia/Kolkata")
# Minutes around a clock change in each direction (UTC), so examples land where wall time and elapsed time differ.
CHANGES = (
    ("America/Los_Angeles", datetime(2026, 3, 8, 10, 0, tzinfo=UTC)),  # forward
    ("America/Los_Angeles", datetime(2026, 11, 1, 9, 0, tzinfo=UTC)),  # back
    ("Europe/London", datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),
    ("Europe/London", datetime(2026, 10, 25, 1, 0, tzinfo=UTC)),
    ("Australia/Lord_Howe", datetime(2026, 4, 4, 15, 0, tzinfo=UTC)),
    ("Australia/Lord_Howe", datetime(2026, 10, 3, 15, 30, tzinfo=UTC)),
)


@st.composite
def local_times(draw: st.DrawFn) -> datetime:
    """An aware time in one of ZONES, half of them within a few hours of a clock change."""
    if draw(st.booleans()):
        zone, change = draw(st.sampled_from(CHANGES))
        at = change + timedelta(seconds=draw(st.integers(-4 * 3600, 4 * 3600)))
    else:
        zone = draw(st.sampled_from(ZONES))
        at = draw(st.datetimes(datetime(2020, 1, 1), datetime(2035, 1, 1), timezones=st.just(UTC)))
    return at.astimezone(ZoneInfo(zone))


@given(loose_crons)
@example("* * * *")
@example("60 * * * *")
@example("*/0 * * * *")
@example("1-2-3 * * * *")
@example("- / , * *")
@example(f"{'9' * 5000} * * * *")
def test_a_cron_builds_or_is_refused_with_valueerror(expr: str) -> None:
    try:
        cron = Cron(expr)
    except ValueError:
        return
    assert len(expr.split()) == 5
    for got, (lo, hi) in zip((cron.minute, cron.hour, cron.dom, cron.month), RANGES, strict=False):
        assert got and all(lo <= v <= hi for v in got)
    assert cron.dow and cron.dow <= set(range(7))
    assert isinstance(cron.matches(datetime(2026, 11, 16, 12, 0)), bool)


@given(valid_crons)
def test_every_expression_in_the_documented_grammar_builds(expr: str) -> None:
    assert Cron(expr).expr == expr


@given(expr=comparable_crons, t=minutes)
@example(expr="0 0 * * 7", t=datetime(2026, 11, 15, 0, 0))  # 7 is Sunday too
@example(expr="0 0 1 * 1", t=datetime(2026, 11, 16, 0, 0))  # both day fields set: either may match
@example(expr="0 0 */2 * 1", t=datetime(2026, 6, 8, 0, 0))  # a stepped star is a restriction too
@example(expr="0 0 * * 5-7", t=datetime(2026, 6, 7, 0, 0))
@example(expr="5/15 * * * *", t=datetime(2026, 6, 7, 0, 35))
def test_matches_agrees_with_croniter(expr: str, t: datetime) -> None:
    assert Cron(expr).matches(t) == croniter.match(expr, t)


@given(field=st.integers(0, 4), data=st.data(), t=minutes)
def test_a_range_of_one_value_is_that_value(field: int, data: st.DataObject, t: datetime) -> None:
    lo, hi = RANGES[field]
    value = data.draw(st.integers(lo, hi))
    parts = ["*"] * 5
    parts[field] = f"{value}-{value}"
    single = list(parts)
    single[field] = f"{value}"
    assert Cron(" ".join(parts)).matches(t) == Cron(" ".join(single)).matches(t) == croniter.match(" ".join(single), t)


@given(field=st.integers(0, 4), data=st.data(), t=minutes)
@example(field=4, data=None, t=datetime(2026, 6, 7, 0, 0)).via("a weekday step from 1 reaches Sunday as 7")
def test_an_open_ended_step_runs_to_the_end_of_the_field(field: int, data: st.DataObject | None, t: datetime) -> None:
    lo, hi = RANGES[field]
    start, step = (data.draw(st.integers(lo, hi)), data.draw(st.integers(1, hi))) if data else (1, 2)
    short, long = ["*"] * 5, ["*"] * 5
    short[field], long[field] = f"{start}/{step}", f"{start}-{hi}/{step}"
    assert Cron(" ".join(short)).matches(t) == Cron(" ".join(long)).matches(t)
    if start < hi:  # not croniter's whole-cycle a-a
        assert Cron(" ".join(short)).matches(t) == croniter.match(" ".join(long), t)


@given(expr=comparable_crons, now=local_times(), duration_s=durations)
# The windows of test_policy.py's DST test: an hour's window opened 1h45m ago by elapsed time (45 minutes by the wall
# clock), and one opened 45 minutes ago across the spring change.
@example(
    expr="30 0 * * *",
    now=datetime(2026, 11, 1, 9, 15, tzinfo=UTC).astimezone(ZoneInfo("America/Los_Angeles")),
    duration_s=3600.0,
)
@example(
    expr="30 1 * * *",
    now=datetime(2026, 3, 8, 10, 15, tzinfo=UTC).astimezone(ZoneInfo("America/Los_Angeles")),
    duration_s=3600.0,
)
@example(expr="* * * * *", now=datetime(2026, 6, 1, 12, 0, 30, tzinfo=UTC), duration_s=0.0)
def test_open_since_is_the_latest_matching_minute_inside_the_window(
    expr: str, now: datetime, duration_s: float
) -> None:
    cron = Cron(expr)
    opened = cron.open_since(now, duration_s)

    # The reference: every whole minute less than duration_s of elapsed time before now, latest first, each read on
    # the wall clock of now's zone.
    minute = now.astimezone(UTC).replace(second=0, microsecond=0)
    expected = None
    while (now - minute).total_seconds() < duration_s:
        if croniter.match(expr, minute.astimezone(now.tzinfo).replace(tzinfo=None)):
            expected = minute
            break
        minute -= timedelta(minutes=1)

    if expected is None:
        assert opened is None
        return
    assert opened is not None
    assert opened.astimezone(UTC) == expected  # compared in UTC: two wall-clock readings can be equal an hour apart
    assert opened.tzinfo is now.tzinfo and cron.matches(opened)
    # Elapsed time, so in UTC: two times in one zone subtract by wall clock.
    assert 0 <= (now.astimezone(UTC) - opened.astimezone(UTC)).total_seconds() < duration_s


@given(expr=valid_crons, now=local_times(), duration_s=durations, longer_s=durations)
def test_a_longer_window_is_open_whenever_a_shorter_one_is(expr, now, duration_s, longer_s) -> None:
    cron = Cron(expr)
    opened = cron.open_since(now, duration_s)
    assume(opened is not None)
    assert cron.open_since(now, duration_s + longer_s) == opened


weird = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.integers(10**300, 10**400),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=20),
    st.text("0123456789.smhd -+e", max_size=12),
    st.from_regex(r"\s*\d{1,400}(\.\d{1,5})?\s*[smhd]?\s*", fullmatch=True),
    st.binary(max_size=8),
    st.lists(st.integers(), max_size=2),
    st.decimals(allow_nan=True, allow_infinity=True),
    st.fractions(),
)


@given(weird)
@example(float("inf"))
@example(float("nan"))
@example("9" * 400)
@example(10**400)
@example(True)
@example("-5m")
@example(Decimal("NaN"))
@example(Fraction(1, 3))
def test_a_duration_is_finite_and_not_negative_or_refused_with_valueerror(value: object) -> None:
    try:
        seconds = parse_duration(value)
    except ValueError:
        return
    assert isinstance(seconds, float) and math.isfinite(seconds) and seconds >= 0


@given(
    number=st.one_of(st.integers(0, 10**6), st.decimals(0, 10**6, places=3)),
    unit=st.sampled_from([("", 1), ("s", 1), ("m", 60), ("h", 3600), ("d", 86400)]),
    pad=st.sampled_from(["", " "]),
)
def test_a_duration_is_its_number_times_its_unit(number, unit: tuple[str, int], pad: str) -> None:
    suffix, scale = unit
    assert parse_duration(f"{pad}{number}{pad}{suffix}{pad}") == pytest.approx(float(number) * scale)
    assert parse_duration(float(number)) == float(number)
