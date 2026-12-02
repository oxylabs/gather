---
name: drift
description: Check whether a Gather parser still works - re-run it on the saved fixtures and on fresh live samples, compare field fill rates and scores with the baseline, and route regressions to a parser fix. Use when a site may have changed or before a scheduled re-run.
argument-hint: "[dataset] [source]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__report mcp__plugin_gather_lab__estimate Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief)
---

# Drift check

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

## Non-negotiable rules

1. **The baseline is `parser/eval.json`** from the last accepted build. Read and keep its per-field scores before evaluating, because evaluation rewrites the file.
2. **Live samples go through the normal test-run path** (estimate, then `net.run`, which starts at once); never fetch them another way.
3. **A regression is fixed in the parser stage** (`/gather:parser fix <field>`), with the drifted pages promoted to fixtures. Never patch `parser.py`.
4. **Gates:** with Personalized settings a dismissed or auto-resolved question, or an empty answer, is **not approval**: stop and say what is waiting.
5. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

This stage asks the user nothing in either settings mode: drifted fields are fixed through the parser's fix path without a question, and you say which and why in one line. Promoted pages reach the user through the parser's `Samples` table (Recommended settings) or question (Personalized settings). For open input you can neither infer nor find, follow guidance's "Question tools" rule: use the callable question tool's free-text answer; chat only when none is callable.

## Flow

1. **Fixtures (no requests):** read `parser/eval.json`, then `mcp__plugin_gather_lab__evaluate(dataset, source)`. A drop here means the parser or its inputs changed, not the site.
2. **Live:** a small test run: `mcp__plugin_gather_lab__estimate(dataset, sources=[source], limits={"max_urls": 20})`, then `mcp__plugin_gather_net__run(dataset, estimate_id=<id>)`, then `mcp__plugin_gather_lab__report(dataset, run_id)`. Compare each field's fill rate with the baseline and with the last full run. For unattended checks, the user can run `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" drift <dataset>` from a terminal or scheduler.
3. Show a table: field, baseline, fixtures now, live now; flag drops of more than 10 points. Nothing flagged: say there is no drift and stop.
4. Fix every flagged field without asking. Say which and why: "price dropped from 0.98 to 0.41 on live pages: rebuilding it with 3 failing live pages as new fixtures (say 'ignore it' to keep the parser as is)." Promote 1-3 failing URLs with `mcp__plugin_gather_net__fetch(mode="fixture")` and invoke `gather:parser` with `<ds> <src> fix <fields>`. Promoting pages makes the sample approval stale, so the parser first samples the new pages (extract, review gate, approve) and only then recodes the fields. A drop on the fixtures only has no live page to promote: invoke the parser fix directly.
