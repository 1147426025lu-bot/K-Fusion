"""Import the official WATERS 2017 APP4MC 0.7.2 model for LET planning."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from math import lcm
from pathlib import Path
import xml.etree.ElementTree as ET


MODEL_TAG = "{http://app4mc.eclipse.org/amalthea/0.7.2}Amalthea"
XSI = "{http://www.w3.org/2001/XMLSchema-instance}"
TIME_TO_US = {"us": 1, "ms": 1000, "s": 1000000}


def reference(node, attribute, target_type):
    name, separator, kind = node.attrib[attribute].partition("?type=")
    if not separator or not name or kind != target_type:
        raise ValueError(f"{attribute}: expected a {target_type} reference")
    return name


def unique_named(root, path):
    nodes = root.findall(path)
    by_name = {node.attrib["name"]: node for node in nodes}
    if len(by_name) != len(nodes):
        raise ValueError(f"duplicate names in {path}")
    return by_name


def time_us(node, child, default=None):
    element = node.find(child)
    if element is None:
        raise ValueError(f"missing {child}")
    value = element.get("value", default)
    if value is None:
        raise ValueError(f"missing {child} value")
    return int(value) * TIME_TO_US[element.attrib["unit"]]


def model_stimuli(root):
    result = {}
    for name, node in unique_named(root, "stimuliModel/stimuli").items():
        kind = node.attrib[XSI + "type"].split(":")[-1]
        if kind == "Periodic":
            period, phase = time_us(node, "recurrence"), time_us(node, "offset", default="0")
            if not 0 <= phase < period:
                raise ValueError(f"invalid offset in {name}")
            data = {"period_us": period, "phase_us": phase}
        elif kind == "Sporadic":
            lo = time_us(node, "stimulusDeviation/lowerBound")
            hi = time_us(node, "stimulusDeviation/upperBound")
            if not 0 < lo <= hi:
                raise ValueError(f"invalid stimulus bounds in {name}")
            data = {"model_lower_us": lo, "model_upper_us": hi}
        else:
            raise ValueError(f"unsupported stimulus {kind}")
        result[name] = dict(kind=kind, **data)
    return result


def build_runnables(root, labels):
    runnables = {}
    for name, node in unique_named(root, "swModel/runnables").items():
        accesses = []
        instructions = None
        for element in node.findall("runnableItems"):
            kind = element.attrib[XSI + "type"]
            if kind == "am:LabelAccess":
                label = reference(element, "data", "Label")
                access = element.attrib["access"]
                if label not in labels or access not in ("read", "write"):
                    raise ValueError(f"{name}: invalid label access")
                statistic = element.find("statistic/value")
                accesses.append(dict(label=label, access=access,
                                     count_statistic=statistic.get("value") if statistic is not None else None))
            elif kind == "am:RunnableInstructions":
                deviation = element.find("default/deviation")
                lower, upper = (int(deviation.find(key).attrib["value"])
                                for key in ("lowerBound", "upperBound"))
                mean = deviation.find("distribution/mean")
                instructions = dict(lower=lower, upper=upper, estim_mean=int(mean.attrib["value"]))
            else:
                raise ValueError(f"{name}: unsupported runnable item {kind}")
        if instructions is None:
            raise ValueError(f"{name}: missing instruction model")
        runnables[name] = dict(accesses=accesses, instructions=instructions)
    return runnables


def model_tasks(root, stimuli, runnables):
    deadlines = {}
    for req in unique_named(root, "constraintsModel/requirements").values():
        task = reference(req, "process", "Task")
        limit = req.find("limit")
        if task in deadlines or limit.get("metric") != "ResponseTime" or limit.get("limitType") != "UpperLimit":
            raise ValueError(f"unsupported response-time requirement for {task}")
        deadlines[task] = time_us(limit, "limitValue")
    schedulers = {}
    for binding in root.findall("mappingModel/taskAllocation"):
        task = reference(binding, "task", "Task")
        if task in schedulers:
            raise ValueError(f"multiple source allocations for {task}")
        schedulers[task] = reference(binding, "scheduler", "TaskScheduler")
    tasks, owners = {}, {}
    for name, node in unique_named(root, "swModel/tasks").items():
        trigger_name, separator, kind = node.attrib["stimuli"].partition("?type=")
        trigger = stimuli[trigger_name]
        if not separator or kind != trigger["kind"]:
            raise ValueError(f"invalid stimulus for {name}")
        entries = node.findall("callGraph/graphEntries")
        if len(entries) != 1 or entries[0].get(XSI + "type") != "am:CallSequence":
            raise ValueError(f"{name}: unsupported call graph")
        calls = []
        for call in entries[0]:
            runnable = reference(call, "runnable", "Runnable")
            if runnable in owners or runnable not in runnables:
                raise ValueError(f"invalid runnable ownership for {runnable}")
            owners[runnable] = name
            calls.append(runnable)
        tasks[name] = dict(stimulus=trigger_name, **trigger, priority=int(node.attrib["priority"]),
                           response_limit_us=deadlines[name], source_scheduler=schedulers[name],
                           runnables=calls)
    if owners.keys() != runnables.keys() or deadlines.keys() != tasks.keys() or schedulers.keys() != tasks.keys():
        raise ValueError("incomplete original runnable, response-time or scheduler coverage")
    return tasks, owners


def effect_chains(root, runnables, tasks, owners, label_sizes):
    events = {name: reference(node, "entity", "Runnable")
              for name, node in unique_named(root, "eventModel/events").items()}
    chains = {}
    for name, node in unique_named(root, "constraintsModel/eventChains").items():
        source = events[reference(node, "stimulus", "RunnableEvent")]
        sink = events[reference(node, "response", "RunnableEvent")]
        current = source
        segments = []
        for edge in node.findall("segments/eventChain"):
            src = events[reference(edge, "stimulus", "RunnableEvent")]
            dst = events[reference(edge, "response", "RunnableEvent")]
            label = edge.attrib["name"].removeprefix("WR_")
            writes = {a["label"] for a in runnables[src]["accesses"] if a["access"] == "write"}
            reads = {a["label"] for a in runnables[dst]["accesses"] if a["access"] == "read"}
            if src != current or not edge.attrib["name"].startswith("WR_") or label not in label_sizes:
                raise ValueError(f"{name}: invalid segment {src} -> {dst}")
            segments.append(dict(producer_runnable=src, consumer_runnable=dst, label=label,
                                 size_bits=label_sizes[label], access_verified=label in writes & reads,
                                 shared_labels=sorted(writes & reads)))
            current = dst
        if not segments or current != sink:
            raise ValueError(f"{name}: incomplete event chain")
        task_names = list(dict.fromkeys(owners[r] for r in [source, *(s["consumer_runnable"] for s in segments)]))
        periodic = all(tasks[task]["kind"] == "Periodic" for task in task_names)
        chains[name] = dict(tasks=task_names, all_periodic=periodic, segments=segments,
                            access_verified=all(s["access_verified"] for s in segments),
                            hyperperiod_us=lcm(*(tasks[task]["period_us"] for task in task_names))
                            if periodic else None)
    return chains


def inspect(path):
    content = path.read_bytes()
    root = ET.fromstring(content)
    if root.tag != MODEL_TAG:
        raise ValueError("expected the original APP4MC 0.7.2 model")
    labels = {}
    for name, node in unique_named(root, "swModel/labels").items():
        size = node.find("size")
        if size.get("unit") != "bit" or int(size.attrib["value"]) <= 0:
            raise ValueError(f"{name}: expected a positive bit width")
        labels[name] = int(size.attrib["value"])
    runnables = build_runnables(root, labels)
    tasks, owners = model_tasks(root, model_stimuli(root), runnables)
    chains = effect_chains(root, runnables, tasks, owners, labels)
    counts = Counter(t["kind"] for t in tasks.values())
    return dict(schema_version=1, source=dict(file=path.name, sha256=sha256(content).hexdigest(),
                                             format="APP4MC 0.7.2"),
                counts=dict(tasks=len(tasks), periodic=counts["Periodic"], sporadic=counts["Sporadic"],
                            runnables=len(runnables), labels=len(labels), chains=len(chains)),
                task_model=tasks, runnable_model=runnables, label_size_bits=labels, effect_chains=chains)


def periodic_chain_plan(manifest, name):
    chain = manifest["effect_chains"][name]
    owners = {runnable: task for task, data in manifest["task_model"].items()
              for runnable in data["runnables"]}
    if not chain["all_periodic"] or not chain["access_verified"]:
        raise ValueError(f"{name}: requires periodic releases and verified label accesses")
    groups = []
    for name_of_task in chain["tasks"]:
        task = manifest["task_model"][name_of_task]
        groups.append(dict(name=name_of_task, period_us=task["period_us"], phase_us=task["phase_us"],
                           let_us=task["period_us"], model_response_limit_us=task["response_limit_us"],
                           source_scheduler=task["source_scheduler"]))
    edges = [dict(producer=owners[s["producer_runnable"]], consumer=owners[s["consumer_runnable"]],
                  label=s["label"], size_bits=s["size_bits"]) for s in chain["segments"]]
    if any(e["producer"] == e["consumer"] for e in edges):
        raise ValueError(f"{name}: contains intra-task runnable semantics")
    return dict(schema_version=1, kind="periodic_let_chain_plan", chain=name,
                source=manifest["source"], hyperperiod_us=chain["hyperperiod_us"], tasks=groups,
                edges=edges, boundary_order="publish_then_capture",
                let_assignment="period, selected by the experiment design",
                workload="model projection, no executable task bodies")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--periodic-chain", help="emit a validated task-level LET planning input")
    args = parser.parse_args()
    try:
        manifest = inspect(args.model)
        output = periodic_chain_plan(manifest, args.periodic_chain) if args.periodic_chain else manifest
    except (ValueError, KeyError, ET.ParseError) as error:
        parser.error(str(error))
    args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest["counts"], sort_keys=True))
