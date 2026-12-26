"""Unoptimized and reuse-only controls for the LET ablation experiments."""

from collections import defaultdict
from functools import lru_cache


def reusable(plan, i):
    raw = plan["channels"][i]
    return (not plan.get("adapter") and raw.get("reuse", True) is True
            and not any(raw.get(key) for key in ("external", "volatile", "side_effects")))


def schedule(tasks, channels, plan, cycle, *, reuse):
    @lru_cache(maxsize=None)
    def releases(period, offset):
        return ((1 << cycle) - 1) // ((1 << period) - 1) << offset

    @lru_cache(maxsize=None)
    def after_publish(period, first, stride, phase):
        # First consumer release on or after each possible producer commit.
        # This independent construction checks the code generation predicate.
        mask = 0
        for t in range(first % period, cycle, period):
            mask |= 1 << ((t + (phase - t) % stride) % cycle)
        return mask

    rows = defaultdict(lambda: ([], []))
    rules = []
    pub, cap = {}, {}
    logical = kept = merged = refreshes = visible = 0
    for i, channel in enumerate(channels):
        writer = None if channel.producer is None else tasks[channel.producer]
        internal = reusable(plan, i)
        optimize = reuse and internal
        if writer is not None:
            first, period = writer.phase + writer.let, writer.period
            for t in range(first % period, cycle, period):
                rows[t][0].append(i)
            key = i
            pub.setdefault(key, dict(first=first, period=period, channels=[]))["channels"].append(i)
        else:
            first = period = None
        for local, reader in enumerate(channel.readers):
            task = tasks[reader]
            stride, phase = task.period, task.phase
            edge = len(rules)
            rule = dict(channel=i, consumer=reader, first_release=phase, stride=stride,
                        first_commit=first, producer_stride=period, input_access="capture")
            rules.append(rule)
            logical += cycle // stride
            if optimize and (writer is None or
                             (period % stride == 0 and first % stride == phase)):
                # Between releases a visible alias must also match the trace.
                rule["input_access"] = "visible"
                visible += 1
                continue
            trigger = dict(period=stride, phase=phase)
            mask = releases(stride, phase)
            if optimize and period > stride:
                rule["input_access"] = "on_change"
                trigger.update(refresh_period=period, offset=(-first) % period)
                mask = 0
                for t in range(phase, cycle, stride):
                    if (t - first) % period < stride:
                        mask |= 1 << t
                refreshes += mask.bit_count()
            if optimize and mask != after_publish(period, first, stride, phase):
                raise ValueError(f"version schedule mismatch on {channel.name} -> {task.name}")
            rule["sample_owner"] = edge
            rule["retained"] = rule["input_access"] == "on_change"
            kept += mask.bit_count()
            key = edge
            cap.setdefault(key, dict(**trigger, samples=[]))["samples"].append(edge)
            for t in range(phase, cycle, stride):
                if mask & (1 << t):
                    rows[t][1].append((i, local))

    program = dict(publish=list(pub.values()), capture=list(cap.values()))
    stats = dict(logical_reads=logical, emitted_captures=kept, eliminated_captures=logical-kept,
                 periodic_refreshes=refreshes, shared_inputs=visible, merged_captures=merged)
    return rows, rules, program, stats
