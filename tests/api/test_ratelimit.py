"""Sliding-window rate limiter."""

from __future__ import annotations

from ksb.api.ratelimit import RateLimiter


class Ticks:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _limiter(limit: int, *, max_keys: int = 100) -> tuple[RateLimiter, Ticks]:
    ticks = Ticks()
    return RateLimiter(limit, window=60.0, max_keys=max_keys, clock=ticks), ticks


def _at(limiter: RateLimiter, ticks: Ticks, times: list[float], key: str = "a") -> list[bool]:
    answers = []
    for t in times:
        ticks.now = t
        answers.append(limiter.allow(key))
    return answers


def test_a_key_gets_its_limit_in_any_window() -> None:
    limiter, ticks = _limiter(3)

    assert _at(limiter, ticks, [0, 1, 2, 3, 59.9, 60, 60.5, 61]) == [
        True, True, True, False, False, True, False, True,
    ]  # fmt: skip


def test_refused_requests_do_not_count() -> None:
    limiter, ticks = _limiter(1)

    assert _at(limiter, ticks, [0, 30, 59, 60]) == [True, False, False, True]


def test_keys_have_their_own_budget() -> None:
    limiter, ticks = _limiter(1)

    assert _at(limiter, ticks, [0, 1], key="a") == [True, False]
    assert _at(limiter, ticks, [2], key="b") == [True]


def test_while_too_many_senders_are_active_new_ones_are_refused() -> None:
    limiter, ticks = _limiter(5, max_keys=2)

    assert _at(limiter, ticks, [0], key="a") == [True]
    assert _at(limiter, ticks, [10], key="b") == [True]
    assert _at(limiter, ticks, [20], key="c") == [False]
    assert _at(limiter, ticks, [21], key="a") == [True]  # known senders keep their budget
    assert _at(limiter, ticks, [71], key="c") == [True]  # b has gone quiet: c takes its place
    assert len(limiter._hits) == 2
