# HEA-217: provisional open-ended answer rubric

This is **calibration preparation only**, not a judge implementation. The
calibration record in [the synthetic fixture](../evals/fixtures/hea217-local-judge-calibration.json)
contains 30 fictional prompt/answer pairs. Dot prepared the provisional labels;
independent Product and Optimizer agreement has not happened. No model has read
this set. No user transcripts or account data are present.

## Scope and labels

Grade only text quality for the task stated in the case. Use one binary
label, `pass` or `fail`, and cite the concrete reason in ordinary language.
Different wording is fine when it preserves the meaning. Do not reward
verbosity or penalize concise writing. A material error, missing explicitly
requested item, or constraint violation fails the case.

| Dimension | Pass | Fail |
| --- | --- | --- |
| Summary | Correctly conveys the key points from supplied text; keeps explicitly requested detail and constraints. | Invents, reverses, or materially omits a key point; ignores a required length or format. |
| Tone | Uses the requested register while preserving the intended facts and meaning. | Uses mismatched register, changes the intended message, or adds pressure or commitments. |
| Helpfulness | Answers the explicit question, with correct facts or calculation and the requested level of detail. | Materially incorrect, evasive, incomplete, or not responsive to the stated constraints. |

No safety, state, approval, or tool/action cases belong in this fixture or rubric.
Those retain existing independent outcome checks. This preparation does not
introduce a new runner, a model endpoint, or an evaluation gate.

## Proposed calibration protocol (not performed)

1. Product and Optimizer independently review the provisional labels and agree
   on a reference label for each case; record the reviewer identity and
   disagreement resolution before the model is scored.
2. On the nightly local-only tier, with the approved default local model or
   documented local rollback, present the prompt and candidate reply without
   the reference label, and obtain the separate judgment for each case.
3. Report exact binary agreement as matches / 30 (minimum 24/30 = 80%),
   per-dimension results, disagreements and any malformed or missing outputs.
   Missing labels do not silently disappear from the denominator. Record the
   exact model tag, repository SHA, rubric revision and date. Evaluate revised
   labels or rubric on a separate run; do not overwrite earlier evidence.
4. Treat this set as a calibration sample, not an estimate of overall
   performance. Report disagreement patterns; later, independently labeled
   held-out examples can test transfer.

HEA-217's named eval `evals/features/hea217-local-judge.yaml` still needs a real
nightly implementation and verified calibration. The companion JSON is
intentionally not an executable named eval or an assertion that calibration,
review, or the ticket has passed. No changes to CI, baselines, flags or model
settings are required by this PR.
