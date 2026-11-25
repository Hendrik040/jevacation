"""Tests for director/clock.py: the virtual clock that tests and replays move by hand, and the real one.

The module and class docstrings of clock.py are the specification. Every wait in this file has a
timeout, so a sleeper that is never woken fails the test instead of hanging the run.
"""

from __future__ import annotations

import asyncio
import math
import time

import pytest

from director.clock import RealClock, VirtualClock

WAIT_S = 5.0
"""The longest any single step of a test may take in real time."""


async def _within(awaitable, seconds: float = WAIT_S):
    """Await something, but give up (and fail) after `seconds` of real time."""
    return await asyncio.wait_for(awaitable, seconds)


def _sleeper(clock: VirtualClock, seconds: float, log: list, name: object) -> asyncio.Task:
    """Start a task that sleeps on the virtual clock and then writes its name and the time into `log`."""

    async def run() -> None:
        await clock.sleep(seconds)
        log.append((name, clock.now()))

    return asyncio.create_task(run())


async def _finish(*tasks: asyncio.Task) -> None:
    """Cancel whatever is still running, so no test leaves a task behind."""
    for task in tasks:
        task.cancel()
    await _within(asyncio.gather(*tasks, return_exceptions=True))


# ------------------------------------------------------------------ where time starts and how it moves


def test_virtual_clock_starts_at_zero_by_default() -> None:
    clock = VirtualClock()
    assert clock.now() == 0.0
    assert isinstance(clock.now(), float)


def test_virtual_clock_starts_where_it_is_told_and_returns_a_float() -> None:
    clock = VirtualClock(start=7)
    assert clock.now() == 7.0
    assert isinstance(clock.now(), float)


def test_virtual_clock_stands_still_while_real_time_passes() -> None:
    clock = VirtualClock(3.5)
    time.sleep(0.01)
    assert clock.now() == 3.5


async def test_advance_moves_time_forward_by_the_amount_given() -> None:
    clock = VirtualClock()
    await _within(clock.advance(1.25))
    assert clock.now() == 1.25
    await _within(clock.advance(0.75))
    assert clock.now() == 2.0


async def test_advance_by_zero_leaves_the_time_alone() -> None:
    clock = VirtualClock(4.0)
    await _within(clock.advance(0))
    assert clock.now() == 4.0


@pytest.mark.parametrize("seconds", [-0.001, -1, -1e9, float("-inf")])
async def test_advance_by_a_negative_amount_is_refused_and_changes_nothing(seconds: float) -> None:
    clock = VirtualClock(2.0)
    with pytest.raises(ValueError, match="backwards"):
        await _within(clock.advance(seconds))
    assert clock.now() == 2.0


def test_set_jumps_forward() -> None:
    clock = VirtualClock()
    clock.set(12.5)
    assert clock.now() == 12.5
    clock.set(12.5)  # the same time again is not backwards
    assert clock.now() == 12.5
    clock.set(13)
    assert clock.now() == 13.0 and isinstance(clock.now(), float)


def test_set_refuses_to_go_backwards_and_changes_nothing() -> None:
    clock = VirtualClock(10.0)
    with pytest.raises(ValueError, match="backwards"):
        clock.set(9.999)
    assert clock.now() == 10.0


async def test_time_never_goes_backwards_over_a_mix_of_moves() -> None:
    clock = VirtualClock()
    seen = [clock.now()]
    for step in (0.0, 0.1, 0.0, 2.5, 1e-9, 0.3):
        await _within(clock.advance(step))
        seen.append(clock.now())
        clock.set(clock.now() + step)
        seen.append(clock.now())
    assert seen == sorted(seen)
    assert seen[-1] > seen[0]


# ----------------------------------------------------------------------------------------- sleepers


async def test_a_sleeper_does_not_wake_until_the_clock_is_moved() -> None:
    clock = VirtualClock()
    log: list = []
    task = _sleeper(clock, 1.0, log, "a")
    await asyncio.sleep(0.02)  # real time passes, virtual time does not
    assert log == []
    assert clock.sleeping == 1
    await _within(clock.advance(1.0))
    assert log == [("a", 1.0)]
    assert clock.sleeping == 0
    await _within(task)


async def test_advancing_exactly_to_the_wake_time_wakes_and_a_hair_less_does_not() -> None:
    clock = VirtualClock()
    log: list = []
    task = _sleeper(clock, 1.0, log, "a")
    await _within(clock.advance(math.nextafter(1.0, 0.0)))
    assert log == []
    assert clock.sleeping == 1
    await _within(clock.advance(1.0 - clock.now()))
    assert clock.now() == 1.0
    assert log == [("a", 1.0)]
    await _within(task)


async def test_the_wake_time_counts_from_the_moment_sleep_was_called() -> None:
    clock = VirtualClock(start=100.0)
    log: list = []
    await _within(clock.advance(5.0))
    task = _sleeper(clock, 2.0, log, "a")
    await _within(clock.advance(1.999))
    assert log == []
    await _within(clock.advance(0.001))
    assert [name for name, _ in log] == ["a"]
    assert log[0][1] == pytest.approx(107.0)
    await _within(task)


