"""Check physical snapshot interference in the native pass."""
from itertools import combinations
from math import gcd
import unittest

from .versioned_let import Budget, compile_plan


def solve(releases, protected=()):
    # Every release samples a distinct channel from a faster producer.
    tasks = [dict(name="W", period_us=1000, let_us=1000)]
    channels, sinks = [], []
    for i,(p,a) in enumerate(releases):
        name = f"R{i}"
        tasks.append(dict(name=name, period_us=p*1000, phase_us=a*1000, let_us=1000))
        channels.append(dict(name=f"x{i}", bytes=16, producer="W", readers=[name], external=i in protected))
        sinks.append(dict(name=f"y{i}", bytes=8, producer=name, readers=[]))
    plan = dict(batch_us=1000, tasks=tasks, channels=channels+sinks)
    result = compile_plan(plan,"irq-copy",Budget(20000),optimize=True)[2]
    return result["snapshot_allocation"]


class SnapshotAllocatorTests(unittest.TestCase):
    def test_exact_search_improves_first_fit(self):
        result = solve([(2,0), (3,0), (6,1), (8,1)])
        self.assertEqual([b["edges"] for b in result["shared_buffers"]], [[0,3],[1,2]])
        self.assertTrue(result["exact"])

    def test_protected_storage_is_private(self):
        result = solve([(4,0),(4,1),(4,2)], protected=(2,))
        self.assertEqual(result["shared_buffers"], [dict(bytes=16, edges=[0,1])])

    def test_bounded_fallback_never_shares_colliding_edges(self):
        releases = [(2,0),(3,0),(6,1),(8,1)]*7
        result = solve(releases)
        groups = [buf["edges"] for buf in result["shared_buffers"]]
        self.assertFalse(result["exact"])
        used = [e for group in groups for e in group]
        self.assertEqual(len(used),len(set(used)))
        for group in groups:
            for i,j in combinations(group,2):
                p,a = releases[i]
                q,b = releases[j]
                self.assertNotEqual((a-b)%gcd(p,q),0)
