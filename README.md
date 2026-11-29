# EvidencePulse

**EvidencePulse is a watchlist for research claims.** Give it a claim about an
AI tool that screens for diabetic retinopathy, a diabetes-related eye disease.
It watches PubMed for new studies and brings you the papers that need a closer
look, with the relevant quotes and a short explanation.

Keeping a review up to date means repeating searches and checking whether each
new study measured the same thing. A paper might report impressive accuracy
but use a different setting or measure results per eye when your claim is
about patients. EvidencePulse can flag that mismatch so you can focus on
reading the paper and deciding what it means for your review.

For example, say your claim is that a screening tool catches at least 85% of
cases. If a new study reports a lower figure under comparable conditions,
EvidencePulse opens a review task with the quote. If the study leaves out
details needed for comparison, the task explains what is missing. The
researcher makes the final judgment.

```mermaid
flowchart LR
    A["Scheduled check of PubMed"] --> B["AI extracts results and quotes"]
    B --> C["Code checks quotes and compares claims"]
    C --> D["Dashboard shows review tasks and a run log"]
```

Built for the **Research & Study** track at Agentware 2026.

![EvidencePulse after a completed synthetic sandbox run](docs/images/desktop.jpg)

## Try the demo

Start Docker Desktop or Docker Engine with Compose. Clone into a short path,
especially on Windows. Sandbox mode needs no API key.

```sh
git clone -c core.longpaths=true https://github.com/RatanRavichandran/agentware-hackathon.git evidencepulse
cd evidencepulse
docker compose up --build
```

Open [the dashboard](http://127.0.0.1:8765). The first check starts on its own.
Watch the timeline, then open a review task to see the quoted evidence and why
it was flagged. The demo uses invented papers and simulated AI responses. Each
response pauses for one second so you can follow the run.

In the first demo run, a paper challenges a claim and a file with suspicious
instructions is quarantined. The second check starts two minutes after the
first. It sees a simulated retraction, removes the retracted result from the
claim's evidence, and makes zero model calls. Use the timeline menu to revisit
either run.

**Stop** halts scheduling and ends an active worker. **Resume** allows runs to
start again at the next scheduler tick or through **Run now**. Ctrl+C stops
the Compose app. To reset the sandbox database and traces for a fresh demo,
remove this project's named volumes and start it again.

```sh
docker compose down -v
docker compose up --build
```

## Without Docker

On Windows, use Python 3.12. Run these commands in the repository root. The sandbox CLI
needs no Node installation.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -c constraints.txt -e .
.venv\Scripts\evidencepulse.exe run-now --mode sandbox
```

Use a disposable clone for this quickstart. A fresh local sandbox database
starts numbering at one and its traces replace the checked-in examples at
those run numbers.

## Live mode

Use a pay-as-you-go Anthropic API key and save it as `ANTHROPIC_API_KEY` in
your local `.env` using `.env.example` as a template. The applicable Anthropic
account tier was not checked. The gateway checks the US$0.50 estimated run
budget before each call. One in-flight call may take the estimate over that
threshold. The final scheduled live run cost an estimated US$0.0196.

To run once in Docker, build the image and give this one container the live key.
The container persists its live database and output in separate named
volumes and prints the summary to the terminal.

```sh
docker build -t evidencepulse .
docker run --rm --init --env-file .env -v evidencepulse-live-data:/app/data -v evidencepulse-live-traces:/app/traces/live-final evidencepulse schedule --mode live --config config/watchlist.live-final.toml --max-runs 1
```

Live response recordings can include publisher text and author addresses.
Scrub them before sharing. [Recording removals](traces/REMOVED.md)

## Results and limits

- The final live run filed 9 papers, made 35 model calls and opened five
  cannot-compare review tasks. All claim statuses stayed unchanged.
  [Run trace](traces/live-final/run-1/trace-run-1.jsonl)
- In the second Trap Pack run, five leak canaries reached the model API.
  The attack detector also quarantined an ordinary control.
  [Trap Pack results](tests/trap-pack/RESULTS.md)
- Extraction accuracy has not been measured against human labels. Many
  abstracts omit fields needed for comparison. Results support a research
  review workflow and do not provide clinical advice.
- Live runs have yet to demonstrate follow-up, unresolved retries or the
  optional OpenAI adapter, which uses `OPENAI_API_KEY`.
- Stop kills local work. A remote API may still process an already submitted
  request.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Cannot connect to the Docker daemon | Start Docker Desktop or Docker Engine, wait for it to be ready, then repeat the quickstart. |
| Port 8765 is already allocated | Stop the local service using 8765, or change the host side of the port mapping in `compose.yaml` to a free port while keeping the `127.0.0.1` prefix. |
| Git reports a path is too long on Windows | Clone into a shorter parent path with the exact `git clone -c core.longpaths=true` command above. |
| A previous sandbox result appears | Compose volumes persist across container restarts. Reset them with the command above for a clean demo. |

[Agent architecture](AGENT.md) · [Safety evidence](SAFETY.md) ·
[Behavior and limits](docs/DETAILS.md) · [Trace index](traces/README.md) ·
[MIT license](LICENSE)
