---
name: crawler
description: Build and test URL discovery for a Gather site source from the approved crawl plan - declarative discovery (sitemap, listing, URL list) when it covers the targets, otherwise a generated Python crawler written by the crawler-coder subagent - then crawl-test it and check pagination. Use after exploration, or to fix a crawler.
argument-hint: "[dataset] [source]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) mcp__plugin_gather_lab__save_document Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__validate mcp__plugin_gather_lab__page mcp__plugin_gather_lab__probe Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate)
---

# Crawler stage

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

If this conversation was compacted during this stage, invoke this skill again before continuing.

## Non-negotiable rules

1. **The approved plan is the strategy.** `explore/plan.json` and `explore/diagram.mmd`: follow them strictly. If the plan is missing or wrong, go back to `/gather:explore`; don't improvise a new strategy here.
2. **Refine, don't restart.** If `crawler/` already exists, fix what fails; never regenerate working code from scratch.
3. **Code is written by the `gather:crawler-coder` subagent**, never on the main thread, and follows the `crawler-playbook` skill (templates, concurrency, sink, progress lines, gate).
4. **Generated code runs only through `mcp__plugin_gather_net__crawl_test` and `mcp__plugin_gather_net__exec`.** Crawler test runs go through `crawl_test`; `net.exec` is only for the two probes the gate reads, the pagination validation and, when JS is required, the API discovery probe. Never run code with Bash: credentials exist only in those subprocesses.
5. **The gate is code:** `mcp__plugin_gather_lab__validate` with `kind: "crawler"` must pass, and the latest crawl test must succeed, before the stage is done.
6. **Broken pagination blocks the source** (over 50% overlap). Suspect pagination (10-50%) is fixed first (step 4); keeping it means partial coverage, which the user's `Pages` answer accepts (Personalized settings) or the recommended option takes (Recommended settings: say it in one line).
7. **Sample URLs shown to the user come from real crawl-test output.** Never invent them.
8. **Gates:** with Personalized settings a dismissed or auto-resolved question, or an empty answer, is **not approval**: stop and say what is waiting.
9. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

With Recommended settings this stage asks the user nothing: the crawl plan was decided in explore's `Pages` step. With Personalized settings it asks `Strategy` (step 1) and, when the approved pages can't be delivered, explore's `Pages` question again, as the guidance skill's "Settings mode" section describes. Decide the strategy (unless `Strategy` asked it), the navigation path and the pagination fix yourself, from the plan and the crawl tests, and say each choice in one line with how to change it. Blocked or empty pages, duplicates and more items than requested in a crawl test are never asked: report them in one line.

