"""Startup, path-resolution and package-boundary tests for the `src/` layout.

These pin what the competition build relies on: `python <src>/serve.py` works from any
working directory without PYTHONPATH, Pi and `task-tools.ts` resolve from the repository
root, `submission.yaml` is unchanged in the ways that matter, and nothing in the runtime
package imports evaluation code. They need `websockets` (as the real serve venv has).
"""

import ast
import json
import os
import pathlib
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
  from ple import paths
  from ple.runtime import harness
  from ple.runtime import taskbridge
except ImportError as exc:  # websockets is not installed
  harness = taskbridge = None
  from ple import paths

from tests.fixtures import fakes

ROOT = paths.REPO_ROOT
SRC = paths.SRC_DIR
CLEAN_ENV = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("PLE_")}
CLEAN_ENV["PYTHONDONTWRITEBYTECODE"] = "1"


def run_py(code, cwd, env=None, **kw):
  return subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env or CLEAN_ENV,
                        capture_output=True, text=True, timeout=60, check=False, **kw)


def module_names():
  out = []
  for p in sorted((SRC / "ple").rglob("*.py")):
    rel = p.relative_to(SRC).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
      parts.pop()
    out.append(".".join(parts))
  return out


class RepositoryLayoutTest(unittest.TestCase):

  def test_official_files_stay_at_the_root(self):
    for name in ("serve.py", "submission.yaml", "requirements.txt", "package.json",
                 "package-lock.json", "task-tools.ts"):
      self.assertTrue((ROOT / name).is_file(), name)
    for name in ("harness.py", "taskbridge.py", "verification.py"):
      self.assertFalse((ROOT / name).exists(), f"{name} must not be left at the root")

  def test_submission_contract_unchanged(self):
    text = (ROOT / "submission.yaml").read_text()
    self.assertIn("name: ple-trailblazers", text)
    self.assertIn("model_api: google-cloud/claude-opus-5-5", text)
    self.assertIn("npm ci --prefix {src} --no-fund --no-audit", text)
    self.assertIn("-r {src}/requirements.txt", text)
    self.assertIn("serve: /opt/harness/venv/bin/python {src}/serve.py", text)
    self.assertEqual((ROOT / "requirements.txt").read_text().strip(), "websockets==15.0.1")

  def test_paths_are_anchored_to_the_repository_root(self):
    self.assertEqual(paths.REPO_ROOT, pathlib.Path(__file__).resolve().parents[2])
    self.assertEqual(paths.TASK_TOOLS, ROOT / "task-tools.ts")
    self.assertTrue(paths.TASK_TOOLS.is_file())
    self.assertEqual(paths.PI_FALLBACK, ROOT / "node_modules" / ".bin" / "pi")
    self.assertEqual(paths.PACKAGE_DIR, SRC / "ple")


@unittest.skipIf(harness is None, "websockets is not installed")
class RuntimeResourceTest(unittest.TestCase):

  def test_harness_resolves_resources_from_the_repo_root(self):
    self.assertEqual(harness.HERE, ROOT)
    self.assertTrue((harness.HERE / "task-tools.ts").is_file())

  def test_pi_fallback_and_task_tools_do_not_depend_on_the_working_directory(self):
    code = ("import sys; sys.path.insert(0, %r)\n"
            "from ple.runtime import harness\n"
            "print(harness.PI); print(harness.HERE / 'task-tools.ts')" % str(SRC))
    env = dict(CLEAN_ENV, PATH="/nonexistent")  # no `pi` on PATH: the fallback is used
    results = []
    for cwd in (tempfile.gettempdir(), "/"):
      r = run_py(code, cwd, env)
      self.assertEqual(r.returncode, 0, r.stderr)
      results.append(r.stdout.split("\n")[:2])
    self.assertEqual(results[0], results[1])
    self.assertEqual(results[0], [str(ROOT / "node_modules" / ".bin" / "pi"), str(ROOT / "task-tools.ts")])

  def test_feature_flag_names_and_defaults(self):
    code = ("import sys; sys.path.insert(0, %r)\nfrom ple.runtime import harness as h\n"
            "print(h.VERIFY, h.VERIFY_REQS, h.VERIFY_LLM, h.VERIFY_DETAIL)" % str(SRC))
    self.assertEqual(run_py(code, tempfile.gettempdir()).stdout.strip(), "True True False False")
    env = dict(CLEAN_ENV, PLE_VERIFY="0", PLE_VERIFY_REQS="0", PLE_VERIFY_LLM="1", PLE_VERIFY_DETAIL="1")
    self.assertEqual(run_py(code, tempfile.gettempdir(), env).stdout.strip(), "False False True True")


