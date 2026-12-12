"""Optional LLM judge for requirement evaluation (verification V2).

Off by default (`PLE_VERIFY_LLM=1` turns it on). It is a *second opinion on a few
inconclusive requirements*, bounded in every direction:

- At most `MAX_CALLS` model calls per task, `MAX_ITEMS_PER_CALL` requirements per
  call, `MAX_EXCERPTS` excerpts of `MAX_EXCERPT_CHARS` characters per requirement,
  `MAX_INPUT_CHARS` of prompt and `MAX_OUTPUT_TOKENS` of reply. Nothing is retried.
- Only requirements whose deterministic status is `inconclusive` for a reason the
  excerpts could settle (`evaluator.JUDGE_ELIGIBLE`) are sent. Nothing about V1
  failures, files that could not be read, or ambiguous requirements goes to the
  model, so it cannot overrule them.
- The reply must be JSON that matches `parse_verdicts` exactly, or the whole
  reply is discarded and every status stays as the deterministic pass left it.
- The judge may only raise `inconclusive` to `satisfied`, and only by citing
  excerpts it was shown. A suggested `missing` is recorded (`llm.suggested`) but
  never applied: a model's say-so is not proof of absence. Its uncertainty is
  recorded, and `high` uncertainty is never accepted.
- It judges whether an excerpt *addresses* a requirement, not whether it is
  engineeringly correct.

`AnthropicJudge` is the one real client (the Anthropic Messages API route the
harness already uses). It has not been exercised against a live endpoint here:
the unit tests use a deterministic fake `Judge`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import urllib.request
from typing import Any, Protocol

from ple.verification.v2 import evaluator as evl
from ple.verification.v2 import requirements as rq

PROMPT_VERSION = "v2.1"
MAX_ITEMS_PER_CALL = 8
MAX_CALLS = 2
MAX_EXCERPTS = 5
MAX_EXCERPT_CHARS = 300
MAX_INPUT_CHARS = 14_000
MAX_OUTPUT_TOKENS = 700
MAX_NOTE_CHARS = 200
VERDICT_STATUSES = ("satisfied", "missing", "inconclusive")
UNCERTAINTIES = ("low", "medium", "high")

SYSTEM = (
    "You check whether quoted excerpts from an engineering deliverable address a stated requirement. "
    "You judge only whether the requirement was addressed, never whether any number or engineering "
    "conclusion is correct. Use only the excerpts given. If they are not enough, answer inconclusive. "
    "Reply with a single JSON object and nothing else."
)
SCHEMA_TEXT = (
    '{"results": [{"id": "<requirement id>", "status": "satisfied|missing|inconclusive", '
    '"evidence_refs": [<excerpt numbers you relied on>], "uncertainty": "low|medium|high", '
    '"note": "<at most 200 characters>"}]}'
)


class JudgeFormatError(ValueError):
  """The judge's reply did not match the schema."""


@dataclasses.dataclass
class JudgeReply:
  text: str
  input_tokens: int = 0
  output_tokens: int = 0


class Judge(Protocol):
  model: str

  async def complete(self, system: str, user: str, max_tokens: int, timeout: float) -> JudgeReply:
    ...


@dataclasses.dataclass
class Verdict:
  id: str
  status: str
  evidence_refs: list[int]
  uncertainty: str
  note: str


@dataclasses.dataclass
class JudgeRecord:
  """What the judge stage did, for the report."""

  enabled: bool = False
  model: str = ""
  prompt_version: str = PROMPT_VERSION
  config: dict[str, Any] = dataclasses.field(default_factory=lambda: {
      "max_calls": MAX_CALLS, "max_items_per_call": MAX_ITEMS_PER_CALL, "max_excerpts": MAX_EXCERPTS,
      "max_excerpt_chars": MAX_EXCERPT_CHARS, "max_input_chars": MAX_INPUT_CHARS,
      "max_output_tokens": MAX_OUTPUT_TOKENS})
  calls: int = 0
  requirements_sent: int = 0
  accepted: int = 0  # raised inconclusive to satisfied
  rejected: int = 0  # verdicts not applied
  input_tokens: int = 0
  output_tokens: int = 0
  errors: list[str] = dataclasses.field(default_factory=list)  # codes, never reply text

  def to_dict(self) -> dict[str, Any]:
    return dataclasses.asdict(self)


