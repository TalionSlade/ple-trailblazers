"""Reproducible offline evaluation of V2 against human annotations (V2.1).

    PYTHONPATH=src python -m evaluation.v2_eval DATASET_DIR [--out eval_out] [--split calibration]
                      [--allow-heldout] [--judge] [--price-in 3 --price-out 15]

`DATASET_DIR/<task>/` holds `annotation.json`, `instruction.txt`, `deliverables/`
(the files the agent produced, at their workdir-relative paths), optional
`inputs/` and `final_message.txt`. See docs/evaluation/verification-v2-dataset.md.

Integrity rules enforced here, not just documented:
- the annotation must attest it was written by a human who had not seen V2 output
  and used no graders, reference files or task tests;
- instruction and deliverable SHA-256s must match the annotation;
- splits are reported separately and never pooled; `heldout` tasks run only with
  `--allow-heldout`; `fixture` tasks are for pipeline tests and carry no result;
- every run records code hashes, the git commit, thresholds, judge model/config.

Gold labels are never derived from V2. V1 and V2 are run unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import dataclasses
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from ple import paths
from ple.verification.v2 import evidence as ev
from ple.verification.v2 import judge as jdg
from ple.verification.v2 import report as rpt
from ple.verification.v2 import verifier as rv
from ple.verification.v1 import verifier as v
from evaluation import metrics as vm

SCHEMA_VERSION = 1
SPLITS = ("calibration", "heldout", "fixture")
GOLD_STATUSES = ("satisfied", "missing", "not_applicable", "unassessable")
CODE_FILES = (  # repo-relative, so provenance keys name the real files
    "src/ple/verification/v2/requirements.py", "src/ple/verification/v2/evidence.py",
    "src/ple/verification/v2/evaluator.py", "src/ple/verification/v2/judge.py",
    "src/ple/verification/v2/report.py", "src/ple/verification/v2/verifier.py",
    "src/ple/verification/v1/verifier.py", "src/ple/verification/v1/formats.py",
    "evaluation/metrics.py", "evaluation/v2_eval.py")
HERE = str(paths.REPO_ROOT)


class DatasetError(ValueError):
  """The annotated task is malformed or fails an integrity check."""


def sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def load_task(task_dir: str) -> dict[str, Any]:
  """Loads and checks one annotated task. Raises DatasetError on any problem."""
  def need(cond: bool, msg: str) -> None:
    if not cond:
      raise DatasetError(f"{os.path.basename(task_dir)}: {msg}")

  try:
    with open(os.path.join(task_dir, "annotation.json"), encoding="utf-8") as f:
      ann = json.load(f)
    with open(os.path.join(task_dir, "instruction.txt"), "rb") as f:
      instruction = f.read()
  except (OSError, ValueError) as exc:
    raise DatasetError(f"{os.path.basename(task_dir)}: cannot read annotation or instruction ({type(exc).__name__})") from exc
  need(ann.get("schema_version") == SCHEMA_VERSION, "unsupported schema_version")
  need(ann.get("split") in SPLITS, f"split must be one of {SPLITS}")
  ind = ann.get("independence") or {}
  need(ind.get("annotated_by") == "human", "independence.annotated_by must be 'human'")
  need(ind.get("v2_output_seen") is False, "annotator must not have seen V2 output")
  need(ind.get("graders_or_references_used") is False, "graders, references or task tests must not be used")
  need(ann.get("instruction_sha256") == sha256(instruction), "instruction.txt does not match its recorded hash")
  digests = ann.get("deliverables") or {}
  for rel, want in digests.items():
    path = os.path.join(task_dir, "deliverables", rel)
    need(os.path.realpath(path).startswith(os.path.realpath(os.path.join(task_dir, "deliverables")) + os.sep), f"bad path {rel}")
    try:
      with open(path, "rb") as f:
        need(sha256(f.read()) == want, f"deliverable {rel} does not match its recorded hash")
    except OSError as exc:
      raise DatasetError(f"{os.path.basename(task_dir)}: deliverable {rel} unreadable") from exc
  ids = set()
  for r in ann.get("requirements") or []:
    need(isinstance(r.get("id"), str) and r["id"] not in ids, "requirement ids must be unique strings")
    ids.add(r["id"])
    need(r.get("status") in GOLD_STATUSES, f"{r['id']}: status must be one of {GOLD_STATUSES}")
    need(bool(r.get("text") or r.get("path")), f"{r['id']}: needs text or path")
  need(bool(ann.get("requirements")), "no requirements")
  need(bool(ann.get("workdir")), "workdir is required")
  ann["_instruction"] = instruction.decode("utf-8")
  ann["_dir"] = task_dir
  return ann


class LocalSession:
  """A `taskbridge.Session` stand-in over a local directory (no container, no network)."""

  def __init__(self, workdir: str, instruction: str):
    self.workdir, self.instruction = workdir, instruction
    self.cancelled = asyncio.Event()
    self.logs: list[str] = []
    self.usages: list[tuple] = []

  def time_left(self):
    return None

  async def log(self, text: str) -> None:
    self.logs.append(text)

  async def usage(self, model: str, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0):
    self.usages.append((model, input_tokens, output_tokens))

  async def exec(self, command: str, timeout_sec: int = 120) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "bash", "-c", command, cwd=self.workdir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    return {"ok": True, "exit_code": proc.returncode, "output": out.decode(), "truncated": False, "timed_out": False}

  async def read_result(self, path: str) -> dict:
    try:
      with open(path, "rb") as f:
        data = f.read(10 << 20)
        truncated = bool(f.read(1))
    except OSError as exc:
      return {"ok": False, "error": str(exc)}
    return {"ok": True, "content_b64": base64.b64encode(data).decode(), "size": len(data), "truncated": truncated}


def find_task_dirs(dataset: str) -> list[tuple[str, str | None]]:
  """Task folders as `(path, folder split)`. Nested `<split>/<task>` or flat `<task>` layout."""
  subdirs = sorted(d for d in os.listdir(dataset) if os.path.isdir(os.path.join(dataset, d)))
  if any(d in SPLITS for d in subdirs):
    return [
        (os.path.join(dataset, sp, t), sp)
        for sp in subdirs if sp in SPLITS
        for t in sorted(os.listdir(os.path.join(dataset, sp))) if os.path.isdir(os.path.join(dataset, sp, t))]
  return [(os.path.join(dataset, d), None) for d in subdirs]


def _copy_tree(src: str, dst: str) -> None:
  if os.path.isdir(src):
    shutil.copytree(src, dst, dirs_exist_ok=True)


async def _run_v2(task: dict[str, Any], judge: Any | None) -> dict[str, Any]:
  """Reproduces the real order: inputs exist, snapshot, deliverables appear, V1, V2."""
  with tempfile.TemporaryDirectory() as tmp:
    wd = os.path.realpath(tmp)
    original = task["workdir"].rstrip("/") or "/"
    instruction = task["_instruction"].replace(original + "/", wd + "/") if original != "/" else task["_instruction"]
    _copy_tree(os.path.join(task["_dir"], "inputs"), wd)
    session = LocalSession(wd, instruction)
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    _copy_tree(os.path.join(task["_dir"], "deliverables"), wd)
    final = ""
    fm = os.path.join(task["_dir"], "final_message.txt")
    if os.path.exists(fm):
      with open(fm, encoding="utf-8") as f:
        final = f.read()
    v1 = await verifier.run(final)
    t = time.monotonic()
    report = await rv.RequirementVerifier(session, verifier, judge).run(final, v1)
    return {"report": report, "wd": wd, "elapsed_sec": round(time.monotonic() - t, 3), "usages": list(session.usages)}


def _rel(path: str | None, wd: str) -> str | None:
  if not path:
    return None
  return path[len(wd) + 1:] if path.startswith(wd + "/") else path


def _predicted(report: rpt.CombinedReport, wd: str) -> list[dict[str, Any]]:
  by_id = {r.requirement_id: r for r in report.results}
  out = []
  for req in report.requirements.requirements:
    res = by_id.get(req.id)
    top = res.evidence[0] if res and res.evidence else None
    out.append({
        "id": req.id, "text": req.description, "path": _rel(req.deliverable_path, wd), "category": req.category,
        "designation": req.designation, "polarity": req.polarity, "blocking": req.blocking,
        "status": res.status if res else None, "reason": res.reason if res else None,
        "source": res.source if res else None,
        "evidence": [{"path": _rel(e.path, wd), "locator": e.locator, "strength": e.strength} for e in (res.evidence if res else [])[:3]],
        "top_evidence": {"path": _rel(top.path, wd), "locator": top.locator} if top else None,
    })
  return out


def _evidence_ok(top: dict[str, Any] | None, gold: list[dict[str, Any]]) -> bool | None:
  """Does the top predicted evidence fall within the human's evidence references?"""
  if not gold or top is None:
    return None
  for g in gold:
    if g.get("path") and g["path"] != top["path"]:
      continue
    loc = (g.get("locator") or "").strip().lower()
    if not loc or str(top["locator"]).lower().startswith(loc) or loc in str(top["locator"]).lower():
      return True
  return False


