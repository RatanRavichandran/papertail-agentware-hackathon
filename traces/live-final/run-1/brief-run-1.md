# EvidencePulse reading brief, run 1


- Mode: live
- Model: `claude-haiku-5-5`
- Run state: completed
- Model calls: 35; cost US$0.0196

## What changed

No claim changed.

## Follow-up investigation

None.

## Retraction check

- Papers checked by every source in this run: 9
- Notices found: none

## Needs review

- cannot_compare, claim `LIVE-AEYEDS-1`, PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: `Cannot compare: these fields differ from the claim or are not stated: setting, threshold, unit. Tried: read open-access full text: 23 section(s); model's calls: list_sections, read_section s18, read_section s8, read_section s5, read_section s3, read_section s19, stopped at the limit of 6 tool calls;...`
- cannot_compare, claim `LIVE-EYEART-1`, PMID 41991402 `Comparative assessment of diagnostic agreement between artificial intelligence and general practitioners in diabetic retinopathy screening using non-mydriatic fundus photography.`: `Cannot compare: these fields differ from the claim or are not stated: condition, threshold, unit. Tried: full text not available (open-access full text).`
- cannot_compare, claim `LIVE-EYEART-1`, PMID 41399713 `Design and validation of a responsible artificial intelligence-based system for the referral of diabetic retinopathy patients.`: `no sensitivity/specificity for EyeArt found in the abstract; full text not available. Tried: full text not available (open-access full text).`
- cannot_compare, claim `LIVE-IDXDR-1`, PMID 42397780 `Evaluation of the Efficacy of Artificial Intelligence-Based Screening for Diabetic Retinopathy in a Predominantly Non-White Population.`: `Cannot compare: these fields differ from the claim or are not stated: condition, setting, threshold, unit. Tried: read open-access full text: 16 section(s); model's calls: list_sections, read_section s8, read_section s2, read_section s4, read_section s10, read_section s15, stopped at the limit of 6 ...`
- cannot_compare, claim `LIVE-IDXDR-1`, PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: `Cannot compare: these fields differ from the claim or are not stated: condition, setting, threshold, unit. Tried: read open-access full text: 14 section(s); model's calls: list_sections, read_section s7, read_section s3, read_section s8, read_section s4, finish; read sections s3, s4, s7, s8; extract...`

## Papers filed

- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: filed, screening: `The document reports prospective studies evaluating the sensitivity and specificity of AEYE-DS for detecting more-than-mild diabetic retinopathy, which is diagnostic accuracy of a watched system.`; `LIVE-AEYEDS-1` cannot_compare
- PMID 42373309 `Real-world integration of an autonomous artificial intelligence system for diabetic retinopathy screening in an endocrinology outpatient clinic.`: excluded, `not an accuracy evaluation of a watched system: The document reports real-world deployment, imageability, and referral outcomes of AEYE-DS but does not evaluate its diagnostic accuracy such as sensitivity or specificity, since confirmatory exams were incomplete and no accuracy metrics are reported.`
- PMID 42736648 `AI Frameworks for the Early Detection and Management of Diabetic Retinopathy: A Real-World Application.`: excluded, `not an accuracy evaluation of a watched system: This is a narrative review that only mentions IDx-DR and EyeArt in passing without reporting any diagnostic accuracy evaluation of them.`
- PMID 41991402 `Comparative assessment of diagnostic agreement between artificial intelligence and general practitioners in diabetic retinopathy screening using non-mydriatic fundus photography.`: filed, screening: `The document reports a cross-sectional evaluation of EyeArt's diagnostic accuracy for diabetic retinopathy, including sensitivity, specificity, and agreement against an ophthalmologist reference standard.`; `LIVE-EYEART-1` cannot_compare
- PMID 41399713 `Design and validation of a responsible artificial intelligence-based system for the referral of diabetic retinopathy patients.`: filed, `no sensitivity/specificity for EyeArt found in the abstract; full text not available`, screening: `The document reports a head-to-head evaluation of RAIS-DR against the watched system EyeArt, including patient-level F1, accuracy and specificity comparisons for referable DR screening.`
- PMID 42651356 `QAI/ML-SaMD: A Hybrid Health-Technology Quantifiable Quality Metric for Artificial Intelligence/Machine Learning-Based Software as a Medical Device.`: excluded, `not an accuracy evaluation of a watched system: The document introduces a composite quality metric for AI/ML SaMD and applies it to IDx-DR as a case study, but it does not report diagnostic accuracy metrics such as sensitivity or specificity for the system.`
- PMID 42397780 `Evaluation of the Efficacy of Artificial Intelligence-Based Screening for Diabetic Retinopathy in a Predominantly Non-White Population.`: filed, screening: `The document reports a retrospective evaluation of the diagnostic accuracy (sensitivity, specificity, predictive values) of LumineticsCore, which is the other name of the watched system IDx-DR.`; `LIVE-IDXDR-1` cannot_compare
- PMID 42082068 `Auto Machine Learning for Diabetic Retinopathy Screening: A Head-to-Head Multiplatform Comparison Against Human Graders and IDx-DR.`: excluded, `not an accuracy evaluation of a watched system: The document benchmarks AutoML platforms (Vertex AI, Rekognition, Canvas, AutoGluon, etc.) and uses IDx-DR only as a reference/comparator for agreement, not as an evaluated system with its own diagnostic accuracy metrics like sensitivity or specificity...`
- PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: filed, screening: `The document is a prospective study reporting sensitivity and specificity of IDx-DR, a watched system, for detecting diabetic retinopathy.`; `LIVE-IDXDR-1` cannot_compare

