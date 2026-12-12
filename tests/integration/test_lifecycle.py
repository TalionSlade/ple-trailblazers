"""Integration tests: verification inside the real task lifecycle.

Runs `taskbridge._session` and `harness.solve` against a fake evaluator
(`fakes.FakeEvaluator`) and a fake `pi` executable, so the real protocol code,
Relay, subprocess handling and `done` logic are exercised. Needs `websockets`.
"""

import asyncio
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
  from ple.runtime import harness
  from ple.runtime import taskbridge
except ImportError as exc:  # websockets is not installed
  harness = taskbridge = None
  IMPORT_ERROR = exc

from ple.verification.v1 import verifier as verification
from tests.fixtures import fakes

FAKE_PI = """#!{python}
import json, os, sys
if "--list-models" in sys.argv:
  sys.exit(0)
sys.stdin.read()
if os.environ.get("FAKE_PI_SILENT"):
  sys.exit(1)
for path, hexdata in json.loads(os.environ.get("FAKE_PI_FILES", "{{}}")).items():
  os.makedirs(os.path.dirname(path), exist_ok=True)
  open(path, "wb").write(bytes.fromhex(hexdata))
print(json.dumps({{"type": "message_end", "message": {{"role": "assistant",
    "content": [{{"type": "text", "text": os.environ["FAKE_PI_REPLY"]}}],
    "usage": {{"input": 10, "output": 5}}}}}}), flush=True)
"""
REPLY = "Delivered the report."


