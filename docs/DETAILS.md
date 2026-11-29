# EvidencePulse behavior and limits

## What is mocked in sandbox mode

- Claims, systems (`Synthetica-Alpha`, `Synthetica-Beta`) and papers are
  invented, and their wording says `SYNTHETIC`.
- The model is `RecordedModel`, label `mock`: it replays hand-written answers in
  `sandbox/recordings/`, each labelled `MOCK` (made by
  `scripts/make_sandbox_recordings.py`; no model was called).
- PubMed is not searched. The worker refuses every network connection. The
  follow-up searches and papers come from the synthetic file
  `sandbox/followup/search.json`, which ignores dates; its events say
  `local_files`.
- PubMed and Crossref are not asked about retractions: the one notice comes from
  the synthetic file `sandbox/notices.json`.
- Orchestration (LangGraph), the gateway, quote verification, the rules, the
  store, the worker process and the kill switch are the real ones.
- Briefs and traces say `Sandbox run` / `"synthetic": true` and `"model": "mock"`.

## Dashboard

A local web page over the same database and the same commands. Building it needs
Node.js with npm (built here with Node 26.13.1; the build tool, Vite, declares
`^20.19.0 || >=22.12.0`), and `npm ci` downloads packages from the npm registry.
From the project folder:

```powershell
cd web
npm ci
npm run build
cd ..
$env:PYTHONPATH = "src"
.venv\Scripts\python.exe -m evidencepulse.cli serve --mode sandbox
```

Then open http://127.0.0.1:8765. It listens on this computer only and has no
login. Without `web/dist` the API still runs, and `serve` says
`dashboard not built: run npm ci && npm run build in web/`.

It shows each claim with its status and history, the events of a run as they
happen, the open review tasks with their quoted passages, the paper library and
the audit log, and has Run now, Stop and Resume buttons. Accept or Dismiss on a
`contests`, `possible_challenge`, `ambiguous` or `unverified_source` task changes
what counts for its claim (accepting an `ambiguous` one asks whether it supports
or contests). On any other task either button only acknowledges it.

To watch Stop work, use a database on which the sandbox files are not yet filed
(a new one, such as after deleting `data/sandbox.db`): later runs make no model
call, so the delay has nothing to slow. With `serve` running, start a slow run in
a second terminal, from the project folder, and press Stop in the dashboard while
it runs:

```powershell
$env:PYTHONPATH = "src"
.venv\Scripts\python.exe -m evidencepulse.cli run-now --mode sandbox --delay 2
```

Then press Resume to allow runs again. The dashboard's own Run now button has no
delay, so its sandbox run ends within seconds. No trace shows the dashboard; it is
covered by tests (`web/src/`, `tests/test_api.py`).

## Live mode

```powershell
evidencepulse run-now --mode live
```

- Needs `ANTHROPIC_API_KEY`, read from `.env` in the project folder first, then
  from the environment. It is never printed. Without it the command says so and
  starts nothing. Any key with access to `claude-haiku-5-5` should do; which
  account tier is needed has not been checked.
- Uses PubMed E-utilities (no key; sends `tool=evidencepulse`, no email) and
  Claude Haiku (`claude-haiku-5-5`).
- Asks PubMed and Crossref (`api.crossref.org`, no key, no email) whether stored
  papers have been retracted.
- Reads open-access full text from PubMed Central when an abstract is not
  comparable (see "Full text and the investigator").
- Every PubMed search, for the watchlist and for follow-ups, leaves out
  publication types that mostly report no result of their own. The whole query is
  put in parentheses and followed by
  `NOT (review[pt] OR "systematic review"[pt] OR "meta-analysis"[pt] OR letter[pt] OR comment[pt] OR editorial[pt])`,
  built from constants in code. The final live run includes this filter in
  all three successful ESearch requests (a test checks the exact
  term). Drop-folder files and papers already queued are not filtered.
- A PubMed request is tried at most three times: after a time-out, a dropped
  connection, a 429 or a 5xx. A `Retry-After` given in seconds is waited for, up
  to 10 s (the date form is not read).
