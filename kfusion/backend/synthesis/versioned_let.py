"""Version and storage planning for the single-worker Linux LET host."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from math import gcd

from .let_timing import hyperperiod_us
from .let_exchange import reusable, schedule, specialize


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


def materialize(rules, refs, packed):
    """Assign physical indices once. Every logical reader uses its owner's binding."""
    next_private = defaultdict(lambda: 2)
    samples = 0
    for edge, rule in enumerate(rules):
        if rule["input_access"] == "visible" or rule["sample_owner"] != edge:
            continue
        rule["metadata_index"] = samples if packed else edge
        samples += 1
        i = rule["channel"]
        if not refs[i] and "shared_buffer" not in rule:
            rule["private_buffer"] = next_private[i]
            next_private[i] += 1
    return samples if packed else len(rules)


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
        if (rule.get("sample_owner") != edge or rule["retained"] or not reusable(plan, i)):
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


def timing_model(plan, channels, budget, write_base, read_base):
    """Return per-channel costs (publish, capture). Times are integer ns."""
    profile = plan.get("io_profile")
    if profile is None:
        costs = [{ref: (budget.exchange_ns(c.size, ref),) * 2 for ref in (True, False)}
                 for c in channels]
        return costs, write_base, read_base, budget.limit_ns, budget.limit_ns
    if not isinstance(profile, dict) or not isinstance(profile.get("source"), str) or not profile["source"].strip():
        raise ValueError("io_profile requires a calibration source")
    limit = plan["batch_us"] * 1000
    reserve = checked_int(profile["entry_reserve_ns"], 0, limit-1, "entry_reserve_ns")
    windows = [checked_int(profile[name], 1, limit, name) for name in ("write_window_ns", "read_window_ns")]
    if not isinstance(profile["sizes"], dict):
        raise ValueError("io_profile.sizes must map byte lengths to operation costs")
    costs = []
    for channel in channels:
        item = profile["sizes"].get(str(channel.size))
        if not item:
            raise InfeasiblePlan(f"missing calibrated costs for {channel.size} bytes")
        costs.append({ref: tuple(checked_int(item[mode][field], 1, limit, field)
                                 for field in ("publish_ns", "capture_ns"))
                      for ref, mode in ((True, "ref"), (False, "copy"))})
    return costs, write_base + reserve, read_base + reserve, *windows


