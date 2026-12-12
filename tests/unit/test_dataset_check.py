"""Tests for dataset preparation and the integrity check. Fixtures are test scaffolding, not data."""

import json
import os
import tempfile
import unittest
from unittest import mock

from evaluation import dataset_check as dc
from evaluation import v2_eval as ve


def build(root, split, slot, sid, mutate=None, finalize=True):
  d = os.path.join(root, split, slot)
  os.makedirs(os.path.join(d, "deliverables/out"), exist_ok=True)
  with open(os.path.join(d, "instruction.txt"), "w") as f:
    f.write("Write /app/out/r.md with a Design Basis section.")
  with open(os.path.join(d, "deliverables/out/r.md"), "w") as f:
    f.write("# Design Basis\n")
  ann = {
      "schema_version": 1, "task_id": slot, "source_task_id": sid, "split": split, "workdir": "/app",
      "annotation_finalized": finalize, "unsupported_formats": [],
      "independence": {"annotated_by": "human", "v2_output_seen": False,
                       "graders_or_references_used": False, "annotator": "AB", "date": "2026-12-12"},
      "requirements": [
          {"id": "H1", "text": "Deliver r", "path": "out/r.md", "category": "deliverable",
           "designation": "mandatory", "status": "satisfied", "evidence": [{"path": "out/r.md"}]},
          {"id": "H2", "text": "Design Basis section", "category": "required_content",
           "designation": "mandatory", "status": "satisfied", "evidence": [{"path": "out/r.md", "locator": "line 1"}]}],
  }
  if mutate:
    mutate(ann)
  with open(os.path.join(d, "annotation.json"), "w") as f:
    json.dump(ann, f)
  dc.seal(d)
  return d


def build_all(root, mutate_slot=None):
  for split, n in dc.EXPECTED.items():
    for i in range(1, n + 1):
      slot = f"{dc.SLOT_PREFIX[split]}-{i:02d}"
      mutate = mutate_slot[1] if mutate_slot and mutate_slot[0] == slot else None
      build(root, split, slot, f"{split}-task-{i}", mutate)


