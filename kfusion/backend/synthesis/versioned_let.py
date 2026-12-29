"""Version and storage planning for the single-worker Linux LET host."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import product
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


class InfeasiblePlan(ValueError):
    pass


class IncompleteSearch(ValueError):
    """The compiler stopped without enough evidence to decide the requested search."""


@dataclass(frozen=True)
class LETGraph:
    plan: dict
    batch: int
    cycle: int
    tasks: tuple[Task, ...]
    channels: tuple[Channel, ...]

    @classmethod
    def parse(cls, plan):
        if plan.get("publication_unit", "channel") not in ("channel", "job"):
            raise ValueError("publication_unit must be channel or job")
        return cls(plan, *read_plan(plan))


def compile_plan(plan, arm, budget, pool_limit=MAX_POOL_BYTES, *, optimize=False, reuse_only=False, feedback=None,
                 guard_budget_ns=0, rt_model=None):
    from .let_joint_pass import LETJointPass, compile_layout

    graph = LETGraph.parse(plan)
    if arm not in ARMS:
        raise ValueError(f"unknown LET mode {arm!r}")
    if optimize and reuse_only:
        raise ValueError("choose either full optimization or reuse only")
    if optimize and not plan.get("adapter"):
        return LETJointPass(arm, budget, pool_limit, feedback, guard_budget_ns=guard_budget_ns,
                            rt_model=rt_model).run(graph)
    if rt_model is not None:
        raise ValueError("RT analysis requires an optimized LLVM task graph")
    if guard_budget_ns:
        raise ValueError("entry guard requires optimized generated jobs")
    if feedback is not None:
        raise ValueError("feedback requires optimized generated LET jobs")
    return compile_layout(plan, arm, budget, pool_limit, optimize, reuse_only)
