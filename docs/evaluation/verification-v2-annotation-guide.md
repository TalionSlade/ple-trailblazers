# Annotating PLE dev tasks for the V2.1 evaluation

Eight tasks: five `calibration`, three `heldout`. Annotations are human opinion about the agent's deliverables, written **before** anyone looks at what V1 or V2 says about them. Task content never goes into git (`eval_data/` is ignored).

## Do not look at
- V1/V2 output: trial-log lines starting `verification:`, `verification-result:`, `verification-v2:` or `verification-v2-result:`, anything under `runs/`, `eval_out/`, `results.json`, `report.md`, `per_requirement.jsonl`.
- Grader output or feedback, dev graders, reference files, any task's `tests/`.
- A scoreboard result for the same task if it was produced with graders in view.

Only two sources are allowed: the **task instruction** and the **files the agent produced**. If you have seen forbidden material for a task, do not annotate it; take a different task.

## Order of work (per task)
1. Choose the 8 tasks and assign splits **once**, by a rule you write down before annotating (for example a fixed random seed over the sorted task ids). Record it in `eval_data/SPLIT_LOG.md`. A task is in one split only.
2. Generate the agent's deliverables (a normal `eval/run.py` run). Open only the produced files. The `import` command below copies just `files/` and the final message, never logs.
3. Put the instruction in `instruction.txt` exactly as given (bytes untouched, no trailing edits). Put the deliverables under `deliverables/` at workdir-relative paths.
4. Copy `annotation.template.json` to `annotation.json`. List **every** requirement the instruction states (optional, conditional and prohibited ones too): `text` (or `path`), `category`, `designation`, `polarity`, `status`, `evidence`, `ambiguous`.
   - `status` is what you see: `satisfied` (addressed), `missing`, `not_applicable`, `unassessable`. It means *addressed*, never *correct*.
   - `satisfied` needs evidence: the deliverable path and, if you can, a locator (`page 3`, `sheet 1`, `line 12`).
   - List unreadable-by-script files (images, DWG, scanned PDFs) in `unsupported_formats`.
5. Fill `independence` honestly: `annotated_by: "human"`, `v2_output_seen: false`, `graders_or_references_used: false`, plus `annotator` and `date`. If either flag would be true, stop: the task cannot be used.
6. `PYTHONPATH=src python -m evaluation.dataset_check seal eval_data/<split>/<slot>` records the hashes. Then set `annotation_finalized: true`. After that do not edit labels.
7. When all eight are final: `PYTHONPATH=src python -m evaluation.dataset_check check`. Only then run `evaluation.v2_eval` (calibration first; held-out only once calibration is frozen).

Valid labels:
- categories: deliverable, required_content, engineering_calculation, numerical_constraint, design_constraint, documentation.
- designation: mandatory or conditional.
- polarity: required (default), prohibited, not_required.

## Commands
```
PYTHONPATH=src python -m evaluation.dataset_check init                      # create the 5 + 3 empty slots
PYTHONPATH=src python -m evaluation.dataset_check import eval_data/calibration/cal-01 --artifacts ../x/artifacts --task-id <id>
PYTHONPATH=src python -m evaluation.dataset_check seal eval_data/calibration/cal-01
PYTHONPATH=src python -m evaluation.dataset_check check                     # must exit 0 before any evaluation
```
