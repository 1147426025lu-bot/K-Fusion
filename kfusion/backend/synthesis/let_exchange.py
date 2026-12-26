"""Periodic LET exchanges shared by storage planning, costing and C emission."""

from collections import defaultdict
from functools import lru_cache


def reusable(plan, i):
    raw = plan["channels"][i]
    return (not plan.get("adapter") and raw.get("reuse", True) is True
            and not any(raw.get(key) for key in ("external", "volatile", "side_effects")))


def schedule(tasks, channels, plan, cycle, *, reuse, merge, eager=()):
    """Map logical reads to physical samples and factor equal time predicates.

    A bit p means that the edge may need a new sample at p modulo the
    hyperperiod. No sampled values, WCETs or successful commits are assumed.
    """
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
    rules, owners = [], {}
    pub, cap = {}, {}
    logical = kept = merged = refreshes = visible = 0
    segment = 0
    for i, channel in enumerate(channels):
        writer = None if channel.producer is None else tasks[channel.producer]
        internal = reusable(plan, i)
        optimize = reuse and internal
        combine = merge and internal
        # A protected access is also an ordering barrier for grouping.
        if not combine:
            segment += 1
        if writer is not None:
            first, period = writer.phase + writer.let, writer.period
            for t in range(first % period, cycle, period):
                rows[t][0].append(i)
            key = (segment, first, period) if combine else (i,)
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
            if optimize and period > stride and i not in eager:
                rule["input_access"] = "on_change"
                trigger.update(refresh_period=period, offset=(-first) % period)
                mask = 0
                for t in range(phase, cycle, stride):
                    if (t - first) % period < stride:
                        mask |= 1 << t
                refreshes += mask.bit_count()
            if optimize and i not in eager and mask != after_publish(period, first, stride, phase):
                raise ValueError(f"version schedule mismatch on {channel.name} -> {task.name}")
            owner = owners.setdefault((i, mask), edge) if combine else edge
            rule["sample_owner"] = owner
            if rule["input_access"] == "on_change":
                # Even if the first reader consumes the sample immediately,
                # another reader may keep it until a later batch.
                rules[owner]["retained"] = True
            if owner != edge:
                merged += mask.bit_count()
                continue
            rule.setdefault("retained", False)
            kept += mask.bit_count()
            if combine:
                # Replace two modular checks by one if the mask is periodic
                # with a single offset (including across the cycle boundary).
                step, rem = divmod(cycle, mask.bit_count())
                offset = (mask & -mask).bit_length() - 1
                if not rem and offset < step and releases(step, offset) == mask:
                    trigger = dict(period=step, phase=offset)
            key = (segment, mask) if combine else (edge,)
            cap.setdefault(key, dict(**trigger, samples=[]))["samples"].append(edge)
            for t in range(phase, cycle, stride):
                if mask & (1 << t):
                    rows[t][1].append((i, local))

    program = dict(publish=list(pub.values()), capture=list(cap.values()))
    stats = dict(logical_reads=logical, emitted_captures=kept, eliminated_captures=logical-kept,
                 periodic_refreshes=refreshes, shared_inputs=visible, merged_captures=merged)
    return rows, rules, program, stats


def specialize(rows, rules, program, cycle):
    """Generate a bounded switch over equivalent phases only for small schedules.

    The fallback has one test per timing group. Keep this conservative count
    for budget admission even when a switch is emitted.
    """
    if cycle > 128:
        return
    starts = {}
    for edge, rule in enumerate(rules):
        starts.setdefault(rule["channel"], edge)
    for op, slot, field in (("publish", 0, "channels"), ("capture", 1, "samples")):
        groups = program[op]
        if len(groups) < 3:
            continue
        classes = defaultdict(list)
        for t, pair in sorted(rows.items()):
            ids = tuple(pair[slot]) if slot == 0 else tuple(starts[i]+k for i,k in pair[slot])
            if ids:
                classes[ids].append(t)
        size = sum(len(g[field]) for g in groups)
        if sum(map(len, classes)) <= 2 * size:
            program[op + "_cases"] = [dict(phases=phases, actions=list(ids))
                                      for ids, phases in classes.items()]