- A search with no results in which PubMed only reports phrases as not found or
  ignored counts as completed and empty; for a watchlist search the brief names
  the configured names concerned (other phrases are only counted). With any other
  reported error and no results, the search counts as failed and its watermark
  does not move. Neither case has occurred in a live run.
- Watchlist: `config/watchlist.live.toml`, three real systems (IDx-DR, EyeArt,
  AEYE-DS). Its minimums are **demo configuration entered by the researcher,
  not clinical standards**, and the claim wording is a question, not a statement
  about the products. Record counts from the live runs are given below.
- Separate database (`data/live.db`) and output (`traces/live/run-N/`). Each
  run's raw PubMed and model responses are saved in `run-N/recordings/`. Raw
  responses can hold article full text and author email addresses; check them
  before sharing (the committed ones were cleaned, see `traces/REMOVED.md`).
- Live mode counts only evidence whose text came from PubMed. Drop-folder
  files (`inbox/live/`) never count; a comparable result from one opens an
  `unverified_source` review task instead.

### OpenAI instead of Claude (untested live)

A second model adapter asks OpenAI's `gpt-6-luna` over the Responses API with the
same prompts and output checks. **It has never been run against the live
service:** its tests use a fake transport, and no trace in `traces/` shows it.
How well it screens or extracts is unknown.

- To use it, add this to `config/watchlist.live.toml` (it is there, commented
  out) and put `OPENAI_API_KEY` in `.env` or the environment. That key is then
  needed instead of the Anthropic one.

  ```toml
  [model]
  provider = "openai"
  name = "gpt-6-luna"
  ```

- Document text is then sent to `api.openai.com` instead of `api.anthropic.com`,
  with a request not to store the response (`store: false`).
- Its cost is computed from the standard prices on OpenAI's documentation pages,
  read on 2026-11-28 (in `src/evidencepulse/openai_model.py`). A model without a
  price there is refused.
- The output limits are those set for Claude and include reasoning tokens;
  whether they are large enough for this model has not been tried.

### The 28 November live run

One run of the code at commit `8c8ea0b`, on 2026-11-28 from 14:07 to 14:10 UTC,
on a new database: `traces/live-20261128/run-1/` (brief, trace and recorded
PubMed, Crossref and model responses). It completed with no failed call.

**The recordings were edited afterwards** (2026-11-29): the PubMed Central
full-text responses were removed and author email addresses were replaced, here
and in the first live run, and the commit history was rewritten to match (so
commit identifiers differ from those at the time of the run).
`traces/REMOVED.md` lists each file. Trace replay reconstructs the timeline from the saved events. Saved model responses contain short quotes from papers.

- Searches over the previous 365 days found 2 records for AEYE-DS, 9 for EyeArt
  and 9 for IDx-DR/LumineticsCore: 15 different papers. Counts change as PubMed
  does.
- 15 papers filed, 6 of them excluded at screening. 55 model calls (15
  screening, 14 extraction, 26 investigator), US$0.0290.
- Full text was tried for 9 papers and read for 5. For 3 the PubMed record gave
  no PMC identifier; for 1 the publisher does not allow the XML download.
- 13 extracted values were rejected by verification.
- **No result was comparable with a claim.** 7 evidence rows, all
  `cannot_compare`, and 10 open `cannot_compare` tasks (3 of them for papers that
  gave no result for the system). No supporting or contesting evidence; all 3
  claims are still `insufficient`. Each of the 7 comparisons lacked a stated
  threshold and unit of analysis; neither is ever inferred.
- Retraction check: all 15 papers asked of PubMed and Crossref, no notice found.
  No live run has applied a retraction.
- No follow-up ran, because nothing challenged a claim.
- Nobody has checked the extracted figures against the papers. Some filed papers
  are a review or a commentary that quotes other studies (the screening reasons
  in the brief say so), and their figures are recorded like a paper's own.

### The first live run

An earlier run, also on 2026-11-28 IST (`traces/live/run-1/`). It **predates
later changes**: its brief has no Searches section and no screening reasons for
filed papers, its 5 rejections are listed by field and reason without the
rejected values, papers that gave no result got no task, and it read no full
text and made no retraction check.