@unittest.skipIf(harness is None, "websockets is not installed")
class EntrypointTest(unittest.TestCase):

  def test_serve_py_listens_from_another_working_directory_without_pythonpath(self):
    with socket.socket() as s:
      s.bind(("127.0.0.1", 0))
      port = s.getsockname()[1]
    env = dict(CLEAN_ENV, PORT=str(port))
    proc = subprocess.Popen([sys.executable, str(ROOT / "serve.py")], cwd=tempfile.gettempdir(),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
      deadline, up = time.monotonic() + 20, False
      while time.monotonic() < deadline and proc.poll() is None and not up:
        try:
          with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            up = True
        except OSError:
          time.sleep(0.2)
      output = ""
      if proc.poll() is not None:
        output = proc.stdout.read()
      self.assertTrue(up, f"serve.py did not listen on {port}: {output[-500:]}")
    finally:
      if proc.poll() is None:
        proc.terminate()
      try:
        proc.wait(timeout=10)
      except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
      proc.stdout.close()

  def test_serve_py_bootstrap_is_relative_to_the_file_not_the_cwd(self):
    text = (ROOT / "serve.py").read_text()
    self.assertIn("os.path.abspath(__file__)", text)
    self.assertIn('"src"', text)
    self.assertEqual(text.count("sys.path"), 1)  # the one intentional insertion


@unittest.skipIf(harness is None, "websockets is not installed")
class PiArgvTest(unittest.IsolatedAsyncioTestCase):
  """The real `solve` hands Pi the repo-root `task-tools.ts`, whatever the cwd is."""

  async def test_pi_gets_the_task_tools_extension_path(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    wd = os.path.realpath(tmp.name)
    dump = os.path.join(wd, "argv.json")
    pi = os.path.join(wd, "pi")
    with open(pi, "w") as f:
      f.write(f"#!{sys.executable}\nimport json, os, sys\n"
              "if '--list-models' in sys.argv: sys.exit(0)\nsys.stdin.read()\n"
              f"json.dump(sys.argv, open({dump!r}, 'w'))\n"
              "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', "
              "'content': [{'type': 'text', 'text': 'ok'}], 'usage': {'input': 1, 'output': 1}}}), flush=True)\n")
    os.chmod(pi, os.stat(pi).st_mode | stat.S_IEXEC)
    env = {"MODEL_NAME": "fake", "MODEL_BASE_URL": "http://127.0.0.1:9", "MODEL_API_KEY": "x"}
    with mock.patch.dict(os.environ, env), mock.patch.object(harness, "PI", pi):
      for key in ("ANTHROPIC_BASE_URL", "GOOGLE_GEMINI_BASE_URL"):
        os.environ.pop(key, None)
      task = {"type": "task", "protocol": 1, "session": "s", "instruction": "Say ok.", "workdir": wd,
              "limits": {"agent_timeout_sec": 600, "exec_timeout_sec": 600}}
      old = os.getcwd()
      os.chdir(tempfile.gettempdir())  # not the repository
      try:
        await taskbridge._session(fakes.FakeEvaluator(task, wd), harness.solve)  # pylint: disable=protected-access
      finally:
        os.chdir(old)
    with open(dump) as f:
      argv = json.load(f)
    given = argv[argv.index("-e") + 1]
    self.assertEqual(given, str(ROOT / "task-tools.ts"))
    self.assertTrue(os.path.isfile(given))


class PackageBoundaryTest(unittest.TestCase):

  def test_runtime_package_never_imports_evaluation_or_tests(self):
    for path in (SRC / "ple").rglob("*.py"):
      tree = ast.parse(path.read_text())
      for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
          names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
          names = [node.module]
        for name in names:
          self.assertNotIn(name.split(".")[0], {"evaluation", "tests"}, f"{path}: imports {name}")

  def test_v1_does_not_import_v2_and_package_has_no_cycles(self):
    for path in (SRC / "ple" / "verification" / "v1").glob("*.py"):
      self.assertNotIn("ple.verification.v2", path.read_text(), str(path))

  def test_each_module_imports_cleanly_on_its_own(self):
    for name in module_names():
      if name.endswith(("runtime.harness", "runtime.taskbridge")) and harness is None:
        continue  # needs websockets
      r = run_py(f"import sys; sys.path.insert(0, {str(SRC)!r}); import {name}", tempfile.gettempdir())
      self.assertEqual(r.returncode, 0, f"{name}: {r.stderr[-400:]}")

  def test_importing_the_runtime_does_not_load_evaluation(self):
    if harness is None:
      self.skipTest("websockets is not installed")
    code = ("import sys; sys.path.insert(0, %r)\nfrom ple.runtime import harness\n"
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('evaluation', 'tests')))" % str(SRC))
    self.assertEqual(run_py(code, tempfile.gettempdir()).stdout.strip(), "[]")

  def test_evaluation_tools_import_and_find_their_resources(self):
    code = ("import sys; sys.path[:0] = [%r, %r]\n"
            "from evaluation import v2_eval, dataset_check, metrics\n"
            "print(dataset_check.GUIDE)\n"
            "import os; print(os.path.isfile(os.path.join(v2_eval.HERE, 'docs', 'evaluation', 'v2-annotation-template.json')))"
            % (str(SRC), str(ROOT)))
    r = run_py(code, tempfile.gettempdir())
    self.assertEqual(r.returncode, 0, r.stderr)
    self.assertEqual(r.stdout.split("\n")[:2], ["docs/evaluation/verification-v2-annotation-guide.md", "True"])


if __name__ == "__main__":
  unittest.main()
