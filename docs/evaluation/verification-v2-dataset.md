# V2 evaluation dataset (schema v1)

Keep datasets **outside git** (`eval_data/` and `eval_out/` are ignored): they hold task content, which AGENTS.md says never to retain or log. Never read dev graders, reference files or any task's `tests/` while annotating.

```
eval_data/<calibration|heldout>/<slot>/   (5 + 3 slots, see verification-v2-annotation-guide.md; a flat eval_data/<task>/ still loads, for fixtures)
  annotation.json      the human labels (template: docs/evaluation/v2-annotation-template.json)
  instruction.txt      the task instruction, verbatim
  deliverables/<path>  what the agent produced, at workdir-relative paths
  inputs/              optional: files present before the run (not deliverables)
  final_message.txt    optional: the agent's final message
```

Also required by `PYTHONPATH=src python -m evaluation.dataset_check check`: `source_task_id`, `annotation_finalized: true`, `independence.annotator` and `.date`, no `<...>` placeholders. `evaluation.v2_eval` runs this check first and refuses an incomplete dataset (`--no-strict` is for fixtures only).

## Annotation fields
- `split`: `calibration` (used to look at failures and tune), `heldout` (touched once, after calibration is frozen; the runner needs `--allow-heldout`), `fixture` (pipeline tests only).
- `instruction_sha256`, `deliverables{path: sha256}`: checked at load, so the evaluated bytes are the annotated bytes.
- `independence`: `annotated_by: "human"`, `v2_output_seen: false`, `graders_or_references_used: false`. The runner rejects anything else. Annotate **before** running V2 on the task.
- `requirements[]`: `id`, `text` (or `path` for a deliverable), `category` (V2's category names), `designation` (`mandatory`/`conditional`), `polarity`, `status`, `evidence[{path, locator?}]`, `ambiguous`, `notes`.
- `status` (what the human sees in the deliverables): `satisfied` (addressed), `missing`, `not_applicable`, or `unassessable` (human cannot tell, or the content is in an unreadable format; excluded from status metrics). It means *addressed*, never *engineeringly correct*.
- `unsupported_formats`: deliverables the human could read but a stdlib extractor cannot (images, DWG, scanned PDFs).
- Record every requirement the instruction states, including optional and conditional ones, so recall is meaningful.

## Running
`PYTHONPATH=src python -m evaluation.v2_eval eval_data --split calibration --out eval_out` (add `--judge --price-in P --price-out P` for the LLM experiment; prices are yours to supply). Outputs: `results.json`, `per_requirement.jsonl`, `report.md`, with commit, code hashes, thresholds and judge config recorded.

## Metrics, kept apart
- **Extraction**: predicted vs gold requirement (matched one-to-one by deliverable path or word overlap >= 0.4). Precision and recall.
- **Classification**: category and designation accuracy on matched pairs.
- **Status**: false-satisfied, false-missing, inconclusive, decided accuracy on matched, assessable pairs, with a confusion table and per-category rows. Gold requirements V2 never extracted are listed as `unmatched_gold`, not counted as status errors.
- **Evidence mapping**: for predicted `satisfied`, whether the top evidence falls in the human's evidence (path, and locator if given).
- **Judge experiment**: status changes, false satisfaction introduced, extra tokens, cost, latency.

Do not change the 0.4 threshold, or V1/V2 rules, to improve a number. Calibrate on the `calibration` split, freeze, then run `heldout` once.