def evaluate_task(task: dict[str, Any], run: dict[str, Any], threshold: float) -> dict[str, Any]:
  """Compares one run with the annotation. Extraction and status metrics are kept apart."""
  report, wd = run["report"], run["wd"]
  pred = _predicted(report, wd)
  gold = task["requirements"]
  gold_items = [{"text": g.get("text", ""), "path": g.get("path")} for g in gold]
  pairs = vm.match_requirements(pred, gold_items, threshold)
  # extraction: predicted requirements that restate a human requirement (blocking or not)
  matched_p = {i for i, _, _ in pairs}
  extraction = {
      "predicted": len(pred), "gold": len(gold), "matched": len(pairs),
      "precision": len(pairs) / len(pred) if pred else None,
      "recall": len(pairs) / len(gold) if gold else None,
      "unmatched_predicted": [pred[i]["id"] for i in range(len(pred)) if i not in matched_p],
      "unmatched_gold": [g["id"] for j, g in enumerate(gold) if j not in {j for _, j, _ in pairs}],
  }
  rows = []
  for i, j, score in pairs:
    p, g = pred[i], gold[j]
    rows.append({
        "task": task["task_id"], "split": task["split"], "pred_id": p["id"], "gold_id": g["id"],
        "match_score": round(score, 3),
        "gold_category": g.get("category"), "pred_category": p["category"],
        "gold_designation": g.get("designation"), "pred_designation": p["designation"],
        "gold_status": g["status"], "pred_status": p["status"], "pred_reason": p["reason"],
        "pred_source": p["source"], "blocking": p["blocking"],
        "evidence_ok": _evidence_ok(p["top_evidence"], g.get("evidence") or []) if p["status"] == "satisfied" else None,
        "gold_ambiguous": bool(g.get("ambiguous")),
    })
  assessed = [r for r in rows if r["gold_status"] != "unassessable"]
  status = vm.status_metrics([(r["pred_status"], r["gold_status"]) for r in assessed])
  status["missed_by_extraction"] = len(extraction["unmatched_gold"])
  per_cat: dict[str, Any] = {}
  for cat in sorted({r["gold_category"] or "unlabelled" for r in assessed}):
    sub = [r for r in assessed if (r["gold_category"] or "unlabelled") == cat]
    per_cat[cat] = vm.status_metrics([(r["pred_status"], r["gold_status"]) for r in sub])
  return {
      "task": task["task_id"], "split": task["split"],
      "extraction": extraction,
      "classification": {
          "category_accuracy": _acc(rows, "gold_category", "pred_category"),
          "designation_accuracy": _acc(rows, "gold_designation", "pred_designation"),
      },
      "status": status, "per_category": per_cat,
      "evidence_mapping_accuracy": vm.evidence_accuracy(
          [(("ok" if r["evidence_ok"] else "bad") if r["evidence_ok"] is not None else None, {"ok"}) for r in rows]),
      "execution_sec": run["elapsed_sec"], "v2_timing": report.timing,
      "v2_status": report.status, "v1_status": (report.v1 or {}).get("status"),
      "documents": report.documents,
      "unsupported_formats_annotated": task.get("unsupported_formats", []),
      "rows": rows, "unmatched_gold": extraction["unmatched_gold"],
  }