def minimize_peak(channels, counts, budget, slots, pool_limit, base_ns, copies, rules, groups,
                  publications, model):
    """Branch and bound on static channel choices. The IRQ guard is independent
    of the empirical model, which may favor copies even for a whole channel.
    """
    costs, base_w, base_r, limit_w, limit_r = model
    n = len(channels)
    minimum = storage_bytes(channels, (True,) * n, slots, copies)
    # Identical action counts and write sets have identical costs.
    patterns = list(dict.fromkeys((tuple(row), tuple(sorted(pub))) for row, pub in zip(counts, publications)))
    irq = [base_ns + budget.action_ns * sum(row) for row, _ in patterns]
    if max(irq) > budget.limit_ns or minimum > pool_limit:
        raise InfeasiblePlan(f"even the all-reference plan requires {max(irq)} ns and {minimum} bytes")
    private = list(copies)
    colors = [set() for _ in channels]
    for color, edges in enumerate(groups):
        for edge in edges:
            i = rules[edge]["channel"]
            private[i] -= 1
            colors[i].add(color)

    # For every phase, bound the write and read completion times separately.
    # Separate minima are optimistic even if they require opposite policies.
    write = [base_w] * len(patterns)
    read = [base_r] * len(patterns)
    volume = [0] * len(patterns)
    variables = []
    for i, channel in enumerate(channels):
        choices = (True,) if channel.producer is None else (True, False)
        loads = {ref: [] for ref in choices}
        extra = budget.exchange_ns(channel.size, False) - budget.action_ns
        for t, (row, pubs) in enumerate(patterns):
            if not row[i]:
                continue
            w = int(i in pubs)
            delta = {ref: (w * a, w * a + (row[i]-w) * b)
                     for ref in choices for a, b in [costs[i][ref]]}
            low_w, low_r = map(min, zip(*delta.values()))
            write[t] += low_w
            read[t] += low_r
            for ref, (dw, dr) in delta.items():
                loads[ref].append((t, dw-low_w, dr-low_r, 0 if ref else row[i]*extra,
                                   0 if ref else row[i]*channel.size))
        if len(choices) == 2:
            # Visit options with low completion-time penalties first.
            def penalty(ref):
                return sum(dw*limit_r + dr*limit_w for _, dw, dr, _, _ in loads[ref])
            order = sorted(choices, key=lambda ref: (penalty(ref), ref))
            variables.append((i, loads, order))

    def score(w, r, count, memory):
        # Equivalent to max(w / limit_w, r / limit_r), without floating point.
        return max(w*limit_r, r*limit_w), w+r, -count, memory

    lo_w, lo_r = max(write), max(read)
    best = best_score = None
    remaining = 2_000_000
    truncated = False

    def search(pos, picked, used, memory, peak_w, peak_r):
        nonlocal best, best_score, remaining, truncated
        if peak_w > limit_w or peak_r > limit_r or memory > pool_limit:
            return
        optimistic = score(peak_w, peak_r, len(picked)+len(variables)-pos, memory)
        if best_score is not None and optimistic >= best_score:
            return
        if pos == len(variables):
            best, best_score = (picked, memory, peak_w, peak_r), optimistic
            return
        i, loads, order = variables[pos]
        for ref in order:
            load = loads[ref]
            remaining -= len(load) + 1
            if remaining < 0:
                truncated = True
                return
            w, r = peak_w, peak_r
            for t, dw, dr, di, size in load:
                w, r = max(w, write[t]+dw), max(r, read[t]+dr)
                if (irq[t]+di > budget.limit_ns or volume[t]+size > MAX_IRQ_COPY_BYTES
                        or w > limit_w or r > limit_r):
                    break
            else:
                for t, dw, dr, di, size in load:
                    write[t] += dw
                    read[t] += dr
                    irq[t] += di
                    volume[t] += size
                if ref:
                    search(pos+1, picked, used, memory, w, r)
                else:
                    added = channels[i].size * (private[i] + len(colors[i]-used))
                    search(pos+1, picked+(i,), used | colors[i], memory+added, w, r)
                for t, dw, dr, di, size in load:
                    write[t] -= dw
                    read[t] -= dr
                    irq[t] -= di
                    volume[t] -= size

    # Always retain a feasible reference-only incumbent, even on large plans.
    ref_w, ref_r = write.copy(), read.copy()
    for _, loads, _ in variables:
        for t, dw, dr, _, _ in loads[True]:
            ref_w[t] += dw
            ref_r[t] += dr
    search(len(variables), (), set(), minimum, max(ref_w), max(ref_r))
    search(0, (), set(), minimum, lo_w, lo_r)
    if best is None:
        if truncated:
            raise InfeasiblePlan("search limit reached without a feasible assignment")
        raise InfeasiblePlan("no channel assignment meets both estimated read/write windows and resource limits")
    picked, payload, peak_w, peak_r = best
    return tuple(i not in picked for i in range(n)), dict(
        peak_lower_bound_ns=lo_r, write_lower_bound_ns=lo_w, direct_copy_channels=len(picked),
        payload_bytes=payload, estimated_write_ns=peak_w, estimated_read_ns=peak_r,
        write_margin_ns=limit_w-peak_w, read_margin_ns=limit_r-peak_r,
        search_complete=not truncated, tie_break_complete=not truncated)


def pack_outputs(plan):
    """Pack labels of one job with exactly the same ordered readers.

    Only generated jobs can supply the single readiness timestamp promised by
    publication_unit=job. Preserve a reverse mapping for the logical trace.
    """
    groups, packed, members = {}, [], []
    for index, raw in enumerate(plan["channels"]):
        key = (raw["producer"], tuple(raw["readers"]))
        if raw["producer"] is None or not reusable(plan, index):
            groups.clear()
            key = None
        dest = groups.get(key)
        if dest is None or packed[dest]["bytes"] + raw["bytes"] > MAX_OP_BYTES:
            dest = len(packed)
            if key is not None:
                groups[key] = dest
            packed.append(dict(raw, bytes=0))
            members.append([])
        members[dest].append(dict(logical=index, offset=packed[dest]["bytes"], bytes=raw["bytes"]))
        packed[dest]["bytes"] += raw["bytes"]
    return dict(plan, channels=packed), members


