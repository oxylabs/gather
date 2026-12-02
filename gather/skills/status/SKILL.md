---
name: status
description: Show where a Gather workspace stands - datasets, sources, stage of each source, stale stages, recent runs - name the next step, and, only when the user asks for it, reset a stage, delete a run or delete a dataset after confirmation. Use when the user asks where they are, what's next, or wants to start a stage over or clean up.
argument-hint: "[dataset] [reset <source> <stage> | delete-run <run_id> | delete]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__progress Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate)
---

# Status

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

For a request to see live progress in a browser, call `mcp__plugin_gather_lab__progress(dataset)` for the named or active dataset. The tool opens the dashboard in a desktop browser. For a link-only request pass `open_browser=false`. Give the returned link and, over SSH, its forwarding command. If the monitor is unavailable, show the ordinary status below.

## Rules

Use the session's `active_dataset` for a continuation without a dataset name. An explicit dataset takes priority. A workspace overview still lists all datasets and runs.

1. Read state only through `mcp__plugin_gather_lab__status(dataset)`; never edit or delete `.dataset-builder/` or `datasets/` files by hand.
2. Keep it short: one line per source (`zalando-de · parser: 7/12 fields valid · stale: none`), then runs, and warnings (missing credentials, stale stages, broken pagination, and `review_recommended` fixture pages that QA added without a human review: name them).
3. Runs come from `runs` in the status, newest first: one line each with id, status (`running`, `paused`, `completed`, `stopped` or `failed`), phase, records and failures, limit and start time. Show up to 5. `paused` means quality control stopped the run at a checkpoint: it is resumable and not failed, and `/gather:run` continues it.
4. Missing or rejected Web API key: give the user the key steps of the `start` skill (its step 1), or tell them `/gather:start` walks them through it. The error's own text names the way that works in this session: `/plugin configure gather@dataset-builder` (`web_api_key`), then `/reload-plugins`, for an installed plugin; `OXYLABS_WEB_API_KEY` in the terminal that starts `claude --plugin-dir` or Codex, then a restart.
5. A source with `spec_error`, or a dataset with `spec_errors`, has an invalid spec: say which file and what is wrong (its `next` starts with `fix datasets/...`), and that you fix it when they say so (Edit the file, then check it with `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate` as its own Bash call). A source marked `direct` is built with the user's own extractor (`/gather:integrate`): it has no crawler or parser stage.
6. **Destructive operations** (reset a stage, delete a run, delete a dataset) run only when the user explicitly asked for one, and then only after an `AskUserQuestion` confirmation (`Reset`) that names exactly what is lost, through `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" ... --yes` in Bash. This is the one question this skill ever asks, in both settings modes. Never offer one during a build or as a way out of a failing stage, never delete files yourself, and never pass `--yes` without that confirmation.
7. A dismissed answer means do nothing.
8. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining. The destructive commands (`reset`, `delete-run`, `delete`) are deliberately not pre-approved.

## Next step

Say the next action from the status result (`next`) in one line, with a stale stage when one needs rebuilding: "Next: test zalando-de (/gather:test zalando-de: crawl and parse about 20 URLs and check coverage); 2 fields are stale since the schema changed." When `next` is null the dataset is complete (its latest run is exported): say so, give the result file in `exports/`, and name a new run (`/gather:run`), another source (`/gather:source`) and a drift check (`/gather:drift`) in that line instead. With no dataset yet, the next step is `/gather:start <url> - <fields>, <how many>, <format>` (the whole build from one line), or `/gather:new` to build it step by step.

When the user invoked status to carry on ("continue", "what's next? do it", "pick up where we left off"), invoke the matching skill (`gather:<stage>` with `<ds> <src>`, or `gather:new`) right away; a complete dataset has nothing to continue. When they only asked where things stand, stop after that line.

## Reset, delete a run, delete a dataset

Do these only when the user asks to start a stage over, clean up, or free disk, or with `reset`, `delete-run` or `delete` in the arguments. They are the app's "reset step", "delete run" and "delete project". Never in a build.

- **Reset a stage** (`explore`, `crawler`, `schema`, `fixtures`, `expected` or `parser`): the only approval the engine records is the sample data (the expected files), so without `--files` a reset just means that data must be approved again; `explore`, `crawler`, `schema` and `parser` take their status from their files and stay done, and a `parser` reset without `--files` changes nothing. With `--files` it also deletes that stage's generated files (`source.yaml` is never deleted), and the confirmation names exactly these:
  - `explore/`; `crawler/` with its test runs; `parser/` plus `map.py`; the dataset's `schema.json`;
  - `expected`: the `page_N_expected.txt` files only;
  - `fixtures`: the whole `fixtures/` folder. That is the saved pages **and** the approved expected files, the picker's `field_hints.json` and selections, and for a target or SERP source the `fixtures/target/` samples, which must be fetched again. To redo only the saved pages, use the parser's refetch instead.
- **Delete a run**: removes `.dataset-builder/runs/<id>/` (records and raw pages). Files already exported to `exports/` are kept. Refused while the run is active.
- **Delete a dataset**: removes `datasets/<ds>/` and its runs. Refused while one of its runs is active.

Confirm first, naming what goes:

```yaml
# AskUserQuestion
questions:
  - question: "Reset the fixtures stage of zalando-de? The sample-data approval is cleared."
    header: "Reset"
    multiSelect: false
    options:
      - label: "Keep the files, clear approvals (Recommended)"
        description: "Saved pages and expected data stay on disk; the sample data must be approved again."
      - label: "Delete the fixtures folder too"
        description: "Removes 6 saved pages, 3 approved expected files and the picker hints. The pages must be fetched again."
      - label: "Cancel"
        description: "Change nothing."
```

For `parser` (and any reset where nothing would be cleared) leave out the keep-files option: offer "Cancel (Recommended)" first, followed by "Delete the parser files" (field modules, parser.py, eval.json; fixtures and expected data stay).

Wait for the user to submit their choice. On cancel, stop. For a confirmed reset or deletion, run the matching command:
- `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" reset <ds> <src> --stage <stage> --yes` (add `--files` for "Delete ... files too"; leave out `<src>` for every source);
- `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" delete-run <run_id> --yes`;
- `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" delete <ds> --yes`.

For a run or a dataset the question is a plain yes/no ("Delete run <id>? Its 1,240 records and raw pages are removed." with [Keep it (Recommended)] [Delete the run]). If the command refuses (an active run), report its message; stop the run from `/tasks` or the `/gather` pane first. Afterwards call `mcp__plugin_gather_lab__status(dataset)` (no dataset after deleting one) and say which stage is next.
