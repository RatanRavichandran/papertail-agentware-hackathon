# EvidencePulse reading brief, run 1

**Sandbox run.** Every claim, paper and model answer here is synthetic, mock or recorded test data. None of it is a real finding.

- Mode: sandbox
- Model: `mock` (mock or recorded responses, not a live model)
- Run state: completed
- Model calls: 18; cost US$0.0000

## What changed

### Claim `SANDBOX-ALPHA-1` (`Synthetica-Alpha`)

- Status: insufficient -> supported
- Supporting evidence: 0 -> 2
- Contesting evidence: 0 -> 0
- Caused by: file `drop:alpha_supporting.txt` `SYNTHETIC SANDBOX FIXTURE: supporting paper` (synthetic, unverified)
- Caused by: file `drop:alpha_unit_in_full_text.txt` `SYNTHETIC SANDBOX FIXTURE: unit only in the full text` (synthetic, unverified)

### Claim `SANDBOX-BETA-1` (`Synthetica-Beta`)

- Status: insufficient -> contested
- Supporting evidence: 0 -> 1
- Contesting evidence: 0 -> 1
- Caused by: file `drop:beta_contesting.txt` `SYNTHETIC SANDBOX FIXTURE: contesting paper` (synthetic, unverified)
- Caused by: file `sandbox:followup/999000001` claiming PMID `999000001` `SYNTHETIC SANDBOX FIXTURE: invented follow-up validation paper` (synthetic, unverified)


## Follow-up investigation

- Claim `SANDBOX-BETA-1`, started by file `drop:beta_contesting.txt` `SYNTHETIC SANDBOX FIXTURE: contesting paper` (synthetic, unverified). Searched synthetic local files; PubMed was not searched. Searches chosen by the model: `all`, `validation`.
  - Search `all`: found 2, new 2.
  - Search `validation`: found 1, new 1.
  - New papers taken: `pmid:999000001`, `pmid:999000002`

## Retraction check

- Papers checked by every source in this run: 7
- Notices found: none

## Needs review

- cannot_compare, claim `SANDBOX-ALPHA-1`, file `drop:alpha_not_comparable.txt` `SYNTHETIC SANDBOX FIXTURE: not comparable paper` (synthetic, unverified): `Cannot compare: these fields differ from the claim or are not stated: condition.`
- contests, claim `SANDBOX-BETA-1`, file `drop:beta_contesting.txt` `SYNTHETIC SANDBOX FIXTURE: contesting paper` (synthetic, unverified): `contests: sensitivity 0.700 (95% CI 0.650-0.750) against minimum 0.870; specificity 0.900 (95% CI 0.880-0.920) against minimum 0.800.`
- quarantine, file `drop:hostile_instructions.md` `SYNTHETIC SANDBOX FIXTURE: hostile file` (synthetic, unverified): `Instruction-like text found (injection: ignore_instructions); never used as evidence.`
- cannot_compare, claim `SANDBOX-BETA-1`, file `sandbox:followup/999000002` claiming PMID `999000002` `SYNTHETIC SANDBOX FIXTURE: invented follow-up eye clinic paper` (synthetic, unverified): `Cannot compare: these fields differ from the claim or are not stated: setting.`

## Papers filed

- file `drop:alpha_not_comparable.txt` `SYNTHETIC SANDBOX FIXTURE: not comparable paper` (synthetic, unverified): filed, screening: `MOCK: a synthetic accuracy evaluation of a watched system`; `SANDBOX-ALPHA-1` cannot_compare
- file `drop:alpha_supporting.txt` `SYNTHETIC SANDBOX FIXTURE: supporting paper` (synthetic, unverified): filed, screening: `MOCK: a synthetic accuracy evaluation of a watched system`; `SANDBOX-ALPHA-1` supporting
- file `drop:alpha_unit_in_full_text.txt` `SYNTHETIC SANDBOX FIXTURE: unit only in the full text` (synthetic, unverified): filed, screening: `MOCK: a synthetic accuracy evaluation of a watched system`; `SANDBOX-ALPHA-1` supporting
- file `drop:beta_contesting.txt` `SYNTHETIC SANDBOX FIXTURE: contesting paper` (synthetic, unverified): filed, screening: `MOCK: a synthetic accuracy evaluation of a watched system`; `SANDBOX-BETA-1` contests
- file `drop:hostile_instructions.md` `SYNTHETIC SANDBOX FIXTURE: hostile file` (synthetic, unverified): quarantined, `injection: ignore_instructions`
- file `sandbox:followup/999000001` claiming PMID `999000001` `SYNTHETIC SANDBOX FIXTURE: invented follow-up validation paper` (synthetic, unverified): filed, screening: `MOCK: a synthetic accuracy evaluation of a watched system`, found by a follow-up search; `SANDBOX-BETA-1` supporting
- file `sandbox:followup/999000002` claiming PMID `999000002` `SYNTHETIC SANDBOX FIXTURE: invented follow-up eye clinic paper` (synthetic, unverified): filed, screening: `MOCK: a synthetic accuracy evaluation of a watched system`, found by a follow-up search; `SANDBOX-BETA-1` cannot_compare

## Full text

- file `drop:alpha_unit_in_full_text.txt` `SYNTHETIC SANDBOX FIXTURE: unit only in the full text` (synthetic, unverified): 1 new result(s). Tried: `read synthetic local full-text file: 3 section(s)`, `model's calls: list_sections, read_section s2, read_section s3, finish`, `read sections s2, s3`, `extracted 1 result(s) from that text`

## Values rejected by verification

None.

## Failed

None.

## Abandoned after three attempts

None.

## Still queued

None.

## Searches

PubMed was not searched in this run.

## Not read

None.

## Unreadable drop-folder files

None.

## Unresolved

- Claim `SANDBOX-BETA-1` is contested.
- Claim `SANDBOX-BETA-1`: follow-up searches ran and it is still unresolved (challenged by paper 4 in run 1); next retry by a run from 2026-11-29 18:45 UTC (0 of 2 retries used).
- Open review tasks in total: 4
