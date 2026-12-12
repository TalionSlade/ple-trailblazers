# Restructuring plan (Phase 1: audit and proposal only)

Status: **proposal, nothing migrated.** Written 2026-12-13 from a read-only audit. No source file was modified. Baseline: **185 tests pass** (`python -B -m unittest discover -s unit_tests -t .`, Python 3.14.7 locally; production runs Python 3.12).

## 1. Current architecture

Everything is a top-level module in one flat directory. Imports are bare (`import verification`), which works because `python serve.py` puts the script's directory first on `sys.path`.

### Modules and responsibilities
| File | LOC | Role | Imports (project) |
|---|---|---|---|
| `serve.py` | 21 | **Official entrypoint.** `taskbridge.run(harness.solve)` | harness, taskbridge |
| `harness.py` | 381 | Per-task Pi setup, run loop, V1/V2 hooks, `PLE_VERIFY*` flags | taskbridge, verification, requirement_verification, judge |
| `taskbridge.py` | 1528 | Competition protocol: WebSocket server, `Session`, `Relay`, `MCPClient`, cancel/deadline. Vendored from the kit's `sample_submissions/taskbridge.py` | none (websockets) |
| `task-tools.ts` | 197 | Pi extension; loaded by path from `harness.py` (`HERE / "task-tools.ts"`) | n/a |
| `verification.py` | 699 | **V1** orchestration: path extraction, snapshot, containment, statuses | deliverable_formats |
| `deliverable_formats.py` | 437 | **V1** per-format structural validators | none |
| `requirements.py` | 697 | **V2** requirement extraction | verification (V1) |
| `evidence.py` | 1004 | **V2** document extractors + evidence collection | deliverable_formats, requirements |
| `evaluator.py` | 212 | **V2** status rules | evidence, requirements |
| `judge.py` | 292 | **V2** optional LLM judge | evaluator, requirements |
| `report.py` | 124 | **V2** combined report | evaluator, judge, requirements |
| `requirement_verification.py` | 118 | **V2** orchestrator | evaluator, evidence, judge, report, requirements, verification |
| `verification_metrics.py` | 115 | Evaluation-only metrics | requirements |
| `v2_eval.py` | 490 | Evaluation-only runner | dataset_check (lazy), evidence, judge, report, requirement_verification, verification, verification_metrics |
| `dataset_check.py` | 249 | Evaluation-only dataset prep and integrity check | requirements, v2_eval |
| `unit_tests/` | ~2,150 | 7 test files + `fakes.py`, stdlib `unittest` | everything above |

### Dependency graph (extracted with `ast`)
```
serve -> harness -> taskbridge
                 -> verification(V1) -> deliverable_formats
                 -> requirement_verification(V2) -> verification, requirements, evidence, evaluator, judge, report
                 -> judge
requirements -> verification            (V2 reuses V1's extract_refs / NEGATION)
evidence -> deliverable_formats, requirements
verification_metrics -> requirements    (evaluation -> V2)
v2_eval -> dataset_check (lazy, in main), V1, V2, verification_metrics
dataset_check -> v2_eval, requirements
```
Findings: **no cycles at module level** (`v2_eval` <-> `dataset_check` is a lazy import inside `main`, a cycle in spirit). **The runtime never imports evaluation code** today. V2 depends on V1, never the reverse.

### Competition and runtime assumptions (from AGENTS.md, `submission.yaml`, code)
- `submission.yaml`: `install` runs `npm ci --prefix {src}` and `uv pip install -r {src}/requirements.txt`; `serve` is `/opt/harness/venv/bin/python {src}/serve.py`. `{src}` is `/opt/harness/src`, the working directory. **`serve.py`, `submission.yaml`, `requirements.txt`, `package.json` and `package-lock.json` must stay at the repo root.** Only `websockets==15.0.1` is installed in the venv, so all code must be stdlib-only.
- Entry is a **single git commit** with `serve.py` and `submission.yaml` at root. `kit check` confirms files referenced by `serve` are committed and warns on uncommitted changes. `manifest.json` in `artifacts/` hashes all harness files; a later restructure invalidates artifacts, so restructure **before** the first dev run (none exists yet).
- `harness.py` locates Pi and the Pi extension relative to itself: `HERE = Path(__file__).parent`, `PI = HERE/node_modules/.bin/pi`, `HERE/task-tools.ts`. `npm ci --prefix {src}` puts `node_modules` at the repo root. **Moving `harness.py` makes `HERE` wrong unless these two paths are re-anchored to the repo root.**
- Docker, Harbor, the kit and the model proxy are not used by this repo's code. They are exercised only by the kit. MCP, Relay and WebSocket live entirely in `taskbridge.py`.
- Local-only, never committed: `eval_data/`, `eval_out/` (gitignored), `runs/`, `node_modules/`, `.venv/`, `*.env`. `artifacts/` does not exist yet and is written only by `eval/run.py`.

