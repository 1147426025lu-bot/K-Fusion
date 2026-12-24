"""Compile a fixed periodic LET calendar independently of workload code."""

from dataclasses import dataclass
from math import lcm


@dataclass(frozen=True)
class PeriodicRelease:
    period_us: int
    phase_us: int
    publish_after_us: int | None


def hyperperiod_us(periods):
    periods = tuple(periods)
    if not periods or any(type(period) is not int or period <= 0 for period in periods):
        raise ValueError("task periods must be positive integer microseconds")
    return lcm(*periods)


def compile_slots(tasks, max_hyperperiod_us):
    """Return (horizon, [(time, release mask, publish mask)]) for a fixed-slot host."""
    period = hyperperiod_us(t.period_us for t in tasks)
    if period > max_hyperperiod_us:
        raise ValueError(f"hyperperiod {period} us exceeds {max_hyperperiod_us} us")

    events = {}
    for i, task in enumerate(tasks):
        phase, offset = task.phase_us, task.publish_after_us
        if type(phase) is not int or not 0 <= phase < task.period_us:
            raise ValueError(f"task {i}: phase is outside its period")
        if offset is not None and (type(offset) is not int or not 0 < offset < task.period_us - phase):
            raise ValueError(f"task {i}: publish offset would leave the fixed-slot period")
        bit = 1 << i
        for release in range(phase, period, task.period_us):
            events.setdefault(release, [0, 0])[0] |= bit
            if offset is not None:
                events.setdefault(release + offset, [0, 0])[1] |= bit
    return period, [(time, *events[time]) for time in sorted(events)]
