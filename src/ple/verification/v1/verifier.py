"""Structural verification of a task's deliverables (V1).

After Pi finishes and before the harness returns its final message, check that
the deliverable files the instruction names exist, are non-empty, are readable
and are structurally valid for their format (`deliverable_formats`).

What V1 does and does not do:
- It is observational. It logs a structured `VerificationResult` to the trial
  log; it never changes the final message, the files, or the protocol traffic.
- "passed" means structurally sound. It says nothing about engineering
  correctness; requirement and engineering verification are later layers.
- Deliverables are the file paths the instruction names, resolved against the
  workdir. The harness does not scan the workdir and never writes to it.
  - A path is *strong* when it is quoted or has a directory part, and *weak*
    when it is a bare, unquoted file name. Only strong paths can fail a task;
    a weak path that is missing or malformed raises a warning.
  - Paths the instruction negates ("do not create x.md") or gives as an example
    ("e.g. y.csv") are ignored. "a.pdf or b.docx" is one alternative group.
  - A path that existed before Pi ran and is unchanged afterwards (size, mtime,
    ctime and inode) is an input and is skipped.
  - Only paths inside the task workspace are inspected. A path that resolves
    outside it, for example through a symlink, is reported but never read.
  - Paths the agent claims in its final message are checked too, but only ever
    raise warnings.
- Only a clean `passed` is `verified`. Warnings, partial reads, skipped or
  uncertain checks, timeouts, cancels and errors never are.
- `DeliverableVerifier.verify` never raises (except `asyncio.CancelledError`
  when the whole task is cancelled), so an internal error leaves the original
  task behaviour untouched.
- Diagnostic messages never quote file content or other file-derived strings.

`session` is duck-typed: it needs `exec`, `read_result`, `log`, `time_left`, a
`workdir`, an `instruction` and a `cancelled` `asyncio.Event`, as
`taskbridge.Session` has.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import posixpath
import re
import shlex
import time
from typing import Any

from ple.verification.v1 import formats
from ple.verification.v1.formats import ERROR, INFO, UNCHECKED_CODES, WARNING, Issue

VERIFY_TIMEOUT_SEC = 30.0  # budget for the post-run checks
SNAPSHOT_TIMEOUT_SEC = 10.0  # budget for the pre-run snapshot
TIME_RESERVE_SEC = 20.0  # task time kept back after verification
MIN_BUDGET_SEC = 3.0  # below this, verification is skipped
MAX_PATHS = 100  # most paths taken from one text
# Extra directories, besides the workdir, whose files may be inspected.
EXTRA_ROOTS: tuple[str, ...] = ()
# Deliverable bytes kept in memory after the V1 read, for the V2 content checks.
MAX_RETAINED_BYTES = 40 << 20

# Statuses of a `VerificationResult`.
PASSED = "passed"  # every expected deliverable was fully checked and is clean
PASSED_WITH_WARNINGS = "passed_with_warnings"  # as passed, but with warnings
FAILED = "failed"  # an expected deliverable is missing or structurally bad
PARTIAL = "partial"  # no failure found, but some check could not complete
NO_DELIVERABLES = "no_deliverables_identified"  # the instruction names no file
SKIPPED = "skipped"  # not run (no time left)
TIMED_OUT = "timed_out"
CANCELLED = "cancelled"
ERRORED = "error"  # an internal error; the task result is unaffected

# --- Path extraction --------------------------------------------------------

# File extensions treated as deliverables when they end a path in the text.
EXTENSIONS = frozenset(formats.VALIDATORS)
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://\S+")
_QUOTED = re.compile(
    r"`(?P<bt>[^`\n]{1,300})`"
    r'|"(?P<dq>[^"\n]{1,300})"'
    r"|\u201c(?P<cq>[^\u201d\n]{1,300})\u201d"
    r"|\u00ab(?P<gq>[^\u00bb\n]{1,300})\u00bb"
    r"|(?<![\w])'(?P<sq>[^'\s]{1,300})'"
    r"|\u2018(?P<cs>[^\u2019\s]{1,300})\u2019"
)
# A bare token: anything between whitespace, quotes, brackets and dashes.
_TOKEN = re.compile(
    r"[^\s`'\"\u201c\u201d\u2018\u2019\u00ab\u00bb()\[\],;|=:"
    r"\u2013\u2014\u2022\u2192\u2026]+"
)
_PATH_CHARS = re.compile(r"[\w@%+~./-]+")
_QUOTED_CHARS = re.compile(r"[\w@%+~./ -]+")  # quoted paths may hold spaces
_EXAMPLE = re.compile(
    r"(?:\be\.?g\.?|\bfor (?:example|instance)|\bsuch as|\bnamed like"
    r"|\bsomething like)[\s,:(\"'`\u201c\u2018]*$",
    re.I,
)
_NEGATION = re.compile(
    r"\b(?:(?:do|does|must|should|shall|may|can|will)\s+not|don'?t|doesn'?t"
    r"|mustn'?t|shouldn'?t|never|avoid|without|instead of|rather than"
    r"|but not|not to)\b(?!\s+(?:forget|fail|neglect|omit|skip|hesitate))",
    re.I,
)
_CLAUSE_BREAK = re.compile(
    r"[;\n]|(?-i:\.\s+(?=[A-Z]))|\bbut\b|\bhowever\b|\bthen\b", re.I
)
_ALTERNATIVE = re.compile(r"[\s,]*(?:or|and/or|/)[\s,]*(?:either\s+)?", re.I)
# Shared with requirements.py (V2), which needs the same negation/example cues.
NEGATION = _NEGATION
EXAMPLE_CUE = _EXAMPLE


@dataclasses.dataclass(frozen=True)
class PathRef:
  """A file path named in a text."""

  path: str  # absolute; not normalised when it holds ".." (the OS resolves it)
  strong: bool  # quoted, or has a directory part; only strong paths can fail
  group: int | None = None  # id shared by "a or b" alternatives


def _clean(raw: str, quoted: bool) -> str | None:
  """Returns `raw` as a path if it looks like a deliverable path, else `None`."""
  raw = raw.strip()
  if not quoted:
    raw = raw.lstrip("*").rstrip(".,:;!?*")
  if not raw or "://" in raw or raw.startswith(("www.", "~", "//")):
    return None
  if not (_QUOTED_CHARS if quoted else _PATH_CHARS).fullmatch(raw):
    return None
  stem, dot, ext = posixpath.basename(raw).rpartition(".")
  if not dot or not stem.strip() or ext.lower() not in EXTENSIONS:
    return None
  return raw


def _excluded(text: str, start: int) -> bool:
  """True if the mention at `start` is an example or a prohibited output."""
  before = text[max(0, start - 80) : start]
  if _EXAMPLE.search(before[-30:]):
    return True
  clause = _CLAUSE_BREAK.split(before)[-1]
  return bool(_NEGATION.search(clause))


def _resolve(raw: str, workdir: str) -> str:
  path = raw if raw.startswith("/") else posixpath.join(workdir, raw)
  # A path with ".." is left alone: only the OS knows where it leads once
  # symlinks are followed, so the container resolves it (see `stat_command`).
  return path if ".." in path.split("/") else posixpath.normpath(path)


def extract_refs(text: str, workdir: str) -> list[PathRef]:
  """Returns the file paths `text` names, in order of first mention.

  Placeholders (`<x>.pdf`, `{id}.json`), globs, URLs and `~` paths are ignored,
  as are paths given as examples or forbidden by the text. Directories (trailing
  slash) are not deliverables in V1.

  Args:
    text: An instruction or a final message.
    workdir: The task's working directory, for relative paths.
  """
  work = _URL.sub(lambda m: " " * len(m.group()), text)
  mentions: list[tuple[int, int, str, bool]] = []  # start, end, path, strong
  blanked: list[tuple[int, int]] = []
  for m in _QUOTED.finditer(work):
    raw = next(g for g in m.groups() if g is not None)
    cleaned = _clean(raw, quoted=True)
    if cleaned is None:
      continue
    blanked.append((m.start(), m.end()))
    if not _excluded(text, m.start()):
      mentions.append((m.start(), m.end(), _resolve(cleaned, workdir), True))
  for start, end in blanked:  # a quoted path is not scanned again as tokens
    work = work[:start] + " " * (end - start) + work[end:]
  for m in _TOKEN.finditer(work):
    cleaned = _clean(m.group(), quoted=False)
    if cleaned is not None and not _excluded(text, m.start()):
      mentions.append(
          (m.start(), m.end(), _resolve(cleaned, workdir), "/" in cleaned)
      )
  mentions.sort()

  groups: dict[int, int] = {}  # mention index -> alternative group id
  for i in range(1, len(mentions)):
    prev, cur = mentions[i - 1], mentions[i]
    if prev[2] != cur[2] and _ALTERNATIVE.fullmatch(text[prev[1] : cur[0]]):
      groups[i - 1] = groups.get(i - 1, i - 1)
      groups[i] = groups[i - 1]
  refs: dict[str, tuple[bool, int | None]] = {}
  for i, (_, _, path, strong) in enumerate(mentions):
    old_strong, old_group = refs.get(path, (False, None))
    refs[path] = (old_strong or strong, old_group if old_group is not None else groups.get(i))
    if len(refs) >= MAX_PATHS:
      break
  return [PathRef(p, s, g) for p, (s, g) in refs.items()]


def extract_paths(text: str, workdir: str) -> list[str]:
  """Returns just the paths of `extract_refs` (strong and weak alike)."""
  return [r.path for r in extract_refs(text, workdir)]


# --- Container inspection ---------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Stat:
  """What the container reported for one path (symlinks followed for stats)."""

  kind: str  # f file, d directory, x dangling symlink, - absent
  link: bool  # the path itself is a symlink
  size: int | None
  mtime: int | None
  ctime: int | None
  inode: int | None
  real: str | None  # the resolved path, if the container could resolve it

  @property
  def exists(self) -> bool:
    return self.kind in ("f", "d")

  def unchanged_from(self, before: Stat) -> bool | None:
    """True or False if known, `None` if a field is missing and it is uncertain."""
    if before.kind != self.kind:
      return False
    pairs = [
        (before.size, self.size),
        (before.mtime, self.mtime),
        (before.ctime, self.ctime),
        (before.inode, self.inode),
    ]
    if any(a is not None and b is not None and a != b for a, b in pairs):
      return False  # a known field differs: changed, whatever else is unknown
    if any(a is None or b is None for a, b in pairs):
      return None
    return True


def stat_command(paths: list[str], workdir: str) -> str:
  """Returns a shell script that reports the state of `paths` in the container.

  Output lines: `W<TAB>realpath-of-workdir`, then one
  `P<TAB>kind link size mtime ctime inode<TAB>realpath<TAB>path` per path
  (absent paths included), then `E<TAB>end`. It picks GNU/busybox (`stat -c`) or
  BSD (`stat -f`) syntax, follows symlinks for the stat fields, and prints `?`
  for anything it cannot determine.
  """
  args = " ".join(shlex.quote(p) for p in paths)
  return (
      f"set -- {args}\n"
      "if stat -L -c '%s' / >/dev/null 2>&1; then fmt=c; else fmt=f; fi\n"
      'rp() { realpath -- "$1" 2>/dev/null || readlink -f -- "$1" 2>/dev/null'
      " || echo '?'; }\n"
      f"printf 'W\\t%s\\n' \"$(rp {shlex.quote(workdir)})\"\n"
      'for p in "$@"; do\n'
      '  if [ -L "$p" ]; then l=l; else l=-; fi\n'
      '  if [ -e "$p" ]; then\n'
      '    if [ -d "$p" ]; then k=d; else k=f; fi\n'
      '    if [ "$fmt" = c ]; then\n'
      "      s=$(stat -L -c '%s %Y %Z %i' -- \"$p\" 2>/dev/null)\n"
      "    else\n"
      "      s=$(stat -L -f '%z %m %c %i' -- \"$p\" 2>/dev/null)\n"
      "    fi\n"
      "    [ -n \"$s\" ] || s='? ? ? ?'\n"
      '    r=$(rp "$p")\n'
      '  elif [ "$l" = l ]; then k=x; s=\'? ? ? ?\'; r=\'?\'\n'
      "  else k=-; s='? ? ? ?'; r='?'\n"
      "  fi\n"
      "  printf 'P\\t%s %s %s\\t%s\\t%s\\n' \"$k\" \"$l\" \"$s\" \"$r\" \"$p\"\n"
      "done\n"
      "printf 'E\\tend\\n'\n"
  )


@dataclasses.dataclass
class Listing:
  """Parsed `stat_command` output."""

  workdir_real: str | None = None
  stats: dict[str, Stat] = dataclasses.field(default_factory=dict)
  complete: bool = False  # the closing `E` line was seen


def parse_listing(output: str) -> Listing:
  """Parses `stat_command` output; lines that do not match are ignored."""
  listing = Listing()
  num = lambda s: int(s) if s.isdigit() else None
  for line in output.splitlines():
    if line.startswith("W\t"):
      value = line[2:]
      listing.workdir_real = None if value in ("", "?") else value
    elif line.startswith("E\t"):
      listing.complete = True
    elif line.startswith("P\t"):
      parts = line.split("\t", 3)
      fields = parts[1].split() if len(parts) == 4 else []
      if len(fields) != 6 or fields[0] not in ("f", "d", "x", "-"):
        continue
      real = None if parts[2] in ("", "?") else parts[2]
      listing.stats[parts[3]] = Stat(
          fields[0], fields[1] == "l", num(fields[2]), num(fields[3]),
          num(fields[4]), num(fields[5]), real,
      )
  return listing


def _inside(path: str, root: str) -> bool:
  root = root.rstrip("/") or "/"
  return root == "/" or path == root or path.startswith(root + "/")


# --- Results ----------------------------------------------------------------


@dataclasses.dataclass
class FileCheck:
  """The outcome for one path."""

  path: str
  source: str  # "instruction" (expected deliverable) or "final_message" (claimed)
  state: str  # ok, warning, failed, unchecked or skipped
  format: str = ""
  size: int | None = None
  strong: bool = True
  exists: bool = False
  link: bool = False  # the path itself is a symlink
  uncertain: bool = False  # could not tell an input from a deliverable
  issues: list[Issue] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class VerificationResult:
  """Structured outcome of one verification run."""

  status: str = SKIPPED
  reason: str = ""
  checks: list[FileCheck] = dataclasses.field(default_factory=list)
  elapsed_sec: float = 0.0
  provenance_known: bool = True  # False when the pre-run snapshot failed
  named_paths: int = 0  # paths the instruction names
  unchanged_inputs: int = 0  # of those, existing and untouched by the run

  @property
  def verified(self) -> bool:
    """True only for a clean `passed`: every expected deliverable fully checked."""
    return self.status == PASSED

  def summary(self) -> str:
    """Returns a one-line summary for the trial log."""
    counts: dict[str, int] = {}
    for c in self.checks:
      counts[c.state] = counts.get(c.state, 0) + 1
    parts = [f"{k}={v}" for k, v in sorted(counts.items())]
    parts.append(f"named={self.named_paths}")
    if self.unchanged_inputs:
      parts.append(f"unchanged={self.unchanged_inputs}")
    why = f" ({self.reason})" if self.reason else ""
    return f"{self.status}{why} {' '.join(parts)} in {self.elapsed_sec:.1f}s"

  def to_dict(self) -> dict[str, Any]:
    """Returns a JSON-serialisable form of the result."""
    return dataclasses.asdict(self) | {"verified": self.verified}


def _state(check: FileCheck) -> str:
  issues = check.issues
  if any(i.severity == ERROR for i in issues):
    # an error on a file that may be an untouched input is not a failure
    return "unchecked" if check.uncertain else "failed"
  if any(i.code in UNCHECKED_CODES for i in issues):
    return "unchecked"
  if any(i.severity == WARNING for i in issues):
    return "warning"
  return "ok"


def overall_status(checks: list[FileCheck]) -> str:
  """Combines per-file checks into a status; only expected deliverables count."""
  expected = [
      c for c in checks if c.source == "instruction" and c.state != "skipped"
  ]
  if not expected:
    return NO_DELIVERABLES
  states = {c.state for c in expected}
  if "failed" in states:
    return FAILED
  if "unchecked" in states:
    return PARTIAL
  if "warning" in states:
    return PASSED_WITH_WARNINGS
  return PASSED


class DeliverableVerifier:
  """Verifies the deliverables one task's instruction names.

  Usage, from the harness:
      verifier = DeliverableVerifier(session)
      await verifier.snapshot()            # before the agent runs
      ...                                  # the agent runs
      await verifier.run(final_message)    # before returning the final message
  """

  def __init__(
      self,
      session: Any,
      *,
      timeout_sec: float = VERIFY_TIMEOUT_SEC,
      snapshot_timeout_sec: float = SNAPSHOT_TIMEOUT_SEC,
  ):
    self.session = session
    self.timeout_sec = timeout_sec
    self.snapshot_timeout_sec = snapshot_timeout_sec
    self.workdir: str = posixpath.normpath(session.workdir or "/")
    self.refs = extract_refs(session.instruction, self.workdir)
    self.expected = [r.path for r in self.refs]
    self._ref = {r.path: r for r in self.refs}
    # path -> its Stat before the run; `None` if no snapshot could be taken
    self.before: dict[str, Stat] | None = None
    # path -> (bytes, truncated) of each file V1 read, within MAX_RETAINED_BYTES.
    # Read-only for V2: it never reads the container itself.
    self.contents: dict[str, tuple[bytes, bool]] = {}
    self._retained = 0

  def _in_scope(self, path: str) -> bool:
    """True if `path` may be inspected: inside the workspace, or has "..".

    A path with ".." is resolved by the container; `_check_file` then keeps it
    only if its real location is inside the workspace.
    """
    if ".." in path.split("/"):
      return True
    return any(_inside(path, r) for r in (self.workdir, *EXTRA_ROOTS))

  async def _listing(self, paths: list[str]) -> Listing:
    reply = await self.session.exec(
        stat_command(paths, self.workdir), timeout_sec=15
    )
    if reply.get("exit_code") not in (0, None):
      raise RuntimeError("the stat script failed")
    listing = parse_listing(reply.get("output") or "")
    if not listing.complete:
      raise RuntimeError("the stat output was incomplete")
    return listing

  async def _guard(self, work: Any, budget: float) -> str:
    """Awaits `work` for `budget` seconds, stopping early on task cancel.

    Returns:
      "done", "timeout" or "cancelled". If "done", exceptions from `work` are
      re-raised. A `CancelledError` of the calling task propagates.
    """
    task = asyncio.ensure_future(work)
    stop = asyncio.ensure_future(self.session.cancelled.wait())
    try:
      await asyncio.wait(
          {task, stop}, timeout=budget, return_when=asyncio.FIRST_COMPLETED
      )
      # a request failing because the task was cancelled is a cancel, not an error
      if stop.done() and (not task.done() or task.exception() is not None):
        return "cancelled"
      if task.done():
        task.result()
        return "done"
      return "timeout"
    finally:
      pending = [t for t in (task, stop) if not t.done()]
      for t in pending:
        t.cancel()
      if pending:
        await asyncio.gather(*pending, return_exceptions=True)

  guard = _guard  # public name, for V2 (same cancel/timeout semantics)

  async def snapshot(self) -> None:
    """Records the state of the named paths before the agent runs.

    Never raises. On any failure `self.before` stays `None`, and existing named
    paths are then checked as "provenance unknown": their problems are reported
    but never count as a failure.
    """
    paths = [p for p in self.expected if self._in_scope(p)]
    if not paths:
      self.before = {}
      return
    box: dict[str, Stat] = {}

    async def take():
      box.update((await self._listing(paths)).stats)

    try:
      if await self._guard(take(), self.snapshot_timeout_sec) == "done":
        self.before = box
    except Exception:  # pylint: disable=broad-exception-caught
      self.before = None

  async def run(self, final_message: str) -> VerificationResult:
    """Verifies, logs the result to the trial log, and returns it. Never raises."""
    result = await self.verify(final_message)
    await self._log(result)
    return result

  async def _log(self, result: VerificationResult) -> None:
    try:
      await self.session.log(f"verification: {result.summary()}")
      body = json.dumps(result.to_dict(), default=str)
      await self.session.log(f"verification-result: {body[:15000]}")
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  async def verify(self, final_message: str) -> VerificationResult:
    """Checks the deliverables and returns the result. Never raises."""
    start = time.monotonic()
    result = VerificationResult(
        provenance_known=self.before is not None, named_paths=len(self.refs)
    )
    try:
      await self._verify(final_message, result)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      result.status = ERRORED
      result.reason = type(exc).__name__  # the message could echo file data
    result.unchanged_inputs = sum(
        1 for c in result.checks
        if any(i.code == "unchanged_input" for i in c.issues)
    )
    result.elapsed_sec = round(time.monotonic() - start, 3)
    return result

  async def _verify(self, final_message: str, result: VerificationResult) -> None:
    claimed = [
        r for r in extract_refs(final_message or "", self.workdir)
        if r.path not in self._ref
    ]
    if not self.refs and not claimed:
      result.status = NO_DELIVERABLES
      result.reason = "the instruction names no deliverable file"
      return
    left = self.session.time_left()
    budget = self.timeout_sec
    if left is not None:
      room = left - TIME_RESERVE_SEC  # keep time for the final message
      if room < MIN_BUDGET_SEC:
        result.status = SKIPPED
        result.reason = "not enough task time left"
        return
      budget = min(budget, room)
    outcome = await self._guard(self._check(claimed, result), budget)
    if outcome == "timeout":
      result.status, result.reason = TIMED_OUT, f"over {budget:.0f}s"
    elif outcome == "cancelled":
      result.status, result.reason = CANCELLED, "the task was cancelled"
    else:
      result.status = overall_status(result.checks)
      if not result.provenance_known and self.refs:
        result.reason = "no pre-run snapshot; inputs not told apart"

  async def _check(self, claimed: list[PathRef], result: VerificationResult) -> None:
    items = [(r, "instruction") for r in self.refs]
    items += [(r, "final_message") for r in claimed]
    scope = [r.path for r, _ in items if self._in_scope(r.path)]
    listing = await self._listing(scope) if scope else Listing(complete=True)
    for ref, source in items:
      if self._in_scope(ref.path):
        check = await self._check_file(ref, source, listing)
      else:
        check = FileCheck(ref.path, source, "unchecked", strong=ref.strong)
        check.issues.append(
            Issue(INFO, "not_inspected", "outside the task workspace; not inspected")
        )
      result.checks.append(check)
    self._apply_alternatives(result.checks)

  def _apply_alternatives(self, checks: list[FileCheck]) -> None:
    """If one of "a or b" exists, the absent alternatives are not failures."""
    groups: dict[int, list[FileCheck]] = {}
    for c in checks:
      ref = self._ref.get(c.path)
      if c.source == "instruction" and ref and ref.group is not None:
        groups.setdefault(ref.group, []).append(c)
    for members in groups.values():
      if len(members) > 1 and any(m.exists for m in members):
        for m in members:
          if not m.exists:
            m.issues = [Issue(INFO, "alternative_not_used", "another alternative exists")]
            m.state = "skipped"

  async def _check_file(self, ref: PathRef, source: str, listing: Listing) -> FileCheck:
    path = ref.path
    expected = source == "instruction"
    firm = expected and ref.strong  # only a firm path can fail the task
    ext = posixpath.splitext(path)[1].lower().lstrip(".")
    check = FileCheck(path, source, "ok", format=ext, strong=ref.strong)
    now = listing.stats.get(path)
    wreal = listing.workdir_real
    add = lambda sev, code, msg: check.issues.append(Issue(sev, code, msg))
    if now is None:
      # the script printed nothing for it: never treat that as "missing"
      add(INFO, "stat_unavailable", "the path could not be inspected")
    elif now.kind == "-":
      before = None if self.before is None else self.before.get(path)
      if before is not None and before.exists:
        add(WARNING, "removed_by_run", "existed before the run and is gone now")
      elif firm:
        add(ERROR, "missing_deliverable", "the file does not exist")
      elif expected:
        add(WARNING, "possible_deliverable_missing", "a named file does not exist")
      else:
        add(WARNING, "claimed_but_missing", "the final message names a file that does not exist")
    elif now.kind == "x":
      check.link = True
      add(ERROR if firm else WARNING, "dangling_symlink", "a symlink whose target does not exist")
    else:
      check.exists, check.link = True, now.link
      await self._check_existing(check, now, wreal, expected, firm)
    if not firm:  # weak and claimed paths can only warn
      for issue in check.issues:
        if issue.severity == ERROR:
          issue.severity = WARNING
    if check.state != "skipped":
      check.state = _state(check)
    return check

  async def _check_existing(
      self, check: FileCheck, now: Stat, wreal: str | None, expected: bool, firm: bool
  ) -> None:
    path = check.path
    add = lambda sev, code, msg: check.issues.append(Issue(sev, code, msg))
    dotdot = ".." in path.split("/")
    real = now.real if now.real is not None else (None if dotdot else path)
    roots = [wreal or self.workdir, *EXTRA_ROOTS]
    if real is None or not any(_inside(real, r) for r in roots):
      add(WARNING, "outside_workspace", "resolves outside the task workspace")
      add(INFO, "not_inspected", "not read: it is outside the task workspace")
      return
    indirect = (
        wreal is not None
        and not dotdot
        and _inside(path, self.workdir)
        and real != posixpath.normpath(
            posixpath.join(wreal, posixpath.relpath(path, self.workdir))
        )
    )
    if now.link or indirect:
      add(WARNING, "symlink", "the path is, or passes through, a symlink")
    if now.kind == "d":
      add(ERROR if firm else WARNING, "is_directory", "the path is a directory")
      return
    if expected:
      before = None if self.before is None else self.before.get(path)
      if before is None:
        check.uncertain = True
      elif before.exists:
        same = now.unchanged_from(before)
        if same:
          check.state = "skipped"
          add(INFO, "unchanged_input", "existed before the run and is unchanged")
          return
        check.uncertain = same is None
      if check.uncertain:
        add(INFO, "provenance_unknown", "could not tell an input from a deliverable")
    check.size = now.size
    if now.size == 0:
      add(ERROR, "empty_file", "the file is empty")
    else:
      await self._validate(check)

  async def _validate(self, check: FileCheck) -> None:
    add = lambda sev, code, msg: check.issues.append(Issue(sev, code, msg))
    reply = await self.session.read_result(check.path)
    if not reply.get("ok"):
      add(ERROR, "unreadable", "the file could not be read")
      return
    try:
      data = base64.b64decode(reply.get("content_b64") or "")
    except ValueError:
      add(ERROR, "unreadable", "the file content did not decode")
      return
    if check.size is None:
      check.size = reply.get("size", len(data))
    if not data:
      add(ERROR, "empty_file", "the file is empty")
      return
    truncated = bool(reply.get("truncated"))
    if self._retained + len(data) <= MAX_RETAINED_BYTES:
      self.contents[check.path] = (data, truncated)
      self._retained += len(data)
    try:
      issues = await asyncio.to_thread(formats.validate, check.format, data, truncated)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      add(WARNING, "validator_error", f"the {check.format} check failed: {type(exc).__name__}")
      return
    if issues is None:
      add(INFO, "no_validator", f"no validator for .{check.format}")
      return
    check.issues.extend(issues)
    if truncated and not any(i.code == "partial_read" for i in issues):
      add(INFO, "partial_read", "over 10 MB: only the first 10 MB were checked")
