"""Compute nominal data age and first reaction for a linear LET task chain."""

import argparse
from collections import defaultdict
import json
from math import lcm
from pathlib import Path


def simulate(plan):
    if plan["kind"] != "periodic_let_chain_plan" or plan["boundary_order"] != "publish_then_capture":
        raise ValueError("expected a periodic LET chain plan with publish before capture")
    tasks = plan["tasks"]
    names = [t["name"] for t in tasks]
    expected = list(zip(names, names[1:]))
    if len(names) < 2 or len(set(names)) != len(names) or expected != [
            (e["producer"], e["consumer"]) for e in plan["edges"]]:
        raise ValueError("the oracle requires one linear task chain")
    for task in tasks:
        period = task["period_us"]
        if not (0 <= task["phase_us"] < period and 0 < task["let_us"] <= period):
            raise ValueError(f"invalid nominal timing for {task['name']}")
    hyperperiod = lcm(*(t["period_us"] for t in tasks))
    if hyperperiod != plan["hyperperiod_us"]:
        raise ValueError("chain hyperperiod differs from its task periods")

    # The interval covers the sum of task LETs and the possible waits for releases.
    settling = sum(t["period_us"] + t["let_us"] for t in tasks)
    window_start = ((settling + hyperperiod - 1) // hyperperiod) * hyperperiod
    window_end = window_start + hyperperiod
    horizon = window_end + settling
    calendar = defaultdict(lambda: ([], []))
    for index, task in enumerate(tasks):
        for release in range(task["phase_us"], horizon, task["period_us"]):
            calendar[release][1].append(index)
            calendar[release + task["let_us"]][0].append(index)

    visible = [None] * len(tasks)
    pending = [None] * len(tasks)
    first_reaction = {}
    age_samples = []
    for boundary, (publish, release) in sorted(calendar.items()):
        for index in publish:
            visible[index] = pending[index]
            origin = visible[index]
            if index != len(tasks) - 1 or origin is None:
                continue
            if window_start <= origin < window_end:
                first_reaction.setdefault(origin, boundary - origin)
            if window_start <= boundary < window_end:
                age_samples.append(boundary - origin)
        for index in release:
            pending[index] = boundary if index == 0 else visible[index - 1]

    source = tasks[0]
    phase, period = source["phase_us"], source["period_us"]
    source_releases = {t for t in range(window_start + phase, window_end, period)}
    if not age_samples:
        raise ValueError("the nominal observation window did not receive a valid source version")
    return dict(kind="nominal_let_chain_oracle", chain=plan["chain"], source=plan["source"],
                measured_on_hardware=False, observation_us=[window_start, window_end],
                source_jobs=len(source_releases), source_jobs_with_response=len(first_reaction),
                first_reaction_us=list(first_reaction.values()),
                data_age_us=dict(samples=len(age_samples), minimum=min(age_samples), maximum=max(age_samples)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        report = simulate(json.loads(args.plan.read_text(encoding="utf-8")))
    except (ValueError, KeyError) as error:
        parser.error(str(error))
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