@unittest.skipIf(harness is None, "websockets is not installed")
class LifecycleTest(unittest.IsolatedAsyncioTestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.wd = os.path.realpath(self.tmp.name)
    self.addCleanup(self.tmp.cleanup)
    bin_dir = tempfile.TemporaryDirectory()  # kept apart from the task workdir
    self.addCleanup(bin_dir.cleanup)
    self.pi = os.path.join(os.path.realpath(bin_dir.name), "pi")
    with open(self.pi, "w") as f:
      f.write(FAKE_PI.format(python=sys.executable))
    os.chmod(self.pi, os.stat(self.pi).st_mode | stat.S_IEXEC)
    env = {"MODEL_NAME": "fake", "MODEL_BASE_URL": "http://127.0.0.1:9",
           "MODEL_API_KEY": "x", "FAKE_PI_REPLY": REPLY}
    patcher = mock.patch.dict(os.environ, env)
    patcher.start()
    self.addCleanup(patcher.stop)
    for key in ("ANTHROPIC_BASE_URL", "GOOGLE_GEMINI_BASE_URL", "FAKE_PI_SILENT"):
      os.environ.pop(key, None)
    for attr, value in (("PI", self.pi), ("VERIFY", True)):
      p = mock.patch.object(harness, attr, value)
      p.start()
      self.addCleanup(p.stop)

  def evaluator(self, instruction, files=None, **kw):
    os.environ["FAKE_PI_FILES"] = json.dumps(
        {os.path.join(self.wd, n): d.hex() for n, d in (files or {}).items()}
    )
    task = {"type": "task", "protocol": 1, "session": "s", "instruction": instruction,
            "workdir": self.wd,
            "limits": {"agent_timeout_sec": 600, "exec_timeout_sec": 600}}
    return fakes.FakeEvaluator(task, self.wd, **kw)

  async def run_task(self, ev):
    await taskbridge._session(ev, harness.solve)  # pylint: disable=protected-access

  def done_frames(self, ev):
    return [m for m in ev.sent if m["type"] == "done"]

  def verification_logs(self, ev):
    return [m["text"] for m in ev.sent
            if m["type"] == "log" and m["text"].startswith("verification")]

  async def test_valid_deliverable_verified_before_done(self):
    ev = self.evaluator(f"Write {self.wd}/out/report.pdf",
                        {"out/report.pdf": fakes.make_pdf()})
    await self.run_task(ev)
    logs = self.verification_logs(ev)
    self.assertTrue(logs[0].startswith("verification: passed"), logs)
    done = self.done_frames(ev)
    self.assertEqual(len(done), 1)
    self.assertEqual(done[0]["final_message"], REPLY)  # unchanged by verification
    self.assertEqual(ev.sent[-1]["type"], "done")  # nothing after done
    first_log = next(i for i, m in enumerate(ev.sent) if m.get("text", "").startswith("verification:"))
    self.assertLess(first_log, ev.sent.index(done[0]))

  async def test_warning_only_deliverable_is_logged_as_not_verified(self):
    ev = self.evaluator(f"Write {self.wd}/r.json", {"r.json": b"{}"})
    await self.run_task(ev)
    self.assertTrue(
        self.verification_logs(ev)[0].startswith("verification: passed_with_warnings"))
    result = json.loads(self.verification_logs(ev)[1].split(": ", 1)[1])
    self.assertIs(result["verified"], False)
    self.assertEqual(self.done_frames(ev)[0]["final_message"], REPLY)

  async def test_symlink_out_of_the_workspace_is_never_read_over_the_protocol(self):
    outside = tempfile.TemporaryDirectory()
    self.addCleanup(outside.cleanup)
    target = fakes.put(os.path.realpath(outside.name), "secret.csv", "a,b\n1,2\n")
    os.symlink(target, os.path.join(self.wd, "link.csv"))
    ev = self.evaluator(f"Write {self.wd}/link.csv")  # exists before and after
    reads = []
    ev.on_read = reads.append
    await self.run_task(ev)
    self.assertEqual(reads, [])
    self.assertEqual(len(self.done_frames(ev)), 1)

  async def test_only_existing_protocol_messages_are_sent(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a,b\n1,2\n"})
    await self.run_task(ev)
    self.assertLessEqual(set(ev.types()),
                         {"exec", "read_file", "log", "usage", "done"})
    self.assertFalse(any(m["type"] == "write_file" for m in ev.sent))

  async def test_missing_deliverable_is_logged_and_task_still_completes(self):
    ev = self.evaluator(f"Write {self.wd}/report.pdf")  # Pi writes nothing
    await self.run_task(ev)
    self.assertTrue(self.verification_logs(ev)[0].startswith("verification: failed"))
    self.assertEqual(self.done_frames(ev)[0]["final_message"], REPLY)

  async def test_task_without_named_files(self):
    ev = self.evaluator("Write a memo about beam deflection.")
    await self.run_task(ev)
    self.assertIn("no_deliverables_identified", self.verification_logs(ev)[0])
    self.assertNotIn("exec", ev.types())  # no container traffic at all
    self.assertEqual(len(self.done_frames(ev)), 1)

  async def test_internal_verifier_error_leaves_task_behaviour_unchanged(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})
    with mock.patch.object(
        verification.DeliverableVerifier, "_check_file",
        side_effect=RuntimeError("bug")):
      await self.run_task(ev)
    self.assertIn("verification: error", self.verification_logs(ev)[0])
    self.assertEqual(self.done_frames(ev)[0]["final_message"], REPLY)
    self.assertNotIn("error", ev.types())

  async def test_constructor_failure_is_ignored(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})
    with mock.patch.object(verification, "DeliverableVerifier",
                           side_effect=RuntimeError("bug")):
      await self.run_task(ev)
    self.assertEqual(self.verification_logs(ev), [])
    self.assertEqual(self.done_frames(ev)[0]["final_message"], REPLY)

  async def test_switch_off_sends_no_verification_traffic(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})
    with mock.patch.object(harness, "VERIFY", False):
      await self.run_task(ev)
    self.assertEqual(self.verification_logs(ev), [])
    self.assertNotIn("exec", ev.types())
    self.assertEqual(len(self.done_frames(ev)), 1)

  async def test_pi_giving_no_answer_still_errors_without_verifying(self):
    os.environ["FAKE_PI_SILENT"] = "1"
    ev = self.evaluator(f"Write {self.wd}/r.csv")
    await self.run_task(ev)
    self.assertEqual(ev.types().count("error"), 1)
    self.assertEqual(self.done_frames(ev), [])
    self.assertEqual(self.verification_logs(ev), [])

  async def test_cancel_during_verification_still_sends_done_promptly(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"},
                        read_delay=10)
    ev.on_read = lambda msg: asyncio.get_running_loop().call_later(
        0.1, ev.inbox.put_nowait, json.dumps({"type": "cancel", "reason": "timeout"}))
    start = time.monotonic()
    await self.run_task(ev)
    self.assertLess(time.monotonic() - start, 6)
    done = self.done_frames(ev)
    self.assertEqual(len(done), 1)
    self.assertEqual(done[0]["final_message"], REPLY)
    self.assertTrue(
        any("verification: cancelled" in t for t in self.verification_logs(ev)))

  def v2_logs(self, ev):
    return [m["text"] for m in ev.sent
            if m["type"] == "log" and m["text"].startswith("verification-v2")]

  async def test_v2_logs_before_done_and_leaves_message_unchanged(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})
    await self.run_task(ev)
    logs = self.v2_logs(ev)
    self.assertTrue(logs[0].startswith("verification-v2: v2 ok"), logs)
    self.assertIn("engineering=not_established", logs[0])
    json.loads(logs[1].split(": ", 1)[1])
    self.assertEqual(self.done_frames(ev)[0]["final_message"], REPLY)
    self.assertEqual(ev.sent[-1]["type"], "done")
    self.assertLessEqual(set(ev.types()), {"exec", "read_file", "log", "usage", "done"})

  async def test_v2_switch_off_matches_v1_only(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})
    with mock.patch.object(harness, "VERIFY_REQS", False):
      await self.run_task(ev)
    self.assertEqual(self.v2_logs(ev), [])
    self.assertTrue(self.verification_logs(ev)[0].startswith("verification: passed"))

  async def test_v2_internal_error_does_not_change_the_task(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})
    with mock.patch("ple.verification.v2.requirements.extract_requirements", side_effect=RuntimeError("bug")):
      await self.run_task(ev)
    self.assertIn("v2 error", self.v2_logs(ev)[0])
    self.assertEqual(self.done_frames(ev)[0]["final_message"], REPLY)
    self.assertNotIn("error", ev.types())

  async def test_v2_constructor_failure_is_ignored(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})
    with mock.patch("ple.verification.v2.verifier.RequirementVerifier", side_effect=RuntimeError("bug")):
      await self.run_task(ev)
    self.assertEqual(self.v2_logs(ev), [])
    self.assertEqual(len(self.done_frames(ev)), 1)

  async def test_v2_never_overrides_a_v1_failure(self):
    ev = self.evaluator(f"Write {self.wd}/report.pdf")  # Pi writes nothing
    await self.run_task(ev)
    self.assertTrue(self.verification_logs(ev)[0].startswith("verification: failed"))
    result = json.loads(self.v2_logs(ev)[1].split(": ", 1)[1])
    self.assertEqual(result["v1"]["status"], "failed")
    self.assertEqual(result["counts"]["by_status"]["satisfied"], 0)

  async def test_cancel_during_v2_still_sends_done_promptly(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"})

    async def slow(*_a, **_k):
      await asyncio.sleep(30)
    asyncio.get_running_loop().call_later(
        1.0, ev.inbox.put_nowait, json.dumps({"type": "cancel", "reason": "timeout"}))
    with mock.patch("ple.verification.v2.verifier.RequirementVerifier._work", slow):
      start = time.monotonic()
      await self.run_task(ev)
    self.assertLess(time.monotonic() - start, 8)
    self.assertEqual(len(self.done_frames(ev)), 1)

  async def test_verification_timeout_does_not_block_done(self):
    ev = self.evaluator(f"Write {self.wd}/r.csv", {"r.csv": b"a\n1\n"},
                        read_delay=10)
    real = verification.DeliverableVerifier

    def short(session):
      return real(session, timeout_sec=0.5)

    with mock.patch.object(verification, "DeliverableVerifier", short):
      start = time.monotonic()
      await self.run_task(ev)
    self.assertLess(time.monotonic() - start, 6)
    self.assertIn("verification: timed_out", self.verification_logs(ev)[0])
    self.assertEqual(self.done_frames(ev)[0]["final_message"], REPLY)


if __name__ == "__main__":
  unittest.main()
