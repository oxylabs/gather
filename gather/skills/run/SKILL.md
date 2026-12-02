---
name: run
description: Run a Gather dataset at full scale locally - estimate requests, time and disk, start the run, follow progress, keep its quality under control while it runs (the engine pauses at checkpoints; the agent cross-checks a sample, repairs a wrong parser field or a blocked fetch, re-parses what was collected and continues, and with Personalized settings asks only when the result would change), then review QA, failures and records, resume, reparse or export. Use when the user wants the full dataset, or when a run is paused by QA.
argument-hint: "[dataset] [new] [sources...] [max-urls]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__progress mcp__plugin_gather_lab__estimate mcp__plugin_gather_lab__report mcp__plugin_gather_lab__qa mcp__plugin_gather_lab__validate mcp__plugin_gather_lab__assemble Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" reparse *)
---

# Run stage

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

If this conversation was compacted during this stage, invoke this skill again before continuing.

## Non-negotiable rules

1. **Estimate first, always.** `mcp__plugin_gather_lab__estimate` returns an `estimate_id`. The estimate fixes the scope and the mode (new run, resume or retry failed); `mcp__plugin_gather_net__run` takes only that id and runs exactly what was estimated.
2. **One active run per source.** Never start a second run while one is active. A stopped run is continued with a resume estimate; reusing an old `estimate_id` starts a new run.
3. **Runs never escalate the fetch profile on their own.** Blocked or thin pages are failure records; the circuit breaker may stop a run with a reason. Report that reason; don't restart blindly. The only way a profile changes is the QA loop's `net.continue_run(profile=...)` (render or user agent, inside the QA repair limit; step 5).
4. **Stopping:** the user stops a run from `/tasks` or the `/gather` pane; a stopped run resumes from where it left off (step 1).
5. **Gates:** with Personalized settings a dismissed or auto-resolved question, or an empty answer, is **not approval**: stop and say what is waiting.
6. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.
7. **The QA loop (step 5) decides for itself.** It asks the user nothing while the run goes. With Recommended settings it never asks: a stop that needs a decision takes the recommended option and the run goes on. With Personalized settings it stops and asks `QA stop` with `AskUserQuestion`, only in the FUNDAMENTAL cases listed there that change the result. It never edits `schema.json`, `dataset.yaml` or the discovery part of `source.yaml` (domains, entry points, selectors, item URL pattern, `geo_location`, locale), and never changes a value the user approved: a pause that needs one of them is settled by the recommended option (Recommended) or by the user's answer (Personalized).

## Asking the user