### Tests
Stdlib `unittest`, run with `-s unit_tests -t .`. Facts that affect a move:
- Bare imports of the modules above in every test file.
- **Cross-test imports:** `test_requirements_v2` imports `AsyncCase` from `test_verification`; `test_v2_eval` imports `JudgeTest` from `test_requirements_v2`.
- **String mock targets** that name modules: `"requirements.extract_requirements"`, `"requirement_verification.RequirementVerifier"`, `"requirement_verification.RequirementVerifier._work"` (`test_lifecycle.py`). `mock.patch.object(harness|verification|ve, ...)` calls use objects and follow the import rewrite.
- `test_lifecycle` writes a fake `pi` executable and patches `harness.PI` and `harness.VERIFY`, so `HERE` and `task-tools.ts` are **not** exercised by any test.
- `test_v2_eval` asserts the provenance dict has the key `"evaluator.py"`.
- Path-sensitive code: `v2_eval.HERE`/`CODE_FILES` (hashes module files by name for provenance), `dataset_check.init` (reads `docs/v2-annotation-template.json`), the `GUIDE` doc path string, and doc cross-references.

## 2. Proposed architecture

Adapted from the suggested tree. Directories exist only for real code; `lifecycle.py`, `relay.py`, `agents/`, `tools/mcp/`, `common/`, `scripts/` and `v3/` code are **not** created (nothing to put in them: `Relay`/`MCPClient` are classes inside `taskbridge.py` and splitting a vendored 1.5k-line file is a behaviour risk, not a restructuring).

```
ple-trailblazers/
├── serve.py                  official entrypoint (stays; gains a 2-line src/ path bootstrap, see decision D1)
├── harness.py                compatibility wrapper (optional, decision D2)
├── submission.yaml  requirements.txt  package.json  package-lock.json  task-tools.ts   (unchanged, root)
├── pyproject.toml            NEW: metadata + src layout for local dev (no runtime deps beyond websockets)
├── src/ple/
│   ├── __init__.py
│   ├── runtime/{__init__,harness,taskbridge}.py
│   └── verification/
│       ├── __init__.py
│       ├── v1/{__init__,verifier,formats}.py
│       ├── v2/{__init__,requirements,evidence,evaluator,judge,report,verifier}.py
│       └── (v3/ only as docs/architecture/verification-v3.md, no code)
├── evaluation/{__init__,v2_eval,dataset_check,metrics}.py      evaluation-only; never imported by src/ple
├── tests/
│   ├── unit/{test_verification,test_requirements_v2,test_metrics,test_v2_eval,test_dataset_check}.py
│   ├── integration/test_lifecycle.py
│   ├── fixtures/{__init__,fakes}.py       (+ shared AsyncCase / fake judge, see 4)
│   └── __init__.py
├── docs/{architecture,verification,evaluation}/
├── eval_data/  eval_out/     local, gitignored (untouched)
└── artifacts/                (not present; untouched)
```

Dependency rule after the move: `runtime -> verification.v1, verification.v2`; `v2 -> v1`; `evaluation -> runtime? no, only verification`; **nothing in `src/ple` imports `evaluation`** (enforced by a test that scans imports).

## 3. File-by-file migration mapping

