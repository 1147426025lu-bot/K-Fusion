// K-Fusion system-level LET optimization. One module contains the whole graph.
// Input is a typed i64 constant, not an external plan file. The rewritten
// module carries the selected bindings, schedule and buffer assignment.
#include "llvm/IR/Constants.h"
#include "llvm/IR/Module.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Passes/PassPlugin.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/raw_ostream.h"
#include <algorithm>
#include <array>
#include <cmath>
#include <functional>
#include <map>
#include <numeric>
#include <set>
#include <tuple>
#include <vector>

using namespace llvm;
namespace {
using Time = int64_t;
using IDs = std::vector<int>;
using Groups = std::vector<IDs>;
using Mask = std::vector<bool>;
using Range = std::pair<Time,Time>;
using Cost = std::array<Range,2>; // publish, capture
enum Arm { ThreadCopy, IRQCopy, FixedRef, LiveRef, Budget };
struct Task { int period, phase, let; };
struct Channel {
  int writer, size;
  bool reusable;
  IDs readers;
};
struct GuardSample {
  Time lead,entry,read,write,callback,probe;
  bool failed;
  std::vector<Time> start; // max(due -> exchange start), indexed by phase
  Time attempts=0, uncovered=0;
  // Wilson score upper endpoint (one-sided nominal 95%). Use only as a
  // screen: periodic wakeups may be correlated. Never a WCET guarantee.
  double upperPPM() const {
    constexpr double z=1.6448536269514722;
    const double n=attempts, k=uncovered;
    return 1e6*(k+z*z/2+z*std::sqrt(k*(1-k/n)+z*z/4))/(n+z*z);
  }
  bool reliable(Time limitPPM) const {
    if (!lead || !attempts) return true;
    return limitPPM<0 ? uncovered*1000<=attempts : upperPPM()<=limitPPM;
  }
};
struct Peer {
  Time priority, period, deadline, cost, jitter, blocking;
  Time offset=-1, floor=0, guardCap=-1;
};
struct RTModel {
  bool enabled=false;
  bool ablateRTA=false, joint=false, guardLimits=false;
  Time robustSlack=-1, phaseSlack=0, localSlack=-1;
  // Phase, direction (0=write), round, reference peak, trial peak, tested lead.
  std::vector<std::array<Time,6>> wakeTrials;
  Time workerFloor=0;
  Time step=0,probes=0;
  Time gamma=0,entryDelta=0,refDelta=0,copyDelta=0,irqJitter=0,guardIRQ=0;
  Time overhead=0,blocking=0,extraPPM=0;
  std::vector<Time> compute;
  std::vector<Peer> peers;
};
struct Input {
  RTModel rt;
  int cycle, arm, model, candidateLimit;
  Time batch, limit, pool, base, check, action, unit, workLimit;
  Time reserve, writeLimit, readLimit;
  Time guardCap=0;
  Time maxUncoveredPPM=-1;
  std::vector<GuardSample> guards;
  bool pack;
  std::vector<Task> tasks;
  std::vector<Channel> labels;
  std::vector<Range> entry;
  std::map<std::pair<int,bool>, Cost> costs;
  Time copyCost(int bytes) const { return unit*((bytes+15)/16); }
  Range price(int bytes, bool ref, int dir) const {
    auto it = costs.find({bytes, ref});
    if (it != costs.end() && it->second[dir].second >= 0) return it->second[dir];
    return {0, action + (ref ? 0 : copyCost(bytes))};
  }
  bool measured(int bytes, int dir) const {
    for (bool ref : {false,true}) {
      auto it = costs.find({bytes, ref});
      if (it == costs.end() || it->second[dir].second < 0) return false;
    }
    return true;
  }
};

// Checked wire format shared with the driver. Reject bad indices and arithmetic
// operands before constructing the graph, even for hand-written LLVM IR.
struct Decoder {
  const ConstantDataSequential &data;
  unsigned pos = 0;
  bool ok = true;
  Time take(Time lo, Time hi) {
    if (!ok || pos >= data.getNumElements()) { ok=false; return lo; }
    Time x = data.getElementAsInteger(pos++);
    if (x < lo || x > hi) { ok=false; return lo; }
    return x;
  }
  bool parse(Input &p) {
    take(1,1);
    p.cycle=take(1,10000); p.batch=take(200000,1000000000);
    p.arm=take(0,4); p.pack=take(0,1);
    p.limit=take(1,p.batch-1); p.pool=take(8,1048576);
    p.base=take(1,p.batch-1); p.check=take(1,p.batch-1);
    p.action=take(1,p.batch-1); p.unit=take(1,p.batch-1);
    p.candidateLimit=take(1,4096); p.workLimit=take(0,20000000);
    int n=take(1,64), m=take(1,64);
    for (int i=0;i<n && ok;++i) {
      int period=take(1,p.cycle);
      p.tasks.push_back({period,int(take(0,period-1)),int(take(1,period))});
      if (p.cycle % period) return false;
    }
    for (int i=0;i<m && ok;++i) {
      Channel c{int(take(-1,n-1)),int(take(8,16384)),bool(take(0,1)),{}};
      if (c.size%8) return false;
      int k=take(0,n);
      while (k-- && ok) c.readers.push_back(take(0,n-1));
      p.labels.push_back(c);
    }
    p.model=take(0,2); p.reserve=take(0,p.batch-1);
    p.writeLimit=take(1,p.batch); p.readLimit=take(1,p.batch);
    if (p.model == 2) {
      for (int i=0;i<p.cycle && ok;++i) {
        Time lo=take(0,1000000000000LL);
        p.entry.emplace_back(lo,take(lo,1000000000000LL));
      }
    }
    int k=take(0,4096);
    while (k-- && ok) {
      int bytes=take(8,16384); bool ref=take(0,1);
      Cost cost;
      for (auto &v: cost) {
        v.first=take(0,1000000000000LL);
        v.second=take(-1,1000000000000LL);
        if (v.second>=0 && v.second<v.first) return false;
      }
      if (!p.costs.emplace(std::make_pair(bytes,ref),cost).second) return false;
    }
    // Optional extension to v1 graphs. Only the existing FIFO worker may
    // wait, and for at most five percent of the period.
    if (pos<data.getNumElements()) p.guardCap=take(0,p.batch/20);
    if (pos<data.getNumElements()) {
      int count=take(2,64);
      std::set<Time> seen;
      auto ns=[&](){return take(0,1000000000000LL);};
      while (count-- && ok) {
        Time lead=take(0,p.batch/20);
        if (!seen.insert(lead).second) return false;
        p.guards.push_back({lead,ns(),ns(),ns(),ns(),ns(),bool(take(0,1))});
      }
      if (!p.guardCap || !seen.count(0)) return false;
      if (pos<data.getNumElements()) {
        // This model uses measured pre-exchange time plus static action
        // prices. Do not mix it with other inclusive timing profiles.
        if (p.model!=0 || p.reserve || !p.costs.empty() || p.writeLimit!=p.readLimit) return false;
        for (auto &sample:p.guards) {
          for (int k=0;k<p.cycle && ok;++k) sample.start.push_back(ns());
          if (!ok || *std::max_element(sample.start.begin(),sample.start.end())<sample.entry) return false;
        }
        if (pos<data.getNumElements()) {
          // v3 counts one potential wait per compute batch, excluding the
          // initial release and including the final publication boundary.
          Time attempts=take(1,1000000000000LL);
          if (attempts%p.cycle) return false;
          for (auto &sample:p.guards) {
            sample.attempts=attempts;
            Time late=take(0,attempts);
            sample.uncovered=late+take(0,attempts-late);
            if (!sample.lead && sample.uncovered) return false;
          }
          if (pos<data.getNumElements()) p.maxUncoveredPPM=take(0,1000000);
          if (pos<data.getNumElements()) {
            auto &r=p.rt;
            Time mode=take(1,7); r.ablateRTA=mode==2; r.enabled=true;
            r.gamma=take(0,3000); r.entryDelta=take(0,p.batch);
            r.refDelta=take(0,p.batch); r.copyDelta=take(0,p.batch);
            r.irqJitter=take(0,p.batch-1); r.guardIRQ=take(1,p.batch-1);
            r.overhead=take(1,p.batch); r.blocking=take(0,p.batch);
            r.extraPPM=take(0,1000000);
            r.compute.assign(p.cycle,r.overhead);
            for (const auto &t:p.tasks) {
              Time cost=take(1,p.batch);
              for(int j=t.phase;j<p.cycle;j+=t.period) r.compute[j]+=cost;
            }
            int count=take(1,32);
            std::set<Time> priorities{50};
            while(count-- && ok) {
              Time pri=take(1,99), period=take(1,1000000000);
              if(!priorities.insert(pri).second) return false;
              Time deadline=take(1,period), cost=take(1,deadline);
              r.peers.push_back({pri,period,deadline,cost,take(0,deadline-1),take(0,deadline)});
            }
            if(mode>=3) {
              r.step=take(1,p.guardCap);
              r.probes=take(1,16);
              for(auto &t:r.peers) t.offset=take(-1,t.period-1);
              if(mode>=4) {
                r.joint=true;
                // Independently observed completion floors and positive model
                // residuals. Neither can relax an existing response constraint.
                auto correct=[&](Time &floor,Time &block) {
                  floor=ns();
                  Time prior=ns();
                  if((floor==0)!=(prior==0)) ok=false;
                  block+=std::max<Time>(0,floor-prior);
                };
                correct(r.workerFloor,r.blocking);
                for(auto &t:r.peers) correct(t.floor,t.blocking);
                if(mode>=5) {
                  for(auto &t:r.peers) {
                    t.guardCap=take(-1,t.deadline);
                    r.guardLimits|=t.guardCap>=0;
                  }
                  if(!r.guardLimits) return false;
                  if(mode>=6) {
                    r.robustSlack=take(0,p.batch);
                    r.phaseSlack=take(0,p.batch);
                    if(pos<data.getNumElements()) r.localSlack=take(0,p.batch);
                    if(pos<data.getNumElements()) {
                      int rows=take(1,p.cycle*2*16*(mode==7?4:1));
                      std::set<std::tuple<Time,Time,Time,Time>> seenJobs;
                      while(rows-- && ok) {
                        Time i=take(0,p.cycle-1),dir=take(0,1),round=take(1,16);
                        Time baseline=take(1,1000000000000LL),trial=take(1,1000000000000LL);
                        Time shorter=mode==7?take(0,p.guardCap):0;
                        if(!seenJobs.emplace(i,dir,round,shorter).second) return false;
                        r.wakeTrials.push_back({i,dir,round,baseline,trial,shorter});
                      }
                    }
                    if(mode==7 && r.wakeTrials.empty()) return false;
                  }
                }
              }
            }
          }
        }
      }
    }
    return ok && pos==data.getNumElements() && (!p.guardCap || p.arm==Budget);
  }
};

struct Rule {
  int channel, reader, owner, kind; // visible=0, capture=1, refresh=2
  bool retained;
};
struct Phase { IDs pub, cap; };
struct Schedule {
  std::vector<Rule> rules;
  std::vector<Phase> phases;
  int writes=0, checks=0, captures=0;
  Schedule(const Input &p, const std::vector<Channel> &channels, const Mask &eager)
      : phases(p.cycle) {
    int segment=0;
    std::set<std::tuple<int,int,int>> pubs;
    std::set<std::pair<int,IDs>> guards;
    for (int i=0;i<int(channels.size());++i) {
      const auto &c=channels[i];
      if (!c.reusable) ++segment;
      int period=0, first=0;
      if (c.writer>=0) {
        auto t=p.tasks[c.writer];
        first=t.phase+t.let; period=t.period;
        for (int s=first%period;s<p.cycle;s+=period) phases[s].pub.push_back(i);
        if (!c.reusable || pubs.emplace(segment,first,period).second) ++writes;
      }
      std::map<IDs,int> owners;
      for (int reader:c.readers) {
        auto t=p.tasks[reader];
        int id=rules.size();
        if (c.reusable && (!period || (!(period%t.period) && first%t.period==t.phase))) {
          rules.push_back({i,reader,-1,0,false});
          continue;
        }
        bool refresh=c.reusable && period>t.period && !eager[i];
        IDs ticks;
        for (int s=t.phase;s<p.cycle;s+=t.period)
          if (!refresh || (s+p.cycle*2-first)%period<t.period) ticks.push_back(s);
        int owner=c.reusable ? owners.emplace(ticks,id).first->second : id;
        rules.push_back({i,reader,owner,refresh?2:1,false});
        if (refresh) rules[owner].retained=true;
        if (owner!=id) continue;
        for (int s:ticks) phases[s].cap.push_back(i);
        captures+=ticks.size();
        if (c.reusable && !guards.emplace(segment,ticks).second) continue;
        ++checks;
        if (refresh) {
          int step=p.cycle/int(ticks.size());
          bool simple=(p.cycle%ticks.size()==0 && ticks.front()<step);
          for (int j=1;j<int(ticks.size());++j)
            simple &= ticks[j]-ticks[j-1]==step;
          if (!simple) ++checks;
        }
      }
    }
    checks+=writes;
  }
};

struct Allocation {
  Time extra=0;
  bool exact=true;
  Groups shared;
};

// Two single-batch snapshots may alias iff they never release together.
// Rebuild the interference subgraph for every candidate set of copies.
Allocation allocate(const Input &p, const std::vector<Channel> &channels,
                    const Schedule &s, const Mask &refs) {
  Allocation result;
  std::map<int,IDs> bins;
  for (int e=0;e<int(s.rules.size());++e) {
    auto r=s.rules[e]; auto &c=channels[r.channel];
    if (r.owner!=e || refs[r.channel]) continue;
    if (r.retained || !c.reusable) result.extra+=c.size;
    else bins[c.size].push_back(e);
  }
  auto task=[&](int e){return p.tasks[s.rules[e].reader];};
  auto conflict=[&](int a,int b) {
    Task x=task(a),y=task(b);
    return (x.phase-y.phase)%std::gcd(x.period,y.period)==0;
  };
  for (auto &bin:bins) {
    int bytes=bin.first;
    auto &edges=bin.second;
    std::stable_sort(edges.begin(),edges.end(),[&](int a,int b){
      return task(a).period<task(b).period;
    });
    auto fits=[&](int e,const IDs &group) {
      return std::none_of(group.begin(),group.end(),[&](int a){return conflict(e,a);});
    };
    Groups best,colors;
    IDs clique;
    for (int e:edges) {
      if (std::all_of(clique.begin(),clique.end(),[&](int a){return conflict(e,a);}))
        clique.push_back(e);
      auto it=std::find_if(best.begin(),best.end(),[&](auto &g){return fits(e,g);});
      if (it==best.end()) best.push_back({e});
      else it->push_back(e);
    }
    int left=edges.size()<=12 ? 2000000 : (edges.size()<=24 ? 2048 : 0);
    std::function<void(unsigned)> color=[&](unsigned k) {
      if (best.size()==clique.size() || colors.size()>=best.size()) return;
      if (--left<0) return;
      if (k==edges.size()) {best=colors; return;}
      for (unsigned j=0;j<colors.size();++j) {
        if (!fits(edges[k],colors[j])) continue;
        colors[j].push_back(edges[k]);
        color(k+1);
        colors[j].pop_back();
      }
      colors.push_back({edges[k]});
      color(k+1);
      colors.pop_back();
    };
    color(0);
    result.exact &= left>=0 || best.size()==clique.size();
    result.extra+=bytes*best.size();
    for (auto &group:best) if (group.size()>1) result.shared.push_back(group);
  }
  return result;
}

json::Array ids(const IDs &v) {
  json::Array a;
  for (int n:v) a.push_back(n);
  return a;
}
json::Array groups(const Groups &v) {
  json::Array a;
  for (auto &g:v) a.push_back(ids(g));
  return a;
}

// Materialize the winning clocks once. The code emitter consumes these
// bindings directly, including the decision whether to specialize a switch.
json::Object lower(const Input &p, const std::vector<Channel> &channels,
                   const Schedule &s, const Groups &layout) {
  struct Clock {
    int first, period, refresh=0, offset=0;
    IDs actions;
  };
  std::vector<Clock> pub,cap;
  std::map<std::tuple<int,int,int>,int> writeGuards;
  std::map<std::pair<int,IDs>,int> readGuards;
  std::map<std::pair<int,int>,IDs> jobs;
  json::Array rules;
  int segment=0,edge=0;
  Time logical=0,visible=0,merged=0,refreshes=0;
  bool internal=true;
  for (int i=0;i<int(channels.size());++i) {
    auto &c=channels[i];
    if (!c.reusable) {++segment;internal=false;}
    int first=0,period=0;
    if (c.writer>=0) {
      Task t=p.tasks[c.writer];
      first=t.phase+t.let; period=t.period;
      int g=c.reusable?writeGuards.emplace(std::make_tuple(segment,first,period),pub.size()).first->second
                      :int(pub.size());
      if (g==int(pub.size())) pub.push_back({first,period});
      pub[g].actions.push_back(i);
      // A job publishes a single ready timestamp. Group only within a
      // segment and producer, never across an observable operation.
      if (p.pack && c.reusable) jobs[{segment,c.writer}].push_back(i);
    }
    for (int reader:c.readers) {
      Task t=p.tasks[reader];
      int e=edge++;
      auto r=s.rules[e];
      logical+=layout[i].size()*(p.cycle/t.period);
      json::Object record{{"channel",i},{"consumer",reader},{"first_release",t.phase},
                          {"stride",t.period},{"input_access",r.kind==0?"visible":r.kind==1?"capture":"on_change"}};
      if (period) {
        record["first_commit"]=first;
        record["producer_stride"]=period;
      } else {
        record["first_commit"]=nullptr;
        record["producer_stride"]=nullptr;
      }
      if (!r.kind) ++visible;
      else {
        record["sample_owner"]=r.owner;
        if (r.owner==e) record["retained"]=r.retained;
        IDs ticks;
        for (int k=t.phase;k<p.cycle;k+=t.period)
          if (r.kind!=2 || (k+2*p.cycle-first)%period<t.period) ticks.push_back(k);
        if (r.kind==2) refreshes+=ticks.size();
        if (r.owner!=e) merged+=ticks.size();
        else {
          int g=c.reusable?readGuards.emplace(std::make_pair(segment,ticks),cap.size()).first->second
                          :int(cap.size());
          if (g==int(cap.size())) {
            Clock clock{t.phase,t.period};
            if (r.kind==2) {
              int step=p.cycle/int(ticks.size());
              bool regular=p.cycle%ticks.size()==0 && ticks.front()<step;
              for (int j=1;j<int(ticks.size());++j) regular &= ticks[j]-ticks[j-1]==step;
              if (regular) {clock.first=ticks.front();clock.period=step;}
              else {clock.refresh=period;clock.offset=(2*p.cycle-first)%period;}
            }
            cap.push_back(clock);
          }
          cap[g].actions.push_back(e);
        }
      }
      rules.push_back(std::move(record));
    }
  }

  json::Object program;
  auto emit=[&](const std::vector<Clock> &clocks,bool publish) {
    json::Array guards;
    std::vector<IDs> actions(p.cycle);
    size_t size=0;
    for (auto &clock:clocks) {
      json::Object g{{"period",clock.period}};
      g[publish?"first":"phase"]=clock.first;
      g[publish?"channels":"samples"]=ids(clock.actions);
      if (clock.refresh) {
        g["refresh_period"]=clock.refresh;g["offset"]=clock.offset;
      }
      guards.push_back(std::move(g));
      size+=clock.actions.size();
      for (int k=clock.first%clock.period;k<p.cycle;k+=clock.period) {
        if (clock.refresh && (k+clock.offset)%clock.refresh>=clock.period) continue;
        actions[k].insert(actions[k].end(),clock.actions.begin(),clock.actions.end());
      }
    }
    program[publish?"publish":"capture"]=std::move(guards);
    if (!internal || clocks.size()<3 || p.cycle>128) return;
    std::map<IDs,IDs> classes;
    for (int k=0;k<p.cycle;++k) if (!actions[k].empty()) classes[actions[k]].push_back(k);
    json::Array cases;
    size_t expanded=0;
    for (auto &entry:classes) {
      expanded+=entry.first.size();
      cases.push_back(json::Object{{"phases",ids(entry.second)},{"actions",ids(entry.first)}});
    }
    if (expanded<=2*size) program[publish?"publish_cases":"capture_cases"]=std::move(cases);
  };
  emit(pub,true); emit(cap,false);
  json::Array shared;
  for (auto &job:jobs)
    if (job.second.size()>1) shared.push_back(ids(job.second));
  if (!shared.empty()) program["job_guards"]=std::move(shared);
  // Keep timestamps, completion markers and metadata ahead of cold payload.
  program["metadata_first"]=internal;
  json::Object stats{{"logical_reads",logical},{"emitted_captures",s.captures},
                     {"eliminated_captures",logical-s.captures},{"periodic_refreshes",refreshes},
                     {"shared_inputs",visible},{"merged_captures",merged}};
  return json::Object{{"program",std::move(program)},{"rules",std::move(rules)},{"stats",std::move(stats)}};
}


// Bertsimas-Sim support function. Three correlated groups within a batch:
// entry displacement, reference operations, and copied 16-byte units.
// Groups compete for Gamma (in thousandths), rounded up to whole ns.
struct Exposure {
  Time ref=0,copy=0;
  Time reserve(Time gamma,Time entry=0) const {
    std::array<Time,3> d{entry,ref,copy};
    std::sort(d.begin(),d.end(),std::greater<Time>());
    Time value=0;
    for(auto x:d) {
      Time share=std::min<Time>(gamma,1000);
      value+=share*x;
      gamma-=share;
    }
    return (value+999)/1000;
  }
};
struct Response {
  Time irq=0,head=0,worker=0,workerLimit=0;
  std::vector<Time> peers, guardDemand;
  bool guardExceeded=false, exhausted=false;
  int workerPhase=-1, slackPhase=-1;
  Time minSlack=INT64_MAX;
  std::vector<Time> finishes;
};
// Cyclic request bound for a multiframe LET stream. Use the largest
// contiguous sum of the residual frames, not count times the busiest frame.
struct CyclicDemand {
  std::vector<Time> prefix{0};
  std::map<Time,Time> cache;
  void append(Time cost) {prefix.push_back(prefix.back()+cost);}
  Time worst(Time count) {
    const Time n=Time(prefix.size())-1, tail=count%n;
    const Time full=(count/n)*prefix.back();
    if (!tail) return full;
    auto [i,fresh]=cache.emplace(tail,0);
    if(fresh) for(Time start=0;start<n;++start) {
      Time stop=start+tail;
      Time end=stop>n ? prefix.back()+prefix[stop-n] : prefix[stop];
      i->second=std::max(i->second,end-prefix[start]);
    }
    return full+i->second;
  }
};
// Constrained deadlines, distinct FIFO priorities, single core. Deadlines
// are relative to the nominal release. Exhaustion cannot prove infeasibility.
static Time response(const Input &p, Peer job,CyclicDemand &irq,CyclicDemand &head,Time lead,
                     bool &exhausted) {
  const auto &r=p.rt;
  const Time own=job.cost+job.blocking;
  const Time limit=job.deadline-job.jitter;
  Time w=own;
  for(int it=0;it<4096 && w<=limit;++it) {
    Time next=own;
    auto add=[&](Time period,Time cost,Time jitter) {
      // Bound before multiplication even for adversarial input graphs.
      const Time count=(w+jitter+period-1)/period;
      if (next>limit || count>(limit-next)/cost) next=limit+1;
      else next+=count*cost;
    };
    for(const auto &h:r.peers)
      if(h.priority>job.priority) add(h.period,h.cost,h.jitter);
    // For the worker the release IRQ is already included in its own head.
    // Lower priorities see the complete head and a separate wait segment.
    Time arrivals=(w+r.irqJitter+p.batch-1)/p.batch;
    if(job.priority>50) next+=irq.worst(arrivals);
    if(job.priority<50) {
      next+=head.worst(arrivals);
      if(lead) add(p.batch,lead,r.irqJitter);
    }
    // Include the extra timer service even for higher-priority peers.
    if(lead) add(p.batch,r.guardIRQ,r.irqJitter);
    if(next==w) return w+job.jitter;
    w=next;
  }
  if(w<=limit) exhausted=true;
  return -1;
}

// Offset-aware interference. Times are integer ns. Each higher-priority
// job occupies at most C inside [release,release+R). A carry-in is possible
// even when its release precedes the left edge. With an unknown epoch use
// every residue. Otherwise only differences congruent modulo gcd can occur.
static Time overlaps(const Peer &job,Time w,Time period,Time offset,Time span,bool synchronized) {
  if(!span) return 0;
  const Time mod=synchronized && job.offset>=0?std::gcd(job.period,period):1;
  const Time left=1-span;
  const Time d=(offset-job.offset-job.jitter-left)%mod;
  const Time first=left+(d<0?d+mod:d);
  return first>=w?0:1+(w-1-first)/period;
}

// R is relative to nominal release. Count interference after the latest
// possible release. Even an earlier release can have at most C+B remaining
// at that time. Use only already established HP completion envelopes.
static bool phaseResponse(const Input &p,Time lead,const CyclicDemand &irq,
                          const CyclicDemand &head,Response &out,
                          const std::vector<Time> *schedule=nullptr) {
  const auto &r=p.rt;
  const Time H=p.batch*p.cycle;
  const Time service=lead?r.guardIRQ:0;
  auto wait=[&](int i) {return schedule?(*schedule)[i]:lead;};
  auto timer=[&](int i) {return wait(i)?r.guardIRQ:Time(0);};
  if(lead && r.irqJitter+service>p.batch) return false;
  IDs order(r.peers.size());
  std::iota(order.begin(),order.end(),0);
  std::sort(order.begin(),order.end(),[&](int a,int b){return r.peers[a].priority>r.peers[b].priority;});
  out.peers.assign(order.size(),0);
  if(r.guardLimits) out.guardDemand.assign(order.size(),0);
  std::vector<Time> finishes(p.cycle);
  // A frame contains the timer, the preemptible wait and the following
  // head. Sum complete turns plus a worst contiguous cyclic remainder.
  CyclicDemand high,low,timers,preparation;
  for(int i=0;i<p.cycle;++i) {
    high.append(irq.prefix[i+1]-irq.prefix[i]+timer(i));
    low.append(head.prefix[i+1]-head.prefix[i]+timer(i)+wait(i));
    if(r.guardLimits) {
      timers.append(timer(i));
      preparation.append(timer(i)+wait(i));
    }
  }
  Time maxFinish=0;
  Time work=4000000;
  auto consume=[&](Time units) {
    if((work-=units)>=0) return true;
    out.exhausted=true;
    return false;
  };
  auto solve=[&](const Peer &t,int peerIndex=-1)->Time {
    const Time limit=t.deadline-t.jitter,own=t.cost+t.blocking;
    const Time floor=std::max<Time>(0,t.floor-t.jitter);
    Time w=std::max(own,floor);
    for(int it=0;it<4096 && w<=limit;++it) {
      if(!consume(1+Time(order.size()))) return -1;
      Time next=own;
      for(int idx:order) {
        const auto &h=r.peers[idx];
        if(h.priority<=t.priority) break;
        if(!out.peers[idx]) return -1;
        Time count=overlaps(t,w,h.period,h.offset,out.peers[idx],h.offset>=0);
        if(count>(limit-next)/h.cost) return -1;
        next+=count*h.cost;
      }
      if(t.priority==50) {
        // Worker includes its release IRQ. It must finish before the
        // next guard. Only service for this boundary can still interfere.
        next+=timer(int(t.offset/p.batch));
      } else {
        const bool lower=t.priority<50;
        const Time end=std::max(lower?maxFinish:r.irqJitter+out.irq,
                                lead?r.irqJitter+service:Time(0));
        // Every contributing cluster has target in (start-end,start+w+lead).
        Time count=(w+lead+end-1+p.batch-1)/p.batch;
        Time demand=(lower?low:high).worst(count);
        if(t.offset>=0) {
          if(!consume(p.cycle)) return -1;
          Time split=0;
          for(int i=0;i<p.cycle && split<demand;++i) {
            Time at=Time(i)*p.batch;
            const auto &seq=lower?head:irq;
            Time cost=seq.prefix[i+1]-seq.prefix[i];
            Time span=lower?finishes[i]:r.irqJitter+cost;
            split+=cost*overlaps(t,w,H,at,span,true);
            const Time ahead=wait(i);
            if(ahead) {
              split+=timer(i)*overlaps(t,w,H,at-ahead,ahead+r.irqJitter+timer(i),true);
              if(lower) split+=ahead*overlaps(t,w,H,at-ahead,ahead,true);
            }
          }
          demand=std::min(demand,split);
        }
        next+=demand;
        // A deadline alone can hide the cost of preparing a light frame
        // behind a heavier one. Limit direct interference in [release,R),
        // including the release jitter interval. Already charged above:
        // do not add this quantity to the response a second time.
        if(t.guardCap>=0 && lead) {
          const Time window=t.jitter+w;
          const Time count=(window+lead+r.irqJitter+service-1+p.batch-1)/p.batch;
          Time extra=(lower?preparation:timers).worst(count);
          if(t.offset>=0) {
            if(!consume(p.cycle)) return -1;
            Peer nominal=t;
            nominal.jitter=0;
            Time split=0;
            for(int i=0;i<p.cycle && split<extra;++i) {
              const Time ahead=wait(i);
              if(!ahead) continue;
              const Time at=Time(i)*p.batch-ahead;
              split+=service*overlaps(nominal,window,H,at,ahead+r.irqJitter+service,true);
              if(lower) split+=ahead*overlaps(nominal,window,H,at,ahead,true);
            }
            extra=std::min(extra,split);
          }
          out.guardDemand[peerIndex]=extra;
          if(extra>t.guardCap) {out.guardExceeded=true;return -1;}
        }
      }
      next=std::max(next,floor);
      if(next==w) return t.jitter+w;
      w=next;
    }
    if(w<=limit) out.exhausted=true;
    return -1;
  };
  for(int idx:order) if(r.peers[idx].priority>50) {
    out.peers[idx]=solve(r.peers[idx],idx);
    if(out.peers[idx]<0) return false;
  }
  for(int i=0;i<p.cycle;++i) {
    Time cost=head.prefix[i+1]-head.prefix[i];
    // Completion of frame i must precede preparation of the NEXT frame.
    Time deadline=p.batch-wait((i+1)%p.cycle);
    Time bound=solve({50,H,deadline,cost,r.irqJitter,r.blocking,Time(i)*p.batch,r.workerFloor});
    if(bound<0) return false;
    finishes[i]=bound;
    if(deadline-bound<out.minSlack) {out.minSlack=deadline-bound;out.slackPhase=i;}
    if(bound>maxFinish) {maxFinish=bound;out.workerPhase=i;}
  }
  if(r.joint) out.finishes=finishes;
  out.worker=maxFinish;
  for(int idx:order) if(r.peers[idx].priority<50) {
    out.peers[idx]=solve(r.peers[idx],idx);
    if(out.peers[idx]<0) return false;
  }
  return true;
}


// Worst normalized completion offset first. Predicted task-wise peak-to-peak
// variation breaks ties. All products are formed only after window admission.
using Rank=std::tuple<Time,Time,Time,Time,Time,Time,int,Time,int,int>;
struct Solver {
  const Input &p;
  int tried=0, feasible=0;
  Time workUnits=0;
  bool complete=true, found=false, rtaExhausted=false;
  Rank best;
  // Second epsilon-constraint pass. Both bounds are anchored at the
  // best feasible robust placement across ALL exchange layouts.
  bool constrained=false;
  Time robustLimit=0,phaseLimit=0;
  using Resources=std::tuple<Time,Time,Time>;
  Resources selected{};
  Time selectedNominal=0;
  using MarkersByPhase=std::vector<std::pair<Time,Time>>;
  MarkersByPhase referenceCosts,chosenCosts;
  std::vector<Time> excludedThrough;
  json::Object result;
  std::string why;
  Mask readAt,writeAt;
  explicit Solver(const Input &p):p(p),readAt(p.cycle),writeAt(p.cycle) {
    if(!p.rt.step) return;
    for(const auto &c:p.labels) {
      if(c.writer>=0) {
        auto t=p.tasks[c.writer];
        for(int k=(t.phase+t.let)%t.period;k<p.cycle;k+=t.period) writeAt[k]=true;
      }
      for(int i:c.readers) {
        auto t=p.tasks[i];
        for(int k=t.phase;k<p.cycle;k+=t.period) readAt[k]=true;
      }
    }
  }