def _strip_fence(text: str) -> str:
  text = text.strip()
  m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
  return m.group(1) if m else text


def parse_verdicts(text: str, allowed: dict[str, int]) -> dict[str, Verdict]:
  """Validates a judge reply against the strict schema.

  Args:
    text: The raw reply.
    allowed: Requirement id -> number of excerpts shown for it.

  Returns:
    Verdicts by requirement id.

  Raises:
    JudgeFormatError: on any deviation (not JSON, extra or missing keys, wrong
      types, unknown ids, duplicate ids, out-of-range references, bad enums, an
      over-long note).
  """
  try:
    doc = json.loads(_strip_fence(text))
  except ValueError as exc:
    raise JudgeFormatError("not valid JSON") from exc
  if not isinstance(doc, dict) or set(doc) != {"results"} or not isinstance(doc["results"], list):
    raise JudgeFormatError("top level must be {'results': [...]}")
  if len(doc["results"]) > len(allowed):
    raise JudgeFormatError("more results than requirements")
  out: dict[str, Verdict] = {}
  for item in doc["results"]:
    if not isinstance(item, dict) or set(item) != {"id", "status", "evidence_refs", "uncertainty", "note"}:
      raise JudgeFormatError("a result has missing or extra keys")
    rid, status, refs, unc, note = (item[k] for k in ("id", "status", "evidence_refs", "uncertainty", "note"))
    if not isinstance(rid, str) or rid not in allowed or rid in out:
      raise JudgeFormatError("unknown or duplicate id")
    if status not in VERDICT_STATUSES or unc not in UNCERTAINTIES:
      raise JudgeFormatError("bad status or uncertainty")
    if not isinstance(refs, list) or any(type(r) is not int for r in refs) or len(set(refs)) != len(refs):
      raise JudgeFormatError("evidence_refs must be distinct integers")
    if any(r < 0 or r >= allowed[rid] for r in refs):
      raise JudgeFormatError("evidence_refs out of range")
    if not isinstance(note, str) or len(note) > MAX_NOTE_CHARS:
      raise JudgeFormatError("bad note")
    out[rid] = Verdict(rid, status, refs, unc, note)
  return out


def select_candidates(
    reqset: rq.RequirementSet, results: list[evl.RequirementResult]
) -> list[tuple[rq.Requirement, evl.RequirementResult]]:
  """The inconclusive requirements worth sending, at most MAX_CALLS * MAX_ITEMS."""
  picked = []
  for res in results:
    req = reqset.get(res.requirement_id)
    if (
        req is not None and res.status == evl.INCONCLUSIVE and res.reason in evl.JUDGE_ELIGIBLE
        and res.evidence and not req.ambiguities and req.polarity == "required"
    ):
      picked.append((req, res))
  picked.sort(key=lambda p: (not p[0].blocking, p[0].id))  # blocking requirements first
  return picked[: MAX_CALLS * MAX_ITEMS_PER_CALL]


def build_prompt(batch: list[tuple[rq.Requirement, evl.RequirementResult]]) -> tuple[str, str, dict[str, int]]:
  """Builds the bounded prompt; returns `(system, user, excerpts shown per id)`."""
  items, shown = [], {}
  for req, res in batch:
    excerpts = [
        {"ref": i, "where": e.locator, "text": e.excerpt[:MAX_EXCERPT_CHARS]}
        for i, e in enumerate(res.evidence[:MAX_EXCERPTS])
    ]
    shown[req.id] = len(excerpts)
    items.append({
        "id": req.id, "requirement": req.description[:300], "expected_evidence": req.expected_evidence,
        "excerpts": excerpts})
  user = f"Reply in exactly this JSON shape: {SCHEMA_TEXT}\n\nRequirements:\n{json.dumps(items)}"
  while len(user) > MAX_INPUT_CHARS and items:  # drop whole items, never cut JSON
    dropped = items.pop()
    shown.pop(dropped["id"], None)
    user = f"Reply in exactly this JSON shape: {SCHEMA_TEXT}\n\nRequirements:\n{json.dumps(items)}"
  return SYSTEM, user, shown