class InfeasiblePlan(ValueError):
    pass


def compile_plan(plan, arm, budget, pool_limit=MAX_POOL_BYTES, *, optimize=False, reuse_only=False):
    if plan.get("publication_unit", "channel") not in ("channel", "job"):
        raise ValueError("publication_unit must be channel or job")
    if not (optimize and plan.get("publication_unit") == "job" and not plan.get("adapter")):
        return compile_layout(plan, arm, budget, pool_limit, optimize, reuse_only)
    read_plan(plan)  # Validate original names, sizes and readers before packing.
    packed, members = pack_outputs(plan)
    variants = [(plan, None)]
    if len(members) < len(plan["channels"]):
        variants.append((packed, members))
    choices, rejected = [], []
    for variant, layout in variants:
        try:
            tasks, channels, c = compile_layout(variant, arm, budget, pool_limit, optimize, reuse_only)
        except InfeasiblePlan as exc:
            rejected.append(str(exc))
            continue
        if layout:
            c["label_layout"] = layout
            c["version_reuse"]["logical_reads"] = sum(
                c["hyperperiod_batches"] // r["stride"] * len(layout[r["channel"]])
                for r in c["read_versions"])
            stats = c["version_reuse"]
            stats["eliminated_captures"] = stats["logical_reads"] - stats["emitted_captures"]
        profile = plan.get("io_profile", {})
        w, r = c["max_estimated_write_ns"] or 0, c["max_estimated_read_ns"] or 0
        rank = (max(w*profile.get("read_window_ns", 1), r*profile.get("write_window_ns", 1)),
                w+r, c["payload_bytes"], len(channels))
        choices.append((rank, (tasks, channels, c)))
    if not choices:
        raise InfeasiblePlan("no admissible layout: " + " / ".join(rejected))
    _, selected = min(choices, key=lambda item: item[0])
    selected[2]["layout_search"] = dict(logical_labels=len(plan["channels"]),
                                        physical_channels=len(selected[1]), rejected=rejected)
    return selected