  struct Markers {
    Time w=0,r=0,loW=0,loR=0,irq=0,volume=0;
    Exposure writeRisk,readRisk;
  };
  std::vector<Markers> bestMarks;
  Time rejectedRTA=0,rejectedIRQ=0,rejectedCPU=0,rejectedEntry=0,rejectedGuard=0;
  // The same clocks determine both the exchange load and where timer
  // interference can coincide with it. A candidate with a lower global
  // entry maximum need not have a lower completion maximum.
  struct Placement {
    Time peak=0, write=0, read=0, lead=0, measured=0;
    Time robustRead=0,robustWrite=0;
    Response rt;
    int criticalPhase=-1;
    Time total=0;
    std::vector<Time> leads;
    Resources resources{};
    MarkersByPhase costs;
  };
  Resources resources(const Placement &a) const {
    Time demand=0,charge=0,response=0;
    for(Time g:a.leads) if(g) charge+=g+p.rt.guardIRQ;
    for(unsigned j=0;j<p.rt.peers.size();++j) {
      const auto &t=p.rt.peers[j];
      auto fraction=[&](Time x){return (x*1000000+t.deadline-1)/t.deadline;};
      if(t.guardCap>=0) demand=std::max(demand,fraction(a.rt.guardDemand[j]));
      response=std::max(response,fraction(a.rt.peers[j]));
    }
    return {demand,charge,response};
  }
  bool phaseModel() const { return !p.guards.empty() && !p.guards.front().start.empty(); }
  const GuardSample &control() const {
    return *std::find_if(p.guards.begin(),p.guards.end(),[](const auto &s){return !s.lead;});
  }
  bool allowed(const GuardSample &s,const GuardSample &base) const {
    if (!s.lead) return true;
    return s.lead<=p.guardCap && s.reliable(p.maxUncoveredPPM) && !s.failed && s.entry<base.entry &&
           s.read<=base.read && s.write<=base.write && s.probe<=base.probe &&
           s.callback<=p.limit && s.callback<=base.callback &&
           std::max(s.read,s.write)<std::max(base.read,base.write);
  }
  bool admit(const GuardSample &s,const std::vector<Markers> &marks,Response &out,bool record=true,
             const std::vector<Time> *schedule=nullptr) {
    const auto &r=p.rt;
    if(s.failed || s.entry>r.irqJitter) {if(record) ++rejectedEntry;return false;}
    Time charge=0;
    for(int k=0;k<p.cycle;++k) {
      Time x=schedule?(*schedule)[k]:s.lead;
      if(x) charge+=x+r.guardIRQ;
    }
    if(__int128(charge)*1000000>__int128(p.batch)*p.cycle*r.extraPPM) {
      if(record) ++rejectedCPU; return false;
    }
    CyclicDemand callbacks,heads;
    for(int k=0;k<p.cycle;++k) {
      const auto &m=marks[k];
      Time irq=std::max(s.callback,m.irq+m.readRisk.reserve(r.gamma));
      if(irq>p.limit) {if(record) ++rejectedIRQ;return false;}
      callbacks.append(irq);
      heads.append(irq+r.compute[k]);
      out.irq=std::max(out.irq,irq);
      out.head=std::max(out.head,irq+r.compute[k]);
    }
    // Explicit experimental control. Keep all other filters, including
    // per-phase callback cost and total CPU limits. Emit no RTA certificate.
    if(r.ablateRTA) return true;
    out.workerLimit=p.batch-s.lead;
    auto reject=[&]() {
      // Only the measured candidate search determines optimality. Probes
      // for future calibration have their own independent completion flag.
      if(record) {
        if(out.exhausted) {complete=false; rtaExhausted=true;}
        else if(out.guardExceeded) ++rejectedGuard;
        else ++rejectedRTA;
      }
      return false;
    };
    if(r.step) {
      if(phaseResponse(p,s.lead,callbacks,heads,out,schedule)) return true;
      return reject();
    }
    out.worker=response(p,{50,p.batch,out.workerLimit,out.head,r.irqJitter,r.blocking},
                        callbacks,heads,s.lead,out.exhausted);
    if(out.worker<0) return reject();
    for(const auto &t:r.peers) {
      Time bound=response(p,t,callbacks,heads,s.lead,out.exhausted);
      if(bound<0) return reject();
      out.peers.push_back(bound);
    }
    return true;
  }
  // A probe is a request for calibration, never a synthesized observation.
  // For fixed storage the structural test is monotone: increasing the lead
  // only expands the wait/timer envelopes and shortens the worker deadline.
  void propose(json::Object &rt,Time selected) {
    const auto &model=p.rt;
    Time unit=model.step;
    Time evaluations=0;
    bool gridComplete=true;
    auto possible=[&](Time index) {
      ++evaluations;
      GuardSample probe{};
      probe.lead=index*unit;
      Response bound;
      bool ok=admit(probe,bestMarks,bound,false);
      if(bound.exhausted) gridComplete=false;
      return ok;
    };
    Time lo=0,hi=p.guardCap/unit;
    while(lo<hi && gridComplete) {
      Time mid=lo+(hi-lo+1)/2;
      if(possible(mid)) lo=mid; else hi=mid-1;
    }
    // Partition the feasible grid at measured points, including failures.
    // Sample the upper edge first. Bisect neighboring gaps around the best
    // measured point and the feasibility frontier, then fill the largest gap.
    std::set<Time> points{0,lo+1};
    for(const auto &s:p.guards)
      if(s.lead%unit==0 && s.lead/unit<=lo) points.insert(s.lead/unit);
    json::Array requests;
    const int capacity=std::min<int>(model.probes,64-int(p.guards.size()));
    auto request=[&](Time x) {
      if(x>0 && x<=lo && int(requests.size())<capacity && points.insert(x).second)
        requests.push_back(x*unit);
    };
    request(lo);
    for(int j=0;j<capacity && int(requests.size())<capacity;++j) {
      Time pick=0;
      std::tuple<int,Time,Time> rank{-1,0,0};
      for(auto it=std::next(points.begin());it!=points.end();++it) {
        Time a=*std::prev(it),b=*it;
        if(b-a<2) continue;
        int near=(selected && a*unit<=selected && selected<=b*unit)?2:b==lo?1:0;
        auto candidate=std::make_tuple(near,b-a,b);
        if(candidate>rank) {rank=candidate;pick=(a+b+1)/2;}
      }
      if(!pick) break;
      request(pick);
    }
    rt["phase_search"]=json::Object{
      {"step_ns",unit},{"grid_limit_ns",lo*unit},{"structural_tests",evaluations},
      {"next_calibration_ns",std::move(requests)},{"selected_measured_ns",selected},
      {"scope","selected_storage_static_costs"},{"objective","max_scheduled_completion_offset"}};
    if(!gridComplete) {
      auto &grid=*rt.getObject("phase_search");
      grid["grid_complete"]=false;
      grid["next_calibration_ns"]=json::Array{};
    }
  }


