"""Combined verification report (V1 structure + V2 requirement completeness).

Deliberately not a single pass/fail. Three separate axes:

- `structural`: V1's verdict on the files (valid, parseable, present).
- `completeness`: whether the deliverables carry evidence for each extracted
  requirement. `all_required_addressed` means "evidence found", not "correct".
- `engineering`: always `not_established`. Neither V1 nor V2 checks numbers,
  methods or conclusions.

Observational only: nothing here feeds back into the agent.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from ple.verification.v2 import evaluator as evl
from ple.verification.v2 import judge as jdg
from ple.verification.v2 import requirements as rq

SCHEMA_VERSION = 1
LOG_LIMIT = 15_000

ALL_ADDRESSED, INCOMPLETE, INDETERMINATE = "all_required_addressed", "incomplete", "indeterminate"
NOT_ASSESSED, NO_REQUIREMENTS = "not_assessed", "no_requirements_extracted"


def completeness(results: list[evl.RequirementResult]) -> str:
  """The completeness level from the blocking requirements' statuses."""
  blocking = [r for r in results if r.blocking and r.status != evl.NOT_APPLICABLE]
  if not blocking:
    return ALL_ADDRESSED if any(r.status == evl.SATISFIED for r in results) else INDETERMINATE
  if any(r.status == evl.MISSING for r in blocking):
    return INCOMPLETE
  if any(r.status == evl.INCONCLUSIVE for r in blocking):
    return INDETERMINATE
  return ALL_ADDRESSED


@dataclasses.dataclass
class CombinedReport:
  v1: dict[str, Any] | None = None
  requirements: rq.RequirementSet | None = None
  results: list[evl.RequirementResult] = dataclasses.field(default_factory=list)
  documents: list[dict[str, Any]] = dataclasses.field(default_factory=list)
  judge: jdg.JudgeRecord | None = None
  status: str = "not_run"  # ok, partial, skipped, timed_out, cancelled, error
  reason: str = ""
  errors: list[str] = dataclasses.field(default_factory=list)
  timing: dict[str, float] = dataclasses.field(default_factory=dict)

  def counts(self) -> dict[str, Any]:
    by_status = {s: 0 for s in evl.STATUSES}
    blocking = {s: 0 for s in evl.STATUSES}
    for r in self.results:
      by_status[r.status] += 1
      blocking[r.status] += r.blocking
    return {"total": len(self.results), "by_status": by_status, "blocking_by_status": blocking}

  def level(self) -> str:
    if self.status in ("not_run", "skipped", "timed_out", "cancelled", "error") and not self.results:
      return NOT_ASSESSED
    if self.requirements is not None and not self.requirements.requirements:
      return NO_REQUIREMENTS
    return completeness(self.results)

  def ambiguities(self) -> list[dict[str, str]]:
    if not self.requirements:
      return []
    return [
        {"requirement_id": r.id, "code": a["code"]}
        for r in self.requirements.requirements for a in r.ambiguities
    ]

  def to_dict(self, detail: bool = False) -> dict[str, Any]:
    v1_status = (self.v1 or {}).get("status")
    return {
        "schema_version": SCHEMA_VERSION,
        "status": self.status, "reason": self.reason,
        "axes": {
            "structural": {"source": "v1", "status": v1_status, "verified": (self.v1 or {}).get("verified")},
            "completeness": {"source": "v2", "level": self.level(), "means": "evidence found, not correctness"},
            "engineering": {"level": "not_established", "note": "not assessed by V1 or V2"},
        },
        "v1": self.v1,
        "counts": self.counts(),
        "results": [r.to_dict(detail) for r in self.results],
        "ambiguities": self.ambiguities(),
        "documents": self.documents,
        "ignored_statements": self.requirements.ignored_statements if self.requirements else 0,
        "truncated_requirements": bool(self.requirements and self.requirements.truncated),
        "judge": self.judge.to_dict() if self.judge else None,
        "timing": self.timing, "errors": self.errors,
    }

  def summary(self) -> str:
    c = self.counts()["by_status"]
    parts = " ".join(f"{k}={v}" for k, v in c.items())
    v1 = (self.v1 or {}).get("status", "n/a")
    return f"v2 {self.status} completeness={self.level()} {parts} v1={v1} engineering=not_established"

  def to_log_dict(self, detail: bool = False) -> str:
    """JSON of at most LOG_LIMIT characters, always valid."""
    d = self.to_dict(detail)
    for step in range(5):
      body = json.dumps(d, default=str)
      if len(body) <= LOG_LIMIT:
        return body
      if step == 0:
        d["v1"] = {k: d["v1"].get(k) for k in ("status", "reason", "verified")} if d["v1"] else None
      elif step == 1:
        for r in d["results"]:
          r["evidence"] = []
      elif step == 2:
        d["documents"] = d["documents"][:10]
      else:
        d["results"] = [{k: r[k] for k in ("requirement_id", "status", "reason", "blocking")} for r in d["results"]]
        d["results"] = d["results"][:100]
        d["log_trimmed"] = True
    return json.dumps({"schema_version": SCHEMA_VERSION, "status": self.status, "log_trimmed": True,
                       "counts": self.counts()})