## Full text

- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: 3 new result(s). Tried: `read open-access full text: 23 section(s)`, `model's calls: list_sections, read_section s18, read_section s8, read_section s5, read_section s3, read_section s19, stopped at the limit of 6 tool calls`, `read sections s3, s5, s8, s18, s19`, `extracted 3 result(s) from that text`
- PMID 41991402 `Comparative assessment of diagnostic agreement between artificial intelligence and general practitioners in diabetic retinopathy screening using non-mydriatic fundus photography.`: 0 new result(s). Tried: `full text not available (open-access full text)`
- PMID 41399713 `Design and validation of a responsible artificial intelligence-based system for the referral of diabetic retinopathy patients.`: 0 new result(s). Tried: `full text not available (open-access full text)`
- PMID 42397780 `Evaluation of the Efficacy of Artificial Intelligence-Based Screening for Diabetic Retinopathy in a Predominantly Non-White Population.`: 1 new result(s). Tried: `read open-access full text: 16 section(s)`, `model's calls: list_sections, read_section s8, read_section s2, read_section s4, read_section s10, read_section s15, stopped at the limit of 6 tool calls`, `read sections s2, s4, s8, s10, s15`, `extracted 1 result(s) from that text`
- PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: 1 new result(s). Tried: `read open-access full text: 14 section(s)`, `model's calls: list_sections, read_section s7, read_section s3, read_section s8, read_section s4, finish`, `read sections s3, s4, s7, s8`, `extracted 1 result(s) from that text`

## Values rejected by verification

- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 2, `sensitivity` = `0.92`, `the quote does not state 0.92 as the sensitivity`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 2, `specificity` = `0.94`, `the quote does not state 0.94 as the specificity`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 3, `sensitivity.ci_low` = `0.8`, `the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 3, `sensitivity.ci_high` = `0.97`, `the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 3, `specificity` = `0.89`, `the quote does not state 0.89 as the specificity`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 5, `sensitivity.ci_low` = `0.79`, `after reading full text: the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 5, `sensitivity.ci_high` = `0.97`, `after reading full text: the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 5, `specificity.ci_low` = `0.9`, `after reading full text: the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 5, `specificity.ci_high` = `0.96`, `after reading full text: the quote does not give both bounds as a 95% confidence interval`
- PMID 41991402 `Comparative assessment of diagnostic agreement between artificial intelligence and general practitioners in diabetic retinopathy screening using non-mydriatic fundus photography.`: result 3, `sensitivity` = `1.0`, `the quote does not state 1.0 as the sensitivity`
- PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: result 2, `unit` = `patient`, `after reading full text: the passage also speaks of another unit`
- PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: result 2, `reference_standard` = `mydriatic fundus examination`, `after reading full text: quote is not in the source`

## Failed

None.

## Abandoned after three attempts

None.

## Still queued

None.

## Searches

- `AEYE-DS`, 2025-11-28 to 2026-11-28: found 2, newly queued 2.
- `EyeArt`, 2025-11-28 to 2026-11-28: found 3, newly queued 3.
- `IDx-DR`, 2025-11-28 to 2026-11-28: found 5, newly queued 4.

## Not read

None.

## Unreadable drop-folder files

None.

## Unresolved

- Claim `LIVE-EYEART-1`: paper 4 cannot be compared and its full text was not read (recorded in run 1); next retry by a run from 2026-11-29 22:09 UTC (0 of 2 retries used).
- Claim `LIVE-EYEART-1`: paper 5 cannot be compared and its full text was not read (recorded in run 1); next retry by a run from 2026-11-29 22:09 UTC (0 of 2 retries used).
- Open review tasks in total: 5