  bool eligible(const GuardSample &s) const {
    // Entry alone is not a quality objective. A slower timer can still
    // lead to an earlier completed exchange. Preserve the peer screen.
    return !s.failed && s.entry<=p.rt.irqJitter && s.callback<=p.limit &&
           s.lead<=p.guardCap && s.reliable(p.maxUncoveredPPM) &&
           (!s.lead || s.probe<=control().probe);
  }

  // Each storage leaf gets its own cost matrix. At fixed peak and IRQ
  // envelope, the shortest qualified lead at every phase has the smallest
  // resource demand. Binary search the peak, NOT the measured lead times.
  Placement assignPhases(const std::vector<Markers> &marks,bool leaf) {
    Placement bestPlan;
    bestPlan.peak=INT64_MAX;
    std::vector<const GuardSample*> samples;
    for(const auto &g:p.guards) if(eligible(g)) samples.push_back(&g);
    if(samples.empty()) return bestPlan;
    if(!leaf) {
      // Optimistic assignment: unbound channels use their cheaper action,
      // every phase gets the quickest start, resources and risk ignored.
      bestPlan.peak=0;
      for(int i=0;i<p.cycle;++i) {
        Time t=INT64_MAX;
        for(auto g:samples) t=std::min(t,g->start[i]);
        if(readAt[i]) bestPlan.peak=std::max(bestPlan.peak,t+marks[i].r-p.base);
        if(writeAt[i]) bestPlan.peak=std::max(bestPlan.peak,t+marks[i].w-p.base);
      }
      return bestPlan;
    }
    std::sort(samples.begin(),samples.end(),[](auto a,auto b){return a->lead<b->lead;});
    struct Cell {Time w,r,rw,rr; Time peak() const {return std::max(rw,rr);}};
    std::vector<std::vector<Cell>> costs;
    std::vector<Time> levels;
    std::set<Time> envelopes;
    for(auto g:samples) {
      auto startMax=*std::max_element(g->start.begin(),g->start.end());
      envelopes.insert(g->callback);
      costs.emplace_back();
      for(int i=0;i<p.cycle;++i) {
        const auto &m=marks[i];
        Time start=g->start[i], delta=startMax-start+p.rt.entryDelta;
        Time w=writeAt[i]?start+m.w-p.base:0;
        Time r=readAt[i]?start+m.r-p.base:0;
        Cell c{w,r,w+(writeAt[i]?m.writeRisk.reserve(p.rt.gamma,delta):0),
                   r+(readAt[i]?m.readRisk.reserve(p.rt.gamma,delta):0)};
        costs.back().push_back(c);
        levels.push_back(c.peak());
      }
    }
    std::sort(levels.begin(),levels.end());
    levels.erase(std::unique(levels.begin(),levels.end()),levels.end());
    for(Time envelope:envelopes) {
      auto feasibleAt=[&](Time limit) {
        Placement a;
        GuardSample bound{};
        bound.callback=envelope;
        for(int i=0;i<p.cycle;++i) {
          size_t j=0;
          for(;j<samples.size();++j) {
            const auto &c=costs[j][i];
            if(samples[j]->callback>envelope || c.peak()>limit) continue;
            if(!excludedThrough.empty() && samples[j]->lead<=excludedThrough[i]) continue;
            if(constrained && std::max(c.r,c.w)>phaseLimit) continue;
            // A global peak can hide an expensive regression on another
            // boundary. Compare each direction with the same phase of
            // the reference, even if the storage layout has changed.
            if(constrained && p.rt.localSlack>=0 &&
               (c.r>referenceCosts[i].first+p.rt.localSlack ||
                c.w>referenceCosts[i].second+p.rt.localSlack)) continue;
            break;
          }
          if(j==samples.size()) return false;
          const auto &g=*samples[j];
          const auto &c=costs[j][i];
          a.leads.push_back(g.lead);
          if(p.rt.localSlack>=0) a.costs.emplace_back(c.r,c.w);
          a.total+=g.lead;
          a.lead=std::max(g.lead,a.lead);
          a.measured=std::max(a.measured,std::max(g.write,g.read));
          a.write=std::max(a.write,c.w); a.read=std::max(a.read,c.r);
          a.robustWrite=std::max(a.robustWrite,c.rw);
          a.robustRead=std::max(a.robustRead,c.rr);
          if(a.criticalPhase<0 || c.peak()>a.peak) {a.peak=c.peak();a.criticalPhase=i;}
        }
        bound.lead=a.lead;
        if(!admit(bound,marks,a.rt,true,&a.leads)) return false;
        if(p.rt.robustSlack>=0) a.resources=resources(a);
        const auto before=std::tie(a.peak,a.total,a.lead)<std::tie(bestPlan.peak,bestPlan.total,bestPlan.lead);
        if(bestPlan.peak==INT64_MAX ||
           (constrained && a.resources!=bestPlan.resources ? a.resources<bestPlan.resources : before))
          bestPlan=std::move(a);
        return true;
      };
      // At fixed upper bounds the shortest admissible lead per phase is
      // componentwise minimal. A longer one cannot reduce the direct
      // interference, reservation or response bound for this envelope.
      if(constrained) {feasibleAt(robustLimit);continue;}
      size_t l=0,h=levels.size();
      while(l<h) {
        auto mid=l+(h-l)/2;
        if(feasibleAt(levels[mid])) h=mid;
        else l=mid+1;
      }
    }
    return bestPlan;
  }


