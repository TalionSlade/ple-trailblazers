"""Dataset preparation and integrity check for the V2.1 evaluation (no V2 is ever run here).

    PYTHONPATH=src python -m evaluation.dataset_check init   [eval_data]            # create the 5 + 3 empty annotation slots
    PYTHONPATH=src python -m evaluation.dataset_check seal   <task_dir>             # record SHA-256s in annotation.json
    PYTHONPATH=src python -m evaluation.dataset_check import <task_dir> --artifacts DIR --task-id ID [--workdir /app]
    PYTHONPATH=src python -m evaluation.dataset_check check  [eval_data]            # exit 0 only if all 8 tasks are complete

`seal` and `import` touch only the task's own files. `import` copies a task's
deliverables (`files/`) and nothing else from an `artifacts/` folder, so trial
logs, which may hold verification lines, are never read. This module imports
`v2_eval.load_task` for the hash and attestation checks, never the V2 modules'
logic, and never produces a prediction.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from typing import Any

from ple import paths
from ple.verification.v2 import requirements as rq
from evaluation import v2_eval as ve

EXPECTED = {"calibration": 5, "heldout": 3}
SLOT_PREFIX = {"calibration": "cal", "heldout": "held"}
ALLOWED_TOP = {"annotation.json", "instruction.txt", "deliverables", "inputs", "final_message.txt", "README.md", "annotation.template.json"}
PLACEHOLDER = re.compile(r"<[^>]*>")
GUIDE = "docs/evaluation/verification-v2-annotation-guide.md"


def init(root: str) -> list[str]:
  """Creates the empty slots. Never overwrites an existing file. Returns the folders made."""
  with open(os.path.join(paths.REPO_ROOT, "docs", "evaluation", "v2-annotation-template.json"), encoding="utf-8") as f:
    template = f.read()
  made = []
  for split, n in EXPECTED.items():
    for i in range(1, n + 1):
      d = os.path.join(root, split, f"{SLOT_PREFIX[split]}-{i:02d}")
      os.makedirs(d, exist_ok=True)
      made.append(d)
      for name, body in (("annotation.template.json", template), ("README.md", _slot_readme(split))):
        path = os.path.join(d, name)
        if not os.path.exists(path):
          with open(path, "w", encoding="utf-8") as f:
            f.write(body)
  top = os.path.join(root, "README.md")
  if not os.path.exists(top):
    with open(top, "w", encoding="utf-8") as f:
      f.write(
          "# eval_data (never commit: it holds task content)\n\n"
          f"Follow {GUIDE}. Do not open runs/, eval_out/, trial logs or any V1/V2 output while annotating.\n")
  return made


def _slot_readme(split: str) -> str:
  held = "\nHELD-OUT slot: annotate it, but do not evaluate it until calibration is frozen.\n" if split == "heldout" else ""
  return (
      f"# {split} slot\n{held}\n"
      f"Read {GUIDE} first. Put here: `instruction.txt` (verbatim), `deliverables/` (the agent's files),\n"
      "optional `inputs/` and `final_message.txt`. Copy `annotation.template.json` to `annotation.json`, fill it in,\n"
      "run `PYTHONPATH=src python -m evaluation.dataset_check seal <this folder>`, then set `annotation_finalized` to true.\n"
      "Do NOT open V1/V2 output, trial logs, eval reports, graders, reference files or tests/.\n")


def _walk(root: str) -> list[str]:
  out = []
  for base, _, files in os.walk(root):
    for name in files:
      out.append(os.path.relpath(os.path.join(base, name), root).replace(os.sep, "/"))
  return sorted(out)


def seal(task_dir: str) -> dict[str, Any]:
  """Writes `instruction_sha256` and `deliverables` hashes into annotation.json.

  Only the hashes change. The human attestation, labels and `annotation_finalized`
  are never touched.
  """
  ann_path = os.path.join(task_dir, "annotation.json")
  with open(ann_path, encoding="utf-8") as f:
    ann = json.load(f)
  with open(os.path.join(task_dir, "instruction.txt"), "rb") as f:
    ann["instruction_sha256"] = ve.sha256(f.read())
  hashes = {}
  droot = os.path.join(task_dir, "deliverables")
  for rel in _walk(droot):
    full = os.path.join(droot, rel)
    if os.path.islink(full):
      raise ve.DatasetError(f"{rel}: symlinks are not allowed in deliverables")
    with open(full, "rb") as f:
      hashes[rel] = ve.sha256(f.read())
  ann["deliverables"] = hashes
  with open(ann_path, "w", encoding="utf-8") as f:
    json.dump(ann, f, indent=2)
  return {"instruction_sha256": ann["instruction_sha256"], "deliverables": len(hashes)}


def import_deliverables(task_dir: str, artifacts: str, task_id: str, workdir: str = "/app") -> list[str]:
  """Copies `<artifacts>/<task_id>/files/**` (and `final_message.md`) into the task folder.

  Reads nothing else from the artifacts folder. Symlinks are refused. Files are
  copied byte for byte, then hashed by `seal`.
  """
  src_root = os.path.join(artifacts, task_id, "files")
  if not os.path.isdir(src_root):
    raise ve.DatasetError(f"no files/ folder for {task_id}")
  dst_root = os.path.join(task_dir, "deliverables")
  copied = []
  prefix = workdir.strip("/")
  for rel in _walk(src_root):
    src = os.path.join(src_root, rel)
    if os.path.islink(src):
      raise ve.DatasetError(f"{rel}: symlink refused")
    inner = rel[len(prefix) + 1:] if prefix and rel.startswith(prefix + "/") else rel
    if inner.startswith("../") or "/../" in inner:
      raise ve.DatasetError(f"{rel}: unsafe path")
    dst = os.path.join(dst_root, inner)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    copied.append(inner)
  fm = os.path.join(artifacts, task_id, "final_message.md")
  if os.path.isfile(fm) and not os.path.islink(fm):
    shutil.copyfile(fm, os.path.join(task_dir, "final_message.txt"))
  return copied


def check_task(task_dir: str, folder_split: str | None) -> list[str]:
  """Problems with one task folder; `[]` means complete. Never runs V2."""
  name = os.path.basename(task_dir)
  pend = f"{name}: "
  if not os.path.isfile(os.path.join(task_dir, "annotation.json")):
    return [pend + "pending: no annotation.json yet"]
  problems: list[str] = []
  for entry in sorted(os.listdir(task_dir)):  # nothing that could carry V1/V2 output
    if entry not in ALLOWED_TOP:
      problems.append(pend + f"unexpected file '{entry}' (possible evaluation output or log)")
  try:
    ann = ve.load_task(task_dir)  # attestation, hashes, schema, ids
  except ve.DatasetError as exc:
    return problems + [str(exc)]
  if folder_split and ann["split"] != folder_split:
    problems.append(pend + f"split '{ann['split']}' does not match its folder '{folder_split}'")
  if ann["split"] not in ("calibration", "heldout"):
    problems.append(pend + "split must be calibration or heldout")
  if ann.get("annotation_finalized") is not True:
    problems.append(pend + "annotation_finalized is not true")
  if not str(ann.get("source_task_id") or "").strip():
    problems.append(pend + "source_task_id missing")
  ind = ann["independence"]
  for key in ("annotator", "date"):
    if not str(ind.get(key) or "").strip():
      problems.append(pend + f"independence.{key} missing")
  if PLACEHOLDER.search(json.dumps({k: v for k, v in ann.items() if not k.startswith("_")})):
    problems.append(pend + "template placeholders (<...>) remain")
  if not ann["_instruction"].strip():
    problems.append(pend + "instruction.txt is empty")
  droot = os.path.join(task_dir, "deliverables")
  on_disk = _walk(droot) if os.path.isdir(droot) else []
  if not on_disk:
    problems.append(pend + "no deliverables")
  for rel in set(on_disk) - set(ann.get("deliverables") or {}):
    problems.append(pend + f"deliverable '{rel}' has no recorded hash")
  for rel in on_disk:
    if os.path.islink(os.path.join(droot, rel)):
      problems.append(pend + f"deliverable '{rel}' is a symlink")
  for r in ann["requirements"]:
    rid = r["id"]
    if r.get("category") not in rq.CATEGORIES:
      problems.append(pend + f"{rid}: category must be one of the V2 categories")
    if r.get("designation") not in rq.DESIGNATIONS:
      problems.append(pend + f"{rid}: designation must be mandatory or conditional")
    if r.get("polarity", "required") not in rq.POLARITIES:
      problems.append(pend + f"{rid}: bad polarity")
    if r["status"] == "satisfied" and not r.get("evidence"):
      problems.append(pend + f"{rid}: satisfied needs at least one evidence reference")
    for e in r.get("evidence") or []:
      if e.get("path") and e["path"] not in on_disk:
        problems.append(pend + f"{rid}: evidence path '{e['path']}' is not a deliverable")
  return problems


def check_dataset(root: str, expected: dict[str, int] | None = None) -> list[str]:
  """All problems for the dataset; `[]` only if the expected tasks are all complete."""
  expected = expected or EXPECTED
  if not os.path.isdir(root):
    return [f"{root}: dataset folder does not exist (run: PYTHONPATH=src python -m evaluation.dataset_check init)"]
  problems: list[str] = []
  dirs = ve.find_task_dirs(root)
  counts = {s: sum(1 for _, sp in dirs if sp == s) for s in expected}
  for split, n in expected.items():
    if counts.get(split, 0) != n:
      problems.append(f"{split}: expected {n} task folders, found {counts.get(split, 0)}")
  if any(sp is None for _, sp in dirs):
    problems.append("flat layout: tasks must live under calibration/ and heldout/")
  seen: dict[str, str] = {}
  for path, sp in dirs:
    problems += check_task(path, sp)
    try:
      with open(os.path.join(path, "annotation.json"), encoding="utf-8") as f:
        sid = str(json.load(f).get("source_task_id") or "").strip()
    except (OSError, ValueError):
      continue
    if sid and sid in seen:
      problems.append(f"{os.path.basename(path)}: source_task_id '{sid}' also used by {seen[sid]} (a task may be in one split only)")
    elif sid:
      seen[sid] = os.path.basename(path)
  return problems


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
  sub = ap.add_subparsers(dest="cmd", required=True)
  for name in ("init", "check"):
    sp = sub.add_parser(name)
    sp.add_argument("root", nargs="?", default="eval_data")
  sp = sub.add_parser("seal")
  sp.add_argument("task_dir")
  sp = sub.add_parser("import")
  sp.add_argument("task_dir")
  sp.add_argument("--artifacts", required=True)
  sp.add_argument("--task-id", required=True)
  sp.add_argument("--workdir", default="/app")
  args = ap.parse_args(argv)
  try:
    if args.cmd == "init":
      print("\n".join(init(args.root)))
    elif args.cmd == "seal":
      print(json.dumps(seal(args.task_dir)))
    elif args.cmd == "import":
      print("\n".join(import_deliverables(args.task_dir, args.artifacts, args.task_id, args.workdir)))
    else:
      problems = check_dataset(args.root)
      for p in problems:
        print(p)
      print(f"{'OK: all 8 tasks complete' if not problems else str(len(problems)) + ' problem(s)'}")
      return 1 if problems else 0
  except (ve.DatasetError, OSError, ValueError) as exc:
    print(f"error: {exc}", file=sys.stderr)
    return 2
  return 0


if __name__ == "__main__":
  sys.exit(main())