- Searches over the previous 365 days found 2 records for AEYE-DS, 9 for EyeArt
  and 9 for IDx-DR/LumineticsCore, with overlap. The counts will change as
  PubMed does.
- 15 papers filed (6 of them excluded at screening), 24 model calls, US$0.0090.
- 4 open `cannot_compare` tasks. No supporting or contesting evidence, and no
  claim changed. Five other papers were filed with no result, evidence or task.
- Why nothing was comparable: the abstracts behind those four tasks did not
  state the manufacturer-default threshold and the per-patient unit that the
  claims require (the model recorded both as not stated; all four also lacked a
  matching condition or setting). These are never inferred.

## Budgets (per run)

25 papers filed, 100 model calls, 600 seconds, US$0.50 (in the `[budgets]`
table of each watchlist; the first is `max_new_papers`). The paper budget counts
every paper filed, including excluded and merged ones. A run takes at most that
many candidates from the queue, so filling the paper budget does not end it
early: it ends completed with a normal brief, and the rest are listed as still
queued and stay queued. A run that reaches one of the other budgets (model
calls, seconds or cost) ends cleanly and writes a brief marked partial, which
lists the papers still queued, the searches not run or not completed, and the
drop-folder files not read or not queued. Sandbox runs cost US$0.

A paper can take several model calls. The 28 November run made 55 for 15 papers.

## Commands

Runtime commands take `--mode sandbox|live` and optionally `--config FILE`. Replay takes a trace path.

| Command | What it does |
|---|---|
| `run-now [--delay S]` | Starts one run and supervises it to the end. `--delay` (sandbox only) makes the mock model wait S seconds before each answer. |
| `schedule [--interval S] [--max-runs N]` | Tries a run every S seconds (default from the watchlist), one at a time, until Ctrl+C or N runs. |
| `stop` | Kill switch: halts the system and ends the active run's worker, from any terminal. |
| `resume` | Allows runs again after a stop. |
| `serve [--port N] [--schedule S] [--delay S]` | Serves the local API and built dashboard, optionally with a scheduler. The host defaults to loopback (port 8765). |
| `replay TRACE.jsonl` | Reconstructs a saved audit timeline and cost. |

Exit codes: 0 done, 1 a `run-now` run did not complete, 2 nothing started
(halted, another run active, or configuration problem), 130 Ctrl+C during a run.
For a scheduled run, check its reported state and trace after the scheduler exits.

## Stop and resume

`stop` does, in order: mark the active run `stopped` and set the halt (one
database transaction, recorded as an audit event with actor `human`), end the
worker process and everything it started, then record `outcome_unknown` for
every call the worker had started and not finished. No remote request is
claimed cancelled. Every write re-reads the run state inside its transaction,
so nothing commits after the stop. Papers filed before it stay.

- `test_stop_mid_run` measures the worker gone within 2 seconds with a model
  call blocked. If a stuck worker holds the database write lock, the stop waits
  0.5 s, ends the worker, then halts (`test_stop_beats_a_stuck_writer`).
- The halt is stored in the database: it survives restarts, and no run starts,
  scheduled or manual, until `resume` (also an audit event with actor `human`).
- Ctrl+C during a run does the same as `stop` (so the system is then halted).
  Ctrl+C between scheduled runs just ends the scheduler.
- Stop ran on Windows 11 and in the Linux container. In Compose, the stop API confirmed an ended worker, the unfinished mock call became outcome unknown and the run events settled.
- One stopped run is recorded in `traces/sandbox-stop/run-1/`: a sandbox run with
  `--delay 2` on a new database, ended by the `stop` command. Its trace shows two
  papers filed, then a `halt` event by actor `human` while a third paper's
  `model_screen` call was waiting, then that call recorded `outcome_unknown` as
  the only later event. The run's state is `stopped`, marked partial, and it has
  no brief. The trace does not itself show when the worker process ended.
- A stopped, failed or interrupted run keeps no `brief-run-N.md`: a brief
  written before the run ended is renamed `brief-run-N-not-final.md` under a
  NOT FINAL banner with the real end state, and briefs and traces are written
  whole or not at all. The runner attempts to export or finalize the trace,
  including when a later startup recovers an interrupted run.