def apply_verdicts(
    batch: list[tuple[rq.Requirement, evl.RequirementResult]], verdicts: dict[str, Verdict],
    judge_model: str, record: JudgeRecord
) -> None:
  """Applies accepted verdicts to the results (see the module docstring)."""
  for req, res in batch:
    v = verdicts.get(req.id)
    if v is None:
      continue
    meta = {"model": judge_model, "prompt_version": PROMPT_VERSION, "uncertainty": v.uncertainty,
            "suggested": v.status, "note": v.note, "refs": v.evidence_refs}
    res.llm = meta
    if v.status == "satisfied" and v.evidence_refs and v.uncertainty != "high" and res.status == evl.INCONCLUSIVE:
      res.deterministic_status = res.status
      res.evidence = [res.evidence[i] for i in v.evidence_refs if i < len(res.evidence)] or res.evidence
      res.status, res.reason, res.source = evl.SATISFIED, "llm_judged_excerpt_addresses_requirement", "llm"
      res.confidence = "medium" if v.uncertainty == "low" else "low"
      record.accepted += 1
    else:
      record.rejected += 1  # missing, inconclusive, uncited, or too uncertain: no change


async def run_judge(
    judge: Judge, reqset: rq.RequirementSet, results: list[evl.RequirementResult],
    timeout_sec: float, usage_cb: Any = None, record: JudgeRecord | None = None
) -> JudgeRecord:
  """Runs the bounded judge stage. Never raises (except cancellation).

  Failures (timeout, transport error, malformed reply) are recorded as codes in
  the returned record and leave every result untouched.
  """
  record = record or JudgeRecord()
  record.enabled, record.model = True, getattr(judge, "model", "")
  candidates = select_candidates(reqset, results)
  for start in range(0, len(candidates), MAX_ITEMS_PER_CALL):
    batch = candidates[start : start + MAX_ITEMS_PER_CALL]
    system, user, shown = build_prompt(batch)
    batch = [(r, s) for r, s in batch if r.id in shown]
    if not batch:
      break
    record.calls += 1
    record.requirements_sent += len(batch)
    try:
      reply = await asyncio.wait_for(judge.complete(system, user, MAX_OUTPUT_TOKENS, timeout_sec), timeout_sec)
    except asyncio.TimeoutError:
      record.errors.append("timeout")
      continue
    except Exception as exc:  # pylint: disable=broad-exception-caught
      record.errors.append(f"call_failed:{type(exc).__name__}")
      continue
    record.input_tokens += max(int(reply.input_tokens or 0), 0)
    record.output_tokens += max(int(reply.output_tokens or 0), 0)
    if usage_cb:
      try:
        await usage_cb(record.model, reply.input_tokens, reply.output_tokens)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
      verdicts = parse_verdicts(reply.text, shown)
    except JudgeFormatError:
      record.errors.append("malformed_reply")
      continue
    apply_verdicts(batch, verdicts, record.model, record)
  return record


class AnthropicJudge:
  """The Anthropic Messages API route (not run against a live endpoint here)."""

  def __init__(self, base_url: str, api_key: str, model: str):
    self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model

  @classmethod
  def from_env(cls) -> AnthropicJudge | None:
    base, key, model = (os.environ.get(k) for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "MODEL_NAME"))
    return cls(base, key, model) if base and key and model else None

  def _call(self, system: str, user: str, max_tokens: int, timeout: float) -> JudgeReply:
    body = json.dumps({
        "model": self.model, "max_tokens": max_tokens, "system": system,
        "messages": [{"role": "user", "content": user}],
    }).encode()
    request = urllib.request.Request(
        f"{self.base_url}/v1/messages", data=body, method="POST",
        headers={"content-type": "application/json", "x-api-key": self.api_key,
                 "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # honours HTTPS_PROXY
      payload = json.loads(response.read(2_000_000))
    text = "".join(b.get("text", "") for b in payload.get("content", []) if b.get("type") == "text")
    usage = payload.get("usage") or {}
    inputs = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return JudgeReply(text, inputs, int(usage.get("output_tokens") or 0))

  async def complete(self, system: str, user: str, max_tokens: int, timeout: float) -> JudgeReply:
    return await asyncio.to_thread(self._call, system, user, max_tokens, timeout)