With Recommended settings this skill asks the user nothing. Decide everything yourself (resume, retry or new run; the scope; what to do about failures; every `QA stop`; the hand-over to export) from the evidence and `<session folder>/profile.json`, and say each choice in one line with how to change it. With Personalized settings it asks `Scope` for every new run (steps 2–3) and `QA stop` (step 5), the second only when a paused run needs a decision that changes the result: the schema, what a value means, the geo, an approved value, which category or section counts, or a discovery change that alters what is collected. Blocked pages, duplicates, more items found than requested and a shortfall warning are never asked in either mode: they take the recommended default (retry or skip, the engine's dedupe, stop at the requested count, fix discovery or accept it) and are reported in one line. The `QA stop` question is one `AskUserQuestion` call built from the evidence and the profile: the recommended option first with "(Recommended)" and the reason, the evidence in the first option's `preview`, never an "Other" option (Claude Code adds free text automatically). The guidance skill's "Settings mode" section lists what each mode asks.

## Flow

### 1. Preconditions

From `mcp__plugin_gather_lab__status(dataset)`: every source in the run has a passing crawler (or declarative discovery) and a parser or `map.py`, nothing is stale, and no run is active. If something is missing or stale, name the stage to rerun and stop.

`runs` in the status lists recent runs (newest first, with status, phase, records and failures). A run with status `paused` was stopped by QA, not by the user: it is neither failed nor done. Go to step 5 with its run id (first `mcp__plugin_gather_lab__qa(dataset, run_id, op="status")`); never estimate or resume it, because only `net.continue_run` acknowledges or repairs what paused it. `new` in the arguments (the test stage's hand-over) means a new run: go to step 2. Otherwise decide what this run does from the newest run of this dataset that is not a test sample, unless the user asked for something else ("new run", "retry the failed ones"). A run with `limit` 25 or less in `runs` is the test stage's sample: never resume or retry it here, and with no other run, start a new run (step 2).
- **`stopped`, or `failed`:** resume it (same run id: skips the URLs already done, re-tries failed ones and continues). Say: "Resuming run 20261021T101500123Z-a1b2c3: 640 of 1000 URLs done, 12 failed (say 'new run' to start over, or 'retry failed only')." A run the circuit breaker stopped (reason `circuit breaker: ...`) is not resumed blindly (rule 3): report the reason. With Recommended settings hand over to `gather:export` so that what was collected is exported and the reason is named in its final line; with Personalized settings stop until the user says what to change.
- **`completed` with failures:** retry only the failed URLs (same run id: re-fetches them and replaces their records; a `completed` run can't be resumed). Say: "Retrying the 12 failed URLs of run <id> (say 'new run' to start over)."
- **Anything else** (no run yet, or `completed` without failures): a new run (step 2).

A `failed` run whose reason reads `discovery stopped at the request cap (N requests) with X of Y URLs found` was cut off by the estimate's request cap, not by a broken crawler: resume it. The resume estimate re-measures URLs per request and raises the cap: show its new request count in the estimate block.

### 2. Scope (new run)

A submitted “Collect remaining” choice from sample export sets the scope to all eligible URLs in either mode. Go directly to step 3 for a fresh estimate without `max_urls`. This choice supersedes `start.items` and `first_run`.

A resume or retry already has its scope (the run's own limits): go to step 3. For a new run you pick how much to run, the first that applies:
1. the size the user asked for: the `max-urls` argument or their request ("first 100", "only the shoes category"), or `start.items` in a one-line build;
2. `first_run` from `<session folder>/profile.json`;
3. a small sample, the first 30 URLs (a quick check of the output), when this dataset has no completed run yet besides test samples;
4. all discovered URLs.

Estimate a requested count first. For “crawl 100k URLs”, use `limits={"max_urls": 100000}` even when the site lists millions. In Recommended mode use that scope directly. In Personalized mode ask `Scope` for every new run, including when the request or start interview supplied the size. Put that size first with "(Recommended)" if feasible. Adapt this example to the actual estimate and alternatives. If disk is tight, use the storage options in step 3 in this same dialog.

```yaml
# AskUserQuestion
questions:
  - header: "Scope"
    question: "How many URLs should this run crawl?"
    multiSelect: false
    options:
      - label: "100,000 URLs (Recommended)"
        description: "Matches the size you requested."
        preview: "<estimated duration and disk space for these 100,000 URLs>"
      - label: "30 URLs"
        description: "Collect a small sample first."
```

Wait for the submitted answer. Reuse the estimate if it matches the selection, or estimate the user's chosen size and storage before starting.

Call `mcp__plugin_gather_lab__estimate(dataset, sources, limits={"max_urls": <n>})` for that limit (each returns its own `estimate_id`). A crawled source without `max_urls` comes back `unbounded`, with its size unknown. For "all", take the expected URL count from the latest crawl test's `expected_total.count` (the item total the site shows, read through the plan's locator; less what discovery leaves out, when the plan's note says the count includes those) or else from `explore/notes.md`, and estimate with `limits={"expected_urls": <that count>}`, or one count per source for a multi-source dataset (`limits={"expected_urls": {"<source>": <count>, ...}}`; sources left out stay unbounded). The engine then projects the run from that count (`projected_urls`; it is never a cap). Say the numbers are approximate.

Say the scope in one line, with where it came from and how to change it: "First run: 30 URLs, about 8 seconds, because this dataset has no full run yet (say 'all' to collect everything)." The scope is the estimate's limit: `max_urls` stops the run after the first N URLs per source, and `net.run` takes it from the estimate id. When the user asks for a different size ("all", "first 1000"), estimate that the same way.

A completed capped run has finished. Collecting a larger scope requires a new estimate and a new run.

### 3. Estimate

For the chosen scope (reuse the estimate from step 2 when its limit matches):
- New run: `mcp__plugin_gather_lab__estimate(dataset, sources, limits={"max_urls": <n>})`, or for "all" `limits={"expected_urls": <expected count>}`.
- Resume: `mcp__plugin_gather_lab__estimate(dataset, resume_run_id=<run id>)`; the sources and limits come from that run.
- Retry failed: `mcp__plugin_gather_lab__estimate(dataset, resume_run_id=<run id>, retry_failed=true)`; it covers only the failed URLs, with no discovery.

Show one compact block, starting with the mode and run id for a resume or retry: URLs per source, requests by kind (plain, rendered), estimated duration, estimated disk use and available space (`disk_free_bytes`). Large JS-pinned sources are slow (roughly 200-1,000 pages an hour at concurrency 8): say so.

Keep raw pages by default. If the estimate exceeds available space, compare `disk_bytes_by_retention.records_only` with available space for the **same URL limit**. With Personalized settings, if records fit and raw pages are optional, put “Collect the requested count, records only (Recommended)” first and offer waiting for more space. If the requested run needs more disk even with records only, or raw pages are required, recommend waiting for enough space and offer a smaller run only as an explicit user choice. Explain that keeping only records prevents checking or reparsing those pages from disk. With Recommended settings, use records only if that fits and the user has left retention to you. An explicit requirement to retain pages takes precedence. If neither option fits or the user chooses to wait, leave the run unstarted, give the estimated space needed and available, and say how to continue. Never change the item count on the user's behalf. When retention changes, estimate again with the same scope and `limits.keep_raw=false`. If disk information is unavailable, describe it as unknown.

### 4. Start

Immediately before the full run starts, call `mcp__plugin_gather_lab__progress(dataset)` once. It opens the dashboard in the default browser when available. Include the URL in the run-start message even when it opened. If the user requested a link only, pass `open_browser=false`. Reuse the link through QA pauses and automatic retries. Over SSH, include the returned forwarding command. If the monitor is unavailable, continue with the usual progress updates.

Say in one line what the run covers ("first 30 URLs, about 8 seconds"), then `mcp__plugin_gather_net__run(dataset, estimate_id=<id>)`: the run starts at once when space permits. If it returns `status: "not_started"` and `reason: "insufficient_disk"`, use its current free-space figure and the storage choices in step 3. Tell the user once: the run continues in the background after 2 minutes, progress shows in `/tasks` and the status line (with a QA badge: ok, warn, paused or fixing), and a notice arrives when it ends. Keep answering other questions meanwhile; don't poll. `net.run` returns when the run ends, or when QA pauses it: `status: "paused"`, `reason: "qa"`, the `run_id` and the `checkpoint` that tripped. A paused run goes to step 5 at once.

### 5. Quality control while it runs

The engine checks the records as they arrive: deterministic, no requests (a checkpoint after the first 50 records and then every 10%). In `qa: auto` the first checkpoint pauses a run that keeps raw pages so a sample can be cross-checked; every later one pauses only when a check trips (`fill_drop`, `constant_value`, `numeric_outliers`, `vocabulary_drift`, `schema_invalid`, `duplicate_content`, `off_target`). The engine handles some flags by itself. Identical pages under several URLs keep one copy and quarantine the others (`duplicate_pages`); identical pages that are far emptier than a normal page are soft-404 or block pages, and every copy is quarantined (`duplicate_content`). Off-target URLs are quarantined when the plan's item pattern matches every fixture URL and the page reads poorly; off-pattern pages that read like items are kept and flagged. Export removes repeats of a record. Records that share an entity key but differ are all kept (`key_collision`), never merged silently. A listing that repeats its last page ends there by itself (`pagination_loops` in the run's discovery state and in the report). A paused run is resumable and never failed. When `net.run` or `net.continue_run` returns `status: "paused"`, work this loop **without asking the user anything** (a FUNDAMENTAL case below is settled by the recommended option, or in Personalized settings by one `QA stop` question) and log each decision with `mcp__plugin_gather_lab__qa(dataset, run_id, op="actions", action={"kind": ..., ...})`. `source` is the checkpoint's `source`.

1. **Look.** `mcp__plugin_gather_lab__qa(dataset, run_id, op="status")`: the flags with example URLs, what is quarantined, whether the QA repair limit still has room (`allowance_left`), the last actions. `op="actions"` lists the decisions so far with `fix_attempts` per field.
2. **Cross-check.** For records-only runs, review the flagged records and saved fixtures. Report any checks that need the missing raw pages as unverified. If the issue cannot be resolved from those records, follow the QA stop guidance below. For runs that kept pages, proceed with the sample. `mcp__plugin_gather_lab__qa(dataset, run_id, op="sample", source, k=5)`, and `urls=[...]` of the pages a flag lists when it lists some (so they are among the checked pages). Spawn one `gather:sample-extractor` agent per page, up to 5, all in one message:

   > Dataset `<ds>`, source `<src>`, page `<url>` (a run page, not a fixture: no stem, no field hints). Schema: `<root>/datasets/<ds>/schema.json`. Page: `<page_md_path>`. Raw HTML: `<page_html_path>` (Grep it for values the markdown lacks, such as sizes or a variant map in `data-*` attributes). Fields: <name: type - description, one per field>. Extract the values for every field.

   `<root>` is the `workspace` path from `mcp__plugin_gather_lab__status`; Read that schema for the field list. Give the agents only the field list and the absolute path, never the record's values: the check is only worth anything if it is independent. An extractor's trailing `NEEDS_DECISION` block is not data: pass only its JSON. Then `mcp__plugin_gather_lab__qa(dataset, run_id, op="compare", source, extracted={<url>: <data of that page>, ...})` gives the agreement per field and the disagreements (record value against page value). `not_compared` lists the fields an extractor left empty where the record has a value: they are unverified, not agreed. They do not block continuing, but say which ones in the QA summary (step 6). A field with a pause flag that is also unverified needs a diagnosis.
3. **Agree.** Every `per_field` rate is 0.9 or more and every flag is one the engine handled by itself at severity `warn` (it has an `action`: `quarantined` or `export dedupes`; a flag with severity `pause` always needs a diagnosis): `mcp__plugin_gather_net__continue_run(dataset, run_id)` acknowledges the pause and the run goes on. When it returns `paused` again, start this loop again; when it returns the finished run, go to step 6.
4. **Diagnose.** Otherwise spawn one `gather:qa-analyst` agent: "diagnose. Dataset `<ds>`, source `<src>`, run `<run_id>`. Flags: <flags with example URLs>. Quarantined: <count and reasons>. Agreement per field and up to 6 disagreements: <compare result>. Fix attempts so far: <fix_attempts>." It returns only JSON: `{root_cause, fields, urls, action, confidence, evidence}`. Log it: `action={"kind": "diagnose", "root_cause": ..., "fields": [...], "confidence": ...}`.
5. **Route** by `root_cause`. Read `fix_attempts` first: a field with two attempts is escalated, never tried a third time.

| root_cause | what happens |
|---|---|
| `parser_field` | repair the field, below |
| `fetch_profile` | quarantine the affected URLs the engine has not (`op="quarantine"`, `urls`, `reason`), then `mcp__plugin_gather_net__test_parser(dataset, source, urls=<up to 3 of them>, render=true)`. When they come back with their values (verdict `pass`, not the same block page again): `mcp__plugin_gather_net__continue_run(dataset, run_id, profile={"render": "html"}, requeue_quarantined=true)`. `profile` takes render and user_agent_type only. When rendering does not fix them, they stay quarantined and the run goes on (`net.continue_run(dataset, run_id)`): say in one line how many pages were left out. Another geo or another site is never tried here (`geo`, `discovery` below) |
| `genuine_data` | the values really are like that (a sale, a real out-of-stock): log `kind: "genuine_data"` with the fields and a one-line summary, then `net.continue_run(dataset, run_id)` |
| `duplicates` | the engine already handled them: `net.continue_run(dataset, run_id)` |
| `schema`, `discovery`, `geo`, `other`, or a `confidence` below 0.7 | **escalate** (FUNDAMENTAL, below): change nothing; Recommended settings take the recommended option, Personalized settings ask with `AskUserQuestion` |

**The QA repair limit is silent.** The engine caps the repair a run may do (fetching quarantined pages again, rendering) and never asks about it: a repair is made inside the cap. When `net.continue_run` answers `allowance_exceeded`, nothing changed and the run stays paused: continue without that repair (`net.continue_run(dataset, run_id)`) and say in one line which pages or fields were left as they are, with no figures.

**Repair a parser field** (the same definition, a better implementation; target and SERP sources have no pages to promote, so a wrong `map.py` is an escalation):

1. Evidence: the disagreeing pages from `urls`, 3 at most; a page that was not in the cross-check goes through `op="sample"` with its `urls` and an extractor agent first. Log `kind: "fix_attempt"`, `field`, `source` for each field you are about to repair.
2. `mcp__plugin_gather_lab__qa(dataset, run_id, op="promote", source, urls=<evidence>, expected={<url>: <data of that page>})`: the stored pages become fixtures with `auto-qa` expected data (listed as "review recommended" in the status). A `fundamental_change` error means the values contradict data the user approved: escalate.
3. One `gather:field-coder` agent per failing field, up to 5 in one message:

   > Workspace root `<root>`. Dataset `<ds>`, source `<src>`. Fields: <field>. Submit the corrected field through `lab.validate(dataset, source, kind="field", name=<field>, implementation=<code>)`: the parser returns <record value> where the page shows <page value> (example URLs: <urls>). Keep the field's definition: same meaning, type and unit. It must read every layout, and pass `mcp__plugin_gather_lab__validate(kind="field", name=<field>)` on every fixture, the new ones included.
   `<root>` is the absolute `workspace` value from `mcp__plugin_gather_lab__status`: agents must get absolute paths (Write and Read take nothing else), and a guessed root writes outside the workspace.
4. Validate on the main thread, never on the agent's word: `mcp__plugin_gather_lab__validate(dataset, source, kind="field", name=<field>)` is `passed` and no warning names a human-approved fixture (every stem the status does not list as review recommended). Failing: one retry on Sonnet with the failures listed. Still failing counts as a failed attempt: with two attempts logged for the field, escalate.
5. `mcp__plugin_gather_lab__assemble(dataset, source)`, then `mcp__plugin_gather_lab__validate(dataset, source, kind="parser")`.
6. `mcp__plugin_gather_net__continue_run(dataset, run_id, refresh_parser=true)`: the records collected so far are re-parsed from the stored pages (no requests; the old records are kept for rollback), then the run goes on. The same flag at the next pause is the second failed attempt for that field.

**FUNDAMENTAL: the result would change.** The user's rule: nothing that changes what the dataset is, or what its values mean, is changed by the loop. These cases always escalate:
- **The schema** (`schema`): adding, removing or renaming a field; a field's type, unit, currency or meaning; `required`; the entity keys.
- **The website or source** (`discovery`): another site, domain, section or category; another source or a dedicated scraper; new entry points; changed discovery selectors or item URL pattern; another discovery strategy; a different page type counted as an item; broken discovery (no new URLs at all, or a loop the engine did not end). Never exclude or add a URL pattern yourself.
- **What the values mean** (`geo`): `geo_location`, locale or language. Never try another geo or locale to fix a blocked or odd page; `net.continue_run` refuses a profile that changes them.
- **Approved data:** any change to a value in expected data the user approved (`fundamental_change` from `op="promote"`).
- **No safe decision:** two failed fix attempts on one field, a root cause `other`, a diagnosis with confidence below 0.7, a wrong `map.py`, or a `fundamental_change` error from any tool (for `refresh_parser`: the schema or source definition changed since the run started).

What happens next depends on the settings mode. Blocked pages, duplicates, more items than requested and a discovery warning about a shortfall are not among these cases: they take the recommended default in both modes.
- **Recommended settings:** take the recommended option yourself and go on, with one line saying what you chose and why. "Continue as is" (`net.continue_run(dataset, run_id)`) when the flagged values are a minority of the records: the final line names the flagged fields or values. "Stop here" when the same fault would repeat on the records still to come (most values of a field are wrong): leave the run paused and hand over to `gather:export`, which exports what was collected. Log the choice (`kind: "escalate"`, the root cause and the choice).
- **Personalized settings:** for the first four cases, which change the result, stop the loop, leave the run paused, and ask with `AskUserQuestion` (`QA stop`): one to four questions, the evidence in the question and the first option's `preview` (the flags, the record value against the page value on one or two URLs), and 2-4 options with the recommended one first. The "No safe decision" case takes the recommended option as above.

```yaml
# AskUserQuestion
questions:
  - question: "QA paused run 20261022T101500123Z-a1b2c3 after 50 records: 41 prices read 94.0 where the pages show $104.00, so the schema's EUR price may be wrong for this site. Changing what a field means is your call."
    header: "QA stop"
    multiSelect: false
    options:
      - label: "Keep the run paused (Recommended)"
        description: "Nothing is changed or fetched. Decide the schema or source change yourself (/gather:schema, /gather:crawler or /gather:source), then start a new run."
        preview: "flag: numeric_outliers on price, 41 of 50 records\nrecord 94.0 | page $104.00 | https://shop.example/p/12\nrecord 51.5 | page $57.00 | https://shop.example/p/31"
      - label: "Continue as is"
        description: "Accept these flags and finish the run; the QA summary lists them."
      - label: "Stop here"
        description: "Keep the 50 records collected. Export them now or resume later."
```

Name the stage that would make the change in the first option: `schema` is `/gather:schema`, `discovery` is `/gather:crawler` (or `/gather:explore`), `geo` and another source is `/gather:source`. A dismissed `QA stop` question keeps the run paused (rule 5). Log the answer (`kind: "escalate"`, the root cause and the answer). A change the user chooses is made by its own stage, never by this loop, and the paused run keeps the definition it started with. "Continue as is" is `net.continue_run(dataset, run_id)`. "Stop here" leaves the run paused: it is resumable, and `/gather:export` exports what was collected.

### 6. Review when it ends

**Discovery warnings first.** A run can complete with discovery stopped early: a listing chain that ended on a bad page, or a capped pager, fails no request. The engine compares each source's discovered URLs (+ the ones the crawler dropped) with the site's own total from the crawl test (or the run's `expected_urls`), checks why each listing chain ended, and compares storefronts of one site with each other. When `net.run` or `net.continue_run` returns `discovery_warnings` (also in the report's Discovery section and `qa` status `discovery`), the dataset may be missing items. A shortfall is never a question, in either mode: take the recommended default and say it in one line, with how to change it. The default is to fix discovery for the source (`/gather:crawler`: a chain that ended on an error or before its pager's last page needs the crawler fixed or simply run again; a pager cap needs a partition by filters from `/gather:explore`) and run that source again, once. A second warning on the same source, or one that the crawler can't fix, is accepted as it is: say in one line how many items are missing. Never change discovery yourself outside those stages.

`mcp__plugin_gather_lab__report(dataset, run_id, fmt="md")`: counts, discovered URLs per source next to the site's total and how the listing chains ended, field coverage (thresholds 0.8/0.5), null rates, failures by reason and stage, sample records, and its quality-control section. Give a short plain QA summary from `mcp__plugin_gather_lab__qa(dataset, run_id, op="status")` in a few lines: checks that tripped and what was done about each, records quarantined and why, duplicates the export removes, entity keys shared by records that differ (`key_collisions`: the export keeps them all; widening `entity.keys` or merging them in the map stage changes the schema, so it is the user's call: name it in one line and change nothing), listings that ended in a pagination loop, fields the cross-checks could not verify, fixtures QA added ("review recommended": say which pages, and that `/gather:parser` reviews them), and the pages or fields a repair left as they are at the QA repair limit. For a deeper look, spawn the `gather:qa-analyst` agent with the run id (review mode); it returns anomalies (constant values, implausible prices, duplicates).

Publishing a run report is optional: if the `Artifact` tool is available and `dataset.yaml` has `artifacts: true`, publish the run-report page (copy `${CLAUDE_PLUGIN_ROOT}/templates/artifacts/run-report.html` to your scratchpad and fill its `#data` script from the report as its header comment describes; consider the account's Dashboard artifact type if one is listed). Otherwise `mcp__plugin_gather_lab__report(dataset, run_id, fmt="html")` writes a local file.

If the run had failures, decide from the failures by reason and stage in the report, and say the choice in one line: "312 failures (290 blocked, 22 parse errors): retrying the failed URLs; blocked pages often come back blocked (say 'export as is' to skip)."
- **Blocked or transient failures** (blocked, timeouts, server errors): retry the failed URLs. Estimate with `retry_failed=true` for this run (step 3), then `net.run` with the new `estimate_id`: same run id and profile, only failed URLs are fetched again, and it starts at once. When the user asks to go on with a stopped run, a resume estimate (`resume_run_id` alone) continues it instead. Blocked failures usually come back blocked: say so before retrying them.
- **Parse errors, and the parser changed since the run:** reparse with the current parser: `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" reparse <run_id> --parser current` as its own Bash call (re-applies the parser to stored HTML, no new requests; needs `keep_raw`).
- **Otherwise:** report the failures and export what there is (the next stage writes the successful records). For parse errors on a field, say that fixing it with `/gather:parser fix <field>` and then a reparse recovers them.

If the run ended `stopped`:
- The user stopped it: it stays stopped. Report what it collected, say that `/gather:run` resumes it and `/gather:export` exports what is there, and stop.
- The circuit breaker stopped it: report the reason (rule 3). With Recommended settings hand over to `gather:export` so that what was collected is exported and the reason is named in its final line; with Personalized settings stop until the user says what to change.
- A retry on a `stopped` run covers the failed URLs only and ends `stopped` again with `retry covered the failed URLs only; ...; resume to finish`: the run is not complete. Report that and resume it for the rest (a resume estimate, step 3).

Multi-source datasets: `mcp__plugin_gather_lab__observations(dataset, run_id)` writes `observations.jsonl` with exact-key entity IDs; continue with `gather:map` for entity review.

## Next stage

When the run is complete (or step 6 decided to export what there is), say the result in one line and invoke `gather:export` with `<ds>` (or `gather:map` first for a multi-source dataset). The user can stop here by saying so: the output stays under `.dataset-builder/runs/`.
