# Restructuring report (Phase 2)

Date: 2026-12-13. Nothing was committed, pushed, stashed, reset or cleaned.

## Summary
The flat repository became a `src/` layout with the runtime, V1, V2, evaluation and tests separated. V1/V2 algorithms, statuses, thresholds, timeouts, flags, the TaskBridge/Relay/WebSocket code, `submission.yaml` and the evaluation data are unchanged. Moved modules differ from their originals only in import lines, except for two path anchors (`HERE` in `harness.py` and `v2_eval.py`) and the `serve.py` bootstrap. `taskbridge.py` is a 100% pure rename.

## Backup and starting state
- Git HEAD at start (unchanged now): `a94d66d239890a25fabbe2e1a0c1818411eb8f8f`.
- Start status: modified `.gitignore`, `verification_metrics.py`; untracked `dataset_check.py`, `v2_eval.py`, `docs/architecture/`, three docs, `unit_tests/test_dataset_check.py`, `unit_tests/test_v2_eval.py`. (Copy saved in the session scratchpad: `mig/head.txt`, `status.txt`, `tracked.diff`.)
- **Rollback archive:** `/Users/rahulsriram/Desktop/Projects/ple-trailblazers-premove-20261213.tar.gz` (344,884 bytes, 186 entries incl. `.git` and `eval_data/`). Verified by extracting it and running `diff -r` against the repository: identical.

## Final tree
```
serve.py  submission.yaml  requirements.txt  package.json  package-lock.json  task-tools.ts   (root, unchanged except serve.py)
pyproject.toml                                  new, local development only
src/ple/
  __init__.py  paths.py                         paths.py is new
  runtime/{__init__,harness,taskbridge}.py
  verification/
    v1/{__init__,verifier,formats}.py
    v2/{__init__,requirements,evidence,evaluator,judge,report,verifier}.py
evaluation/{__init__,v2_eval,dataset_check,metrics}.py
tests/
  unit/{test_verification,test_requirements_v2,test_metrics,test_v2_eval,test_dataset_check}.py
  integration/{test_lifecycle,test_entrypoint}.py   test_entrypoint is new
  fixtures/fakes.py
docs/{architecture,evaluation}/
eval_data/  eval_out/  (local, gitignored, untouched)
```

## Files moved and renamed
| From | To |
|---|---|
| `harness.py` | `src/ple/runtime/harness.py` |
| `taskbridge.py` | `src/ple/runtime/taskbridge.py` (byte-identical) |
| `verification.py` | `src/ple/verification/v1/verifier.py` |
| `deliverable_formats.py` | `src/ple/verification/v1/formats.py` |
| `requirements.py`, `evidence.py`, `evaluator.py`, `judge.py`, `report.py` | `src/ple/verification/v2/<same name>` |
| `requirement_verification.py` | `src/ple/verification/v2/verifier.py` |
| `verification_metrics.py` | `evaluation/metrics.py` |
| `v2_eval.py`, `dataset_check.py` | `evaluation/` |
| `unit_tests/fakes.py` | `tests/fixtures/fakes.py` |
| `unit_tests/test_*.py` | `tests/unit/` (lifecycle: `tests/integration/test_lifecycle.py`) |
| `docs/verification-v2-*.md`, `docs/v2-annotation-template.json` | `docs/evaluation/` |

Tracked files moved with `git mv` (history kept); untracked ones with `mv`. `unit_tests/` was removed once empty.

## Compatibility decisions
- **`serve.py`** inserts `<its own directory>/src` into `sys.path` (relative to `__file__`, not the working directory), then imports `ple.runtime`. It is the only `sys.path` change. `submission.yaml` is byte-identical.
- **No root `harness.py` wrapper** (it would have broken `patch.object(harness, ...)`).
- **`task-tools.ts` stays at the root**; `node_modules/` is installed there by `npm ci --prefix {src}`. `src/ple/paths.py` derives both from its own location.
- **Imports** use aliases so code bodies and module identity are unchanged.
- **Evaluation** lives outside `src/ple`; nothing under `src/ple` imports `evaluation` or `tests` (enforced by a test).
- Feature flags `PLE_VERIFY`, `PLE_VERIFY_REQS`, `PLE_VERIFY_LLM`, `PLE_VERIFY_DETAIL`: names and defaults unchanged (a test pins them).