async def test_sleepers_wake_in_the_order_of_their_wake_times_whatever_order_they_started_in() -> None:
    clock = VirtualClock()
    log: list = []
    tasks = [_sleeper(clock, seconds, log, seconds) for seconds in (3.0, 1.0, 2.5, 0.5, 2.0)]
    await _within(clock.advance(10.0))
    assert [name for name, _ in log] == [0.5, 1.0, 2.0, 2.5, 3.0]
    await _within(asyncio.gather(*tasks))


async def test_each_sleeper_sees_its_own_wake_time_not_the_end_of_the_advance() -> None:
    clock = VirtualClock()
    log: list = []
    tasks = [_sleeper(clock, seconds, log, seconds) for seconds in (3.0, 1.0, 2.0)]
    await _within(clock.advance(10.0))
    assert log == [(1.0, 1.0), (2.0, 2.0), (3.0, 3.0)]
    assert clock.now() == 10.0
    await _within(asyncio.gather(*tasks))


async def test_sleepers_with_the_same_wake_time_wake_in_the_order_they_went_to_sleep() -> None:
    clock = VirtualClock()
    log: list = []
    tasks = [_sleeper(clock, 1.0, log, name) for name in ("first", "second", "third", "fourth")]
    await _within(clock.advance(1.0))
    assert [name for name, _ in log] == ["first", "second", "third", "fourth"]
    assert {t for _, t in log} == {1.0}
    await _within(asyncio.gather(*tasks))


async def test_only_the_sleepers_that_are_due_wake() -> None:
    clock = VirtualClock()
    log: list = []
    tasks = [_sleeper(clock, seconds, log, seconds) for seconds in (1.0, 2.0, 3.0)]
    await _within(clock.advance(2.0))
    assert [name for name, _ in log] == [1.0, 2.0]
    assert clock.sleeping == 1
    await _within(clock.advance(1.0))
    assert [name for name, _ in log] == [1.0, 2.0, 3.0]
    await _within(asyncio.gather(*tasks))


async def test_code_that_sleeps_in_a_loop_runs_once_per_period_inside_one_advance() -> None:
    clock = VirtualClock()
    beats: list[float] = []

    async def metronome() -> None:
        while True:
            await clock.sleep(1.0)
            beats.append(clock.now())

    task = asyncio.create_task(metronome())
    await _within(clock.advance(3.5))
    assert beats == [1.0, 2.0, 3.0]
    assert clock.now() == 3.5
    await _within(clock.advance(0.5))
    assert beats == [1.0, 2.0, 3.0, 4.0]
    await _finish(task)


async def test_two_loops_with_different_periods_interleave_as_on_a_real_clock() -> None:
    clock = VirtualClock()
    log: list = []

    async def loop(name: str, period: float) -> None:
        while True:
            await clock.sleep(period)
            log.append((name, clock.now()))

    tasks = [asyncio.create_task(loop("slow", 1.5)), asyncio.create_task(loop("fast", 1.0))]
    await _within(clock.advance(3.0))
    # At 3.0 both are due. "slow" asked first (at 1.5, before "fast" asked again at 2.0), so it wakes first.
    assert log == [("fast", 1.0), ("slow", 1.5), ("fast", 2.0), ("slow", 3.0), ("fast", 3.0)]
    await _finish(*tasks)


async def test_advance_by_zero_wakes_nobody_who_is_not_due() -> None:
    clock = VirtualClock()
    log: list = []
    task = _sleeper(clock, 0.5, log, "a")
    await _within(clock.advance(0))
    await _within(clock.advance(0.0))
    assert log == []
    assert clock.sleeping == 1
    await _finish(task)


async def test_set_wakes_nobody_and_the_next_advance_wakes_those_already_due() -> None:
    clock = VirtualClock()
    log: list = []
    task = _sleeper(clock, 1.0, log, "a")
    await _within(clock.settle())
    clock.set(5.0)
    await asyncio.sleep(0.01)
    assert log == [], "set() must not wake a sleeper"
    assert clock.sleeping == 1
    await _within(clock.advance(0))
    # The sleeper was due at 1.0, but time must not run backwards for it: it sees 5.0.
    assert log == [("a", 5.0)]
    assert clock.now() == 5.0
    await _within(task)


@pytest.mark.parametrize("seconds", [0, 0.0, -0.0, -1, -1e9, float("-inf")])
async def test_a_sleep_of_zero_or_less_returns_without_the_clock_moving(seconds: float) -> None:
    clock = VirtualClock(1.0)
    await _within(clock.sleep(seconds), 1.0)
    assert clock.now() == 1.0
    assert clock.sleeping == 0


async def test_a_sleep_of_zero_still_lets_other_tasks_run() -> None:
    clock = VirtualClock()
    ran: list[str] = []

    async def other() -> None:
        ran.append("other")

    task = asyncio.create_task(other())
    await _within(clock.sleep(0), 1.0)
    assert ran == ["other"]
    await _within(task)


