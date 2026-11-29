# Saved runs

Dates are UTC. Sandbox scenarios use invented inputs and recorded mock answers.
The two adapter checks use the real Anthropic API with synthetic input.

| Trace folder | Date | Mode and model | Code reference | What it shows |
|---|---|---|---|---|
| [sandbox](sandbox/) | 2026-11-28 | Sandbox, mock | Recorded in f0ddee0 | Unattended processing, a contested claim, follow-up, quarantine, then a synthetic retraction on run 2. Predates Compose. |
| [sandbox-stop](sandbox-stop/) | 2026-11-28 | Sandbox, mock | Recorded in f0ddee0 | Stop during a mock call, followed by an unknown outcome. Predates Linux container verification. |
| [live](live/) | 2026-11-27 | Live, Claude Haiku | Recorded in d895fd0 | Initial scheduled PubMed run. Predates the full-text investigator. |
| [live-20261128](live-20261128/) | 2026-11-28 | Live, Claude Haiku | 8c8ea0b at run time, before the history rewrite | PubMed, full-text investigation, notices and quoted results. Fifteen papers filed, seven cannot-compare evidence rows, 55 model calls and US$0.0290 estimated cost. Predates Compose. |
| [live-model adapter check](live-model-20261127T204102820802Z/) | 2026-11-27 | Live API check, Claude Haiku | Recorded in d895fd0 | One extraction check on synthetic input before the full pipeline. |
| [live-investigator adapter check](live-investigator-20261128T083540748872Z/) | 2026-11-28 | Live API check, Claude Haiku | Recorded in a880284 | Investigator check on synthetic input. Predates the later full live run. |
| [live-final](live-final/) | 2026-11-28 | Live, Claude Haiku | 9ac0148 | One unattended scheduled run with publication-type filtering. Nine papers, 35 model calls, US$0.0196 estimated cost, five cannot-compare tasks and unchanged claims. No follow-up ran. |

[Recording removals](REMOVED.md) lists the PMC full text and author addresses
removed from saved responses. The trace is the audit timeline. Replay displays
that timeline and never makes model calls.

[Trap Pack observations](../tests/trap-pack/RESULTS.md) list the separate hostile
input trials.