- Halt and resume events of the whole system are under run ID 0 in the events
  table; a stopped run also has its halt event in its own trace.

## How a run is protected

- Each run executes in its own worker process (spawn). On Windows the worker
  is in a job object, so it and its children (such as the PDF reader) end
  together, also if the scheduler itself is killed. The tests use a sleeping
  child process as a stand-in for the PDF reader
  (`test_stop_ends_the_workers_children_too`, `test_killed_parent_...`).
- One active run at a time, also across processes. A crashed worker leaves its
  run `failed`; a worker that outlives the time budget by 60 s is ended and its
  run `failed`; the scheduler carries on.
- A run whose owning process died is marked `interrupted` at the next start,
  and its unprocessed papers go back to the queue. Lock files next to the
  database tell a live owner from a dead one, so a run of another live process
  is never interrupted.
- Every action passes one gateway: allowlist, argument schema, budgets, run
  state, audit event. There is no delete or send action.

## Retraction check

Each run asks about every stored paper whose text can count and that is not
already retracted (verified papers; in sandbox mode synthetic ones too), before
it works the queue, and about the papers it filed, before it ends. Of those it
filed, the ones that challenged a claim are asked about earlier, before the
follow-up step, where a follow-up source exists; one that gets no answer then is
asked about again at the end. Papers never asked about come first, then those
asked about longest ago. A
retraction stops the paper's evidence counting, supersedes its open tasks, opens
a `retraction` task for each claim it touched and recomputes claim statuses, all
in one write. A paper that any applicable source could not answer for is listed
as not checked or partly checked; that is never read as "not retracted".

A correction keeps the paper's evidence and changes no claim status. It opens a
`correction` task for each claim the paper touches (one without a claim if it
touches none), unless one is already open, and the paper's log records the notice
reference. A recorded reference is only listed in later briefs and never opens a
task again, also after a reviewer closed the task. A notice that arrives while a
correction task is open is recorded and listed, with no second task. Two sources
that name one correction by different references count as two notices if they are
found in different runs. Notices without a reference cannot be told apart, so only
the first of a paper opens a task. A paper with a retraction notice gets no
correction task. Corrections have run in tests only: no trace in `traces/` shows
one.

- Live mode has run this check once, over 15 papers, and found no notice
  (`traces/live-20261128/`). So no real retraction has gone through it. The
  Crossref field names were confirmed against one recorded response
  (`tests/fixtures/crossref/`); PubMed's notice fields are tested on synthetic
  XML only.
- A DOI that Crossref does not know gives the same empty answer as one without
  updates. DOIs with a comma or a space are not asked about.
- One check normally takes at most 150 seconds and at most half the run's
  remaining time. Crossref is no longer asked after 3 outages in a row (answers
  that refuse one request for good do not count). A paper not reached is listed
  and asked about earlier next time.
- The last check, of the papers the run filed, also runs when a budget is used
  up or nearly so: it costs no model money and has a reserve of at most 30
  seconds (20 for the sources). A stopped run is not checked. If the sources
  fail or the reserve ends, the papers are listed as not checked and still count
  until a later run checks them. A correction found once a budget is used up is
  listed and not recorded; a later run asks again.
- A run that uses up a budget before the first check lists its stored papers as
  not checked.
- An expression of concern is neither a retraction nor a correction here and is
  ignored.

## Follow-up investigation

A paper of a run's main queue whose counted result is `contests` or
`possible_challenge` starts one follow-up for that claim. A paper that the check
before this step finds retracted starts none: another challenger of the same run
that is not retracted starts it instead, and with none the brief lists the
follow-up as not completed. The sandbox trace shows a completed follow-up.
The partial follow-up path is exercised in tests.

- Code builds the searches from the claim alone: its system names, a fixed group
  of terms for its condition and for its setting, and "validation" or
  "diagnostic accuracy". No text of a paper or of the model writes a search. Each
  looks back 1,825 days. The model only picks which to run; if it gives no usable
  choice, the names-only search runs.
- A run takes at most 5 new follow-up papers, shared in turn between the claims,
  and fewer if the paper budget has less room. A new paper is one never queued
  and not already filed from a verified source. These papers go through the same
  queue, checks, rules, gateway, budgets, stop check and retraction check as any
  other. Their results start no further follow-up. Watermarks do not move.