def _acc(rows: list[dict[str, Any]], gold_key: str, pred_key: str) -> float | None:
  labelled = [r for r in rows if r.get(gold_key)]
  return sum(r[gold_key] == r[pred_key] for r in labelled) / len(labelled) if labelled else None


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
  """Pools tasks of ONE split (counts, not averages of rates)."""
  rows = [r for res in results for r in res["rows"] if r["gold_status"] != "unassessable"]
  n_pred = sum(r["extraction"]["predicted"] for r in results)
  n_gold = sum(r["extraction"]["gold"] for r in results)
  n_match = sum(r["extraction"]["matched"] for r in results)
  per_cat = {}
  for cat in sorted({r["gold_category"] or "unlabelled" for r in rows}):
    per_cat[cat] = vm.status_metrics([(r["pred_status"], r["gold_status"]) for r in rows if (r["gold_category"] or "unlabelled") == cat])
  confusion = collections.Counter((r["gold_status"], r["pred_status"]) for r in rows)
  ev_rows = [r["evidence_ok"] for r in rows if r["evidence_ok"] is not None]
  return {
      "tasks": len(results),
      "extraction": {"predicted": n_pred, "gold": n_gold, "matched": n_match,
                     "precision": n_match / n_pred if n_pred else None, "recall": n_match / n_gold if n_gold else None},
      "classification": {"category_accuracy": _acc(rows, "gold_category", "pred_category"),
                         "designation_accuracy": _acc(rows, "gold_designation", "pred_designation")},
      "status": vm.status_metrics([(r["pred_status"], r["gold_status"]) for r in rows]),
      "per_category": per_cat,
      "confusion_gold_to_pred": {f"{g}->{p}": n for (g, p), n in sorted(confusion.items())},
      "evidence_mapping_accuracy": (sum(ev_rows) / len(ev_rows)) if ev_rows else None,
      "evidence_mapping_n": len(ev_rows),
      "execution_sec_total": round(sum(r["execution_sec"] for r in results), 3),
      "execution_sec_max": max((r["execution_sec"] for r in results), default=None),
  }


