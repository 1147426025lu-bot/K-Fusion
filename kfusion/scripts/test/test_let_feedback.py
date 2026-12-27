import tempfile
import unittest
import hashlib
import json
from pathlib import Path

from scripts.let_feedback import _hashes, _observe, build_feedback, _check_policy_comparison


class FeedbackTests(unittest.TestCase):
    def test_same_lead_allowed_only_with_original_calibration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            build = root/"build"/"demo"
            sha = lambda value: hashlib.sha256(value).hexdigest()
            profile = dict(candidates=[{"lead_ns":0},{"lead_ns":80000}],
                           contract_sha256=sha(b'{}'), plan_sha256=sha(b'{}'),
                           jobs_sha256=sha(b'jobs'), module_sha256=sha(b'kernel'))
            content = json.dumps(profile,sort_keys=True,separators=(",",":")).encode()
            (root/"demo.guard.json").write_bytes(content)
            for arm in ("baseline","guard80","auto"):
                b = build/arm
                b.mkdir(parents=True)
                (b/"jobs.c.inc").write_bytes(b"jobs")
                (b/"kf_rosace.ko").write_bytes(b"kernel")
                (b/"plan.json").write_bytes(b"{}")
                (b/"versioned_contract.json").write_bytes(b"{}")
            for lead in (0,80000):
                rows = [dict(arm=a,worker_guard_ns=n) for a,n in
                        [("baseline",0),("guard80",80000),("auto",lead)]]
                choice = dict(profile_sha256=sha(content),lead_ns=lead,same_exchange=True)
                (build/"auto"/"versioned_contract.json").write_text(json.dumps(dict(guard_choice=choice)))
                _check_policy_comparison(root, "demo", rows)
                with self.assertRaises(ValueError):
                    _check_policy_comparison(root, "demo", rows[:-1])
                rows[-1]["worker_guard_ns"] = 32000
                with self.assertRaises(ValueError):
                    _check_policy_comparison(root, "demo", rows)
            rows[-1]["worker_guard_ns"] = 80000
            (root/"demo.guard.json").write_text("{}")
            with self.assertRaises(ValueError):
                _check_policy_comparison(root, "demo", rows)

    def test_splits_are_disjoint_before_reading_any_measurements(self):
        for train, holdout in [([1,2],[2]),([1,1],[3]),([],[1]),([1],[])]:
            with self.assertRaises(ValueError):
                build_feedback(Path("."),"case",train,holdout,{})

    def test_validation_counts_excess_without_retraining(self):
        training, test = {}, {}
        for v in (11,18,17):
            _observe(training,v)
        for v in (18,19,21):
            _observe(test,v,training["max_ns"])
        self.assertEqual(training["max_ns"],18)
        self.assertEqual(test["exceedances"],2)
        self.assertEqual(test["max_excess_ns"],3)

    def test_duplicate_digest_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"build.sha256"
            path.write_text("aa  ./exchange.h\nbb  exchange.h\n")
            with self.assertRaises(ValueError):
                _hashes(path)