## Import and test-code changes
- Every `import x` of a moved module became `from ple.<pkg> import <module> [as x]`; tests import `tests.fixtures.fakes` and `tests.unit.test_*` helpers (cross-test imports preserved).
- String mock targets: `"requirements.extract_requirements"` -> `"ple.verification.v2.requirements.extract_requirements"`; `"requirement_verification.RequirementVerifier"` (two uses) -> `"ple.verification.v2.verifier.RequirementVerifier"`.
- Provenance (D6): `assertIn("evaluator.py", ...)` -> `assertIn("src/ple/verification/v2/evaluator.py", ...)`, plus `assertIsNotNone(...)` so the path must really resolve to the file. Provenance keys are now repo-relative paths.
- Docs, docstrings and messages now name `PYTHONPATH=src python -m evaluation.<tool>`.
- Diff check against the pre-move originals: the only non-import code differences are `harness.HERE`, `v2_eval.HERE`/`CODE_FILES`, `dataset_check` template and guide paths, and the `serve.py` bootstrap.

## Test results
| Run | Result |
|---|---|
| Baseline before moving (Python 3.14.7) | 185 passed |
| After, Python 3.14.7 | **199 passed** (185 existing + 14 new) |
| After, Python 3.12.16 with `websockets==15.0.1` (the production pin) | **199 passed** |

No test was deleted or weakened; the only edited assertions are the provenance key above and the three mock-target strings.

New tests (`tests/integration/test_entrypoint.py`, 14): official files at the root and the old root modules gone; `submission.yaml` and `requirements.txt` contract; `paths` anchoring; Pi fallback and `task-tools.ts` resolution identical from two different working directories with no `pi` on PATH; the real `solve` passes Pi `-e <repo>/task-tools.ts` even when the cwd is elsewhere; flag defaults and overrides; **`python serve.py` started from another directory, with no PYTHONPATH, listens on `$PORT`**; the `serve.py` bootstrap is `__file__`-relative with exactly one `sys.path` insertion; no `src/ple` import of `evaluation`/`tests`; V1 does not import V2; each of the package's modules imports cleanly in a fresh interpreter (circular-import check); importing the runtime loads no evaluation module; evaluation tools import and find their template and guide.

Other checks run: `python -m evaluation.v2_eval --help`; `python -m evaluation.dataset_check check` on local `eval_data` (read-only; 8 pending, as before); `v2_eval` still refuses an incomplete dataset and runs no V2. `eval_data/` is byte-identical to the backup.

## Incident (disclosed)
While adding an import, one of my scripts opened `evaluation/v2_eval.py` for writing before reading it and emptied it. I restored the original from the verified tarball, re-applied the intended edits, and the 185-test baseline then passed. The final file differs from the original only as listed above.

A pre-existing weak spot, not changed here: since the dataset gate was added, `test_cli_rejects_judge_without_credentials` returns 2 because the dataset check fails, not because of the missing credentials. It still passes. Passing `--no-strict` in that test would restore its intent.

## Remaining risks
- **Official startup is not validated.** The kit (`../ple`) is not on this machine, so `kit check`, `eval/run.py`, Docker and Harbor were not run. `python serve.py` starting and listening is tested locally; the real `/opt/harness/src` build is not.
- **`task-tools.ts` and Pi path** are covered by the argv test with a fake Pi, not by a real Pi.
- **Commit required for the kit:** the kit builds from git-tracked files, so `src/`, `evaluation/`, `tests/` and `pyproject.toml` must be committed (your step) before `kit check`.
- `pyproject.toml` is not referenced by `install`; I could not confirm the kit ignores it.
- Artifacts: none exist, so no manifest was invalidated. After the first dev run, further restructuring would invalidate them.

## Commands
```bash
# run as the competition does (needs PORT; no PYTHONPATH)
PORT=8765 python serve.py

# tests (Python 3.12 + websockets==15.0.1 for production parity)
PYTHONPATH=src python -m unittest discover -s tests -t .
PYTHONPATH=src python -m unittest tests.integration.test_entrypoint

# evaluation tools (offline; never run on held-out before calibration is frozen)
PYTHONPATH=src python -m evaluation.dataset_check init
PYTHONPATH=src python -m evaluation.dataset_check check
PYTHONPATH=src python -m evaluation.v2_eval eval_data --split calibration --out eval_out

# optional editable install for local development
pip install -e .
```

## Git state at the end
HEAD `a94d66d239890a25fabbe2e1a0c1818411eb8f8f`. Uncommitted: renames staged by `git mv` plus the modified, new and untracked files listed by `git status`. Nothing committed, pushed, stashed or reset.

## Still pending (environment-dependent)
Official kit startup (`python -m kit check`), `eval/run.py`, a real Pi run, Docker/Harbor.
