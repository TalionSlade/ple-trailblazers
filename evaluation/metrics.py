"""Offline metrics for judging V2 against hand-made labels (see docs/evaluation/verification-v2-evaluation.md).

Pure functions; no I/O. Labels must be written by a person from instruction text
and deliverables they are allowed to read. Never from graders, reference files or
a task's `tests/`.
"""

from __future__ import annotations

import re
from typing import Any

from ple.verification.v2 import requirements as rq


def _norm(text: str) -> frozenset[str]:
  return frozenset(rq.stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in rq._STOP)  # pylint: disable=protected-access


def overlap(a: str, b: str) -> float:
  """Jaccard overlap of stemmed content words."""
  x, y = _norm(a), _norm(b)
  return len(x & y) / len(x | y) if x | y else 0.0


def extraction_pr(predicted: list[str], gold: list[str], threshold: float = 0.5) -> dict[str, float]:
  """Precision/recall of extracted requirement descriptions, greedy one-to-one matching."""
  used: set[int] = set()
  hits = 0
  for p in predicted:
    best, best_i = 0.0, -1
    for i, g in enumerate(gold):
      score = overlap(p, g)
      if i not in used and score > best:
        best, best_i = score, i
    if best >= threshold:
      used.add(best_i)
      hits += 1
  precision = hits / len(predicted) if predicted else 0.0
  recall = hits / len(gold) if gold else 0.0
  f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
  return {"precision": precision, "recall": recall, "f1": f1, "matched": hits}


def status_metrics(pairs: list[tuple[str, str]]) -> dict[str, Any]:
  """`pairs` are `(predicted_status, gold_status)` with gold in satisfied/missing/not_applicable.

  - false_satisfied_rate: gold missing, predicted satisfied (over gold missing).
  - false_missing_rate: gold satisfied, predicted missing (over gold satisfied).
  - inconclusive_rate: predicted inconclusive (over all).
  - decided_accuracy: correct among the non-inconclusive predictions.
  """
  total = len(pairs)
  gold_missing = [p for p in pairs if p[1] == "missing"]
  gold_sat = [p for p in pairs if p[1] == "satisfied"]
  decided = [p for p in pairs if p[0] != "inconclusive"]

  def rate(n: int, d: int) -> float | None:
    return n / d if d else None

  return {
      "n": total,
      "false_satisfied_rate": rate(sum(p[0] == "satisfied" for p in gold_missing), len(gold_missing)),
      "false_missing_rate": rate(sum(p[0] == "missing" for p in gold_sat), len(gold_sat)),
      "inconclusive_rate": rate(sum(p[0] == "inconclusive" for p in pairs), total),
      "decided_accuracy": rate(sum(p[0] == p[1] for p in decided), len(decided)),
  }


def evidence_accuracy(pairs: list[tuple[str | None, set[str]]]) -> float | None:
  """Share of satisfied requirements whose top evidence locator is in the gold set of valid locators."""
  scored = [(loc, gold) for loc, gold in pairs if loc is not None]
  return sum(loc in gold for loc, gold in scored) / len(scored) if scored else None


def cost(input_tokens: int, output_tokens: int, in_per_mtok: float, out_per_mtok: float) -> float:
  """Dollar cost of the judge calls, at prices the caller supplies."""
  return input_tokens / 1e6 * in_per_mtok + output_tokens / 1e6 * out_per_mtok


DEFAULT_MATCH_THRESHOLD = 0.4  # fixed before any labelled run; never tune it on results


def match_requirements(
    predicted: list[dict[str, Any]], gold: list[dict[str, Any]], threshold: float = DEFAULT_MATCH_THRESHOLD
) -> list[tuple[int, int, float]]:
  """One-to-one matching of predicted to gold requirements, best score first.

  Each item is a dict with `text` and optionally `path` (a deliverable path).
  Two deliverable requirements match on equal path (basename or full path);
  everything else matches on `overlap(text) >= threshold`.

  Returns:
    `(predicted index, gold index, score)` triples.
  """
  scored = []
  for i, p in enumerate(predicted):
    for j, g in enumerate(gold):
      pp, gp = p.get("path"), g.get("path")
      if pp or gp:
        score = 1.0 if pp and gp and (pp == gp or pp.rsplit("/", 1)[-1] == gp.rsplit("/", 1)[-1]) else 0.0
      else:
        score = overlap(p.get("text", ""), g.get("text", ""))
      if score >= threshold and score > 0:
        scored.append((score, i, j))
  scored.sort(key=lambda t: (-t[0], t[1], t[2]))
  used_p: set[int] = set()
  used_g: set[int] = set()
  out = []
  for score, i, j in scored:
    if i not in used_p and j not in used_g:
      used_p.add(i)
      used_g.add(j)
      out.append((i, j, score))
  return sorted(out)