def compare_judge(base: dict[str, Any], assisted: dict[str, Any]) -> dict[str, Any]:
  """Deterministic vs LLM-assisted, for one task's two evaluate_task results."""
  b = {r["pred_id"]: r for r in base["rows"]}
  changes, false_sat = [], 0
  for r in assisted["rows"]:
    old = b.get(r["pred_id"])
    if old and old["pred_status"] != r["pred_status"]:
      changes.append({"pred_id": r["pred_id"], "from": old["pred_status"], "to": r["pred_status"], "gold": r["gold_status"]})
      if r["pred_status"] == "satisfied" and r["gold_status"] in ("missing", "not_applicable"):
        false_sat += 1
  return {"changes": changes, "false_satisfied_introduced": false_sat,
          "inconclusive_before": sum(r["pred_status"] == "inconclusive" for r in base["rows"]),
          "inconclusive_after": sum(r["pred_status"] == "inconclusive" for r in assisted["rows"])}


def provenance(threshold: float, judge: Any | None) -> dict[str, Any]:
  def digest(name: str) -> str | None:
    try:
      with open(os.path.join(HERE, name), "rb") as f:
        return sha256(f.read())[:16]
    except OSError:
      return None

  def git(*args: str) -> str | None:
    try:
      return subprocess.run(["git", *args], cwd=HERE, capture_output=True, text=True, timeout=10, check=False).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
      return None

  return {
      "eval_schema_version": SCHEMA_VERSION, "report_schema_version": rpt.SCHEMA_VERSION,
      "requirements_schema_version": 1, "python": platform.python_version(),
      "git_commit": git("rev-parse", "HEAD"), "git_dirty": bool(git("status", "--porcelain")),
      "code_sha256_16": {n: digest(n) for n in CODE_FILES}, "match_threshold": threshold,
      "judge": None if judge is None else {
          "model": getattr(judge, "model", ""), "prompt_version": jdg.PROMPT_VERSION,
          "max_calls": jdg.MAX_CALLS, "max_items_per_call": jdg.MAX_ITEMS_PER_CALL,
          "max_output_tokens": jdg.MAX_OUTPUT_TOKENS, "max_excerpt_chars": jdg.MAX_EXCERPT_CHARS},
  }