  Placement place(const std::vector<Markers> &marks,bool leaf) {
    if(p.rt.joint) return assignPhases(marks,leaf);
    Placement winner;
    if (!phaseModel()) return winner;
    const auto &base=control();
    winner.peak=INT64_MAX;
    for (const auto &s:p.guards) {
      if (!allowed(s,base)) continue;
      Placement a;
      // Partial nodes retain the nominal lower bound. Never reject a
      // subtree based on a risk cost for a still unbound channel.
      const bool robust=leaf && p.rt.enabled;
      if(robust && !admit(s,marks,a.rt)) continue;
      const Time maxStart=robust?*std::max_element(s.start.begin(),s.start.end()):0;
      a.measured=std::max(s.read,s.write);
      a.lead=s.lead;
      for (int k=0;k<p.cycle;++k) {
        // Production of the estimate is separate from IRQ budget admission.
        // Replace the nominal fixed cost, never add it to measured setup.
        Time w=s.start[k]+marks[k].w-p.base, r=s.start[k]+marks[k].r-p.base;
        if(!p.rt.step || writeAt[k]) a.write=std::max(a.write,w);
        if(!p.rt.step || readAt[k]) a.read=std::max(a.read,r);
        if(robust) {
          Time migration=maxStart-s.start[k]+p.rt.entryDelta;
          w+=marks[k].writeRisk.reserve(p.rt.gamma,migration);
          r+=marks[k].readRisk.reserve(p.rt.gamma,migration);
        }
        if(p.rt.step && !writeAt[k]) w=0;
        if(p.rt.step && !readAt[k]) r=0;
        a.robustWrite=std::max(a.robustWrite,w);
        a.robustRead=std::max(a.robustRead,r);
        if (std::max(w,r)>a.peak) {
          a.peak=std::max(w,r);
          a.criticalPhase=k;
        }
      }
      if (std::tie(a.peak,a.lead)<std::tie(winner.peak,winner.lead)) winner=a;
    }
    return winner;
  }
  void evaluate(const Groups &layout,const std::vector<Channel> &channels,const Mask &eager) {
    ++tried;
    Schedule s(p,channels,eager);
    int n=channels.size();
    Time minimum=0;
    Mask refs(n,true);
    IDs variables;
    for (int i=0;i<n;++i) {
      auto &c=channels[i];
      minimum+=c.size*(c.writer<0 ? 1 : p.arm==FixedRef ? 4 : 2);
      if (p.model==1 && !p.measured(c.size,0)) {
        why="missing calibrated costs for "+std::to_string(c.size)+" bytes"; return;
      }
      if (c.writer<0) continue;
      refs[i]=p.arm>=FixedRef;
      if (p.arm==Budget) variables.push_back(i);
    }
    if (minimum>p.pool) {why="all-reference payload exceeds pool limit";return;}
    Time base=p.base+p.check*s.checks;
    Time highIRQ=base;
    std::vector<Markers> marks(p.cycle);
    // Each operation contributes to a write marker, a read marker, or both.
    // Unassigned decisions use independent minima, a lower bound even if
    // the best write and read prices come from incompatible choices.
    struct Delta {int phase; Time w,r,loW,loR,irq,bytes;bool publish;};
    std::vector<std::array<std::vector<Delta>,2>> deltas(n);
    for (int k=0;k<p.cycle;++k) {
      auto &m=marks[k]; auto &phase=s.phases[k];
      bool wCovered=false,rCovered=false;
      auto apply=[&](int i,int dir) {
        auto &c=channels[i];
        if (p.model==2 && p.measured(c.size,dir)) (dir?rCovered:wCovered)=true;
        auto cp=p.price(c.size,false,dir), ref=p.price(c.size,true,dir);
        Time low=(p.arm==Budget && c.writer>=0) ? std::min(cp.second,ref.second)
                                                : (refs[i]?ref.second:cp.second);
        m.r+=low;
        if (!dir) m.w+=low;
        m.irq+=p.action;
        if (p.arm==Budget && c.writer>=0) {
          for (int b:{0,1}) {
            auto price=b?ref:cp;
            Time excess=price.second-low;
            deltas[i][b].push_back({k,dir?0:excess,excess,dir?0:price.first,price.first,
                                     b?0:p.copyCost(c.size),b?0:c.size,dir==0});
          }
        } else if (p.rt.enabled && refs[i]) {
          m.readRisk.ref+=p.rt.refDelta;
          if(!dir) m.writeRisk.ref+=p.rt.refDelta;
        } else if (!refs[i]) {
          m.irq+=p.copyCost(c.size);
          m.volume+=c.size;
        }
      };
      for (int i:phase.pub) apply(i,0);
      for (int i:phase.cap) apply(i,1);
      Time start=p.model==2 ? p.entry[k].second : p.base+p.reserve;
      if (p.model==2) m.loW=m.loR=p.entry[k].first;
      Time checks=wCovered?0:p.check*s.writes;
      m.w+=start+checks;
      m.r+=start+checks+(rCovered?0:p.check*(s.checks-s.writes));
      m.irq+=base;
      highIRQ=std::max(highIRQ,m.irq);
      if (p.arm!=ThreadCopy && m.volume>65536) {why="hard IRQ copy limit";return;}
    }
    if (p.arm==Budget && highIRQ>p.limit) {
      why="even the all-reference plan requires "+std::to_string(highIRQ)+" ns"; return;
    }
    auto peaks=[&]() {
      Time w=0,r=0;
      for (auto &m:marks) {w=std::max(w,m.w); r=std::max(r,m.r);}
      return Range{w,r};
    };
    auto bounds=peaks();
    auto spread=[&](bool read) {
      Time worst=0;
      if (p.model!=2) return worst;
      for (int j=0;j<int(p.tasks.size());++j) {
        if (read && std::none_of(s.rules.begin(),s.rules.end(),[&](auto &r){return r.reader==j;})) continue;
        Task t=p.tasks[j];
        Time hi=0,lo=INT64_MAX;
        for (int k=(t.phase+(read?0:t.let))%t.period;k<p.cycle;k+=t.period) {
          auto &m=marks[k];
          lo=std::min(lo,read?m.loR:m.loW);
          hi=std::max(hi,read?m.r:m.w);
        }
        worst=std::max(worst,hi-lo);
      }
      return worst;
    };
    auto change=[&](int i,bool ref,int sign) {
      bool valid=true;
      for (auto &d:deltas[i][ref]) {
        auto &m=marks[d.phase];
        m.w+=sign*d.w; m.r+=sign*d.r; m.loW+=sign*d.loW; m.loR+=sign*d.loR;
        m.irq+=sign*d.irq; m.volume+=sign*d.bytes;
        if(p.rt.enabled) {
          auto apply=[&](Exposure &e) {
            if(ref) e.ref+=sign*p.rt.refDelta;
            else e.copy+=sign*((d.bytes+15)/16)*p.rt.copyDelta;
          };
          apply(m.readRisk);
          if(d.publish) apply(m.writeRisk);
        }
        valid &= m.irq<=p.limit && m.volume<=65536;
      }
      return valid;
    };
    bool accepted=false;
    Time left=p.workLimit;
    std::function<void(unsigned,int)> search=[&](unsigned depth,int copied) {
      auto [w,r]=peaks();
      if (p.arm==Budget && (w>p.writeLimit || r>p.readLimit)) return;
      if (p.arm==ThreadCopy) w=r=0;
      Time objective=p.arm==Budget ? std::max(w*p.readLimit,r*p.writeLimit) : std::max(w,r);
      // Unassigned costs are componentwise lower bounds. Taking max over
      // phases then min over admitted lead times preserves the lower bound.
      auto placement=place(marks,depth==variables.size());
      if(placement.peak==INT64_MAX) {
        why="no lead satisfies calibration, robust IRQ, CPU and response-time constraints";
        return;
      }
      int maxCopies=copied+int(variables.size()-depth);
      if (constrained && depth<variables.size() && placement.peak>std::min(robustLimit,phaseLimit)) return;
      if (!constrained && accepted && found && Rank{placement.peak,objective,0,0,w+r,0,-maxCopies,minimum,n,s.captures}>=best) return;
      if (depth==variables.size()) {
        auto a=allocate(p,channels,s,refs);
        complete &= a.exact;
        if (minimum+a.extra>p.pool) {why="snapshot payload exceeds pool limit"; return;}
        accepted=true;
        Time sw=spread(false), sr=spread(true);
        // Entry peaks can migrate between phases. If the observed envelope
        // ties, minimize the maximum exchange time under arbitrary alignment
        // of that delay before preferring a copy. The two extrema are not
        // reported as a single observation.
        Time residual=0;
        if (p.model==2)
          for (int k=0;k<p.cycle;++k)
            residual=std::max(residual,marks[k].r-p.entry[k].second);
        Rank score{placement.peak,objective,p.rt.joint?placement.total:placement.lead,std::max(sw,sr),w+r,residual,
                   -copied,minimum+a.extra,n,s.captures};
        if (found && (constrained && placement.resources!=selected ? placement.resources>selected : score>=best)) return;
        found=true; best=score;
        selected=placement.resources;
        selectedNominal=std::max(placement.read,placement.write);
        if(p.rt.localSlack>=0) chosenCosts=placement.costs;
        if(p.rt.step) bestMarks=marks;
        json::Array choices;
        IDs forced;
        for (int i=0;i<n;++i) {
          choices.push_back(bool(refs[i]));
          if (eager[i]) forced.push_back(i);
        }
        result=json::Object{
          {"partition",groups(layout)},{"eager",ids(forced)},{"refs",std::move(choices)},
          {"exchange",lower(p,channels,s,layout)},{"groups",groups(a.shared)},{"allocation_exact",a.exact},
          {"payload_bytes",minimum+a.extra},{"estimated_write_ns",w},{"estimated_read_ns",r},
          {"peak_lower_bound_ns",bounds.second},{"write_lower_bound_ns",bounds.first},
          {"write_spread_ns",sw},{"read_spread_ns",sr},{"direct_copy_channels",copied},
          {"write_margin_ns",p.writeLimit-w},{"read_margin_ns",p.readLimit-r},
          {"checks",s.checks}};
        if (p.model==2) result["max_exchange_ns"]=residual;
        if (phaseModel()) {
          result["guard_choice"]=json::Object{{"lead_ns",placement.lead},{"budget_ns",p.guardCap},
              {"candidates",int(p.guards.size())},{"training_peak_ns",placement.measured},
              {"critical_phase",placement.criticalPhase},{"predicted_write_ns",placement.write},
              {"predicted_read_ns",placement.read}};
          if(p.rt.joint) {
            auto &g=*result.getObject("guard_choice");
            json::Array v;
            for(auto x:placement.leads) v.push_back(x);
            g["phase_lead_ns"]=std::move(v);
            g["sum_lead_ns"]=placement.total;
            g["scheduled_waits"]=int(std::count_if(placement.leads.begin(),placement.leads.end(),
                                                   [](Time x){return x>0;}));
            g["lead_semantics"]="maximum_over_cycle";
            g["uniform"]=std::all_of(placement.leads.begin(),placement.leads.end(),
                                     [&](Time x){return x==placement.lead;});
            g["validation"]="requires_independent_replay";
          }
          if(p.rt.enabled) {
            const auto &rt=placement.rt;
            json::Array peers;
            for(unsigned i=0;i<rt.peers.size();++i) {
              const auto &task=p.rt.peers[i];
              json::Object info{{"priority",task.priority},{"response_ns",rt.peers[i]},
                {"deadline_ns",task.deadline},{"slack_ns",task.deadline-rt.peers[i]}};
              if(task.guardCap>=0) {
                info["guard_limit_ns"]=task.guardCap;
                info["guard_demand_ns"]=rt.guardDemand[i];
              }
              peers.push_back(std::move(info));
            }
            result["rt_analysis"]=json::Object{{"robust_read_ns",placement.robustRead},
              {"robust_write_ns",placement.robustWrite},{"robust_irq_ns",rt.irq},
              {"worker_response_ns",rt.worker},{"worker_limit_ns",rt.workerLimit},
              {"worker_slack_ns",rt.workerLimit-rt.worker},{"head_cost_ns",rt.head},
              {"peers",std::move(peers)}};
            if(p.rt.joint) {
              auto &a=*result.getObject("rt_analysis");
              json::Array bounds;
              for(auto x:rt.finishes) bounds.push_back(x);
              a["worker_by_phase_ns"]=std::move(bounds);
              a["worker_slack_ns"]=rt.minSlack;
              a["worker_min_slack_phase"]=rt.slackPhase;
              a["worker_limit_ns"]=p.batch-placement.leads[(rt.workerPhase+1)%p.cycle];
            }
            if(p.rt.step) (*result.getObject("rt_analysis"))["worker_critical_phase"]=rt.workerPhase;
            if(p.rt.ablateRTA) {
              auto &info=*result.getObject("rt_analysis");
              for(auto key:{"worker_response_ns","worker_limit_ns","worker_slack_ns","peers"})
                info.erase(key);
              info["rta_disabled_for_ablation"]=true;
            }
          }
        }
        return;
      }
      int i=variables[depth];
      for (bool ref:{true,false}) {
        left-=1+Time(deltas[i][ref].size());
        if (phaseModel()) left-=Time(p.guards.size())*p.cycle;
        if (left<0) {complete=false;return;}
        refs[i]=ref;
        if (change(i,ref,1)) search(depth+1,copied+!ref);
        change(i,ref,-1);
        refs[i]=true;
      }
    };
    if (!variables.empty()) {
      for (int i:variables) change(i,true,1);
      search(variables.size(),0);
      for (int i:variables) change(i,true,-1);
    }
    search(0,0);
    workUnits+=p.workLimit-std::max<Time>(left,0);
    if (accepted) ++feasible;
    else if (why.empty()) why="no channel assignment meets both estimated read/write windows and resource limits";
  }

