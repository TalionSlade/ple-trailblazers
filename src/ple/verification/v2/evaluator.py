"""Evaluation of requirements against collected evidence (verification V2).

Statuses, per requirement:

- `satisfied`: the deliverables carry evidence that the requirement was
  *addressed*. This is semantic completeness, never engineering correctness: a
  document that reports "deflection 12.3 mm" is satisfying "report the
  deflection", and says nothing about whether 12.3 mm is right.
- `missing`: no evidence was found although the deliverables could be read in
  full, and the requirement is unambiguous. For file deliverables this is a
  fact (the file is absent); for content it means "no lexical evidence", because
  key-term matching cannot see synonyms.
- `inconclusive`: evidence is insufficient, partial, unreadable, ambiguous or the
  requirement depends on a condition that cannot be decided.
- `not_applicable`: negated or not-required statements, the unused alternative
  of "a or b", and conditions the deliverable explicitly marks as not applicable.

Rules enforced here:

- A mention is not satisfaction: one term appearing in a paragraph is
  `inconclusive`; a heading, several terms together, or a value reported next to
  the terms is evidence.
- Evidence must come from a deliverable that V1 found structurally sound enough
  to read. A file V1 failed is never evidence, and a `satisfied` deliverable
  requirement needs V1's `ok`/`warning` state. V2 can never turn a V1 failure
  into a pass (`apply_v1_floor` asserts it).
- Ambiguous requirements never produce `missing`.
- An unsupported, unreadable, partial or not-retained deliverable cannot rule a
  requirement out: that is `inconclusive`.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from ple.verification.v2 import evidence as ev
from ple.verification.v2 import requirements as rq

SATISFIED, MISSING, INCONCLUSIVE, NOT_APPLICABLE = (
    "satisfied", "missing", "inconclusive", "not_applicable")
STATUSES = (SATISFIED, MISSING, INCONCLUSIVE, NOT_APPLICABLE)

# Inconclusive reasons where a reader (human or, if enabled, the judge) could settle it.
JUDGE_ELIGIBLE = frozenset({
    "body_mention_only", "single_term_mention", "terms_present_not_together", "partial_terms_found",
    "no_numeric_value_near_terms", "value_without_expected_unit", "heading_without_value",
})


@dataclasses.dataclass
class RequirementResult:
  requirement_id: str
  category: str
  status: str
  reason: str  # a reason code, never task text
  confidence: str = "medium"  # of this determination: high/medium/low
  blocking: bool = False
  evidence: list[ev.Evidence] = dataclasses.field(default_factory=list)
  documents_searched: int = 0
  source: str = "deterministic"  # or "llm" when the judge raised inconclusive to satisfied
  deterministic_status: str = ""  # the status before the judge, if it changed it
  llm: dict[str, Any] | None = None

  def to_dict(self, detail: bool = True, max_evidence: int = 3) -> dict[str, Any]:
    d = dataclasses.asdict(self)
    d["evidence"] = [e.to_dict(detail) for e in self.evidence[:max_evidence]]
    d["evidence_total"] = len(self.evidence)
    if self.llm and not detail:
      d["llm"] = {k: v for k, v in self.llm.items() if k != "note"}
    return d


def _result(req: rq.Requirement, status: str, reason: str, confidence: str = "medium", **kw: Any) -> RequirementResult:
  return RequirementResult(req.id, req.category, status, reason, confidence, req.blocking, **kw)


def _deliverable(req: rq.Requirement, checks: dict[str, Any]) -> RequirementResult:
  check = checks.get(req.deliverable_path or "")
  file_ev = ev.file_evidence(req, check)
  found = [file_ev] if file_ev else []
  if check is None:
    return _result(req, INCONCLUSIVE, "not_inspected", "low")
  if check.state in ("ok", "warning"):
    reason = "file_present_and_valid" if check.state == "ok" else "file_present_with_structural_warnings"
    return _result(req, SATISFIED, reason, "high" if check.state == "ok" else "medium", evidence=found)
  if check.state == "failed":
    if not check.exists:
      if not req.strong_path or req.ambiguities:
        return _result(req, INCONCLUSIVE, "weak_path_not_found", "low", evidence=found)
      return _result(req, MISSING, "file_absent", "high", evidence=found)
    return _result(req, INCONCLUSIVE, "file_structurally_invalid", "high", evidence=found)
  if check.state == "skipped":
    return _result(req, INCONCLUSIVE, "unchanged_pre_existing_file", "medium", evidence=found)
  return _result(req, INCONCLUSIVE, "structural_check_incomplete", "medium", evidence=found)


def _content(
    req: rq.Requirement, docs: list[ev.Document], excluded: dict[str, str]
) -> RequirementResult:
  es = ev.collect_evidence(req, docs)
  base = dict(evidence=es.evidence, documents_searched=es.documents)
  if es.documents == 0:
    scoped = [p for p in excluded if not req.applies_to or p in req.applies_to]
    return _result(
        req, INCONCLUSIVE,
        "deliverable_structurally_invalid" if scoped else "no_inspectable_deliverable", "medium", **base)
  if es.searchable == 0:
    return _result(req, INCONCLUSIVE, "deliverables_not_inspectable", "high", **base)
  if es.terms_total == 0:
    return _result(req, INCONCLUSIVE, "no_key_terms", "low", **base)
  expected, best = req.expected_evidence, es.best
  if best == "reference":
    return _result(req, SATISFIED, "standard_cited", "medium", **base)
  if best == "numeric":
    return _result(req, SATISFIED, "value_reported_with_terms", "medium", **base)
  if best == "heading":
    if expected == "numeric_value":
      return _result(req, INCONCLUSIVE, "heading_without_value", "medium", **base)
    return _result(req, SATISFIED, "heading_found", "medium", **base)
  if best == "colocated":
    if expected == "numeric_value":
      return _result(req, INCONCLUSIVE, "no_numeric_value_near_terms", "medium", **base)
    if expected == "heading":
      return _result(req, INCONCLUSIVE, "body_mention_only", "medium", **base)
    if es.terms_total >= 2:
      return _result(req, SATISFIED, "terms_colocated", "low", **base)
    return _result(req, INCONCLUSIVE, "single_term_mention", "medium", **base)
  if best == "numeric_no_unit":
    return _result(req, INCONCLUSIVE, "value_without_expected_unit", "medium", **base)
  if best == "mention":
    reason = "terms_present_not_together" if es.terms_found == es.terms_total else "partial_terms_found"
    return _result(req, INCONCLUSIVE, reason, "medium", **base)
  # no evidence at all (an explicit "not applicable" does not count as evidence here)
  if best == "" or best == "explicit_na":
    if es.documents > es.statuses.get(ev.INSPECTED, 0):
      return _result(req, INCONCLUSIVE, "some_deliverables_not_fully_inspected", "medium", **base)
    if req.ambiguities or req.confidence == "low":
      return _result(req, INCONCLUSIVE, "ambiguous_requirement", "low", **base)
    return _result(req, MISSING, "no_lexical_evidence", "medium", **base)
  return _result(req, INCONCLUSIVE, "unclassified_evidence", "low", **base)


def _apply_condition(req: rq.Requirement, res: RequirementResult) -> RequirementResult:
  if not req.condition or res.status == SATISFIED:
    return res  # evidence present: the condition did not need deciding
  if any(e.strength == "explicit_na" for e in res.evidence):
    res.status, res.reason, res.confidence = NOT_APPLICABLE, "condition_marked_not_applicable", "low"
    return res
  res.status, res.reason, res.confidence = INCONCLUSIVE, "condition_undecided", "low"
  return res


def evaluate_requirement(
    req: rq.Requirement, checks: dict[str, Any], docs: list[ev.Document], excluded: dict[str, str]
) -> RequirementResult:
  """Evaluates one requirement. See the module docstring for the rules."""
  if req.polarity != "required":
    return _result(req, NOT_APPLICABLE, req.polarity, "high")
  if req.category == "deliverable":
    res = _deliverable(req, checks)
  else:
    res = _content(req, docs, excluded)
  res = _apply_condition(req, res)
  if res.status == MISSING and req.category != "deliverable" and (req.ambiguities or req.confidence == "low"):
    res.status, res.reason, res.confidence = INCONCLUSIVE, "ambiguous_requirement", "low"
  return res


def evaluate_requirements(
    reqset: rq.RequirementSet,
    checks: dict[str, Any],
    docs: list[ev.Document],
    excluded: dict[str, str] | None = None,
) -> list[RequirementResult]:
  """Evaluates every requirement of `reqset`.

  Args:
    reqset: The extracted requirements.
    checks: V1's `FileCheck` per path (`VerificationResult.checks`).
    docs: The documents V2 could read (V1-sound deliverables only).
    excluded: Paths of deliverables V1 found unusable, with a reason code.
  """
  excluded = excluded or {}
  results = [evaluate_requirement(r, checks, docs, excluded) for r in reqset.requirements]
  by_id = {res.requirement_id: res for res in results}
  groups: dict[str, list[rq.Requirement]] = {}
  for r in reqset.requirements:
    if r.alternative_group and r.polarity == "required":
      groups.setdefault(r.alternative_group, []).append(r)
  for members in groups.values():
    chosen = [m for m in members if by_id[m.id].status == SATISFIED]
    if chosen:  # "a or b": one is enough, the other is not needed
      for m in members:
        if m not in chosen and by_id[m.id].status != SATISFIED:
          by_id[m.id].status, by_id[m.id].reason = NOT_APPLICABLE, "alternative_provided"
          by_id[m.id].confidence = "medium"
  return results


def apply_v1_floor(results: list[RequirementResult], reqset: rq.RequirementSet, checks: dict[str, Any]) -> None:
  """Asserts V2 did not turn a V1 failure into a satisfied deliverable.

  Raises:
    AssertionError: if a `satisfied` deliverable requirement has a V1 state other
      than ok/warning. This is a safety net for the rules in `_deliverable`.
  """
  for res in results:
    req = reqset.get(res.requirement_id)
    if req and req.category == "deliverable" and res.status == SATISFIED:
      check = checks.get(req.deliverable_path or "")
      assert check is not None and check.state in ("ok", "warning"), "V2 must not override V1"