def compile_layout(plan, arm, budget, pool_limit, optimize, reuse_only):
    if arm not in ARMS:
        raise ValueError(f"unknown LET mode {arm!r}")
    batch, cycle, tasks, channels = read_plan(plan)
    checked_int(pool_limit, 8, MAX_POOL_BYTES, "pool_limit")
    for name in ("base_ns", "schedule_check_ns", "action_ns", "copy_ns_per_16_bytes"):
        checked_int(getattr(budget, name), 1, batch * 1000 - 1, name)
    checked_int(budget.limit_ns, 1, batch * 1000 - 1, "limit_ns")
    if optimize and reuse_only:
        raise ValueError("choose either full optimization or reuse only")
    full = optimize and not plan.get("adapter")
    rows, rules, program, analysis = schedule(tasks, channels, plan, cycle,
                                              reuse=optimize or reuse_only, merge=full)
    if full and all(reusable(plan, i) for i in range(len(channels))):
        specialize(rows, rules, program, cycle)
    copies = [0] * len(channels)
    for edge, rule in enumerate(rules):
        if rule.get("sample_owner") == edge:
            copies[rule["channel"]] += 1

    # A writer and its consumers run on the same worker and retire before it
    # acknowledges the batch. That leaves the current visible version and at
    # most one pending version per channel, including after a dropped result.
    slots = tuple(1 if c.producer is None else 4 if arm == "irq-ref-fixed" else 2 for c in channels)
    write_checks = len(program["publish"])
    schedule_checks = write_checks + sum(1 + ("refresh_period" in group) for group in program["capture"])
    irq_schedule_base = budget.base_ns + budget.schedule_check_ns * schedule_checks
    write_base = budget.base_ns + budget.schedule_check_ns * write_checks
    if "io_profile" in plan and (arm != "irq-budget" or plan.get("adapter") or plan["io_profile"] is None):
        raise ValueError("io_profile requires a generated irq-budget task graph and a cost table")
    model = timing_model(plan, channels, budget, write_base, irq_schedule_base)
    counts = []
    for publish, capture in rows.values():
        row = [0] * len(channels)
        for i in publish:
            row[i] += 1
        for i, _ in capture:
            row[i] += 1
        counts.append(row)
    groups = color_snapshots(plan, channels, rules) if full else []
    if arm == "irq-budget" and full:
        refs, selection = minimize_peak(channels, counts, budget, slots, pool_limit,
                                        irq_schedule_base, copies, rules, groups,
                                        [set(pub) for pub, _ in rows.values()], model)
    elif arm == "irq-budget":
        refs = choose_references(channels, counts, budget, slots, pool_limit, irq_schedule_base, copies)
    else:
        refs = tuple(c.producer is None or arm in {"irq-ref-fixed", "irq-ref-live"} for c in channels)
    allocation = allocate_snapshots(channels, rules, groups, refs, copies)
    program["metadata_entries"] = materialize(rules, refs, full)
    payload = storage_bytes(channels, refs, slots, copies) + sum(
        buf["bytes"] for buf in allocation["shared_buffers"])
    if payload > pool_limit:
        raise InfeasiblePlan(f"{arm}: {payload} payload bytes exceed pool limit {pool_limit}")

    boundaries = []
    costs, base_w, base_r, limit_w, limit_r = model
    for phase, (publish, capture) in sorted(rows.items()):
        actions = publish + [i for i, _ in capture]
        copied = sum(channels[i].size for i in actions if not refs[i])
        estimated = (budget.base_ns if arm == "thread-copy" else
                     irq_schedule_base + sum(budget.exchange_ns(channels[i].size, refs[i]) for i in actions))
        pub_ns = sum(costs[i][refs[i]][0] for i in publish)
        cap_ns = sum(costs[i][refs[i]][1] for i, _ in capture)
        write_cost = None if arm == "thread-copy" else base_w + pub_ns
        read_cost = None if arm == "thread-copy" else base_r + pub_ns + cap_ns
        if arm != "thread-copy" and copied > MAX_IRQ_COPY_BYTES:
            raise InfeasiblePlan(f"{arm}: boundary {phase} exceeds the hard IRQ copy limit of {MAX_IRQ_COPY_BYTES} bytes")
        boundaries.append(dict(phase=phase, publish=publish, capture=capture, estimated_write_ns=write_cost,
                               exchange_copy_bytes=copied, estimated_irq_ns=estimated, estimated_read_ns=read_cost))
    peak = max(row["estimated_irq_ns"] for row in boundaries)
    peak_write = None if arm == "thread-copy" else max(row["estimated_write_ns"] for row in boundaries)
    peak_read = None if arm == "thread-copy" else max(row["estimated_read_ns"] for row in boundaries)
    if arm == "irq-budget" and peak > budget.limit_ns:
        raise ValueError("generated hard IRQ actions exceed the configured cost estimate")
    contract = dict(arm=arm, batch_us=batch, hyperperiod_batches=cycle, payload_bytes=payload,
                    budget=vars(budget), max_estimated_irq_ns=peak, boundaries=boundaries,
                    max_schedule_checks_per_irq=0 if arm == "thread-copy" else schedule_checks,
                    version_rule="max(-1, floor((capture - first_commit) / producer_stride))",
                    initial_version=-1, failed_commit="keep the last complete visible version",
                    read_versions=rules, exchange_program=program, max_estimated_write_ns=peak_write,
                    policy="optimized" if full else "reuse" if reuse_only and not plan.get("adapter") else "baseline",
                    pool_limit_bytes=pool_limit, max_estimated_read_ns=peak_read,
                    channels=[dict(name=c.name, bytes=c.size, storage="ref" if refs[i] else "copy",
                                   slots=slots[i] if refs[i] else 2, readers=len(c.readers),
                                   snapshot_copies=0 if refs[i] else copies[i])
                              for i, c in enumerate(channels)])
    if plan.get("io_profile"):
        contract["io_profile"] = plan["io_profile"]
    if optimize or reuse_only:
        contract["version_reuse"] = analysis
    if full:
        contract["snapshot_allocation"] = allocation
        if arm == "irq-budget":
            if (selection["payload_bytes"] != payload or selection["estimated_read_ns"] != peak_read or
                    selection["estimated_write_ns"] != peak_write or peak_read > limit_r or peak_write > limit_w):
                raise ValueError("planned and emitted costs disagree")
            contract["selection"] = selection
    return tasks, channels, contract