async def run_dataset(
    dataset: str, *, splits: list[str] | None = None, allow_heldout: bool = False, judge: Any | None = None,
    threshold: float = vm.DEFAULT_MATCH_THRESHOLD, price_in: float = 0.0, price_out: float = 0.0,
) -> dict[str, Any]:
  """Runs every task of `dataset`; returns the full evaluation (see `write_outputs`)."""
  tasks = []
  for path, folder_split in find_task_dirs(dataset):
    task = load_task(path)
    if folder_split and task["split"] != folder_split:
      raise DatasetError(f"{os.path.basename(path)}: annotation split '{task['split']}' is not its folder '{folder_split}'")
    tasks.append(task)
  skipped = [t["task_id"] for t in tasks if t["split"] == "heldout" and not allow_heldout]
  tasks = [t for t in tasks if t["task_id"] not in skipped and (not splits or t["split"] in splits)]
  by_split: dict[str, list] = collections.defaultdict(list)
  comparisons, judge_totals = [], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "latency_sec": 0.0}
  for task in tasks:
    base_run = await _run_v2(task, None)
    base = evaluate_task(task, base_run, threshold)
    by_split[task["split"]].append(base)
    if judge is not None:
      run = await _run_v2(task, judge)
      assisted = evaluate_task(task, run, threshold)
      rec = run["report"].judge
      comp = compare_judge(base, assisted) | {"task": task["task_id"], "split": task["split"]}
      if rec:
        comp |= {"calls": rec.calls, "input_tokens": rec.input_tokens, "output_tokens": rec.output_tokens,
                 "errors": rec.errors, "latency_sec": run["report"].timing.get("judge_sec", 0.0)}
        for k in ("calls", "input_tokens", "output_tokens"):
          judge_totals[k] += getattr(rec, k)
        judge_totals["latency_sec"] = round(judge_totals["latency_sec"] + comp["latency_sec"], 3)
      comp["assisted_status_metrics"] = assisted["status"]
      comparisons.append(comp)
  out: dict[str, Any] = {
      "provenance": provenance(threshold, judge),
      "heldout_skipped": skipped,
      "splits": {s: {"aggregate": aggregate(rs), "tasks": rs} for s, rs in by_split.items()},
      "note": "Splits are never pooled. 'fixture' results test the pipeline and say nothing about V2.",
  }
  if judge is not None:
    judge_totals["cost_usd"] = round(vm.cost(judge_totals["input_tokens"], judge_totals["output_tokens"], price_in, price_out), 6)
    judge_totals["prices_per_mtok"] = {"in": price_in, "out": price_out, "supplied_by_caller": True}
    out["judge_experiment"] = {"totals": judge_totals, "per_task": comparisons}
  return out


def write_outputs(result: dict[str, Any], out_dir: str) -> list[str]:
  """Writes results.json, per_requirement.jsonl and report.md. Never touches artifacts/."""
  if os.path.basename(os.path.normpath(out_dir)) == "artifacts":
    raise ValueError("refusing to write into artifacts/")
  os.makedirs(out_dir, exist_ok=True)
  paths = []
  p = os.path.join(out_dir, "results.json")
  with open(p, "w", encoding="utf-8") as f:
    json.dump(result, f, indent=2, default=str)
  paths.append(p)
  p = os.path.join(out_dir, "per_requirement.jsonl")
  with open(p, "w", encoding="utf-8") as f:
    for s in result["splits"].values():
      for t in s["tasks"]:
        for row in t["rows"]:
          f.write(json.dumps(row) + "\n")
  paths.append(p)
  p = os.path.join(out_dir, "report.md")
  with open(p, "w", encoding="utf-8") as f:
    f.write(render_markdown(result))
  paths.append(p)
  return paths


def _pct(x: float | None) -> str:
  return "n/a" if x is None else f"{100 * x:.1f}%"


