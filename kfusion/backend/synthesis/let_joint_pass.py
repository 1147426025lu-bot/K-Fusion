"""Task-graph transformation before Linux LET host and IRQ code generation."""

from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
import atexit
import os
import re
import shlex
import subprocess
import tempfile
import hashlib
import json

from .let_exchange import reusable, schedule
from .versioned_let import (
    ARMS, Budget, MAX_IRQ_COPY_BYTES, MAX_OP_BYTES, MAX_POOL_BYTES,
    checked_int, read_plan, choose_references, storage_bytes, materialize,
    allocate_snapshots, timing_model, InfeasiblePlan, IncompleteSearch,
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_feedback(plan, cycle, data):
    if "io_profile" in plan:
        raise ValueError("select one cost source, io_profile or feedback")
    if not isinstance(data, dict) or data.get("plan_sha256") != digest(plan):
        raise ValueError("feedback does not match the logical task plan")
    phases = data["phase_begin_ns"]
    if not isinstance(phases, list) or len(phases) != cycle or not isinstance(data["stages"], list):
        raise ValueError("invalid feedback phases or stages")
    table = {}
    for row in phases + data["stages"]:
        checked_int(row["samples"], 1, 10**12, "samples")
        stage = "direction" in row
        low = checked_int(row["min_ns" if stage else "min"], 0, 10**12, "minimum")
        checked_int(row["max_ns" if stage else "max"], low, 10**12, "maximum")
    for row in data["stages"]:
        size = checked_int(row["bytes"], 8, MAX_OP_BYTES, "bytes")
        key = row["direction"], size, row["storage"]
        if (size % 8 or key[0] not in ("publish", "capture") or
                key[2] not in ("copy", "ref") or key in table):
            raise ValueError("invalid or duplicate feedback stage")
        table[key] = row
    return table


class ObservationModel:
    """Use per-phase entry ranges and only measured single-action stages.

    These intervals are empirical proxies. They include scheduling checks.
    The separate static IRQ admission test is never relaxed by observations.
    """
    def __init__(self, feedback, table, channels, tasks, rows, budget, write_checks, checks):
        self.rows = rows
        self.phases = feedback["phase_begin_ns"]
        self.table = table
        self.channels = channels
        self.costs = []
        for c in channels:
            upper = {}
            for ref, storage in ((True, "ref"), (False, "copy")):
                costs = [table.get((direction, c.size, storage), {}) for direction in ("publish", "capture")]
                upper[ref] = tuple(x.get("max_ns", budget.exchange_ns(c.size, ref)) for x in costs)
            self.costs.append(upper)
        self.extra = {}
        for phase, (pub, cap) in rows.items():
            # A measured whole stage already includes its checks. Keep the
            # nominal schedule cost for an empty or wholly unmeasured stage.
            def guard(direction, indices, count):
                covered = any(all((direction, channels[i].size, mode) in table for mode in ("copy", "ref"))
                              for i in indices)
                return 0 if covered else count * budget.schedule_check_ns
            w = guard("publish", pub, write_checks)
            self.extra[phase] = w, w + guard("capture", (i for i, _ in cap), checks-write_checks)

    def bases(self, phase):
        start = self.phases[phase]["max"]
        w, r = self.extra[phase]
        return start + w, start + r

    def coverage(self, refs):
        used = set()
        for pub, cap in self.rows.values():
            for direction, indices in (("publish", pub), ("capture", (i for i, _ in cap))):
                for i in indices:
                    used.add((direction, self.channels[i].size, "ref" if refs[i] else "copy"))
        return [dict(direction=d, bytes=size, storage=s, samples=self.table.get((d,size,s), {}).get("samples", 0))
                for d,size,s in sorted(used)]


def apply_partition(plan, partition):
    if len(partition) == len(plan["channels"]):
        return plan, None
    packed, layout = [], []
    for block in partition:
        offset = 0
        members = []
        for i in block:
            size = plan["channels"][i]["bytes"]
            members.append(dict(logical=i, offset=offset, bytes=size))
            offset += size
        packed.append(dict(plan["channels"][block[0]], bytes=offset))
        layout.append(members)
    return dict(plan, channels=packed), layout


@lru_cache(maxsize=1)
def plugin():
    """Build once per compiler invocation, or use a prebuilt LLVM plugin."""
    custom = os.environ.get("KF_LET_PLUGIN")
    if custom:
        return Path(custom).resolve()
    source = Path(__file__).resolve().parents[1] / "pass/KFusionLETJointPass.cpp"
    config = os.environ.get("LLVM_CONFIG", "llvm-config")
    flags = shlex.split(subprocess.check_output(
        [config, "--cxxflags", "--ldflags", "--libs", "core", "passes"], text=True))
    directory = tempfile.TemporaryDirectory(prefix="kf-let-")
    atexit.register(directory.cleanup)
    target = Path(directory.name) / "KFusionLETJointPass.so"
    subprocess.run([os.environ.get("CXX", "clang++"), "-std=c++17", "-O2", "-fPIC",
                    "-shared", str(source), *flags, "-o", str(target)], check=True)
    return target


def invoke(words):
    ir = "@__kf_let_graph = private constant [%d x i64] [%s]\n" % (
        len(words), ", ".join("i64 " + str(int(x)) for x in words))
    out = subprocess.check_output([os.environ.get("LLVM_OPT", "opt"), "-load-pass-plugin=" + str(plugin()),
                                   "-passes=kf-let-joint", "-verify-each", "-S", "-o", "-", "-"],
                                  input=ir, text=True)
    result = re.search(r'^@__kf_let_solution = private constant \[\d+ x i8\] c"(.*)"$', out, re.M)
    if not result:
        raise ValueError("kf-let-joint did not produce an LLVM solution")
    data = json.loads(re.sub(r"\\([0-9A-Fa-f]{2})", lambda m: chr(int(m[1],16)), result[1]))
    if "error" in data:
        if data.get("search_complete") is False:
            raise IncompleteSearch(data["error"])
        raise InfeasiblePlan(data["error"])
    return data


def rt_words(model, graph, batch):
    """Validate the manifest only. The LLVM pass owns all timing decisions."""
    limits = {"gamma_milli":(0,3000),"entry_delta_ns":(0,batch),
              "ref_delta_ns":(0,batch),"copy_delta_per_16_ns":(0,batch),
              "irq_jitter_ns":(0,batch-1),"guard_irq_ns":(1,batch-1),
              "worker_overhead_ns":(1,batch),"worker_blocking_ns":(0,batch),
              "extra_cpu_ppm":(0,1000000)}
    if (not isinstance(model,dict) or type(model.get("ablate_rta",False)) is not bool or
            set(model)-{"ablate_rta","phase_search"}!=set(limits)|{"task_wcet_ns","peers"}):
        raise ValueError("RT model requires all costs and task/peer definitions")
    words = [2 if model.get("ablate_rta") else 1]+[checked_int(model[k],lo,hi,k) for k,(lo,hi) in limits.items()]
    wcet = model["task_wcet_ns"]
    if not isinstance(wcet,dict) or set(wcet)!={t.name for t in graph.tasks}:
        raise ValueError("RT model must cover exactly the LET tasks")
    words.extend(checked_int(wcet[t.name],1,batch,t.name) for t in graph.tasks)
    peers = model["peers"]
    if not isinstance(peers,list):
        raise ValueError("RT peers must be a list")
    words.append(checked_int(len(peers),1,32,"peer count"))
    phase=model.get("phase_search")
    if "phase_search" in model:
        if (model.get("ablate_rta") or not isinstance(phase,dict) or
                set(phase)-{"per_phase","responses","guard_interference_ns","multi_objective"}!={"step_ns","max_probes"}):
            raise ValueError("phase_search requires RTA, step_ns and max_probes")
        joint = phase.get("per_phase",False)
        if type(joint) is not bool or ("responses" in phase and not joint):
            raise ValueError("responses require per_phase mode")
        if "guard_interference_ns" in phase and not joint:
            raise ValueError("guard interference limits require per_phase mode")
        if "multi_objective" in phase and "guard_interference_ns" not in phase:
            raise ValueError("multi_objective requires named guard limits")
        words[0]=4 if joint else 3
    pri,names = {50},set()
    for t in peers:
        if (not isinstance(t,dict) or
                set(t)-({"offset_ns"} if phase else set())!={"name","priority","period_ns","deadline_ns",
                                             "wcet_ns","release_jitter_ns","blocking_ns"}):
            raise ValueError("incomplete or unsupported peer parameters")
        pr = checked_int(t["priority"],1,99,"priority")
        if pr in pri or not isinstance(t["name"],str) or not t["name"] or t["name"] in names:
            raise ValueError("distinct FIFO priorities and peer names required, worker uses 50")
        pri.add(pr)
        names.add(t["name"])
        period = checked_int(t["period_ns"],1,10**9,"period")
        d = checked_int(t["deadline_ns"],1,period,"deadline")
        words.extend((pr,period,d,checked_int(t["wcet_ns"],1,d,"wcet"),
                      checked_int(t["release_jitter_ns"],0,d-1,"release jitter"),
                      checked_int(t["blocking_ns"],0,d,"blocking")))
    if phase:
        words.extend((checked_int(phase["step_ns"],1,batch//20,"step_ns"),
                      checked_int(phase["max_probes"],1,16,"max_probes")))
        words.extend(checked_int(t["offset_ns"],0,t["period_ns"]-1,"offset_ns")
                     if "offset_ns" in t else -1 for t in peers)
        if joint:
            obs=phase.get("responses",{})
            if "worker" in names or not isinstance(obs,dict) or set(obs)-(names|{"worker"}):
                raise ValueError("invalid response evidence keys")
            for key in ["worker"]+[t["name"] for t in peers]:
                if key not in obs:
                    words.extend((0,0))
                    continue
                rec=obs[key]
                if not isinstance(rec,dict) or set(rec)!={"observed_ns","predicted_ns"}:
                    raise ValueError("response evidence requires an observation and its prior bound")
                words.extend(checked_int(rec[n],1,10**12,n) for n in ("observed_ns","predicted_ns"))
            if "guard_interference_ns" in phase:
                caps=phase["guard_interference_ns"]
                if not isinstance(caps,dict) or not caps or set(caps)-names:
                    raise ValueError("guard limits must name one or more existing peers")
                words[0]=5
                words.extend(checked_int(caps[t["name"]],0,t["deadline_ns"],"guard limit")
                             if t["name"] in caps else -1 for t in peers)
                if "multi_objective" in phase:
                    spec=phase["multi_objective"]
                    keys=("robust_slack_ns","phase_slack_ns")
                    if not isinstance(spec,dict) or set(spec)-{"local_slack_ns","omission_trials","shorter_trials"}!=set(keys):
                        raise ValueError("multi_objective requires two explicit peak tolerances")
                    words[0]=6
                    words.extend(checked_int(spec[k],0,batch,k) for k in keys)
                    if "local_slack_ns" in spec:
                        words.append(checked_int(spec["local_slack_ns"],0,batch,"local_slack_ns"))
                    if "omission_trials" in spec or "shorter_trials" in spec:
                        omitted=spec.get("omission_trials",[])
                        shorter=spec.get("shorter_trials",[])
                        if "local_slack_ns" not in spec or not isinstance(omitted,list) or not isinstance(shorter,list):
                            raise ValueError("paired omission trials require local_slack_ns and a list")
                        if shorter:
                            words[0]=7
                        words.append(checked_int(len(omitted)+len(shorter),1,graph.cycle*(128 if shorter else 32),"trial rows"))
                        seen=set()
                        for index,row in enumerate(omitted+shorter):
                            skip=index<len(omitted)
                            fields={"phase","direction","round","guarded_ns"}
                            fields.update({"omitted_ns"} if skip else {"shortened_ns","tested_lead_ns","reference_lead_ns"})
                            if not isinstance(row,dict) or set(row)!=fields:
                                raise ValueError("invalid paired trial fields")
                            lead=0
                            if not skip:
                                reference=checked_int(row["reference_lead_ns"],2,batch//20,"reference lead")
                                lead=checked_int(row["tested_lead_ns"],1,reference-1,"shortened lead")
                            i=checked_int(row["phase"],0,graph.cycle-1,"phase")
                            rnd=checked_int(row["round"],1,16,"round")
                            direction=row["direction"]
                            if direction not in ("read","write") or (i,direction,rnd,lead) in seen:
                                raise ValueError("unknown or duplicate trial")
                            seen.add((i,direction,rnd,lead))
                            words.extend((i,int(direction=="read"),rnd))
                            words.extend(checked_int(row[k],1,10**12,k) for k in ("guarded_ns","omitted_ns" if skip else "shortened_ns"))
                            if shorter:
                                words.append(lead)
    return words


@dataclass(frozen=True)
class LETJointPass:
    """Driver for the LLVM New Pass Manager. No solver or fallback in the driver."""
    arm: str
    budget: Budget
    pool_limit: int = MAX_POOL_BYTES
    feedback: dict | None = None
    candidate_limit: int = 512
    work_limit: int = 2_000_000
    guard_budget_ns: int = 0
    rt_model: dict | None = None

    def run(self, graph):
        plan, b, batch = graph.plan, self.budget, graph.batch*1000
        if self.arm != "irq-budget" and (self.feedback is not None or "io_profile" in plan):
            raise ValueError("feedback or io_profile requires irq-budget")
        checked_int(self.pool_limit, 8, MAX_POOL_BYTES, "pool_limit")
        for key,value in vars(b).items():
            checked_int(value, 1, batch-1, key)
        words = [1, graph.cycle, batch, ARMS.index(self.arm), plan.get("publication_unit")=="job",
                 b.limit_ns, self.pool_limit, b.base_ns, b.schedule_check_ns, b.action_ns,
                 b.copy_ns_per_16_bytes, self.candidate_limit, self.work_limit,
                 len(graph.tasks), len(graph.channels)]
        for t in graph.tasks:
            words.extend((t.period,t.phase,t.let))
        for i,c in enumerate(graph.channels):
            words.extend((c.producer if c.producer is not None else -1, c.size, reusable(plan,i),
                          len(c.readers), *c.readers))
        observations = None
        kind = self.feedback.get("kind") if isinstance(self.feedback,dict) else None
        phased = kind in ("worker_guard_v2","worker_guard_v3","worker_guard_v4")
        entry_profile = phased or kind == "worker_guard_v1"
        if entry_profile and (not self.guard_budget_ns or self.feedback["plan_sha256"]!=digest(plan)):
            raise ValueError("worker guard calibration requires a matching graph and a positive guard budget")
        if self.feedback is not None and not entry_profile:
            table = validate_feedback(plan,graph.cycle,self.feedback)
            observations = self.feedback, table
            words.extend((2,0,batch,batch))
            for row in self.feedback["phase_begin_ns"]:
                words.extend((row["min"],row["max"]))
            keys = sorted({(size,mode) for _,size,mode in table})
            words.append(len(keys))
            for size,mode in keys:
                words.extend((size,mode=="ref"))
                for direction in ("publish","capture"):
                    row = table.get((direction,size,mode),{})
                    words.extend((row.get("min_ns",0),row.get("max_ns",-1)))
        elif "io_profile" in plan:
            profile = plan["io_profile"]
            if not isinstance(profile,dict):
                raise ValueError("io_profile requires a calibration source")
            _,reserve,_,w,r = timing_model(plan, (), b, 0, 0)
            words.extend((1,reserve,w,r,2*len(profile["sizes"])))
            for size,values in profile["sizes"].items():
                for mode in ("copy","ref"):
                    words.extend((int(size),mode=="ref"))
                    for key in ("publish_ns","capture_ns"):
                        words.extend((0,checked_int(values[mode][key],1,batch,key)))
        else:
            words.extend((0,0,b.limit_ns,b.limit_ns,0))
        if self.guard_budget_ns:
            if self.arm != "irq-budget":
                raise ValueError("entry guard requires irq-budget")
            words.append(checked_int(self.guard_budget_ns,1,batch//20,"guard_budget_ns"))
        if entry_profile:
            if "io_profile" in plan:
                raise ValueError("guard calibration cannot combine inclusive timing models")
            trials = self.feedback["candidates"]
            words.append(checked_int(len(trials),2,64,"guard candidates"))
            for row in trials:
                words.append(checked_int(row["lead_ns"],0,batch//20,"lead_ns"))
                for metric in ("entry_ns","read_ns","write_ns","callback_ns","probe_ns"):
                    words.append(checked_int(row[metric],1,10**12,metric))
                words.append(checked_int(row["failed"],0,1,"failed"))
            if phased:
                for row in trials:
                    starts = row["phase_start_max_ns"]
                    if not isinstance(starts,list) or len(starts)!=graph.cycle:
                        raise ValueError("incomplete phase timing data")
                    words.extend(checked_int(x,0,10**12,"phase_start_max_ns") for x in starts)
            if kind in ("worker_guard_v3","worker_guard_v4"):
                count = checked_int(self.feedback.get("opportunities"),1,10**12,"opportunities")
                words.append(count)
                for row in trials:
                    late = checked_int(row.get("guard_late"),0,count,"guard_late")
                    words.extend((late,checked_int(row.get("guard_skipped"),0,count-late,"guard_skipped")))
                if kind == "worker_guard_v4":
                    words.append(checked_int(self.feedback.get("max_uncovered_ppm"),0,10**6,"max_uncovered_ppm"))
        if self.rt_model is not None:
            if kind!="worker_guard_v4":
                raise ValueError("RT analysis requires worker_guard_v4 calibration")
            words.extend(rt_words(self.rt_model,graph,batch))
            if self.rt_model.get("phase_search",{}).get("step_ns",0)>self.guard_budget_ns:
                raise ValueError("phase search step exceeds guard budget")
        answer = invoke(words)
        analysis = answer.pop("rt_analysis",None)
        if (self.rt_model is not None) != (analysis is not None):
            raise ValueError("missing or unexpected LLVM response-time analysis")
        guard = answer.pop("entry_guard",None)
        choice = answer.pop("guard_choice",None)
        if entry_profile and (not choice or choice["lead_ns"] != (guard or {}).get("lead_ns",0)):
            raise ValueError("LLVM failed to select a measured worker guard")
        if self.guard_budget_ns and not choice and not (guard and 0 < guard["lead_ns"] <= self.guard_budget_ns):
            raise ValueError("LLVM did not supply a bounded worker guard")
        blocks = answer.pop("partition")
        if sorted(i for group in blocks for i in group) != list(range(len(graph.channels))):
            raise ValueError("invalid LLVM publication partition")
        physical, layout = apply_partition(plan, blocks)
        eager = answer.pop("eager")
        info = dict(compiler_pass="kf-let-joint", logical_labels=len(graph.channels),
                    physical_channels=len(blocks), eager_channels=eager,
                    evaluated=answer.pop("evaluated"), feasible=answer.pop("feasible"),
                    search_complete=answer["search_complete"],
                    rejected=[answer.pop("rejection_example")] if "rejection_example" in answer else [])
        tasks, channels, c = compile_layout(physical, self.arm, b, self.pool_limit, True, False,
                                            observations, answer)
        c["layout_search"] = info
        if layout:
            c["label_layout"] = layout
        if entry_profile:
            # Check the calibration's original (unprotected) exchange program.
            # The joint optimum may choose a different layout or sample plan.
            reference = c
            if phased:
                reference = replace(self,feedback=None,guard_budget_ns=0,rt_model=None).run(graph)[2]
                if (self.rt_model or {}).get("phase_search",{}).get("per_phase"):
                    table=choice.get("phase_lead_ns")
                    lookup={t["lead_ns"]:t for t in trials}
                    if (not isinstance(table,list) or len(table)!=graph.cycle or
                            any(type(v) is not int or v not in lookup or lookup[v]["failed"] or
                                not 0<=v<=self.guard_budget_ns for v in table) or
                            max(table)!=choice["lead_ns"] or sum(table)!=choice["sum_lead_ns"] or
                            choice["uniform"]!=(len(set(table))==1) or
                            (max(table) and (guard or {}).get("uniform")!=choice["uniform"]) or
                            (max(table) and (guard or {}).get("phase_lead_ns")!=table)):
                        raise ValueError("invalid phase guard schedule")
                    starts=[lookup[x]["phase_start_max_ns"][i] for i,x in enumerate(table)]
                    finishes=analysis["worker_by_phase_ns"]
                    if (len(finishes)!=graph.cycle or max(finishes)!=analysis["worker_response_ns"] or
                            min(batch-table[(i+1)%graph.cycle]-v for i,v in enumerate(finishes))
                            !=analysis["worker_slack_ns"]):
                        raise ValueError("invalid cyclic worker bounds")
                else:
                    starts = next(t["phase_start_max_ns"] for t in trials if t["lead_ns"]==choice["lead_ns"])
                offsets = {row["phase"]:row for row in c["boundaries"]}
                active=None
                if self.rt_model and "phase_search" in self.rt_model:
                    active={"read":set(),"write":set()}
                    for ch in graph.channels:
                        if ch.producer is not None:
                            t=graph.tasks[ch.producer]
                            active["write"].update(range((t.phase+t.let)%t.period,graph.cycle,t.period))
                        for idx in ch.readers:
                            t=graph.tasks[idx]
                            active["read"].update(range(t.phase,graph.cycle,t.period))
                for direction,checks in (("write",len(c["exchange_program"]["publish"])),
                                         ("read",c["max_schedule_checks_per_irq"])):
                    fixed = b.base_ns + checks*b.schedule_check_ns
                    peak = max((start + offsets.get(i,{}).get(f"estimated_{direction}_ns",fixed)-b.base_ns
                                for i,start in enumerate(starts) if active is None or i in active[direction]),default=0)
                    if peak != choice[f"predicted_{direction}_ns"]:
                        raise ValueError("phase cost differs from emitted exchange plan")
                choice["same_exchange"] = all(c.get(k)==reference.get(k) for k in
                    ("exchange_program","label_layout","channels","snapshot_allocation","read_versions"))
            if digest(reference)!=self.feedback["contract_sha256"]:
                raise ValueError("calibrated exchange program differs from the compiled program")
            c["guard_choice"] = dict(choice, profile_sha256=digest(self.feedback))
        if guard:
            c["entry_guard"] = guard
        if analysis is not None:
            if "phase_search" in self.rt_model:
                search=analysis["phase_search"]
                spec=self.rt_model["phase_search"]
                leads=search["next_calibration_ns"]
                seen={x["lead_ns"] for x in trials}
                if (search["selected_measured_ns"]!=choice["lead_ns"] or choice["lead_ns"] not in seen or
                        search["step_ns"]!=spec["step_ns"] or len(leads)>spec["max_probes"] or
                        len(set(leads))!=len(leads) or seen.intersection(leads) or
                        not 0<=search["grid_limit_ns"]<=self.guard_budget_ns or
                        any(not 0<x<=search["grid_limit_ns"] or x%spec["step_ns"] for x in leads)):
                    raise ValueError("invalid adaptive lead search")
            disabled=self.rt_model.get("ablate_rta",False)
            if (analysis.get("rta_disabled_for_ablation",False)!=disabled or
                    (disabled and ("peers" in analysis or "worker_response_ns" in analysis)) or
                    (not disabled and (len(analysis["peers"])!=len(self.rt_model["peers"]) or
                                       analysis["worker_slack_ns"]<0)) or analysis["robust_irq_ns"]>b.limit_ns or
                    analysis["robust_read_ns"]<choice["predicted_read_ns"] or
                    analysis["robust_write_ns"]<choice["predicted_write_ns"]):
                raise ValueError("inconsistent RT analysis")
            for peer,src in zip(analysis.get("peers",[]),self.rt_model["peers"]):
                if peer["priority"]!=src["priority"] or peer["response_ns"]>src["deadline_ns"]:
                    raise ValueError("invalid peer response certificate")
                caps=self.rt_model.get("phase_search",{}).get("guard_interference_ns",{})
                if src["name"] in caps:
                    limit=caps[src["name"]]
                    if peer.get("guard_limit_ns")!=limit:
                        raise ValueError("missing or mismatched guard limit")
                    checked_int(peer.get("guard_demand_ns"),0,limit,"guard demand")
                peer["name"]=src["name"]
            multi=self.rt_model.get("phase_search",{}).get("multi_objective")
            if multi:
                cert=analysis["multi_objective"]
                ref,sel=cert["reference"],cert["selected"]
                for metric,actual in (("phase",max(choice["predicted_read_ns"],choice["predicted_write_ns"])),
                                      ("robust",max(analysis["robust_read_ns"],analysis["robust_write_ns"]))):
                    limit=ref[metric+"_peak_ns"]+multi[metric+"_slack_ns"]
                    if sel[metric+"_peak_ns"]!=actual or actual>limit or cert[metric+"_limit_ns"]!=limit:
                        raise ValueError("multi-objective peak certificate mismatch")
                reserved=sum(v+self.rt_model["guard_irq_ns"] for v in choice["phase_lead_ns"] if v)
                if reserved!=sel["reserved_per_cycle_ns"]:
                    raise ValueError("invalid cyclic reservation")
                for cost,key in (("guard_demand_ns","max_guard_deadline_ppm"),("response_ns","max_response_deadline_ppm")):
                    if max((t.get(cost,0)*1000000+t["deadline_ns"]-1)//t["deadline_ns"]
                           for t in analysis["peers"])!=sel[key]:
                        raise ValueError("invalid peer interference certificate")
                rank=("max_guard_deadline_ppm","reserved_per_cycle_ns","max_response_deadline_ppm")
                if tuple(sel[k] for k in rank)>tuple(ref[k] for k in rank):
                    raise ValueError("dominated resource allocation")
                if "local_slack_ns" in multi:
                    rows=cert["phase_costs"]
                    if [t["phase"] for t in rows]!=list(range(graph.cycle)):
                        raise ValueError("missing phase cost")
                    loss=max(0,max(t[key]-t["reference_"+key] for t in rows for key in ("read_ns","write_ns")))
                    if (loss!=cert["max_local_loss_ns"] or loss>multi["local_slack_ns"] or
                            cert["local_slack_ns"]!=multi["local_slack_ns"]):
                        raise ValueError("per-phase degradation exceeds policy")
                    if "omission_trials" in multi or multi.get("shorter_trials"):
                        cutoffs=cert["excluded_through_ns"]
                        if len(cutoffs)!=graph.cycle or any(x<=y for x,y in zip(choice["phase_lead_ns"],cutoffs)):
                            raise ValueError("excluded wake in the compiled schedule")
            c["rt_analysis"]=dict(analysis,model=self.rt_model,model_sha256=digest(self.rt_model))
        if observations:
            c["feedback"] = self.feedback
            c["feedback_sha256"] = digest(self.feedback)
        return tasks, channels, c


def expand_exchange(exchange, channels, cycle):
    """Expand the LLVM-selected periodic actions for the measurement manifest."""
    rules, program = exchange["rules"], exchange["program"]
    rows = {}
    for group in program["publish"]:
        period = group["period"]
        for tick in range(group["first"] % period, cycle, period):
            rows.setdefault(tick, ([], []))[0].extend(group["channels"])
    for group in program["capture"]:
        period = group["period"]
        for tick in range(group["phase"], cycle, period):
            if "refresh_period" in group and (tick + group["offset"]) % group["refresh_period"] >= period:
                continue
            for edge in group["samples"]:
                rule = rules[edge]
                i = rule["channel"]
                rows.setdefault(tick, ([], []))[1].append((i, channels[i].readers.index(rule["consumer"])))
    for pubs, reads in rows.values():
        pubs.sort()
        reads.sort()
    return rows, rules, program, exchange["stats"]


def compile_layout(plan, arm, budget, pool_limit, optimize, reuse_only, observations=None,
                   answer=None):
    batch, cycle, tasks, channels = read_plan(plan)
    checked_int(pool_limit, 8, MAX_POOL_BYTES, "pool_limit")
    for name in ("base_ns", "schedule_check_ns", "action_ns", "copy_ns_per_16_bytes"):
        checked_int(getattr(budget, name), 1, batch * 1000 - 1, name)
    checked_int(budget.limit_ns, 1, batch * 1000 - 1, "limit_ns")
    if optimize and reuse_only:
        raise ValueError("choose either full optimization or reuse only")
    full = optimize and answer is not None
    if full:
        rows, rules, program, analysis = expand_exchange(answer.pop("exchange"), channels, cycle)
    else:
        rows, rules, program, analysis = schedule(tasks, channels, plan, cycle,
                                                  reuse=optimize or reuse_only)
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
    observed = None
    if observations:
        for phase in range(cycle):
            rows.setdefault(phase, ([], []))
        observed = ObservationModel(*observations, channels, tasks, rows, budget, write_checks, schedule_checks)
        model = observed.costs, 0, 0, batch*1000, batch*1000
    bases = {p: observed.bases(p) if observed else model[1:3] for p in rows}
    counts = []
    for publish, capture in rows.values():
        row = [0] * len(channels)
        for i in publish:
            row[i] += 1
        for i, _ in capture:
            row[i] += 1
        counts.append(row)
    groups, exact = [], True
    if full:
        refs = answer.pop("refs")
        groups = answer.pop("groups")
        exact = answer["allocation_exact"]
        if len(refs) != len(channels) or answer.pop("checks") != schedule_checks:
            raise ValueError("LLVM version bindings and emitted schedule disagree")
        selection = answer
        selection["tie_break_complete"] = selection["search_complete"]
        if not observed:
            selection.pop("write_spread_ns")
            selection.pop("read_spread_ns")
    elif arm == "irq-budget":
        refs = choose_references(channels, counts, budget, slots, pool_limit, irq_schedule_base, copies)
    else:
        refs = tuple(c.producer is None or arm in {"irq-ref-fixed", "irq-ref-live"} for c in channels)
    allocation = allocate_snapshots(channels, rules, groups, refs, copies)
    allocation["exact"] = exact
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
        base_w, base_r = bases[phase]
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
            if observed:
                selection["stage_coverage"] = observed.coverage(refs)
            contract["selection"] = selection
    return tasks, channels, contract