async def test_a_cancelled_sleeper_is_forgotten_and_does_not_block_the_others() -> None:
    clock = VirtualClock()
    log: list = []
    doomed = _sleeper(clock, 1.0, log, "doomed")
    early = _sleeper(clock, 0.5, log, "early")
    late = _sleeper(clock, 2.0, log, "late")
    await _within(clock.settle())
    assert clock.sleeping == 3
    doomed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _within(doomed)
    assert clock.sleeping == 2
    await _within(clock.advance(3.0))
    assert log == [("early", 0.5), ("late", 2.0)]
    assert clock.sleeping == 0
    assert clock.now() == 3.0
    await _within(asyncio.gather(early, late))


async def test_cancelling_every_sleeper_leaves_a_clock_that_still_works() -> None:
    clock = VirtualClock()
    log: list = []
    tasks = [_sleeper(clock, 1.0 + i, log, i) for i in range(5)]
    await _within(clock.settle())
    await _finish(*tasks)
    assert clock.sleeping == 0
    await _within(clock.advance(100.0))
    assert log == []
    assert clock.now() == 100.0
    survivor = _sleeper(clock, 1.0, log, "new")
    await _within(clock.advance(1.0))
    assert log == [("new", 101.0)]
    await _within(survivor)


async def test_sleeping_counts_the_waiting_sleepers() -> None:
    clock = VirtualClock()
    assert clock.sleeping == 0
    log: list = []
    tasks = [_sleeper(clock, 1.0, log, i) for i in range(3)]
    await _within(clock.settle())
    assert clock.sleeping == 3
    await _within(clock.advance(1.0))
    assert clock.sleeping == 0
    await _within(asyncio.gather(*tasks))


async def test_settle_lets_ready_tasks_run_without_moving_time() -> None:
    clock = VirtualClock(2.0)
    ran: list[int] = []

    async def chain(depth: int) -> None:
        for step in range(depth):
            ran.append(step)
            await asyncio.sleep(0)

    task = asyncio.create_task(chain(5))
    await _within(clock.settle())
    assert ran == [0, 1, 2, 3, 4]
    assert clock.now() == 2.0
    await _within(task)


async def test_a_thousand_sleepers_wake_in_order_and_quickly() -> None:
    clock = VirtualClock()
    log: list = []
    count = 1000
    # Started in a scrambled order (7 and 1000 share no factor, so this visits every number once).
    order = [(i * 7) % count for i in range(count)]
    tasks = [_sleeper(clock, (k + 1) * 0.01, log, k) for k in order]
    began = time.perf_counter()
    await _within(clock.advance(count * 0.01 + 1.0), 20.0)
    took = time.perf_counter() - began
    assert [name for name, _ in log] == list(range(count))
    assert clock.sleeping == 0
    assert took < 5.0, f"waking {count} sleepers took {took:.2f} s"
    await _within(asyncio.gather(*tasks))


async def test_a_thousand_sleepers_at_the_same_instant_wake_in_the_order_they_went_to_sleep() -> None:
    clock = VirtualClock()
    log: list = []
    tasks = [_sleeper(clock, 1.0, log, k) for k in range(1000)]
    began = time.perf_counter()
    await _within(clock.advance(1.0), 20.0)
    took = time.perf_counter() - began
    assert [name for name, _ in log] == list(range(1000))
    assert took < 5.0, f"waking 1000 sleepers took {took:.2f} s"
    await _within(asyncio.gather(*tasks))


async def test_wait_for_with_a_virtual_sleep_can_time_out_in_real_time() -> None:
    """A sleeper nobody wakes stays asleep: the virtual clock never moves on its own."""
    clock = VirtualClock()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(clock.sleep(0.001), 0.05)
    assert clock.now() == 0.0
    assert clock.sleeping == 0, "the sleeper that timed out was cancelled and must not be counted"


# --------------------------------------------------------------------------------------- real clock


def test_real_clock_starts_near_zero() -> None:
    clock = RealClock()
    first = clock.now()
    assert 0.0 <= first < 0.5


def test_real_clock_never_goes_backwards() -> None:
    clock = RealClock()
    readings = [clock.now() for _ in range(2000)]
    assert readings == sorted(readings)
    time.sleep(0.005)
    assert clock.now() > readings[0]


def test_two_real_clocks_each_start_at_their_own_zero() -> None:
    first = RealClock()
    time.sleep(0.02)
    second = RealClock()
    assert first.now() - second.now() >= 0.015


async def test_real_clock_sleep_waits_about_as_long_as_asked() -> None:
    clock = RealClock()
    before = clock.now()
    await _within(clock.sleep(0.02))
    waited = clock.now() - before
    assert 0.015 <= waited < 1.0, f"asked for 0.02 s, waited {waited:.4f} s"


@pytest.mark.parametrize("seconds", [0, -1, -1e9, float("-inf")])
async def test_real_clock_sleep_of_zero_or_less_returns_at_once(seconds: float) -> None:
    clock = RealClock()
    before = clock.now()
    await _within(clock.sleep(seconds), 1.0)
    assert clock.now() - before < 0.5


def test_both_clocks_offer_what_the_clock_protocol_asks_for() -> None:
    for clock in (RealClock(), VirtualClock()):
        assert isinstance(clock.now(), float)
        assert asyncio.iscoroutinefunction(clock.sleep)
