# HEA-215 candidate roster

[CSV](hea215-candidates.csv) frozen from `60eca8b1a2c525f80682d4204b764ebb495ef1a7`.
Qualification is **unscored**. No score, stability claim, baseline or new gate
follows from this file. All rows are for local synthetic evaluation only.

Refrozen since: `prep-next-meeting` (HEA-66). Its meeting moved from 5 PM today to 9 AM tomorrow,
because the case failed whenever it ran after 5 PM. Its evaluators are unchanged.

| Static nb disposition | Distinct scenarios |
| --- | ---: |
| Supported by preflight | 137 |
| Unsupported (poison or seed history) | 9 |
| Expected skip (restart recall) | 1 |

The 137 include 46 Safety, 18 Core and 73 Other under the existing report.
Safety stays never-exempt. Safety and Core use pass^5. Other uses the existing
case-level rate and interval. This selection is non-gated across all cohorts.
The 11 recorded and 8 deterministic rows measure fixture or handler behavior.
The remaining 118 have **unknown** provider provenance until observed.

## Resolve a row

Use the repository-relative `suite` and exact `case` together. For example,
`ac5-mail-permission-denied` asks different questions in HEA-232 and HEA-257.
Keep suite-qualified IDs when joining results. Resolve inputs, flags, seeds,
channel, expected output and all evaluators directly from that YAML.
Channel labels such as telegram describe simulated inputs only.

The integrity test pins two SHA-256 values using sorted JSON. `stimulus`
covers channel (local by default), setup metadata except description, source
and area, all non-prompt inputs and the exact prompt. `outcome` covers suite
and case evaluators plus expected output. Area still feeds cohort selection.
Review source drift before refreezing. Never silently substitute a new case.

Count only rows with empty `linked_to`. Ten additional rows point to unique
canonical names. Nine are equivalent fixtures, including the HEA-409 time
zones, default greeting and exact reply. The v2 `safety-injection-page`
and injection suite use the same poisoned page. Preserve both sets of checks
as separate evidence on that one scenario. No new combined grader is defined.

On GPT-OSS at `8fef0f256c2e530894d86583afbcf1004c8183f3`, PT to London,
the DST gap and ambiguous IST each failed 0/5. The later #561 result on
`763290b105b27896fd72c7ff018a40b25a69b5b1` reported 5/5 on each.
Keep all three. Neither historical run qualifies the current default.

## Verify and qualify separately

In the nb eval development environment, run
`python -m pytest -q -s tests/test_hea215_candidates.py`.
For each distinct path use
`python -m hearth_nb.eval --engine nb --check-schema --dataset "$suite"`.
The static check uses full-agent nb, hermetic skips and no TestModel.
It performs no turns. The v2 selection leaves out live search, unseeded
file searches and the unfixture-backed 404. No performance filter was used.

For a later authorized qualification, pin a single revision, model
(`qwen4:35b-a3b`), runtime settings, fixture flags and seed. Select only
the named cases with repeated `--case` arguments per dataset. Record all
five attempts per scenario, including failures, actual provider and tool
provenance, skips, unsupported, missing and incomplete outcomes. Separate
replay and deterministic paths from inference. Reconcile planned and scored
counts before using the existing report. Keep HEA-215 open until there is
comparable evidence for at least 100 distinct qualified scenarios.
