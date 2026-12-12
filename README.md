# ple-trailblazers

Our entry for the Kaggle hackathon [Google – Agent Harness on Physical-Engineering's Last Exam](https://www.kaggle.com/competitions/physical-engineerings-last-exam) (PLE). We build an agent harness and pair it with one Google-sponsored model. It is graded on real engineering tasks: calculation packages, design reviews, drawings, IFC models and memos.

**Deadline: 5 Jan 2027, 23:59 UTC** (6 Jan, 05:29 IST). By then we need one Kaggle Writeup (at most 2,000 words) that points at a single commit of this repo, with `artifacts/` from a full dev-set run.

## Where things stand

This repo starts from the kit's `pi-opus` sample, unchanged except for the entry name. That is the [Pi](https://github.com/badlogic/pi-mono) coding agent 1.1.0 on `google-cloud/claude-opus-5-5`, taken from [google-research/ple](https://github.com/google-research/ple) at commit `5cf736f`. The same harness is the official [submission template](https://github.com/physical-engineerings-last-exam/submission-template), so it is the baseline to beat:

| Source | Dev score (29 tasks) | Cost / task | Time / task |
|---|---|---|---|
| Template's published `artifacts/` (1 run) | 0.491 | – | – |
| ple-bench.com dev leaderboard, Pi + Opus 5.5 (mean of 3 runs) | 0.474 | ≈ $13.30 | ≈ 71 min |
| Best published pair: Gemini 4 Neon + Hermes Agent | 0.599 | ≈ $13.00 | ≈ 61 min |

Costs are at list prices. A full dev pass of this harness is roughly 29 × $13 ≈ $385 in model calls. The harness design is still open and will be decided in our ideation session.

## Layout

Run from the repo root. Tests and evaluation tools need `src/` on the path:

```bash
PYTHONPATH=src python -m unittest discover -s tests -t .
PYTHONPATH=src python -m evaluation.dataset_check check
PYTHONPATH=src python -m evaluation.v2_eval eval_data --split calibration
python serve.py            # as the competition does: needs PORT, no PYTHONPATH
```

| File | Purpose |
|---|---|
| `submission.yaml` | Entry name, `model_api`, and the install and serve commands |
| `serve.py` | WebSocket entrypoint, `taskbridge.run(harness.solve)`. Adds `src/` to `sys.path` (relative to itself), then imports the `ple` package |
| `src/ple/runtime/harness.py` | Per-task Pi setup and the run loop. Prompt (`NOTE`), reasoning level (`THINKING`), retry settings, and fallback limits for models Pi doesn't know (`UNKNOWN_MODEL`) |
| `src/ple/runtime/taskbridge.py` | The competition protocol and the local relay to the task container (the kit's file, unchanged) |
| `src/ple/paths.py` | Where `task-tools.ts` and `node_modules/.bin/pi` live, derived from the file's location, never the working directory |
| `task-tools.ts` | Points Pi's `read`, `write`, `edit` and `bash` at the task container. Stays at the root |
| `src/ple/verification/v1/` | `verifier.py`, `formats.py`: structural deliverable checks run after Pi and before `done`. They only write to the trial log. `PLE_VERIFY=0` switches them off for A/B runs |
| `src/ple/verification/v2/` | `requirements.py`, `evidence.py`, `evaluator.py`, `judge.py`, `report.py`, `verifier.py`: extract requirements from the instruction, find evidence in the deliverables V1 read, grade each `satisfied`/`missing`/`inconclusive`/`not_applicable`. Log only. `PLE_VERIFY_REQS=0` switches it off; `PLE_VERIFY_LLM=1` adds a bounded model judge. Completeness is not engineering correctness |
| `evaluation/` | Offline only, never imported by `src/ple`: `v2_eval.py` runner, `dataset_check.py`, `metrics.py`. Docs in `docs/evaluation/`. `eval_data/` and `eval_out/` stay local and gitignored |
| `tests/` | Stdlib `unittest`: `unit/`, `integration/` (lifecycle, entrypoint, paths), `fixtures/`. See the commands below; the integration tests need `websockets` |
| `docs/architecture/` | The restructuring plan and report |
| `package.json`, `package-lock.json` | Pi 1.1.0 and its dependencies, pinned |
| `AGENTS.md` | The organizers' build-and-check guide for coding agents (from ple-bench.com/agents.md) |
| `artifacts/` | Not here yet. Written only by `eval/run.py`, never by hand |

Note: Pi 1.1.0's model catalog predates Gemini 4 Argon, so Argon falls back to `UNKNOWN_MODEL`. Set its limits there and leave `reasoning` unset, or Argon answers `400`. See the kit's `sample_submissions/pi-opus/README.md`. Check the Gemini 4 models added on 23 Nov the same way before switching to one.

## Setup

Clone this repo next to the competition kit:

```bash
git clone https://github.com/google-research/ple
git clone https://github.com/TalionSlade/ple-trailblazers
```

You need:
- Docker and [uv](https://docs.astral.sh/uv/).
- Harbor: `uv tool install harbor==0.20.0 --with websockets`.
- On Windows, the kit says to run everything inside WSL 2 with both repos on the Linux filesystem.
- Dev-set access: accept the terms on the [dataset page](https://huggingface.co/datasets/google/physical-engineerings-last-exam), then set `HF_TOKEN`.
- A model endpoint. Either:
  - start the kit's Vertex AI proxy in your own Google Cloud project (`kit/model_proxy/start.sh`, billed to that project; see `docs/models.md`), or
  - use a self-hosted model through `openai-compatible/` (see `docs/local-models.md`).

  Kaggle allows dev runs on a personal or local model as long as the writeup names the model and judge we used.

From `ple/`:

```bash
uv run python -m kit check ../ple-trailblazers                  # schema, build, model, listen, smoke
uv run python eval/run.py ../ple-trailblazers --tasks <task-id> # run and grade one dev task
uv run python eval/run.py ../ple-trailblazers                   # full dev set, writes artifacts/
uv run python -m kit artifacts ../ple-trailblazers              # validate artifacts/ as the evaluator does
```

**Machine size.** `eval/run.py` sizes each parallel slot for the largest selected task: 6 CPUs and 16.25 GB for the full dev set. Task containers need 4, 8 or 12 GB, plus 4.25 GB for the serve stack. A 16 GB laptop can debug the 4 GB tasks one at a time, but not the five 12 GB tasks. Run full passes on a bigger Linux box.

## Team rules

- **Fair play.**
  - Never read or use dev graders, reference files or anything under a task's `tests/`.
  - No logic that recognises specific tasks.
  - `artifacts/` comes only from `eval/run.py`, run on the harness at the same commit. Organizers re-run a dev sample live and disqualify entries that don't reproduce.
- **No keys in git.** Stage 2 runs on Google's key, so the entry needs none. `*.env` is gitignored; keep local keys in those files.
- **No dataset files in git.** Task content belongs only in `artifacts/`. The data is for competition use only.
- **Kaggle team.**
  - Up to 5 people, one submission per team.
  - Code and data may be shared privately only within the merged Kaggle team. Merge before anyone outside it sees this repo while it is private.
  - The repo must be public at competition close.
- **Log every harness change with its dev-score delta.** The writeup rubric's biggest items need evidence:
  - ablations in the form "added X, score went from A to B" (25 pts)
  - a comparison across at least two models (15 pts)
  - a score-vs-compute curve (20 pts)

## Licence

Apache-2.0 (see `LICENSE`), as in the kit's samples. Kaggle's winner licence is Apache-2.0 or MIT for code and CC BY 4.0 for the writeup.
