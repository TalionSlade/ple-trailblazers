import unittest

from evaluation import metrics as m


class MetricsTest(unittest.TestCase):

  def test_extraction(self):
    r = m.extraction_pr(["state the design assumptions", "invented thing"], ["state design assumptions", "report deflection"])
    self.assertEqual((r["precision"], r["recall"]), (0.5, 0.5))
    self.assertEqual(m.extraction_pr([], [])["f1"], 0.0)

  def test_status_rates(self):
    r = m.status_metrics([("satisfied", "missing"), ("missing", "missing"), ("missing", "satisfied"),
                          ("satisfied", "satisfied"), ("inconclusive", "satisfied")])
    self.assertEqual(r["false_satisfied_rate"], 0.5)
    self.assertAlmostEqual(r["false_missing_rate"], 1 / 3)
    self.assertEqual(r["inconclusive_rate"], 0.2)
    self.assertEqual(r["decided_accuracy"], 0.5)
    self.assertIsNone(m.status_metrics([])["false_satisfied_rate"])

  def test_evidence_and_cost(self):
    self.assertEqual(m.evidence_accuracy([("page 1", {"page 1"}), ("page 2", {"page 1"}), (None, set())]), 0.5)
    self.assertAlmostEqual(m.cost(1_000_000, 500_000, 3, 15), 10.5)