def render_markdown(result: dict[str, Any]) -> str:
  lines = ["# V2 evaluation report", "", result["note"], ""]
  pv = result["provenance"]
  lines += [f"Commit `{pv['git_commit']}` (dirty: {pv['git_dirty']}), match threshold {pv['match_threshold']}, "
            f"judge: {pv['judge'] and pv['judge']['model'] or 'off'}", ""]
  if result["heldout_skipped"]:
    lines += [f"Held-out tasks not run (need --allow-heldout): {len(result['heldout_skipped'])}", ""]
  for split, body in result["splits"].items():
    a = body["aggregate"]
    banner = " (PIPELINE FIXTURE: not a result)" if split == "fixture" else ""
    lines += [f"## Split: {split}{banner}", f"{a['tasks']} task(s). Counts matter more than rates when n is small.", "",
              "### Extraction (did V2 find the human's requirements?)",
              f"precision {_pct(a['extraction']['precision'])}, recall {_pct(a['extraction']['recall'])} "
              f"({a['extraction']['matched']} matched of {a['extraction']['predicted']} predicted / {a['extraction']['gold']} gold)", "",
              "### Classification (matched requirements only)",
              f"category {_pct(a['classification']['category_accuracy'])}, designation {_pct(a['classification']['designation_accuracy'])}", "",
              "### Status (matched, assessable requirements only; extraction misses are excluded here)"]
    s = a["status"]
    lines += [f"n={s['n']}: false-satisfied {_pct(s['false_satisfied_rate'])}, false-missing {_pct(s['false_missing_rate'])}, "
              f"inconclusive {_pct(s['inconclusive_rate'])}, decided accuracy {_pct(s['decided_accuracy'])}, "
              f"evidence mapping {_pct(a['evidence_mapping_accuracy'])} (n={a['evidence_mapping_n']})", "",
              "| gold -> predicted | n |", "|---|---|"]
    lines += [f"| {k} | {n} |" for k, n in a["confusion_gold_to_pred"].items()]
    lines += ["", "| category | n | false-sat | false-miss | inconclusive |", "|---|---|---|---|---|"]
    for cat, m in a["per_category"].items():
      lines.append(f"| {cat} | {m['n']} | {_pct(m['false_satisfied_rate'])} | {_pct(m['false_missing_rate'])} | {_pct(m['inconclusive_rate'])} |")
    lines += ["", f"Execution: total {a['execution_sec_total']} s, slowest task {a['execution_sec_max']} s", ""]
  if "judge_experiment" in result:
    t = result["judge_experiment"]["totals"]
    lines += ["## Judge experiment (deterministic vs LLM-assisted)",
              f"calls {t['calls']}, tokens in/out {t['input_tokens']}/{t['output_tokens']}, latency {t['latency_sec']} s, "
              f"cost ${t['cost_usd']} at caller-supplied prices", ""]
    for c in result["judge_experiment"]["per_task"]:
      lines.append(f"- {c['task']} ({c['split']}): {len(c['changes'])} status change(s), "
                   f"false-satisfied introduced {c['false_satisfied_introduced']}, inconclusive {c['inconclusive_before']} -> {c['inconclusive_after']}")
  return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
  ap.add_argument("dataset")
  ap.add_argument("--out", default="eval_out")
  ap.add_argument("--split", action="append", choices=SPLITS)
  ap.add_argument("--allow-heldout", action="store_true")
  ap.add_argument("--judge", action="store_true", help="also run the LLM-assisted experiment (needs ANTHROPIC_* and MODEL_NAME)")
  ap.add_argument("--no-strict", action="store_true", help="skip the 5 calibration + 3 held-out dataset check (fixtures only)")
  ap.add_argument("--threshold", type=float, default=vm.DEFAULT_MATCH_THRESHOLD)
  ap.add_argument("--price-in", type=float, default=0.0, help="USD per million input tokens")
  ap.add_argument("--price-out", type=float, default=0.0, help="USD per million output tokens")
  args = ap.parse_args(argv)
  if not args.no_strict:
    from evaluation import dataset_check  # pylint: disable=import-outside-toplevel
    problems = dataset_check.check_dataset(args.dataset)
    if problems:
      print("dataset check failed (use `python -m evaluation.dataset_check check` for details):", file=sys.stderr)
      for pr in problems[:20]:
        print(f"  - {pr}", file=sys.stderr)
      return 2
  judge = None
  if args.judge:
    judge = jdg.AnthropicJudge.from_env()
    if judge is None:
      print("--judge needs ANTHROPIC_BASE_URL, ANTHROPIC_API_KEY and MODEL_NAME", file=sys.stderr)
      return 2
  try:
    result = asyncio.run(run_dataset(
        args.dataset, splits=args.split, allow_heldout=args.allow_heldout, judge=judge,
        threshold=args.threshold, price_in=args.price_in, price_out=args.price_out))
  except DatasetError as exc:
    print(f"dataset error: {exc}", file=sys.stderr)
    return 2
  for p in write_outputs(result, args.out):
    print(p)
  return 0


if __name__ == "__main__":
  sys.exit(main())
