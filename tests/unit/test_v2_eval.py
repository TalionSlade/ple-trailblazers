"""Pipeline tests for v2_eval. The fixture is hand-written and proves nothing about V2."""

import asyncio
import json
import os
import tempfile
import unittest

from evaluation import v2_eval as ve
from evaluation import metrics as vm
from tests.unit.test_requirements_v2 import JudgeTest

INSTRUCTION = (
    "Write /app/out/report.md containing sections: Design Basis and Shear Check. "
    "Report the maximum deflection in mm. Do not create /app/out/notes.md.")
REPORT = "# Design Basis\nSimply supported.\n\nMaximum deflection: 12.4 mm\n"


def make_task(root, name="t1", split="fixture", mutate=None, report=REPORT):
  d = os.path.join(root, name)
  os.makedirs(os.path.join(d, "deliverables/out"), exist_ok=True)
  with open(os.path.join(d, "instruction.txt"), "w") as f:
    f.write(INSTRUCTION)
  with open(os.path.join(d, "deliverables/out/report.md"), "w") as f:
    f.write(report)
  ann = {
      "schema_version": 1, "task_id": name, "split": split, "workdir": "/app",
      "instruction_sha256": ve.sha256(INSTRUCTION.encode()),
      "deliverables": {"out/report.md": ve.sha256(report.encode())},
      "independence": {"annotated_by": "human", "v2_output_seen": False, "graders_or_references_used": False},
      "requirements": [
          {"id": "H1", "text": "Deliver the report", "path": "out/report.md", "category": "deliverable",
           "designation": "mandatory", "status": "satisfied", "evidence": [{"path": "out/report.md"}]},
          {"id": "H2", "text": "Design Basis section", "category": "required_content", "designation": "mandatory",
           "status": "satisfied", "evidence": [{"path": "out/report.md", "locator": "line 1"}]},
          {"id": "H3", "text": "Shear Check section", "category": "required_content", "designation": "mandatory",
           "status": "missing"},
          {"id": "H4", "text": "Report the maximum deflection in mm", "category": "engineering_calculation",
           "designation": "mandatory", "status": "satisfied"},
          {"id": "H5", "text": "Do not create notes", "path": "out/notes.md", "category": "deliverable",
           "designation": "mandatory", "polarity": "prohibited", "status": "not_applicable"},
          {"id": "H6", "text": "Provide a mooring plan", "category": "required_content",
           "designation": "mandatory", "status": "missing"},
      ],
  }
  if mutate:
    mutate(ann)
  with open(os.path.join(d, "annotation.json"), "w") as f:
    json.dump(ann, f)
  return d


class DatasetIntegrityTest(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)

  def rejects(self, mutate, text):
    d = make_task(self.tmp.name, mutate=mutate)
    with self.assertRaisesRegex(ve.DatasetError, text):
      ve.load_task(d)

  def test_valid_loads(self):
    self.assertEqual(ve.load_task(make_task(self.tmp.name))["split"], "fixture")

  def test_independence_attestation_enforced(self):
    self.rejects(lambda a: a["independence"].update(v2_output_seen=True), "seen V2")
    self.rejects(lambda a: a["independence"].update(graders_or_references_used=True), "graders")
    self.rejects(lambda a: a["independence"].update(annotated_by="v2"), "human")

  def test_hash_mismatch_rejected(self):
    self.rejects(lambda a: a.update(instruction_sha256="0" * 64), "hash")
    self.rejects(lambda a: a["deliverables"].update({"out/report.md": "0" * 64}), "hash")

  def test_schema_rejected(self):
    self.rejects(lambda a: a.update(split="train"), "split")
    self.rejects(lambda a: a["requirements"][0].update(status="maybe"), "status")
    self.rejects(lambda a: a["requirements"].append(dict(a["requirements"][0])), "unique")
    self.rejects(lambda a: a["deliverables"].update({"../../x": "0" * 64}), "bad path")


class MatchTest(unittest.TestCase):

  def test_one_to_one_and_path_match(self):
    pred = [{"text": "Deliver /app/a.md", "path": "a.md"}, {"text": "state the design assumptions"},
            {"text": "state the design assumptions again"}]
    gold = [{"text": "Deliver a", "path": "out/a.md"}, {"text": "state design assumptions"}]
    got = vm.match_requirements(pred, gold)
    self.assertEqual({(i, j) for i, j, _ in got}, {(0, 0), (1, 1)})

  def test_deliverable_never_matches_by_words(self):
    self.assertEqual(vm.match_requirements([{"text": "report", "path": "x.md"}], [{"text": "report", "path": "y.md"}]), [])


