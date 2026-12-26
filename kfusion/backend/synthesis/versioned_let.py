"""Version and storage planning for the single-worker Linux LET host."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from math import gcd

from .let_timing import hyperperiod_us


ARMS = ("thread-copy", "irq-copy", "irq-ref-fixed", "irq-ref-live", "irq-budget")
MAX_BOUNDARIES = 10_000
MAX_CHANNELS = 64
MAX_OP_BYTES = 16_384
MAX_IRQ_COPY_BYTES = 65_536
MAX_POOL_BYTES = 1_048_576


@dataclass(frozen=True)
class Task:
    name: str
    period: int
    phase: int
    let: int
    operation: str


@dataclass(frozen=True)
class Channel:
    name: str
    producer: int | None
    readers: tuple[int, ...]
    size: int


@dataclass(frozen=True)
class Budget:
    limit_ns: int
    base_ns: int = 12_000
    schedule_check_ns: int = 48
    action_ns: int = 160
    copy_ns_per_16_bytes: int = 32

    def exchange_ns(self, size, reference):
        return self.action_ns + (0 if reference else self.copy_ns_per_16_bytes * ((size + 15) // 16))


def checked_int(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer in {low}..{high}")
    return value


def read_plan(plan):
    batch = checked_int(plan["batch_us"], 200, 1_000_000, "batch_us")
    if plan.get("worker_model", "single_worker") != "single_worker":
        raise ValueError("version storage requires the single-worker Linux LET host")
    tasks = []
    names = {}
    for item in plan["tasks"]:
        name = item["name"]
        if not isinstance(name, str) or not name.isascii() or not name.isidentifier() or name in names:
            raise ValueError(f"invalid or duplicate task name {name!r}")
        period = checked_int(item["period_us"], batch, batch * MAX_BOUNDARIES, "period_us")
        phase = checked_int(item.get("phase_us", 0), 0, period - 1, "phase_us")
        let = checked_int(item["let_us"], batch, period, "let_us")
        if item.get("hold_us", 0) != 0:
            raise ValueError(f"{name}: retained views are outside this worker's storage contract")
        if period % batch or phase % batch or let % batch:
            raise ValueError(f"{name}: time fields must align to batch_us")
        operation = item.get("operation", "arithmetic")
        if operation not in {"arithmetic", "scan"}:
            raise ValueError(f"{name}: unknown operation {operation!r}")
        names[name] = len(tasks)
        tasks.append(Task(name, period // batch, phase // batch, let // batch, operation))
    checked_int(len(tasks), 1, MAX_CHANNELS, "task count")
    cycle = hyperperiod_us(t.period for t in tasks)
    checked_int(cycle, 1, MAX_BOUNDARIES, "hyperperiod in batches")

    channels = []
    seen = set()
    for item in plan["channels"]:
        name = item["name"]
        if not isinstance(name, str) or not name or name in seen:
            raise ValueError(f"invalid or duplicate channel name {name!r}")
        seen.add(name)
        source = item["producer"]
        producer = None if source is None else names[source]
        readers = tuple(names[reader] for reader in item["readers"])
        if len(readers) != len(set(readers)):
            raise ValueError(f"{name}: duplicate reader")
        size = checked_int(item["bytes"], 8, MAX_OP_BYTES, "bytes")
        if size % 8:
            raise ValueError(f"{name}: bytes must be 8-byte aligned")
        channels.append(Channel(name, producer, readers, size))
    checked_int(len(channels), 1, MAX_CHANNELS, "channel count")
    if {c.producer for c in channels if c.producer is not None} != set(range(len(tasks))):
        raise ValueError("all jobs need a publication channel on this host")
    return batch, cycle, tuple(tasks), tuple(channels)


def events(tasks, channels, cycle):
    rows = defaultdict(lambda: ([], []))
    version_rules = []
    for index, channel in enumerate(channels):
        producer = None if channel.producer is None else tasks[channel.producer]
        first_commit = None if producer is None else producer.phase + producer.let
        if producer is not None:
            for phase in range(first_commit % producer.period, cycle, producer.period):
                rows[phase][0].append(index)
        for reader_index, reader in enumerate(channel.readers):
            consumer = tasks[reader]
            for phase in range(consumer.phase, cycle, consumer.period):
                rows[phase][1].append((index, reader_index))
            version_rules.append(dict(channel=index, consumer=reader, first_release=consumer.phase,
                                      stride=consumer.period, first_commit=first_commit,
                                      producer_stride=None if producer is None else producer.period))
    return rows, version_rules


def reusable(plan, i):
    raw = plan["channels"][i]
    return (not plan.get("adapter") and raw.get("reuse", True) is True
            and not any(raw.get(key) for key in ("external", "volatile", "side_effects")))


def optimize_captures(plan, tasks, channels, rows, rules):
    """Retain all publications. Optimize read-only internal inputs on the single worker."""
    actions = {}
    for rule in rules:
        i, reader = rule["channel"], rule["consumer"]
        first, period = rule["first_commit"], rule["producer_stride"]
        consumer = tasks[reader]
        # Only generated arithmetic/scan jobs have proven read-only inputs.
        # Preserve the original handling of adapters and annotated external data.
        internal = reusable(plan, i)
        action = "capture"
        if internal and (first is None or (
                period % consumer.period == 0 and first % consumer.period == consumer.phase)):
            # A publish is always also a reader release. The visible version
            # therefore equals the last sample even between reader releases.
            action = "visible"
        elif internal and period > consumer.period:
            action = "on_change"
        rule["input_access"] = action
        actions[i, reader] = action

    original = changes = kept = 0
    for phase, (_, inputs) in rows.items():
        original += len(inputs)
        required = []
        for i, reader_index in inputs:
            reader = channels[i].readers[reader_index]
            action = actions[i, reader]
            if action == "visible":
                continue
            if action == "on_change":
                producer = tasks[channels[i].producer]
                # (previous release, this release] includes the current boundary.
                if (phase - producer.phase - producer.let) % producer.period >= tasks[reader].period:
                    continue
                changes += 1
            required.append((i, reader_index))
        inputs[:] = required
        kept += len(required)
    return dict(logical_reads=original, emitted_captures=kept, eliminated_captures=original - kept,
                periodic_refreshes=changes, shared_inputs=sum(a == "visible" for a in actions.values()))


def storage_bytes(channels, references, slots, copies):
    return sum(channel.size * (slots[i] if references[i] else 2 + copies[i])
               for i, channel in enumerate(channels))


def choose_references(channels, counts, budget, slots, pool_limit, base_ns, copies):
    """Prefer legal copies on small graphs, or use a checked bounded greedy search."""
    n = len(channels)
    base = [base_ns + budget.action_ns * sum(row) for row in counts]
    all_ref = (True,) * n
    if max(base) > budget.limit_ns or storage_bytes(channels, all_ref, slots, copies) > pool_limit:
        raise ValueError("even the all-reference plan exceeds the IRQ estimate or pool budget")

    def load(selection):
        extra = [budget.exchange_ns(c.size, False) - budget.action_ns if not ref else 0
                 for c, ref in zip(channels, selection)]
        return [start + sum(a * b for a, b in zip(row, extra)) for start, row in zip(base, counts)]

    def feasible(selection):
        return storage_bytes(channels, selection, slots, copies) <= pool_limit and max(load(selection)) <= budget.limit_ns

    # The tie-break prefers smaller memory, then lower estimated peak.
    def score(selection):
        return (sum(not ref for ref in selection), -storage_bytes(channels, selection, slots, copies), -max(load(selection)))

    if n <= 9:
        candidates = [(True,) if c.producer is None else (True, False) for c in channels]
        return max((p for p in product(*candidates) if feasible(p)), key=score)
    order = sorted(range(n), key=lambda i: (channels[i].size * max(row[i] for row in counts), i))
    picked = list(all_ref)
    for i in order:
        if channels[i].producer is None:
            continue
        picked[i] = False
        if not feasible(picked):
            picked[i] = True
    return tuple(picked)


def color_snapshots(plan, channels, rules):
    """First-fit coloring of equal-size input copies with disjoint lifetimes."""
    colors = defaultdict(list)
    members = []
    # Shorter periods first. A capture lives until the worker retires this
    # batch. Two periodic releases intersect iff their phases agree mod gcd.
    for edge, rule in sorted(enumerate(rules), key=lambda item: item[1]["stride"]):
        i = rule["channel"]
        if rule["input_access"] != "capture" or not reusable(plan, i):
            continue
        size = channels[i].size
        phase, period = rule["first_release"], rule["stride"]
        for color in colors[size]:
            if all((phase - rules[e]["first_release"]) % gcd(period, rules[e]["stride"])
                   for e in members[color]):
                break
        else:
            color = len(members)
            colors[size].append(color)
            members.append([])
        members[color].append(edge)
    return [edges for edges in members if len(edges) > 1]


def allocate_snapshots(channels, rules, groups, refs, copies):
    """Drop unused colors after choosing which channels actually copy."""
    shared = []
    saved = 0
    for edges in groups:
        active = [e for e in edges if not refs[rules[e]["channel"]]]
        if len(active) < 2:
            continue
        size = channels[rules[active[0]]["channel"]].size
        for edge in active:
            rules[edge]["shared_buffer"] = len(shared)
            copies[rules[edge]["channel"]] -= 1
        shared.append(dict(bytes=size, edges=active))
        saved += (len(active) - 1) * size
    return dict(shared_buffers=shared, saved_bytes=saved)


def minimize_peak(channels, counts, budget, slots, pool_limit, base_ns, copies, rules, groups):
    """Minimize estimated peak, then prefer more direct-copy channels.

    In this cost model switching from a reference to a copy only adds
    nonnegative time and space. All references give an attainable lower bound
    on the peak. Search only the remaining slack at each boundary.
    """
    base = [base_ns + budget.action_ns * sum(row) for row in counts]
    peak = max(base)
    n = len(channels)
    minimum = storage_bytes(channels, (True,) * n, slots, copies)
    if peak > budget.limit_ns or minimum > pool_limit:
        raise ValueError("even the all-reference plan exceeds the IRQ estimate or pool budget")
    private = list(copies)
    colors = [set() for _ in channels]
    for color, edges in enumerate(groups):
        for edge in edges:
            i = rules[edge]["channel"]
            private[i] -= 1
            colors[i].add(color)

    slack = [peak - cost for cost in base]
    available = [MAX_IRQ_COPY_BYTES] * len(base)
    candidates = []
    for i, channel in enumerate(channels):
        if channel.producer is None:
            continue
        extra = budget.exchange_ns(channel.size, False) - budget.action_ns
        load = [(t, row[i] * extra, row[i] * channel.size)
                for t, row in enumerate(counts) if row[i]]
        if all(ns <= slack[t] and size <= available[t] for t, ns, size in load):
            candidates.append((sum(ns for _, ns, _ in load), i, load))
    candidates.sort()
    # Bound work for large graphs. This can only affect the tie-break, never
    # the peak, the IRQ copy cap or the pool limit.
    best = ()
    best_bytes = minimum
    remaining = 2_000_000
    truncated = False

    def search(pos, picked, used, memory):
        nonlocal best, best_bytes, remaining, truncated
        if (len(picked), -memory) > (len(best), -best_bytes):
            best, best_bytes = picked, memory
        possible = len(picked) + len(candidates) - pos
        if pos == len(candidates) or possible < len(best) or (possible == len(best) and memory >= best_bytes):
            return
        _, i, load = candidates[pos]
        remaining -= 1 + len(load)
        if remaining < 0:
            truncated = True
            return
        added = channels[i].size * (private[i] + len(colors[i] - used))
        if memory + added <= pool_limit and all(ns <= slack[t] and size <= available[t]
                                                for t, ns, size in load):
            for t, ns, size in load:
                slack[t] -= ns
                available[t] -= size
            search(pos + 1, picked + (i,), used | colors[i], memory + added)
            for t, ns, size in load:
                slack[t] += ns
                available[t] += size
        search(pos + 1, picked, used, memory)

    search(0, (), set(), minimum)
    return tuple(i not in best for i in range(n)), dict(
        peak_lower_bound_ns=peak, direct_copy_channels=len(best),
        payload_bytes=best_bytes, tie_break_complete=not truncated)


def compile_plan(plan, arm, budget, pool_limit=MAX_POOL_BYTES, *, optimize=False, reuse_only=False):
    if arm not in ARMS:
        raise ValueError(f"unknown LET mode {arm!r}")
    batch, cycle, tasks, channels = read_plan(plan)
    checked_int(pool_limit, 8, MAX_POOL_BYTES, "pool_limit")
    for name in ("base_ns", "schedule_check_ns", "action_ns", "copy_ns_per_16_bytes"):
        checked_int(getattr(budget, name), 1, batch * 1000 - 1, name)
    checked_int(budget.limit_ns, 1, batch * 1000 - 1, "limit_ns")
    rows, rules = events(tasks, channels, cycle)
    copies = [len(c.readers) for c in channels]
    if optimize or reuse_only:
        analysis = optimize_captures(plan, tasks, channels, rows, rules)
        for rule in rules:
            if rule["input_access"] == "visible":
                copies[rule["channel"]] -= 1

    # A writer and its consumers run on the same worker and retire before it
    # acknowledges the batch. That leaves the current visible version and at
    # most one pending version per channel, including after a dropped result.
    slots = tuple(1 if c.producer is None else 4 if arm == "irq-ref-fixed" else 2 for c in channels)
    schedule_checks = sum(c.producer is not None for c in channels) + sum(copies)
    schedule_checks += sum(rule.get("input_access") == "on_change" for rule in rules)
    irq_schedule_base = budget.base_ns + budget.schedule_check_ns * schedule_checks
    counts = []
    for publish, capture in rows.values():
        row = [0] * len(channels)
        for i in publish:
            row[i] += 1
        for i, _ in capture:
            row[i] += 1
        counts.append(row)
    full = optimize and not plan.get("adapter")
    groups = color_snapshots(plan, channels, rules) if full else []
    if arm == "irq-budget" and full:
        refs, selection = minimize_peak(channels, counts, budget, slots, pool_limit,
                                        irq_schedule_base, copies, rules, groups)
    elif arm == "irq-budget":
        refs = choose_references(channels, counts, budget, slots, pool_limit, irq_schedule_base, copies)
    else:
        refs = tuple(c.producer is None or arm in {"irq-ref-fixed", "irq-ref-live"} for c in channels)
    allocation = allocate_snapshots(channels, rules, groups, refs, copies)
    payload = storage_bytes(channels, refs, slots, copies) + sum(
        buf["bytes"] for buf in allocation["shared_buffers"])
    if payload > pool_limit:
        raise ValueError(f"{arm}: {payload} payload bytes exceed pool limit {pool_limit}")

    boundaries = []
    for phase, (publish, capture) in sorted(rows.items()):
        actions = publish + [i for i, _ in capture]
        copied = sum(channels[i].size for i in actions if not refs[i])
        estimated = (budget.base_ns if arm == "thread-copy" else
                     irq_schedule_base + sum(budget.exchange_ns(channels[i].size, refs[i]) for i in actions))
        if arm != "thread-copy" and copied > MAX_IRQ_COPY_BYTES:
            raise ValueError(f"{arm}: boundary {phase} exceeds the hard IRQ copy limit of {MAX_IRQ_COPY_BYTES} bytes")
        boundaries.append(dict(phase=phase, publish=publish, capture=capture,
                               exchange_copy_bytes=copied, estimated_irq_ns=estimated))
    peak = max(row["estimated_irq_ns"] for row in boundaries)
    if arm == "irq-budget" and peak > budget.limit_ns:
        raise ValueError("generated hard IRQ actions exceed the configured cost estimate")
    contract = dict(arm=arm, batch_us=batch, hyperperiod_batches=cycle, payload_bytes=payload,
                    budget=vars(budget), max_estimated_irq_ns=peak, boundaries=boundaries,
                    max_schedule_checks_per_irq=0 if arm == "thread-copy" else schedule_checks,
                    version_rule="max(-1, floor((capture - first_commit) / producer_stride))",
                    initial_version=-1, failed_commit="keep the last complete visible version",
                    read_versions=rules,
                    channels=[dict(name=c.name, bytes=c.size, storage="ref" if refs[i] else "copy",
                                   slots=slots[i] if refs[i] else 2, readers=len(c.readers),
                                   snapshot_copies=0 if refs[i] else copies[i])
                              for i, c in enumerate(channels)])
    if optimize or reuse_only:
        contract["version_reuse"] = analysis
    if full:
        contract["snapshot_allocation"] = allocation
        if arm == "irq-budget":
            if selection["payload_bytes"] != payload or selection["peak_lower_bound_ns"] != peak:
                raise ValueError("planned and emitted costs disagree")
            contract["selection"] = selection
    return tasks, channels, contract
