"""V2 orchestrator: requirement completeness, run after V1, before `done`.

Observational and fail-safe: `run` never raises (except task cancellation),
never writes to the container, never changes V1's result, and is bounded by one
time budget. Anything it cannot do becomes a status in the report.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ple.verification.v2 import evaluator as evl
from ple.verification.v2 import evidence as ev
from ple.verification.v2 import judge as jdg
from ple.verification.v2 import report as rpt
from ple.verification.v2 import requirements as rq
from ple.verification.v1 import verifier as v1mod

TIMEOUT_SEC = 45.0
TIME_RESERVE_SEC = 20.0
MIN_BUDGET_SEC = 3.0
LLM_TIMEOUT_SEC = 25.0
SOUND_STATES = ("ok", "warning")


class RequirementVerifier:
  """Usage: `await RequirementVerifier(session, verifier).run(final_message, v1_result)`."""

  def __init__(
      self, session: Any, v1: v1mod.DeliverableVerifier, judge: jdg.Judge | None = None, *,
      timeout_sec: float = TIMEOUT_SEC, llm_timeout_sec: float = LLM_TIMEOUT_SEC, detail: bool = False,
  ):
    self.session, self.v1, self.judge = session, v1, judge
    self.timeout_sec, self.llm_timeout_sec, self.detail = timeout_sec, llm_timeout_sec, detail

  def _budget(self) -> float:
    budget = self.timeout_sec
    left = self.session.time_left() if hasattr(self.session, "time_left") else None
    if left is not None:
      budget = min(budget, left - TIME_RESERVE_SEC)
    return budget

  def _documents(self, checks: dict[str, Any]) -> tuple[list[ev.Document], dict[str, str]]:
    docs, excluded = [], {}
    for path, check in checks.items():
      if check.source != "instruction" and not check.exists:
        continue
      if check.state not in SOUND_STATES and check.state != "unchecked":
        excluded[path] = f"v1_{check.state}"
        continue
      data = self.v1.contents.get(path)
      docs.append(ev.extract_document(
          path, check.format, data[0] if data else None, data[1] if data else False, check.source))
    return docs, excluded

  async def run(self, final_message: str, v1_result: v1mod.VerificationResult | None) -> rpt.CombinedReport:
    start = time.monotonic()
    report = rpt.CombinedReport(v1=v1_result.to_dict() if v1_result else None)
    try:
      budget = self._budget()
      if budget < MIN_BUDGET_SEC:
        report.status, report.reason = "skipped", "no_time"
      else:
        outcome = await self.v1.guard(self._work(report, final_message, v1_result), budget)
        if outcome != "done":
          report.status = "cancelled" if outcome == "cancelled" else "timed_out"
          report.reason = outcome
          if report.results:  # deterministic stage finished; only the judge was cut short
            report.errors.append(f"stage_{outcome}")
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      report.status, report.reason = "error", type(exc).__name__
      report.errors.append(type(exc).__name__)
    report.timing["total_sec"] = round(time.monotonic() - start, 3)
    await self._log(report)
    return report

  async def _work(self, report: rpt.CombinedReport, final_message: str, v1_result) -> None:
    t = time.monotonic()
    reqset = await asyncio.to_thread(rq.extract_requirements, self.session.instruction, self.v1.workdir)
    report.requirements = reqset
    report.timing["extract_sec"] = round(time.monotonic() - t, 3)
    checks = {c.path: c for c in (v1_result.checks if v1_result else [])}
    t = time.monotonic()
    docs, excluded = await asyncio.to_thread(self._documents, checks)
    report.documents = [d.summary() for d in docs] + [
        {"path": p, "status": "excluded", "notes": [why]} for p, why in excluded.items()]
    report.timing["evidence_sec"] = round(time.monotonic() - t, 3)
    results = evl.evaluate_requirements(reqset, checks, docs, excluded)
    evl.apply_v1_floor(results, reqset, checks)
    report.results = results
    report.status = "ok" if v1_result is not None else "partial"
    if v1_result is None:
      report.reason = "v1_unavailable"
    if self.judge is not None:
      await self._judge(report, reqset, results)

  async def _judge(self, report, reqset, results) -> None:
    record = report.judge = jdg.JudgeRecord(enabled=True, model=getattr(self.judge, "model", ""))
    t = time.monotonic()
    budget = max(min(self.llm_timeout_sec, self._budget()), 1.0)
    try:
      await jdg.run_judge(self.judge, reqset, results, budget, self.session.usage, record)
    finally:  # also on timeout/cancel: keep what was recorded
      report.timing["judge_sec"] = round(time.monotonic() - t, 3)
      report.errors.extend(f"judge:{e}" for e in record.errors)
      pass

  async def _log(self, report: rpt.CombinedReport) -> None:
    try:
      await self.session.log(f"verification-v2: {report.summary()}")
      await self.session.log(f"verification-v2-result: {report.to_log_dict(self.detail)}")
    except Exception:  # pylint: disable=broad-exception-caught
      pass