When the approved pages can't be delivered, partial coverage changes the result. With Recommended settings take the recommended option (crawl what the Web API reaches), and say in one line which listings are missing. With Personalized settings ask explore's `Pages` question again: one `AskUserQuestion` call (header `Pages`) built from the evidence and `<session folder>/profile.json`, the recommended option first with "(Recommended)" and the reason, the evidence (what the Web API reaches, what it can't and why) in that option's `preview`, never an "Other" option (Claude Code adds free text).

`mcp__plugin_gather_net__exec` (the coder's two probes) is the only tool that may still show the host's own prompt: never work around it, and never turn it into a question of your own.

## Flow

### 1. Choose the discovery method

Use the approved plan and source preferences from the exploration handoff. On resume or after another writer changes them, use `lab.status(dataset, source=<src>, view="explore")` once. For a legacy list summarized by `saved_sitemap_list`, read the saved discovery block if you need its complete list. For a mixed index keep the index and the selected `sitemap_pattern` together. With `page_type`/`page_type_other`, `category` and `navigation_hints`, the crawler collects only that page type, stays inside the category when one is set, and the plan already accounts for the navigation hints. If `declarative_discovery` is set (a product sitemap, a single listing pattern, or a URL list covers all targets), write it into `source.yaml` `discovery` (`spec-format`) through `lab.save_document(dataset, source, document="source.yaml", old_text=<current discovery block>, content=<revised block>)`, use the successful save as the spec check, and skip to step 3. Otherwise `discovery: {strategy: code, entry: crawler/main.py}`.

Summarise for the user before coding: entry points, navigation path, selectors, pagination, and the strategy (plain HTML, an API replayed through the Web API, or rendering). Then go ahead without asking: the plan was decided in explore's `Pages` step. Say: "Generating the crawler from the approved plan: <strategy> (say 'change the strategy' to revise the plan first)." If the user asks for a change, update the plan in `/gather:explore` first (rule 1). With Personalized settings, ask `Strategy` instead of going ahead: "Does this crawl strategy look right before I generate the crawler?", with "Looks good, start coding (Recommended)" first, the summary in its `preview`, and "Adjust the strategy first" (revise the plan in `/gather:explore`, rule 1).

### 2. Generate the crawler

With a Codex key entered in chat, have the coder request authenticated tests and probes from the main thread. Run those calls yourself and give the coder their results so it can iterate.

Spawn one `gather:crawler-coder` agent:

> Dataset `<ds>`, source `<src>`. Write the URL-discovery crawler in `datasets/<ds>/sources/<src>/crawler/` following the `crawler-playbook` skill. The plan is `explore/plan.json` with `explore/diagram.mmd`: follow this strategy strictly. <If crawler/ exists: "Refine the existing crawler; do not restart. Problem: <failure>">. Don't write `scraper.py` or `storage.py` (the gate copies the canonical versions in); copy `requirements.txt` from `${CLAUDE_PLUGIN_ROOT}/templates/crawler/` unchanged. Crawl preferences: <source.yaml preferences or none>. JS required: <true/false>; discovered APIs: <summary with each one's replay result, or none>. Test the crawler only with `mcp__plugin_gather_net__crawl_test` (`max_pages` 1, `max_urls` 10 while coding; 3 and 50 before the gate). Use `mcp__plugin_gather_net__exec` only for the API probe (if JS is required) and the pagination validation, saved to `crawler/test_runs/`. Iterate until `mcp__plugin_gather_lab__validate(kind="crawler")` passes. Return: files written, the pagination verdict, sample URLs from a real run, and a `NEEDS_DECISION` block for any decision you can't make.

Wait for its completion notice. If it returns a `NEEDS_DECISION` block (an opaque API response, login needed), answer it yourself from the plan, the profile and the evidence (the `gather:guidance` skill, "Escalation") and re-spawn it with its task plus `Decision: <the answer>`, refining rather than restarting. A decision that changes the approved pages (a login wall, items the Web API can't reach) takes the recommended option with Recommended settings, and is asked as the `Pages` question (below) with Personalized settings. If it returns an API URL to replay, fetch it with `mcp__plugin_gather_net__fetch(dataset=<ds>, source=<src>, urls=[<api_url>], mode="single")` and re-spawn it with the result.

#### When the Web API can't reach the items

When the coder reports that the Web API can't reach the items (Strategies 1-3 failed), decide in this order without asking, and say each step in one line with the coder's evidence:

1. **Another navigation path.** If the plan has another Web API path to the items, re-spawn the coder with it. Say: "The Web API can't reach the items through <path> (<evidence>), so I'm switching to <next path> from the plan."
2. **Partial coverage**, when no other path works. Crawling only what the Web API reaches (the rest stays out of the dataset) is the recommended option: with Recommended settings take it and say in one line which listings are missing. With Personalized settings ask explore's `Pages` question again with the evidence: which listings and roughly how many items the Web API reaches, which it can't and why. Re-spawn the coder with the answer; for partial coverage, tell the user plainly which listings are missing. Never substitute a browser (Playwright, a local Chrome or any other).

**`.gz`-only sitemaps** (the plan's `site_info.sitemap_gz` is `unreadable`): the same order with no coder involved. A non-gzip path from the plan first (a listing, or an uncompressed sitemap); otherwise partial coverage as above (the `Pages` question with Personalized settings).

### 3. Crawl test

Call `mcp__plugin_gather_lab__validate(dataset, source, kind="crawler")` yourself (never trust the coder's report). For declarative discovery, proceed directly to the required crawl test. For a code crawler, run the test unless the current status shows a success newer than the last code change. Call `mcp__plugin_gather_net__crawl_test(dataset, source, max_pages=3, max_urls=50)`.

Report: URLs found, pages fetched, duration, failures, duplicates, how many URLs match the target URL pattern, and 5-10 real sample URLs. Add the site's own item total (`expected_total.count`, read live through the plan's locator; say if it could not be read) and how the listing chains ended (`chains.by_reason`, with any `discovery_flags`); a full run is compared with that total. If the test failed or found nothing, re-spawn the crawler-coder with the error (refine, don't restart).

The gate's `pagination_tail` and `chain_ends` checks are warnings: the crawler passes, but without a tested tail or `storage.chain_end()` an early stop in a full run goes unnoticed. Re-spawn the crawler-coder once to add them (crawler-playbook rules 13 and 15) before the run stage.

### 4. Pagination verdict

From `crawler/test_runs/pagination_validation_*.json` (or the crawl test's overlap check for declarative discovery):
- **working:** continue.
- **broken** (the source is blocked; say so plainly) or **suspect:** fix it without asking, in this order, and say each step in one line with the overlap statistics: "27% of page-2 items repeat page 1, so I'm looking for the listing's data in its embedded JSON."
  1. **Embedded data:** look for the data or an API URL in the page's embedded JSON (`__NEXT_DATA__` or inline state, through the Web API), following `${CLAUDE_PLUGIN_ROOT}/skills/explore-playbook/API_PROBING.md`; replay an API it names through the Web API and re-spawn the coder with it.
  2. **Another navigation path** from the plan: re-spawn the coder with it.
  3. **Keep it or stop**, when neither works. With Recommended settings keep suspect pagination (the sink drops the repeats; the coverage may be partial) and say so in one line with the overlap statistics. With Personalized settings ask the `Pages` question again with the overlap statistics and sample repeats (`page 1: 48 items, page 2: 48 items, overlap: 13 (27%)` and two repeated URLs) in the first option's preview: keeping suspect pagination (partial coverage) or stopping is the user's call. Broken pagination stays blocked in both modes: say so in one line and finish the build with what the other sources hold, or stop it there with the command that continues it.

## Next stage

When the gate passes and pagination works, say one line with the result ("URL discovery works: 1,240 URLs in the crawl test, pagination clean; defining the fields next.") and invoke the `gather:schema` skill with `<ds> <src>`. If `schema.json` is already approved, invoke `gather:parser` instead.