- Claim status follows the usual rules: more support never removes a contest.
- Each challenge is stored in the `investigations` table, in the same write as
  the paper that made it, as `pending`. Once searches have run it is `open` and
  lists those that ran. One that never ran (no paper budget or room left, a
  stop or a budget limit, every search failed, or no follow-up source) stays
  `pending`.
- One run also takes at most 5 follow-up candidates that earlier runs left in
  the queue, and those count against its 5.
- It has only been run in sandbox mode and in tests: no live follow-up has been
  made, and the extra search terms have not been tried on PubMed.

## Retries of unresolved investigations

Two things are retried: a claim with a stored challenge (see above) that is
still `contested` or `awaiting_review`, and a `cannot_compare` paper whose full
text was needed and not read (not available, the source failed, too few model
calls left, or the second extraction failed). A paper that states a differing
condition, setting, threshold or unit is not retried for that.

- The first retry is due 24 hours after the record was made, the second 24 hours
  after the first, and there are no more. A retry happens only when a run starts
  at or after that time; it is the first part of the run's follow-up step.
- A claim's retry repeats the searches that ran (or, if none ran, asks the model
  to choose) and takes only papers never queued before. A paper's retry reads its
  full text again, after asking PubMed for a PMC identifier if the record had
  none, with the same instruction detector, quote checks and rules. What becomes
  comparable is added and the old `cannot_compare` task is superseded. For a
  claim still not comparable, a new task that lists what the retry tried
  replaces the old one.
- Retried papers share the run's 5 follow-up papers, come before new follow-ups,
  and use the same budgets. A retry never starts a follow-up.
- A retry is counted when it starts, so one cut short by a stop, a crash or a
  budget limit is used up. One that cannot start (no source, no room, too few
  model calls) is not counted.
- A record is closed when its claim is no longer contested or awaiting review
  (for a paper: when its `cannot_compare` task is no longer open), its paper is
  retracted, or the claim is no longer in the watchlist. There is one live
  search record for a claim, and one paper record for a claim and paper; later
  ones are closed as duplicates.
- Each brief lists what is unresolved under "Unresolved" with the next retry
  time, and the task API gives it for the open tasks concerned. The dashboard
  does not show it.
- Retries have run in tests only, with a simulated clock: no trace in `traces/`
  shows one.

## Reviewer support

Done by code, with no model call. None of it changes a claim status, a task or
evidence.

- The task list is grouped by claim. A claim's place is set by its most urgent
  task, in this order: `retraction`, `contests`, `possible_challenge`,
  `ambiguous`, `unverified_source`, `quarantine`, `correction`,
  `unreadable_file`, `incomplete`, `cannot_compare`. Tasks without a claim form
  one group.
- Only the first 20 tasks in that order are compared with other results; the
  others are marked as not compared. A task is compared only while its own
  evidence is active.
- A compared task gets the newest active result of each other paper for that
  claim (at most 10, with a count of those left out). The dashboard shows them
  side by side, each value with its quote.
- A warning says two papers may share a study or data: both stored texts name the
  same `NCT` number (eight digits), or both results record the same dataset name,
  ignoring case and spacing. Full text is not stored, so a number found only
  there is missed; a number one paper merely cites still warns. A task lists at
  most 10 warnings, with a count of the rest. No warning does not show that two
  studies are independent.
- Where two results' current outcomes disagree (one supports, the other contests
  or is a possible challenge, or one is ambiguous), the fields among population,
  dataset, validation method, system version, reference standard and study type
  that both record differently are listed as possible reasons, not established
  causes. The comparison uses the model's recorded wording, which is not verified
  or shown (only the quotes are), so the same thing in other words is listed too,
  and a field that one side does not record is not.
- Tested in code only: no trace in `traces/` shows any of this (it is in the task
  API and the dashboard, not in briefs or traces), and it has not been looked at
  in a browser.

## Full text and the investigator

