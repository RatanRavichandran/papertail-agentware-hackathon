# EvidencePulse agent

**Track** Research & Study

EvidencePulse watches a configured group of claims about AI-assisted diabetic
retinopathy screening. Each scheduled run files new papers, compares eligible
quoted results with the stored claims and opens review tasks. The dashboard is
a local view of the ledger, runs and reviewer decisions.

```mermaid
flowchart TD
    Schedule --> Discovery["Discover PubMed and local candidates"]
    Discovery --> Notices["Check stored papers for publication notices"]
    Notices --> Screen["Screen, extract and investigate missing fields"]
    Screen --> Verify["Verify source quotes and numbers"]
    Verify --> Compare["File and compare against the watched claims"]
    Compare --> Followup["Run bounded follow-up when eligible"]
    Followup --> Brief["Save brief and audit trace"]
```

The model screens candidates, extracts quoted fields, chooses allowed source
sections during full-text investigation and selects from code-generated
follow-up searches. Code sets the budgets and validates requests, verifies
quotes and numbers, checks comparability, determines outcomes, applies
publication notices and writes the ledger. A reviewer can accept or dismiss a
task through the dashboard.

## Tools and permissions

| Who | What the gateway permits |
|---|---|
| Agent reads | Search PubMed, fetch records and full text, read the drop folder, request screening, extraction, investigation and query selection, read bounded tool results and fetch notices |
| Agent writes | File papers, apply notices, link evidence, set claim status, create tasks, maintain the queue and watermark, track investigations and notice checks, record rejections, write briefs and export traces |
| Human | Decide review tasks. The runner also exposes separate stop and resume controls. |

The live network clients use HTTPS endpoints on `eutils.ncbi.nlm.nih.gov`,
`api.crossref.org`, and the selected model host `api.anthropic.com` or
`api.openai.com`. Sandbox adapters use local synthetic fixtures and make no
network requests. The sample watchlists limit each run to 25 new papers, 100
model calls, 600 seconds and an estimated US$0.50 model cost. Investigation
and follow-up have additional limits.

## Stack and models

Python 3.12, SQLite, LangGraph, FastAPI, React, TypeScript, Vite and Docker.
Live traces use `claude-haiku-5-5`. Sandbox runs use `mock`. The optional
`gpt-6-luna` adapter was tested with fake transport and has yet to run live.
Claude Code and Codex helped design, implement, test and document the project.

[Safety evidence](SAFETY.md) | [Run traces](traces/README.md)