  json::Object run() {
    if(p.rt.robustSlack<0) return runSingle();
    Solver anchor(p);
    auto original=anchor.runSingle();
    if(!anchor.found) return original;
    if(!anchor.complete) return json::Object{{"search_complete",false},
      {"error",anchor.rtaExhausted?"incomplete minimax reference search: response analysis budget exhausted":
                                  "incomplete minimax reference search"}};
    constrained=true;
    referenceCosts=std::move(anchor.chosenCosts);
    // A repeated loss at a shorter lead excludes that lead and smaller
    // ones conservatively. This never admits an uncalibrated lead.
    if(!p.rt.wakeTrials.empty()) {
      excludedThrough.assign(p.cycle,-1);
      struct Evidence {Time peak=0,omitted=0; int pairs=0,worse=0;};
      std::map<std::tuple<int,int,Time>,Evidence> groups;
      for(auto [phase,dir,round,guarded,omitted,lead]:p.rt.wakeTrials) {
        if(!(dir?readAt:writeAt)[phase])
          return json::Object{{"error","feedback on phase without a logical event"}};
        auto &e=groups[{int(phase),int(dir),lead}];
        ++e.pairs;
        e.worse+=omitted>guarded+p.rt.localSlack;
        e.peak=std::max(e.peak,guarded);
        e.omitted=std::max(e.omitted,omitted);
      }
      for(auto &[key,e]:groups) {
        auto [phase,dir,lead]=key;
        if(e.pairs>=2 && 2*e.worse>e.pairs && e.omitted>e.peak+p.rt.localSlack)
          excludedThrough[phase]=std::max(excludedThrough[phase],lead);
      }
    }
    robustLimit=std::get<0>(anchor.best)+p.rt.robustSlack;
    phaseLimit=anchor.selectedNominal+p.rt.phaseSlack;
    auto answer=runSingle();
    if(!found) return answer;
    if(!complete) return json::Object{{"search_complete",false},
      {"error",rtaExhausted?"incomplete resource search: response analysis budget exhausted":
                           "incomplete resource search"}};
    auto &a=*answer.getObject("rt_analysis");
    auto certificate=[](const Solver &s) {
      return json::Object{{"robust_peak_ns",std::get<0>(s.best)},{"phase_peak_ns",s.selectedNominal},
        {"max_guard_deadline_ppm",std::get<0>(s.selected)},{"reserved_per_cycle_ns",std::get<1>(s.selected)},
        {"max_response_deadline_ppm",std::get<2>(s.selected)},{"work_units",s.workUnits}};
    };
    a["multi_objective"]=json::Object{{"method","epsilon_constraint"},
      {"robust_limit_ns",robustLimit},{"phase_limit_ns",phaseLimit},
      {"reference",certificate(anchor)},{"selected",certificate(*this)}};
    if(p.rt.localSlack>=0) {
      json::Array phases;
      Time loss=0;
      for(int i=0;i<p.cycle;++i) {
        auto [r0,w0]=referenceCosts[i];
        auto [r1,w1]=chosenCosts[i];
        loss=std::max({loss,r1-r0,w1-w0});
        phases.push_back(json::Object{{"phase",i},{"reference_read_ns",r0},{"reference_write_ns",w0},
                                      {"read_ns",r1},{"write_ns",w1}});
      }
      auto &m=*a.getObject("multi_objective");
      m["local_slack_ns"]=p.rt.localSlack;
      m["max_local_loss_ns"]=loss;
      m["phase_costs"]=std::move(phases);
      if(!excludedThrough.empty()) {
        json::Array kept,cutoffs;
        for(int i=0;i<p.cycle;++i) {
          if(excludedThrough[i]>=0) kept.push_back(i);
          cutoffs.push_back(excludedThrough[i]);
        }
        m["excluded_through_ns"]=std::move(cutoffs);
        m["protected_phases"]=std::move(kept);
      }
    }
    return answer;
  }