| From | To | Change |
|---|---|---|
| `serve.py` | `serve.py` | stays; imports `ple.runtime.*` (D1) |
| `harness.py` | `src/ple/runtime/harness.py` + root wrapper (D2) | `HERE` re-anchored to repo root; imports updated |
| `taskbridge.py` | `src/ple/runtime/taskbridge.py` | **byte-identical** (git rename); no import changes |
| `task-tools.ts` | stays at root (D3) | none |
| `verification.py` | `src/ple/verification/v1/verifier.py` | import of `formats` only |
| `deliverable_formats.py` | `src/ple/verification/v1/formats.py` | none |
| `requirements.py` | `.../v2/requirements.py` | `import verification` -> V1 path |
| `evidence.py` | `.../v2/evidence.py` | imports |
| `evaluator.py` | `.../v2/evaluator.py` | imports |
| `judge.py` | `.../v2/judge.py` | imports |
| `report.py` | `.../v2/report.py` | imports |
| `requirement_verification.py` | `.../v2/verifier.py` | imports |
| `verification_metrics.py` | `evaluation/metrics.py` | import path; one file, so no `metrics/` package |
| `v2_eval.py` | `evaluation/v2_eval.py` | imports; `HERE`/`CODE_FILES` provenance (R2) |
| `dataset_check.py` | `evaluation/dataset_check.py` | imports; template/guide paths (R3) |
| `unit_tests/*` | `tests/unit`, `tests/integration`, `tests/fixtures` | imports, mock-target strings, cross-test helper moved (R4) |
| `docs/verification-v2-evaluation.md`, `-dataset.md`, `-annotation-guide.md`, `v2-annotation-template.json` | `docs/evaluation/` | path references updated |
| `README.md`, `.gitignore` | in place | layout table, commands |
| `AGENTS.md`, `CLAUDE.md`, `LICENSE`, `.gitattributes`, `package*.json`, `requirements.txt`, `submission.yaml` | unchanged | `CLAUDE.md` `@README.md @AGENTS.md` still valid |

Moves use `git mv` for tracked files (history preserved); untracked files use `mv`. Contents change only where imports or path anchors require it.

## 4. Import changes
- Package imports everywhere: `from ple.verification.v1 import verifier as v1`, etc. No `sys.path` edits inside the package.
- **Only** `serve.py` adds the source directory to `sys.path` (D1), because the official command is `python {src}/serve.py` and `src/ple` is not next to it.
- Tests and evaluation tools run with `PYTHONPATH=src` (documented) or after `pip install -e .`.
- The lazy `dataset_check` import in `v2_eval.main` stays lazy; the cycle is documented, not changed.
- `requirements.py` -> V1 stays the only V2->V1 edge besides the orchestrator.

## 5. Decisions that need your approval
- **D1 (competition-critical): how `src/ple` becomes importable at serve time.**
  - *A (recommended):* `serve.py` inserts `<serve.py dir>/src` at the front of `sys.path` before importing. 2 lines; `submission.yaml` unchanged; behaviour identical. This is the one place the "avoid `sys.path` manipulation" rule is knowingly bent.
  - *B:* change `install` to also `uv pip install {src}` (needs `pyproject.toml` + a build backend fetched at build time). Cleaner imports, but edits `submission.yaml`, adds a build dependency and one more thing to fail in the 30-minute build.
  - *C:* keep `harness.py`/`taskbridge.py` at root and move only verification/evaluation/tests. Lowest risk, but runtime stays flat.
- **D2: root `harness.py` wrapper.** Not needed by the official path (`serve.py` is the entry). Tests patch `harness.PI`/`harness.VERIFY`; a re-export wrapper would make `patch.object(harness, "VERIFY")` patch the wrapper, **not** the module that reads it, silently breaking tests. Recommendation: **no `harness.py` wrapper**; tests import `ple.runtime.harness`. Only `serve.py` remains at the root.
- **D3: `task-tools.ts`.** Recommend it **stays at root** this pass. It is loaded by path and no test covers that path, so a move cannot be verified here.
- **D4: renames.** `verification.py` -> `v1/verifier.py`, `deliverable_formats.py` -> `v1/formats.py`, `requirement_verification.py` -> `v2/verifier.py`, `verification_metrics.py` -> `evaluation/metrics.py` (avoids `verification.v1.verification` and `requirement_verification.verification`). Say if you would rather keep original filenames.
- **D5: baseline checkpoint.** The working tree has uncommitted work (`dataset_check.py`, `v2_eval.py`, tests, docs, edits to `.gitignore`/`verification_metrics.py`). You asked me not to commit. Rollback is simplest from a clean baseline, so either you commit first, or I save a tarball of the working tree outside the repo (e.g. `~/Desktop/Projects/ple-trailblazers-premove.tar.gz`) before starting.

