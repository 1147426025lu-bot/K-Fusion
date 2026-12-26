import tempfile
import unittest
from pathlib import Path

from scripts.let_feedback import _hashes, _observe, build_feedback


class FeedbackTests(unittest.TestCase):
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
