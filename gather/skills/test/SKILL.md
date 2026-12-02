---
name: test
description: Test a Gather source end to end on a small sample - crawler plus parser through the same runner as full runs - and review field coverage, failures and records; also test the parser on ad-hoc URLs and promote them to fixtures. Use after the parser is built, or before a full run.
argument-hint: "[dataset] [source | all] [urls...]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__estimate mcp__plugin_gather_lab__report Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief)
---

# Test stage

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

If this conversation was compacted during this stage, invoke this skill again before continuing.

## Non-negotiable rules

1. **Sample runs use the same code path as full runs**: `mcp__plugin_gather_lab__estimate` with a small limit, then `mcp__plugin_gather_net__run`, which starts at once. The pinned fetch profile is used and nothing escalates, so a test that passes predicts the full run. Ad-hoc URLs go through `mcp__plugin_gather_net__test_parser` (the app's Parser Tester): it fetches and parses without writing fixtures.
2. **Coverage thresholds:** a field is good at a fill rate of 0.8 or more, weak from 0.5, bad below 0.5. A URL is good when 0.9 or more of its fields are filled, weak from 0.7.
3. **Error pages are failures, not data.** A record from a blocked or 4xx page is a bug to report. **Report only what the tool results say:** counts, fill rates and example values come from the `net.run` result and `lab.report`; never generalise a value across records ("all in stock") unless the report shows it for every record.
4. **Fixes go back to the stage that owns them:** field problems to `/gather:parser fix <field>`, discovery problems to `/gather:crawler`. Never patch `parser.py` or run output by hand.
5. **Gates:** with Personalized settings a dismissed or auto-resolved question, or an empty answer, is **not approval**: stop and say what is waiting.
6. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

With Recommended settings this stage asks the user nothing. Choose the URLs, the rendering, the pages to promote and the next step yourself by the rules below, and say each choice in one line with how to change it. With Personalized settings it asks `URLs` before step 1 (a sample run of 20 discovered URLs first, with "(Recommended)", or URLs the user gives, which go to step 3) and `Render JS` in step 3, and `Page logic` when the coverage leaves open which of two blocks on a page a weak field should read (the parser stage asks the same question when it recodes the field), as the guidance skill's "Settings mode" section describes. Blocked pages, empty pages and duplicates in the sample are never asked: report them in the coverage lines. Pages it promotes reach the user through the parser's `Samples` table or question. For open input you can neither infer nor find, follow guidance's "Question tools" rule: use the callable question tool's free-text answer; chat only when none is callable.

## Flow

### 1. Sample run

`mcp__plugin_gather_lab__estimate(dataset, sources=[<src> or all], limits={"max_urls": 20})`, say in one line what it covers ("sample run: 20 URLs, about 10 seconds"), then `mcp__plugin_gather_net__run(dataset, estimate_id=<id>, keep_raw=true)` (the sources and limits come from the estimate): the run starts at once.

A run longer than 2 minutes moves to the background; wait for its completion notice. A sample stays below the first QA checkpoint (50 records), so it does not pause; if `net.run` still returns `status: "paused"` (a larger scope), hand over to `/gather:run`, which owns the QA loop.

### 2. Coverage

`mcp__plugin_gather_lab__report(dataset, run_id=<id>, fmt="md")`. Show:
- a field table: fill rate with good/weak/bad per the thresholds;
- URLs: good/weak/bad counts and the worst 3 URLs;
- failures grouped by reason (blocked, not found, timeout, parse error) with one example each;
- the first 3 records (truncated values).

### 3. Ad-hoc URLs (parser tester)

URLs in the arguments, or a request to "test the parser on some pages", skip the sample run and come here. Choose the URLs and the rendering yourself:
- **URLs:** the ones the user pasted (in the arguments or the message), used as given, or a file the user names (Read it; one URL per line). Otherwise the next 5 discovered: `discovered.jsonl` of the latest successful crawl test under `.dataset-builder/crawl_test/<src>/`, minus URLs already in `fixtures/url_map.json`. Only URLs on the source's `domains`; never invent URLs. At most 25 per call.
- **Rendering:** the pinned profile (`render=null`), the same as runs: rendered only when the parser needs it (`source.yaml` `fetch.render`). `render=true` (the page is rendered with JavaScript, Web API run_js) or `render=false` (the raw page) only when the user asks. With Personalized settings, ask `Render JS` with these three, the pinned profile first with "(Recommended)"; the evidence is data quality: whether the values the parser reads sit in the raw page or only appear after rendering.

Say it: "Testing the parser on the next 5 discovered URLs with the pinned profile (paste URLs, or say 'render JS' or 'no rendering', to change)."

Call `mcp__plugin_gather_net__test_parser(dataset, source, urls, render=<null for the pinned profile, true or false>)`. No fixture is written.

Show the outcome as the app's banner, then the details:
- every URL succeeded: **All tests passed**: "Parser ran successfully on N URLs.";
- none succeeded: **Parser test failed**: "All N URLs failed." plus the first error;
- otherwise: **X passed, Y failed** plus the first error.
- a field table from `per_field` (good from 0.8, weak from 0.5, bad below), and per URL its status, coverage (good from 0.9, weak from 0.7) and a short data preview or the error.

Then keep the pages that teach the parser something: promote up to 3 URLs, failing ones first, where the parser failed or a field was empty though the page shows it (the user says it is there, or the field is filled on most of the other URLs). Passing pages are not promoted. `mcp__plugin_gather_net__fetch(dataset, source, urls=<chosen>, mode="fixture")`. Say: "Promoting https://shop.example/p/road-pro to the parser fixtures: price null, coverage 0.62 (say 'don't promote' to skip)." A promoted page stays a fixture, so every later field validation covers it; it has no expected data until the parser stage samples it, and its samples then go through the parser's `Samples` question (step 4). No such page promotes nothing.

### 4. Decide

Decide from the field table: the sample run's report (step 2) or `per_field` of the parser tester (step 3).
- **Fields below 0.8** (weak or bad): fix them. Promote 1-3 URLs where they are empty with `mcp__plugin_gather_net__fetch(dataset, source, urls, mode="fixture")` (skip the ones step 3 already promoted), then invoke `gather:parser` with `<ds> <src> fix <fields>`. Say: "2 fields below 0.8 (color 0.55, rating 0.40): rebuilding them with 3 failing pages as new fixtures (say 'keep them' to go on with the current coverage)." When the user says a value sits elsewhere on the page, invoke `gather:pick` with the field on those pages first: their picks guide the fix. Promoting pages makes the sample approval stale, so the parser first samples the new pages (extract, review gate, approve) and only then recodes the fields. The parser hands back to this stage when the fix is done; a field still below 0.8 after one fix is not fixed again: name it in the hand-over line.
- **Every field at 0.8 or more**, or the user keeps the current coverage: go to the next stage.

The user can ask to test more URLs instead (step 3).

## Next stage

Say one line with the result and invoke `gather:run` with `<ds> new`: a new run with the scope the run stage picks, never a retry of this sample. For a multi-source dataset, test every source first.