class PipelineTest(unittest.IsolatedAsyncioTestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)

  async def test_end_to_end_metrics_and_outputs(self):
    make_task(self.tmp.name)
    res = await ve.run_dataset(self.tmp.name)
    body = res["splits"]["fixture"]
    a = body["aggregate"]
    self.assertEqual(a["extraction"]["gold"], 6)
    self.assertGreaterEqual(a["extraction"]["matched"], 4)
    task = body["tasks"][0]
    st = {r["gold_id"]: r["pred_status"] for r in task["rows"]}
    self.assertEqual(st["H1"], "satisfied")
    self.assertEqual(st["H2"], "satisfied")
    self.assertEqual(st["H3"], "missing")
    self.assertEqual(st["H5"], "not_applicable")
    self.assertTrue(all(r["pred_status"] != "satisfied" for r in task["rows"] if r["gold_status"] == "missing"))
    out = os.path.join(self.tmp.name, "out")
    paths = ve.write_outputs(res, out)
    self.assertTrue(all(os.path.exists(p) for p in paths))
    with open(paths[2]) as f:
      md = f.read()
    self.assertIn("PIPELINE FIXTURE", md)
    self.assertIn("Extraction", md)
    with open(paths[0]) as f:
      json.load(f)
    with self.assertRaises(ValueError):
      ve.write_outputs(res, os.path.join(self.tmp.name, "artifacts"))
    prov = res["provenance"]
    key = "src/ple/verification/v2/evaluator.py"
    self.assertIn(key, prov["code_sha256_16"])
    self.assertIsNotNone(prov["code_sha256_16"][key])  # the path really resolves to the file
    self.assertEqual(prov["judge"], None)

  async def test_extraction_and_status_metrics_are_separate(self):
    make_task(self.tmp.name)
    task = ve.load_task(os.path.join(self.tmp.name, "t1"))
    run = await ve._run_v2(task, None)  # pylint: disable=protected-access
    r = ve.evaluate_task(task, run, 0.4)
    self.assertIn("unmatched_gold", r["extraction"])
    self.assertIn("missed_by_extraction", r["status"])
    # a gold requirement V2 never extracted is not counted as a status error
    self.assertLessEqual(r["status"]["n"], r["extraction"]["matched"])

  async def test_heldout_needs_flag_and_splits_not_pooled(self):
    make_task(self.tmp.name, "a", "calibration")
    make_task(self.tmp.name, "b", "heldout")
    res = await ve.run_dataset(self.tmp.name)
    self.assertEqual(res["heldout_skipped"], ["b"])
    self.assertEqual(list(res["splits"]), ["calibration"])
    res = await ve.run_dataset(self.tmp.name, allow_heldout=True)
    self.assertEqual(set(res["splits"]), {"calibration", "heldout"})

  async def test_unassessable_excluded_from_status(self):
    make_task(self.tmp.name, mutate=lambda a: a["requirements"][2].update(status="unassessable"))
    res = await ve.run_dataset(self.tmp.name)
    ids = [r["gold_id"] for r in res["splits"]["fixture"]["tasks"][0]["rows"] if r["gold_status"] != "unassessable"]
    self.assertNotIn("H3", ids)

  async def test_judge_experiment_records_cost_changes_and_false_satisfaction(self):
    # the deflection is only mentioned in the body, so the deterministic pass is inconclusive
    make_task(self.tmp.name, report="# Design Basis\nWe discussed the deflection of the beam.\n",
              mutate=lambda a: a["requirements"][3].update(status="missing"))

    def reply(user):
      ids = [r["id"] for r in json.loads(user.split("Requirements:\n", 1)[1])]
      return json.dumps({"results": [
          {"id": i, "status": "satisfied", "evidence_refs": [0], "uncertainty": "low", "note": ""} for i in ids]})

    res = await ve.run_dataset(self.tmp.name, judge=JudgeTest.Fake(reply), price_in=3, price_out=15)
    exp = res["judge_experiment"]
    self.assertGreater(exp["totals"]["calls"], 0)
    self.assertGreater(exp["totals"]["cost_usd"], 0)
    self.assertTrue(exp["per_task"][0]["changes"])
    self.assertGreaterEqual(exp["per_task"][0]["false_satisfied_introduced"], 1)  # the judge was wrong here
    base = res["splits"]["fixture"]["tasks"][0]
    self.assertTrue(all(r["pred_source"] == "deterministic" for r in base["rows"]))  # judge off by default
    self.assertEqual(res["provenance"]["judge"]["model"], "fake-judge")

  def test_cli_rejects_judge_without_credentials(self):
    for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "MODEL_NAME"):
      os.environ.pop(k, None)
    self.assertEqual(ve.main([self.tmp.name, "--judge"]), 2)


if __name__ == "__main__":
  unittest.main()