## 6. Compatibility and submission risks
| # | Risk | Severity | Mitigation / status |
|---|---|---|---|
| R1 | `HERE` in `harness.py` points at `src/ple/runtime` after the move: wrong Pi binary and `task-tools.ts` path. **No test covers it.** | **High** | Anchor to repo root (`parents[3]`); add an assertion-style test that the resolved `task-tools.ts` exists and that `node_modules/.bin/pi` resolves to the root `node_modules` path. True end-to-end check needs the kit: **pending** |
| R2 | `v2_eval` provenance hashes files by bare name; `test_v2_eval` asserts key `"evaluator.py"` | Medium | Keys become package-relative paths; that one assertion's literal changes (not weakened: still asserts the evaluator is hashed). **Needs your sign-off** |
| R3 | `dataset_check`/docs reference `docs/v2-annotation-template.json` and the guide path | Low | Update constants and docs; test `init` still produces slots |
| R4 | String mock targets and cross-test imports in `test_lifecycle`/`test_v2_eval`/`test_requirements_v2` | Medium | Update strings to new module paths; move `AsyncCase` and the fake judge into `tests/fixtures`; count must stay 185 and no assertion body changes |
| R5 | `kit check` / evaluator import path at startup (`python {src}/serve.py`, cwd `/opt/harness/src`) | **High** | D1; verify locally with `cd <repo> && python serve.py` import + a port-listen smoke using the real `taskbridge.run`. **Real startup via the kit is pending (kit not on this machine)** |
| R6 | Python 3.12 vs local 3.14 | Medium | Re-run the suite on `/opt/homebrew/bin/python3.12` in a venv with `websockets==15.0.1` (needs network for the install) |
| R7 | Kit builds "what git tracks plus untracked non-ignored files"; new `src/` must be added to git or the build lacks it | Medium | Report it; the commit is yours |
| R8 | `taskbridge.py` is vendored from the kit; moving it hides upstream diffs | Low | Moved byte-identical; recorded in the report |
| R9 | `pyproject.toml` is new; a packaging file could change how `uv pip install -r requirements.txt` behaves | Low | It is not referenced by `install`; `requirements.txt` untouched |

## 7. Migration sequence and rollback
1. (D5) Baseline checkpoint. Re-run the 185 tests and record the count.
2. Create `src/ple/...`, `evaluation/`, `tests/` skeletons.
3. `git mv`/`mv` files per section 3, one group at a time in this order: V1, V2, runtime, evaluation, tests. Update imports after each group and run the suite after each group.
4. `serve.py` bootstrap (D1) and `HERE` re-anchoring (R1).
5. Docs and README path updates; `.gitignore` check.
6. Validation (Phase 5): 185 tests, import smoke, `serve.py` import smoke, no-evaluation-in-runtime scan, flag-default check (`PLE_VERIFY*`), `git diff -M --stat` review, py3.12 run.
7. Report (`restructuring-report.md`).

**Rollback:** every step is a file move plus import edits, so `git mv` history and the baseline checkpoint restore the old tree exactly: `git restore --staged . && git checkout -- . && git clean -fd` against a committed baseline, or untar the checkpoint. Local `eval_data/` and `eval_out/` are never touched by any step (they are gitignored, so `git clean -fd` would not remove them either).

## 8. Not validated in this phase
Everything above is analysis. Not done and not claimed: any move, the 3.12 run, a real `serve.py` startup, `kit check`, `eval/run.py`, Docker/Harbor. The kit (`../ple`) is not present on this machine, so official startup validation will remain **pending** after Phase 5 unless you provide it.

---

## 9. Implementation notes (added after Phase 2)

Executed as approved (D1 A, D2 no wrapper, D3 `task-tools.ts` at root, D4 renames, D5 verified tarball, D6 provenance key). Differences from this plan:

1. **`src/ple/paths.py` added.** Not in section 2; you asked for centralised path resolution. It holds `REPO_ROOT`, `TASK_TOOLS` and `PI_FALLBACK`, all derived from the file's location. `harness.HERE` is now `paths.REPO_ROOT` (same value the old `HERE` had).
2. **Cross-test helpers were not moved into `tests/fixtures`.** Section 4/R4 proposed moving `AsyncCase` and the fake judge. You asked to preserve cross-test imports, so they stay in `tests/unit/test_verification.py` and `tests/unit/test_requirements_v2.py` and are imported from there.
3. **Imports use aliases** (for example `from ple.verification.v1 import verifier as verification`), so code bodies and `mock.patch.object(...)` targets are untouched and module identity is preserved.
4. **No `docs/verification/` folder** (nothing belongs in it) and no `evaluation/metrics/` package (one file).
5. **`pyproject.toml` added** (local development only; not used by `submission.yaml`).
6. **Tests and evaluation tools need `PYTHONPATH=src`**, or `pip install -e .`.