class DatasetCheckTest(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = self.tmp.name
    self.addCleanup(self.tmp.cleanup)

  def test_init_creates_5_plus_3_and_is_idempotent(self):
    made = dc.init(self.root)
    self.assertEqual(len(made), 8)
    marker = os.path.join(made[0], "README.md")
    with open(marker, "a") as f:
      f.write("mine")
    dc.init(self.root)
    with open(marker) as f:
      self.assertIn("mine", f.read())  # never overwritten

  def test_empty_slots_are_pending_not_complete(self):
    dc.init(self.root)
    problems = dc.check_dataset(self.root)
    self.assertEqual(len([p for p in problems if "pending" in p]), 8)

  def test_all_eight_complete_passes(self):
    build_all(self.root)
    self.assertEqual(dc.check_dataset(self.root), [])

  def failing(self, mutate, text, slot="cal-01"):
    shutil_root = tempfile.TemporaryDirectory()
    self.addCleanup(shutil_root.cleanup)
    build_all(shutil_root.name, (slot, mutate))
    problems = dc.check_dataset(shutil_root.name)
    self.assertTrue(any(text in p for p in problems), problems)

  def test_each_incompleteness_is_caught(self):
    self.failing(lambda a: a.update(annotation_finalized=False), "annotation_finalized")
    self.failing(lambda a: a.update(source_task_id=""), "source_task_id missing")
    self.failing(lambda a: a["independence"].update(annotator=""), "annotator")
    self.failing(lambda a: a["independence"].update(v2_output_seen=True), "seen V2")
    self.failing(lambda a: a["requirements"][1].update(evidence=[]), "evidence")
    self.failing(lambda a: a["requirements"][1].update(category="vibes"), "category")
    self.failing(lambda a: a["requirements"][1].update(designation="maybe"), "designation")
    self.failing(lambda a: a["requirements"][1].update(text="<fill me in>"), "placeholders")
    self.failing(lambda a: a["requirements"][1]["evidence"].append({"path": "nope.md"}), "not a deliverable")

  def test_hash_tampering_detected(self):
    build_all(self.root)
    with open(os.path.join(self.root, "calibration/cal-02/deliverables/out/r.md"), "a") as f:
      f.write("edited after sealing")
    self.assertTrue(any("hash" in p for p in dc.check_dataset(self.root)))
    build_all(self.root)  # rebuilt: fine again
    with open(os.path.join(self.root, "heldout/held-01/instruction.txt"), "a") as f:
      f.write(" edited")
    self.assertTrue(any("hash" in p for p in dc.check_dataset(self.root)))

  def test_unhashed_extra_deliverable_and_stray_outputs_rejected(self):
    build_all(self.root)
    with open(os.path.join(self.root, "calibration/cal-03/deliverables/extra.csv"), "w") as f:
      f.write("a")
    with open(os.path.join(self.root, "calibration/cal-04/report.md"), "w") as f:
      f.write("an evaluation report")
    problems = dc.check_dataset(self.root)
    self.assertTrue(any("no recorded hash" in p for p in problems))
    self.assertTrue(any("unexpected file 'report.md'" in p for p in problems))

  def test_counts_split_folder_and_duplicate_sources(self):
    build_all(self.root)
    self.assertEqual(dc.check_dataset(self.root, {"calibration": 4, "heldout": 3}),
                     ["calibration: expected 4 task folders, found 5"])
    other = tempfile.TemporaryDirectory()
    self.addCleanup(other.cleanup)
    build_all(other.name)
    os.rename(os.path.join(other.name, "heldout/held-01"), os.path.join(other.name, "calibration/cal-06"))
    problems = dc.check_dataset(other.name)
    self.assertTrue(any("does not match its folder" in p for p in problems))
    self.assertTrue(any("expected 5 task folders, found 6" in p for p in problems))
    dup = tempfile.TemporaryDirectory()
    self.addCleanup(dup.cleanup)
    build_all(dup.name, ("held-01", lambda a: a.update(source_task_id="calibration-task-1")))
    self.assertTrue(any("one split only" in p for p in dc.check_dataset(dup.name)))

  def test_check_never_runs_v2(self):
    build_all(self.root)
    with mock.patch.object(ve, "_run_v2", side_effect=AssertionError("V2 must not run")):
      self.assertEqual(dc.check_dataset(self.root), [])

  def load(self, d):
    with open(os.path.join(d, "annotation.json")) as f:
      return json.load(f)

  def test_seal_changes_only_hashes(self):
    d = build(self.root, "calibration", "cal-01", "x", finalize=False)
    before = self.load(d)
    with open(os.path.join(d, "deliverables/out/r.md"), "a") as f:
      f.write("more")
    dc.seal(d)
    after = self.load(d)
    for k in before:
      if k not in ("deliverables",):
        self.assertEqual(before[k], after[k], k)
    self.assertNotEqual(before["deliverables"], after["deliverables"])
    self.assertIs(after["annotation_finalized"], False)

  def test_import_copies_only_files_and_refuses_symlinks(self):
    art = os.path.join(self.root, "artifacts/t1")
    os.makedirs(os.path.join(art, "files/app/out"))
    with open(os.path.join(art, "files/app/out/r.md"), "wb") as f:
      f.write(b"\x00bytes\xff")
    with open(os.path.join(art, "final_message.md"), "w") as f:
      f.write("done")
    with open(os.path.join(art, "trial.log"), "w") as f:
      f.write("verification-v2: SHOULD NEVER BE COPIED")
    dest = os.path.join(self.root, "calibration/cal-01")
    os.makedirs(dest)
    copied = dc.import_deliverables(dest, os.path.join(self.root, "artifacts"), "t1")
    self.assertEqual(copied, ["out/r.md"])
    with open(os.path.join(dest, "deliverables/out/r.md"), "rb") as f:
      self.assertEqual(f.read(), b"\x00bytes\xff")
    self.assertEqual(sorted(os.listdir(dest)), ["deliverables", "final_message.txt"])
    os.symlink("/etc/hosts", os.path.join(art, "files/app/link.txt"))
    with self.assertRaises(ve.DatasetError):
      dc.import_deliverables(dest, os.path.join(self.root, "artifacts"), "t1")

  def test_runner_supports_nested_layout_and_gates_cli(self):
    build_all(self.root)
    dirs = ve.find_task_dirs(self.root)
    self.assertEqual(len(dirs), 8)
    # the CLI refuses an incomplete dataset before running anything
    empty = tempfile.TemporaryDirectory()
    self.addCleanup(empty.cleanup)
    dc.init(empty.name)
    with mock.patch.object(ve, "_run_v2", side_effect=AssertionError("must not run")):
      self.assertEqual(ve.main([empty.name]), 2)


if __name__ == "__main__":
  unittest.main()