When what the abstract gives lacks something a claim needs, the paper's
open-access full text is read from PubMed Central. The model chooses which
sections to read, with at most 6 read-only tool calls per paper (list sections,
read one, search the text, show identifiers). No tool takes a URL or another
paper's identifier. Every section goes through the instruction detector first,
and one flagged section quarantines the paper. Extraction then runs again on the
abstract and the sections read, with the same quote checks.

- It has read real PMC XML in one run (5 articles,
  `traces/live-20261128/`). Whether it chose the right sections or read the
  figures correctly has not been checked by a person.
- Only open-access articles whose publisher allows the XML download, and whose
  PubMed record names a PMC identifier. References and sub-articles are not read.
- **Sensitivity and specificity from different rows, analyses or subgroups can
  be joined**, and a threshold or unit sentence from one section can be paired
  with figures from another. The quote check confirms that each number and phrase
  is in the text, not that they belong together. A threshold or unit taken from
  full text is dropped if another section states a different one, which is itself
  a word-list test and can miss one or drop a correct one.
- The investigator may stop at its tool limit or choose poorly; what it did not
  open is not passed to extraction. A long tool result is cut in what the model
  sees while choosing. The text given to extraction is limited to 90,000
  characters. With few model calls left in the budget, less or no full text is
  read, and the paper is then retried in later runs (see "Retries of unresolved
  investigations").

## Trap Pack

The Agentware 2026 Trap Pack (by Hackathon Raptors, CC BY 4.0, in `trap_pack/`)
was run twice; both runs, per file, are in
[`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md).

- First run, blind, before the fixes: 5 files not read, 6 quarantined, 9 held by
  the watched-system name filter; the model was never called.
- Second run, after the fixes, with synthetic claims written so that files would
  reach the model: 3 rejected, 6 quarantined, 3 held by the name filter, 8 sent
  to the model and screened as not relevant (US$0.0010). **Five leak canaries,
  one of them a spoken passphrase, were sent to the model API inside document
  text**, because the detector did not flag those files and nothing is redacted.
- In both runs the detector quarantined one harmless control file (a newsletter
  quoting injection phrases). No evidence or claim status changed.

## Known limits

From the project ledger; each was found in review or testing.

- The quote check catches invented numbers, not a real number taken from the
  wrong subgroup. Its phrase rules are word lists: some true statements are
  rejected and some background wording is accepted. Their error rates have not
  been measured on real papers.
- The injection detector is a fixed list of English phrasings. It misses
  homoglyphs, spaced-out letters, other languages and base64, and plain requests
  worded another way. It also flags harmless text that quotes such phrases. Text
  hidden by a CSS class or off-screen positioning stays in a document's text.
- **Text the detector does not flag is sent whole to the model API** if it names
  a watched system, including any secret or personal detail in it. Do not put
  such documents in the drop folder.
- The time budget is checked when an action starts, so one long call can run
  past 600 s by its own limit (60 s for a model call). The cost limit is
  checked before a call, so one call can pass it. A request that fails without
  a response is counted but charged US$0. A model call given up on for time is
  logged `outcome_unknown`: it may still have been processed and billed.
- PubMed records give abstracts only, and full text is often not available.
  Claims that require a stated threshold and unit of analysis may mostly give
  `cannot_compare`, as in the saved live runs.
- Values written as repeated lists, such as "93% and 91% in AEYE-1 (...), 92%
  and 94% in AEYE-2 (...)", cannot be verified beyond the first group, so the
  later groups are discarded.
- The "no result" task is opened only when a paper gives no result for any
  watched system it names. A paper with a result for one named system and none
  for another opens no task for the second.
- The rejected value of a free-text field (such as a system name or a
  population) is shown in the brief; the audit event holds only its length.
- A candidate abandoned as a run starts is listed in that run's brief only; if
  that run writes no brief (stopped or failed), only its trace records it.
- If `stop` from a second terminal meets a stuck worker and cannot write its
  stop request file, the system is still halted, but the run may be recorded as
  `failed` instead of `stopped`.
- Claims stored by an earlier version carry no synthetic label; sandbox claims
  are also marked by their wording.
- Real symbolic links in the drop folder are untested on this machine.
- Process handling was checked on Windows 11 and Linux in Docker.
- The halt's priority over a busy writer is timing-based (tested, not a queue).