  json::Object runSingle() {
    if(p.rt.joint) {
      // A positive residual cannot invalidate this lower bound. Report the
      // actual conflict instead of losing it in layout search diagnostics.
      for(const auto &t:p.rt.peers) if(t.floor>t.deadline)
        return json::Object{{"error","observed response "+std::to_string(t.floor)+
          " ns exceeds deadline "+std::to_string(t.deadline)+" ns at priority "+std::to_string(t.priority)}};
      if(p.rt.workerFloor>p.batch)
        return json::Object{{"error","observed worker response exceeds batch period"}};
    }
    int n=p.labels.size();
    int cap=std::min(p.candidateLimit,std::max(3,12000000/(p.cycle*n)));
    std::vector<Groups> layouts;
    Groups original;
    for (int i=0;i<n;++i) original.push_back({i});
    layouts.push_back(original);
    if (p.pack) {
      Groups blocks;
      IDs sizes;
      std::function<void(int,int)> visit=[&](int i,int first) {
        if (int(layouts.size())>cap) return;
        if (i==n) {
          if (blocks!=original) layouts.push_back(blocks);
          return;
        }
        auto &c=p.labels[i];
        bool barrier=!c.reusable || c.writer<0;
        if (!barrier) {
          for (int b=first;b<int(blocks.size());++b) {
            auto &prev=p.labels[blocks[b][0]];
            if (prev.writer!=c.writer || prev.readers!=c.readers || sizes[b]+c.size>16384) continue;
            sizes[b]+=c.size; blocks[b].push_back(i);
            visit(i+1,first);
            blocks[b].pop_back(); sizes[b]-=c.size;
          }
        }
        sizes.push_back(c.size); blocks.push_back({i});
        visit(i+1,barrier?int(blocks.size()):first);
        blocks.pop_back(); sizes.pop_back();
      };
      visit(0,0);
    }
    // Round robin across layouts, testing lazy refresh first. A bounded
    // search always reports truncation, including incomplete graph coloring.
    for (int round=0;;++round) {
      bool any=false;
      for (auto &layout:layouts) {
        std::vector<Channel> channels;
        IDs optional;
        for (auto &block:layout) {
          Channel c=p.labels[block.front()];
          c.size=0;
          for (int i:block) c.size+=p.labels[i].size;
          if (p.arm==Budget && c.reusable && c.writer>=0) {
            auto t=p.tasks[c.writer];
            for (int j:c.readers) {
              Task r=p.tasks[j];
              if (t.period>r.period && (t.period%r.period || (t.phase+t.let)%r.period!=r.phase)) {
                optional.push_back(channels.size()); break;
              }
            }
          }
          channels.push_back(c);
        }
        if (optional.size()<31 && unsigned(round)>=(1U<<optional.size())) continue;
        if (tried>=cap) {complete=false;break;}
        Mask eager(channels.size(),false);
        for (int k=0;k<int(optional.size());++k)
          eager[optional[k]]=round==1 || (round>1 && k<31 && ((round-1)>>k & 1));
        evaluate(layout,channels,eager);
        any=true;
      }
      if (!any || tried>cap) break;
    }
    if(rtaExhausted) why="response analysis budget exhausted";
    if (!found) result["error"]=(complete?"":"search incomplete: ")+why;
    if (found && p.guardCap) {
      // Protect all phases against migration of the worst observed delay.
      // Feedback measures due -> exchange start, not isolated IRQ latency.
      Time envelope=0;
      for (auto &r:p.entry) envelope=std::max(envelope,r.second);
      Time lead=envelope?std::min(envelope,p.guardCap):p.guardCap;
      if (phaseModel()) {
        lead=*result.getObject("guard_choice")->getInteger("lead_ns");
        if (control().attempts) {
          auto &choice=*result.getObject("guard_choice");
          json::Array rejected, scores;
          for (const auto &s:p.guards) {
            if (!s.reliable(p.maxUncoveredPPM)) rejected.push_back(s.lead);
            if (s.lead && p.maxUncoveredPPM>=0)
              scores.push_back(json::Object{{"lead_ns",s.lead},{"uncovered",s.uncovered},
                  {"wilson_upper_ppm",s.upperPPM()},{"eligible",p.rt.joint?eligible(s):allowed(s,control())}});
            if (s.lead==lead && !p.rt.joint) choice["uncovered"]=s.uncovered;
          }
          choice["opportunities"]=control().attempts;
          if (p.maxUncoveredPPM>=0) {
            choice["screen"]="wilson_one_sided_95";
            choice["max_uncovered_ppm"]=p.maxUncoveredPPM;
            choice["coverage_by_lead"]=std::move(scores);
          } else choice["max_uncovered_per_thousand"]=1;
          choice["rejected_for_coverage_ns"]=std::move(rejected);
        }
        for (auto &s:p.guards) if (s.lead==lead)
          envelope=*std::max_element(s.start.begin(),s.start.end());
      } else if (!p.guards.empty()) {
        // All observations use the selected exchange program and identical
        // kernel module. Budget bounds reserved wall time, not measured CPU.
        const auto &base=control();
        auto winner=base;
        for (const auto &s:p.guards) {
          if (!s.lead || !allowed(s,base)) continue;
          auto peak=std::max(s.read,s.write);
          if (peak>=std::max(base.read,base.write)) continue;
          if (std::make_tuple(peak,s.entry,s.lead) <
              std::make_tuple(std::max(winner.read,winner.write),winner.entry,winner.lead))
            winner=s;
        }
        lead=winner.lead;
        result["guard_choice"]=json::Object{{"lead_ns",lead},{"budget_ns",p.guardCap},
            {"candidates",int(p.guards.size())},{"training_peak_ns",std::max(winner.read,winner.write)}};
      }
      if (lead) result["entry_guard"]=json::Object{{"budget_ns",p.guardCap},{"lead_ns",lead},
          {"observed_start_max_ns",envelope},{"clock","CLOCK_MONOTONIC"},
          {"first_guarded_boundary",1},{"context","worker"}};
      if(lead && p.rt.joint) {
        json::Array v;
        Time startMax=0;
        const auto &table=*result.getObject("guard_choice")->getArray("phase_lead_ns");
        for(int k=0;k<p.cycle;++k) {
          Time x=*table[k].getAsInteger();
          v.push_back(x);
          for(const auto &s:p.guards) if(s.lead==x) startMax=std::max(startMax,s.start[k]);
        }
        auto &g=*result.getObject("entry_guard");
        g["phase_lead_ns"]=std::move(v);
        g["uniform"]=*result.getObject("guard_choice")->getBoolean("uniform");
        g["observed_start_max_ns"]=startMax;
      }
    }
    if(found && p.rt.enabled) {
      auto &rt=*result.getObject("rt_analysis");
      if(p.rt.step) propose(rt,*result.getObject("guard_choice")->getInteger("lead_ns"));
      if(rtaExhausted) rt["response_search_complete"]=false;
      rt["rejected_evaluations"]=json::Object{{"cpu",rejectedCPU},{"rta",rejectedRTA},
        {"irq",rejectedIRQ},{"entry_or_failure",rejectedEntry}};
      if(p.rt.guardLimits)
        (*rt.getObject("rejected_evaluations"))["guard_interference"]=rejectedGuard;
    }
    result["search_complete"]=complete;
    result["evaluated"]=tried;
    result["work_units"]=workUnits;
    result["feasible"]=feasible;
    if (!why.empty()) result["rejection_example"]=why;
    return std::move(result);
  }
};

struct LETJointPass : PassInfoMixin<LETJointPass> {
  PreservedAnalyses run(Module &m,ModuleAnalysisManager &) {
    auto *graph=m.getNamedGlobal("__kf_let_graph");
    if (!graph) return PreservedAnalyses::all();
    auto *data=graph->hasInitializer()?dyn_cast<ConstantDataSequential>(graph->getInitializer()):nullptr;
    Input p{};
    if (!data || !data->getElementType()->isIntegerTy(64) || !Decoder{*data}.parse(p)
        || !graph->use_empty() || m.getNamedValue("__kf_let_solution")) {
      m.getContext().emitError("invalid K-Fusion LET graph");
      return PreservedAnalyses::all();
    }
    auto output=Solver(p).run();
    std::string text;
    raw_string_ostream stream(text);
    stream<<json::Value(std::move(output));
    stream.flush();
    auto *value=ConstantDataArray::getString(m.getContext(),text,false);
    new GlobalVariable(m,value->getType(),true,GlobalValue::PrivateLinkage,value,"__kf_let_solution");
    graph->eraseFromParent();
    return PreservedAnalyses::none();
  }
};
} // namespace

extern "C" LLVM_ATTRIBUTE_WEAK PassPluginLibraryInfo llvmGetPassPluginInfo() {
  return {LLVM_PLUGIN_API_VERSION,"KFusionLETJointPass",LLVM_VERSION_STRING,
    [](PassBuilder &pb) {
      pb.registerPipelineParsingCallback([](StringRef name,ModulePassManager &pm,
                                              ArrayRef<PassBuilder::PipelineElement>) {
        if (name!="kf-let-joint") return false;
        pm.addPass(LETJointPass());
        return true;
      });
    }};
}
