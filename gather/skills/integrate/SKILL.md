---
name: integrate
description: Integrate Oxylabs Web API data acquisition into the user's existing codebase in its own language and stack - scan the repo, derive the schema from their model, build fixtures and approved expected data, write client, extraction and mapping code directly in their stack, gate it with their tests plus evaluate --cmd conformance and a live smoke test, and leave a runbook. Use when the user wants scraping inside an existing service, not a standalone dataset.
argument-hint: "[what to acquire]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) mcp__plugin_gather_lab__save_document Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate)
---

# Integrate into an existing codebase

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

Load the `gather:integration-recipes`, `gather:spec-format` and `gather:fetch-policy` skills if they are not already loaded. If this conversation was compacted during this stage, invoke this skill again before continuing.

## Non-negotiable rules

1. **Their stack, their conventions.** Code goes in the repo's language, HTTP client, config/secret mechanism, test framework and layout. Read neighbouring code before writing.
2. **Direct mode is the default:** write extraction directly in their stack, with fixtures and `lab.evaluate --cmd` as the gate. The Python crawler and parser are only built to "prototype in Python first": when the repo has no runnable test setup, or the user asks for it.
3. **The integration reads credentials from its environment or secret store** (`OXYLABS_WEB_API_KEY`, sent as a Bearer token). Keep keys out of code, config and tests. Live calls during development go only through `mcp__plugin_gather_net__exec`. Follow the `start` skill if the plugin needs a key.
4. **Schema from their model.** `NOT NULL` becomes `x-required`, never JSON-Schema `required`.
5. **Fixtures and expected data follow the build-mode gates:** fixtures captured raw and rendered, sample values approved by the user before any extraction code (the parser skill's steps 1-4).
6. **Conformance is measured, not claimed:** their extractor command must pass `mcp__plugin_gather_lab__evaluate(dataset, source, cmd=...)`.
7. **The user deploys.** Never deploy, schedule or push anything; write a runbook instead.
8. **Gates:** with Personalized settings a dismissed or auto-resolved question, or an empty answer, is **not approval**: stop and say what is waiting.
9. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining. Their own test and smoke commands are the exception: they run through Bash as the repo documents them.

## Asking the user

This skill asks no question of its own. The stages it uses ask theirs by settings mode: `Pages` from explore's plan (step 4), `Fields` from the schema skill (step 3) and `Samples` from the parser skill's sample step (step 4) are decided and said in one line with Recommended settings, and asked with Personalized settings. Decide the approach, placement, sink, scheduler and where the fixtures live from the repo scan and `<session folder>/profile.json`, and say each choice in one line with how to change it.

## Flow

### 1. Repo scan

Find: language and framework, HTTP client conventions, scheduler (cron, Celery, Sidekiq, k8s CronJob, ...), sinks (ORM models, tables, queues), secrets handling, test framework and CI. Summarise in five lines.

### 2. Approach and placement

Write the code directly in the repo's language: fixtures and evaluate are the gate, and no Python goes into their repo. Prototype in Python first (build the standalone crawler and parser, then translate) only when the repo has no runnable test setup to gate the port with, or the user asks for it (rule 2).

Place the code, the sink and the scheduler glue where the scan points: beside the code that does the most similar work, into the model the schema comes from (step 3), on the scheduler the repo already uses (with none, write the job as a command and describe scheduling it in the runbook). Say the approach and the planned layout in one line: "Writing it directly in TypeScript under src/acquisition/shop/ (client.ts, extract.ts with its CLI, map.ts into the Product model, job.ts for the existing cron jobs, extract.test.ts); say 'prototype in Python first' or name another place to change it."

### 3. Dataset spec

Use `lab.save_document` to create `dataset.yaml` and one `source.yaml` per site under `datasets/<ds>/` at the repo root. Saving the dataset spec adds `.dataset-builder/` to `.gitignore`. In direct mode write `extract: {cmd: "<their extractor command>"}` into each `source.yaml` (any non-empty string until the command exists): it is the marker that makes `lab.status` and the status line drop the crawler and parser stages and send the source to this skill. Check the specs with `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate` as its own Bash call (read-only; `lab.status` also shows an invalid spec as `spec_error` / `spec_errors` and sets `next` to the fix). Derive the fields from their model and follow the schema skill through its `Fields` decision and lab validation to save `schema.json`.

### 4. Sources, fixtures and expected data

For each source: run `gather:explore` (autopilot) for URL discovery and stop at its approved plan. In direct mode no crawler is generated, so don't follow explore's hand-off to the crawler stage (step 5 implements discovery in their stack); with the `extract.cmd` marker from step 3 the status line no longer suggests the crawler or parser stage for this source.

Then the parser skill's steps 2-4 only (capture, sample extraction, approval), without its step 1: `pick_fixtures` needs a successful crawl test, which direct mode never has. Choose the fixture URLs yourself: the target page type's `example_urls` in `explore/plan.json` (pages explore verified), topped up to about 6 with URLs the user pastes (only on the source's `domains`). Say: "Using these 6 fixture pages from the approved plan (paste other URLs to change them)." The user sees what was extracted from them in the parser skill's `Samples` table or question. With the "Prototype in Python first" approach the crawler exists after its crawl test and the parser skill's step 1 works as written. Stop after `mcp__plugin_gather_lab__validate(kind="expected")` passes; don't build `parser.py` in direct mode.

Fixture placement: commit them gzipped (tests run offline; a few hundred KB per source), unless the repo's `.gitignore` or its contributing or repository policy excludes such files (HTML, fixtures, binary or large files): then gitignore them and fetch them in CI (keeps the repo clean; CI needs a Web API key). Git LFS only when the user asks for it. Say it in one line with the caveat: "Committing the fixtures gzipped under tests/fixtures/shop/ (about 300 KB); they are third-party pages, so licence and size caveats apply (say 'fetch in CI' to keep them out of the repo)."

### 5. Implement

Write, in their stack (`integration-recipes`): the client (env secrets, status handling, retries, ISO geo, pinned profile, bounded concurrency), extraction per field with a conformance CLI (`--html <file> --url <url>` → JSON on stdout), mapping into their model with idempotent upsert by the entity keys, and scheduler glue. For large codebases, spawn the `gather:integrator` agent with the scan summary, the choices from step 2 and the dataset paths; validate its result yourself in step 6.

URL discovery: implement the explore plan's strategy (sitemap, listing pagination, API) in their stack, following the same rules as `crawler-playbook` (no guessed URLs, worker pool, `CRAWLER_CONCURRENCY`-style env tuning, no barrier batches).

### 6. Gate

1. Their native tests on the fixtures, run with their test command.
2. `mcp__plugin_gather_lab__evaluate(dataset, source, cmd="<their extractor command>")`: fix failing fields one at a time until per-field F1 is acceptable; show the table.
3. Live smoke test, 1-3 requests: `mcp__plugin_gather_net__exec(dataset, source, cmd="<their smoke command>", cwd=<repo dir>)`. The key exists only in that subprocess, as `OXYLABS_WEB_API_KEY` (`OXYLABS_BASE_URL` when set).

### 7. Runbook

Write `docs/acquisition-<source>.md` (or their docs location): configuration and secret names, how to run and schedule, failure records and retries, drift checks (`lab.evaluate --cmd` on fixtures, `/gather:drift`), and the size of a run (URLs, requests, time and disk) from `mcp__plugin_gather_lab__estimate`. Recommend the production pattern that fits their volume (`integration-recipes` → production patterns).

## Done

When the integration passes its tests and the smoke test, say so in one line with the runbook's path, and stop: the user reviews the runbook and deploys when ready (rule 7). Add one line that `/gather:source` adds another site the same way (explore, fixtures and extraction).
