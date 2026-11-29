# EvidencePulse reading brief, run 1


- Mode: live
- Model: `claude-haiku-5-5`
- Run state: completed
- Model calls: 55; cost US$0.0290

## What changed

No claim changed.

## Follow-up investigation

None.

## Retraction check

- Papers checked by every source in this run: 15
- Notices found: none

## Needs review

- cannot_compare, claim `LIVE-AEYEDS-1`, PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: `Cannot compare: these fields differ from the claim or are not stated: setting, threshold, unit. Tried: read open-access full text: 23 section(s); model's calls: list_sections, read_section s18, read_section s19, read_section s8, read_section s9, finish; read sections s8, s9, s18, s19; extracted 3 re...`
- cannot_compare, claim `LIVE-EYEART-1`, PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: `Cannot compare: these fields differ from the claim or are not stated: condition, setting, threshold, unit. Tried: read open-access full text: 45 section(s); model's calls: list_sections, read_section s29, read_section s28, read_section s9, read_section s38, read_section s39, stopped at the limit of ...`
- cannot_compare, claim `LIVE-IDXDR-1`, PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: `Cannot compare: these fields differ from the claim or are not stated: condition, setting, threshold, unit. Tried: read open-access full text: 45 section(s); model's calls: list_sections, read_section s29, read_section s28, read_section s9, read_section s38, read_section s39, stopped at the limit of ...`
- cannot_compare, claim `LIVE-EYEART-1`, PMID 41991402 `Comparative assessment of diagnostic agreement between artificial intelligence and general practitioners in diabetic retinopathy screening using non-mydriatic fundus photography.`: `Cannot compare: these fields differ from the claim or are not stated: condition, threshold, unit. Tried: full text not available (open-access full text).`
- cannot_compare, claim `LIVE-EYEART-1`, PMID 41593821 `Targeting vision-threatening disease in EyeArt-based diabetic retinopathy screening.`: `Cannot compare: these fields differ from the claim or are not stated: condition, setting, threshold, unit. Tried: read open-access full text: 1 section(s); model's calls: list_sections, read_section s1, finish; read sections s1; extracted 1 result(s) from that text.`
- cannot_compare, claim `LIVE-EYEART-1`, PMID 41528924 `Diagnostic Accuracy of the EyeArt Artificial Intelligence System for Diabetic Retinopathy: A Systematic Review and Meta-Analysis.`: `no sensitivity/specificity for EyeArt found in the abstract; full text not available. Tried: full text not available (open-access full text).`
- cannot_compare, claim `LIVE-EYEART-1`, PMID 41399713 `Design and validation of a responsible artificial intelligence-based system for the referral of diabetic retinopathy patients.`: `no sensitivity/specificity for EyeArt found in the abstract; full text not available. Tried: full text not available (open-access full text).`
- cannot_compare, claim `LIVE-IDXDR-1`, PMID 42397780 `Evaluation of the Efficacy of Artificial Intelligence-Based Screening for Diabetic Retinopathy in a Predominantly Non-White Population.`: `Cannot compare: these fields differ from the claim or are not stated: condition, setting, threshold, unit. Tried: read open-access full text: 16 section(s); model's calls: list_sections, read_section s8, read_section s9, read_section s10, finish; read sections s8, s9, s10; extracted 1 result(s) from...`
- cannot_compare, claim `LIVE-IDXDR-1`, PMID 42082068 `Auto Machine Learning for Diabetic Retinopathy Screening: A Head-to-Head Multiplatform Comparison Against Human Graders and IDx-DR.`: `no sensitivity/specificity for IDx-DR found in the abstract; full text not available. Tried: full text not available (open-access full text).`
- cannot_compare, claim `LIVE-IDXDR-1`, PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: `Cannot compare: these fields differ from the claim or are not stated: condition, setting, threshold, unit. Tried: read open-access full text: 14 section(s); model's calls: list_sections, read_section s7, read_section s3, read_section s4, read_section s8, read_section s9, stopped at the limit of 6 to...`

## Papers filed

- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: filed, screening: `The document reports prospective evaluations of AEYE-DS, including sensitivity and specificity for detecting more-than-mild diabetic retinopathy, which is a watched system.`; `LIVE-AEYEDS-1` cannot_compare
- PMID 42373309 `Real-world integration of an autonomous artificial intelligence system for diabetic retinopathy screening in an endocrinology outpatient clinic.`: excluded, `not an accuracy evaluation of a watched system: The document is a real-world implementation study of AEYE-DS reporting imageability, referral uptake and patient satisfaction, but it does not report a diagnostic accuracy measure such as sensitivity or specificity for the system.`
- PMID 42736648 `AI Frameworks for the Early Detection and Management of Diabetic Retinopathy: A Real-World Application.`: excluded, `not an accuracy evaluation of a watched system: This is a review article that only mentions IDx-DR and EyeArt in passing without reporting any evaluation of their diagnostic accuracy.`
- PMID 42107714 `Global approval and certification of ophthalmic AI devices: A comparative regulatory perspective.`: excluded, `not an accuracy evaluation of a watched system: This narrative review compares regulatory pathways for ophthalmic AI and only mentions LumineticsCore and EyeArt as examples; it reports no diagnostic accuracy evaluation such as sensitivity or specificity.`
- PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: filed, screening: `This is a review summarizing reported sensitivity and specificity figures for EyeArt and IDx-DR, which are watched systems, so it reports diagnostic accuracy evaluations rather than just mentioning them.`; `LIVE-EYEART-1` cannot_compare; `LIVE-IDXDR-1` cannot_compare
- PMID 41991402 `Comparative assessment of diagnostic agreement between artificial intelligence and general practitioners in diabetic retinopathy screening using non-mydriatic fundus photography.`: filed, screening: `The document reports a cross-sectional study evaluating the diagnostic accuracy (sensitivity, specificity, agreement) of EyeArt v3.0.0 for diabetic retinopathy screening.`; `LIVE-EYEART-1` cannot_compare
- PMID 41618067 `Artificial Intelligence-Based Medical Devices for Diabetic Retinopathy Screening in the European Union.`: excluded, `not an accuracy evaluation of a watched system: This scoping review maps regulatory status and reporting heterogeneity across 13 CE-certified systems and explicitly performs no quantitative synthesis or comparative ranking, so it does not report a diagnostic accuracy evaluation of IDx-DR or EyeArt s...`
- PMID 41593821 `Targeting vision-threatening disease in EyeArt-based diabetic retinopathy screening.`: filed, screening: `The letter discusses and interprets an evaluation of EyeArt's diagnostic accuracy, citing near-perfect binocular sensitivity and high specificity against ophthalmologist grading, though it is commentary rather than primary research.`; `LIVE-EYEART-1` cannot_compare
- PMID 41528924 `Diagnostic Accuracy of the EyeArt Artificial Intelligence System for Diabetic Retinopathy: A Systematic Review and Meta-Analysis.`: filed, `no sensitivity/specificity for EyeArt found in the abstract; full text not available`, screening: `This systematic review and meta-analysis pools sensitivity, specificity, and diagnostic odds ratio data evaluating the diagnostic accuracy of the EyeArt system for diabetic retinopathy detection.`
- PMID 41399713 `Design and validation of a responsible artificial intelligence-based system for the referral of diabetic retinopathy patients.`: filed, `no sensitivity/specificity for EyeArt found in the abstract; full text not available`, screening: `The document reports a head-to-head evaluation of RAIS-DR against the watched system EyeArt, including patient-level F1, accuracy and specificity comparisons for referable DR, which are diagnostic accuracy measures.`
- PMID 41344407 `Prospective validation of deep-learning algorithms for diabetic retinopathy screening: A systematic review and meta-analysis.`: excluded, `not an accuracy evaluation of a watched system: This is a meta-analysis of prospective DL DR screening studies that pools accuracy across many systems rather than reporting an evaluation of a watched system; IDx-DR and EyeArt are only mentioned as comparators in pivotal FDA trials.`
- PMID 42651356 `QAI/ML-SaMD: A Hybrid Health-Technology Quantifiable Quality Metric for Artificial Intelligence/Machine Learning-Based Software as a Medical Device.`: excluded, `not an accuracy evaluation of a watched system: The document proposes a composite quality metric for AI/ML SaMD and applies it to IDx-DR, but it does not report a diagnostic accuracy evaluation such as sensitivity or specificity.`
- PMID 42397780 `Evaluation of the Efficacy of Artificial Intelligence-Based Screening for Diabetic Retinopathy in a Predominantly Non-White Population.`: filed, screening: `The document reports a diagnostic accuracy evaluation (sensitivity, specificity, predictive values) of LumineticsCore, which is the other name for the watched system IDx-DR (formerly IDx-DR).`; `LIVE-IDXDR-1` cannot_compare
- PMID 42082068 `Auto Machine Learning for Diabetic Retinopathy Screening: A Head-to-Head Multiplatform Comparison Against Human Graders and IDx-DR.`: filed, `no sensitivity/specificity for IDx-DR found in the abstract; full text not available`, screening: `The study evaluates diagnostic accuracy (AUC, sensitivity, specificity) of several AutoML platforms and reports agreement of those platforms against IDx-DR, a watched system used here as a reference standard, though IDx-DR itself is not the system being scored against ground truth.`
- PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: filed, screening: `The document is a prospective study reporting sensitivity and specificity of IDx-DR, a watched system, for detecting diabetic retinopathy.`; `LIVE-IDXDR-1` cannot_compare

## Full text

- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: 3 new result(s). Tried: `read open-access full text: 23 section(s)`, `model's calls: list_sections, read_section s18, read_section s19, read_section s8, read_section s9, finish`, `read sections s8, s9, s18, s19`, `extracted 3 result(s) from that text`
- PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: 4 new result(s). Tried: `read open-access full text: 45 section(s)`, `model's calls: list_sections, read_section s29, read_section s28, read_section s9, read_section s38, read_section s39, stopped at the limit of 6 tool calls`, `read sections s9, s28, s29, s38, s39`, `extracted 5 result(s) from that text`
- PMID 41991402 `Comparative assessment of diagnostic agreement between artificial intelligence and general practitioners in diabetic retinopathy screening using non-mydriatic fundus photography.`: 0 new result(s). Tried: `full text not available (open-access full text)`
- PMID 41593821 `Targeting vision-threatening disease in EyeArt-based diabetic retinopathy screening.`: 1 new result(s). Tried: `read open-access full text: 1 section(s)`, `model's calls: list_sections, read_section s1, finish`, `read sections s1`, `extracted 1 result(s) from that text`
- PMID 41528924 `Diagnostic Accuracy of the EyeArt Artificial Intelligence System for Diabetic Retinopathy: A Systematic Review and Meta-Analysis.`: 0 new result(s). Tried: `full text not available (open-access full text)`
- PMID 41399713 `Design and validation of a responsible artificial intelligence-based system for the referral of diabetic retinopathy patients.`: 0 new result(s). Tried: `full text not available (open-access full text)`
- PMID 42397780 `Evaluation of the Efficacy of Artificial Intelligence-Based Screening for Diabetic Retinopathy in a Predominantly Non-White Population.`: 1 new result(s). Tried: `read open-access full text: 16 section(s)`, `model's calls: list_sections, read_section s8, read_section s9, read_section s10, finish`, `read sections s8, s9, s10`, `extracted 1 result(s) from that text`
- PMID 42082068 `Auto Machine Learning for Diabetic Retinopathy Screening: A Head-to-Head Multiplatform Comparison Against Human Graders and IDx-DR.`: 0 new result(s). Tried: `full text not available (open-access full text)`
- PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: 1 new result(s). Tried: `read open-access full text: 14 section(s)`, `model's calls: list_sections, read_section s7, read_section s3, read_section s4, read_section s8, read_section s9, stopped at the limit of 6 tool calls`, `read sections s3, s4, s7, s8, s9`, `extracted 1 result(s) from that text`

## Values rejected by verification

- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 2, `sensitivity` = `0.92`, `the quote does not state 0.92 as the sensitivity`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 2, `specificity` = `0.94`, `the quote does not state 0.94 as the specificity`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 3, `sensitivity.ci_low` = `0.8`, `the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 3, `sensitivity.ci_high` = `0.97`, `the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 3, `specificity` = `0.89`, `the quote does not state 0.89 as the specificity`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 5, `specificity.ci_low` = `0.9`, `after reading full text: the quote does not give both bounds as a 95% confidence interval`
- PMID 42712598 `Autonomous AI-driven point-of-care screening for diabetic retinopathy compared to reading center multi-expert clinical review: results from three prospective controlled pivotal validation studies with AEYE-DS in over 1,200 patients.`: result 5, `specificity.ci_high` = `0.96`, `after reading full text: the quote does not give both bounds as a 95% confidence interval`
- PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: result 1, `sensitivity` = `0.985`, `the quote does not state 0.985 as the sensitivity`
- PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: result 2, `sensitivity` = `0.872`, `after reading full text: the quote does not state 0.872 as the sensitivity`
- PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: result 2, `specificity` = `0.907`, `after reading full text: the quote does not state 0.907 as the specificity`
- PMID 42046731 `Diabetic Retinopathy Detection: AI Models and Approaches.`: result 6, `sensitivity` = `0.985`, `after reading full text: the quote does not state 0.985 as the sensitivity`
- PMID 42397780 `Evaluation of the Efficacy of Artificial Intelligence-Based Screening for Diabetic Retinopathy in a Predominantly Non-White Population.`: result 1, `unit` = `patient`, `after reading full text: the quote does not say the analysis was per patient`
- PMID 41611862 `Real-world performance of the AI diagnostic system IDx-DR in the diagnosis of diabetic retinopathy and its main confounders.`: result 2, `unit` = `patient`, `after reading full text: the quote does not say the analysis was per patient`

## Failed

None.

## Abandoned after three attempts

None.

## Still queued

None.

## Searches

- `AEYE-DS`, 2025-11-28 to 2026-11-28: found 2, newly queued 2.
- `EyeArt`, 2025-11-28 to 2026-11-28: found 9, newly queued 9.
- `IDx-DR`, 2025-11-28 to 2026-11-28: found 9, newly queued 4.

## Not read

None.

## Unreadable drop-folder files

None.

## Unresolved

- Open review tasks in total: 10
