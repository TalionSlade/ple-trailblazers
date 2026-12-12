# Evaluating V2 (requirement verification)

Status: **methodology only. No measurements exist yet**, and nothing here supports a claim that V2 changes the competition score. V2 is observational: it never alters the agent's output, so any score effect would come only from a later change that acts on its report.

## What is measured, and against what

All labels are made by a person from the **task instruction and the agent's own deliverables**. Never read dev graders, reference files or any task's `tests/`. Keep labels outside git (task content must not be committed).

| Metric | Definition | Function |
|---|---|---|
| Extraction precision / recall | Extracted requirement descriptions vs. a hand-written list of requirements (greedy 1:1, stemmed-word Jaccard >= 0.5) | `verification_metrics.extraction_pr` |
| False-satisfied rate | Gold `missing`, predicted `satisfied` (over gold missing). The costly error: V2 would reassure when it should not | `status_metrics` |
| False-missing rate | Gold `satisfied`, predicted `missing` (over gold satisfied) | `status_metrics` |
| Inconclusive rate | Share of predictions that abstain. Report it next to accuracy, since abstaining is the safe way to look accurate | `status_metrics` |
| Decided accuracy | Correct among non-inconclusive predictions | `status_metrics` |
| Evidence-mapping accuracy | For `satisfied`, whether the top evidence locator is one the labeller accepts | `evidence_accuracy` |
| Latency | `timing` in `verification-v2-result` (`extract_sec`, `evidence_sec`, `judge_sec`, `total_sec`) | trial log |
| Token / API cost | `judge` record in the report, and the `usage` frames; price with `verification_metrics.cost` | trial log |

Gold statuses are only `satisfied`, `missing`, `not_applicable`. The labeller judges "was it addressed", never "is it correct", matching what V2 claims.

## Procedure

1. Pick tasks and fix the sample before looking at V2's output. Label requirements from the instruction, then label each against the deliverables the harness produced.
2. Run with `PLE_VERIFY_DETAIL=0` (default) and compare the trial-log JSON to the labels. Detail logging is for local debugging only.
3. Run deterministic-only and `PLE_VERIFY_LLM=1` on the same artifacts. The difference is the judge's contribution. Report both rates and cost.
4. Report counts with the rates. With few tasks the rates are anecdotes.

## Targets worth watching (not results)

A V2 worth acting on has a near-zero false-satisfied rate on blocking requirements. Rising false-missing from synonym blindness (the matcher is lexical) is expected and is why `missing` is reported as "no lexical evidence". The LLM judge may only raise `inconclusive` to `satisfied`, so it cannot lower false-satisfied protection.

## Known measurement limits

PDF text is read without font maps, so some PDFs yield `unsupported` or low coverage. Images and DWG are never read. Those count as inconclusive, not as errors.
