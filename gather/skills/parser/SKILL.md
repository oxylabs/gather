---
name: parser
description: Build the HTML parser for a Gather site source - choose and capture fixtures, extract sample data, show it and get it approved (asked of the user with Personalized settings), code each field with subagents, validate, assemble parser.py and evaluate it. Use after the schema is approved, or to fix fields after a test.
argument-hint: "[dataset] [source] [fix <field>...]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) mcp__plugin_gather_lab__save_document Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__page mcp__plugin_gather_lab__probe mcp__plugin_gather_lab__expected mcp__plugin_gather_lab__validate mcp__plugin_gather_lab__assemble mcp__plugin_gather_lab__pick_fixtures Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate)
---

# Parser stage

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

If this conversation was compacted during this stage, invoke this skill again before continuing.

## Non-negotiable rules

1. **The schema is fixed.** `datasets/<ds>/schema.json` was approved in the schema stage. Never redesign or rewrite it here; a schema change goes back to `/gather:schema`. The one exception is a field's `description` recording a reading chosen in step 3, before the samples are approved.
2. **Sample extraction and approval come before any coding.** Never spawn a field coder until `mcp__plugin_gather_lab__validate` with `kind: "expected"` passes (expected files present, schema-valid, approved for the current hashes). The approver is the user's `Samples` answer in Personalized settings; in Recommended settings you approve after checking the evidence (step 4).
3. **Only `mcp__plugin_gather_lab__expected` writes expected files.** Subagents return JSON; the main thread saves it. Never write `page_N_expected.txt` yourself.
4. **Never paste expected JSON into the chat.** Show the sample table (flat schemas) or the review board, nothing else.
5. **Never write field code on the main thread and never edit `parser/parser.py`.** Field modules come from `gather:field-coder` subagents; `mcp__plugin_gather_lab__assemble` writes `parser.py`.
6. **Validation is the main thread's job, never a subagent's self-report.** After each coder finishes, call `mcp__plugin_gather_lab__validate` with `kind: "field"` for each of its fields.
7. **At most 5 field coders at once**, launched in one message. One retry per failing field (on Sonnet), then it goes to the `Samples` handling of step 7.
8. **`requires_js` is decided by the engine** from field validation (fails on raw, passes on rendered = needs JS). Never take it from a coder's message.
9. **Only parse the fixture URLs.** Never fetch extra pages to "complete" a listing; extract what is there.
10. **Expected data is a reference, not ground truth.** It was extracted from a truncated view: an ACTUAL with more array items is correct. The user's latest instructions override it.
11. **Gates:** with Personalized settings a dismissed or auto-resolved question, or an empty answer, is **not approval**: stop and say what is waiting. A request to skip the review ("I trust it") is not approval either: the sample table is still shown (Recommended) or asked (Personalized).
12. Talk to the user in URLs, not internal filenames (`page_3.html`, `parse_price.py`). Be terse: report findings and results, not intentions.
13. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

**Recommended settings:** this stage asks the user nothing. Decide `Samples` yourself and show the sample table in your reply without waiting for an answer (step 4); decide a field's reading and a page's logic yourself too. Say each choice in one line with how to change it.

**Personalized settings:** this stage asks `Samples` (is the first parsed sample right: step 4; again only for a field the coders can't fill as approved, steps 7 and 9), `Reading` (a field the page offers in two readings: a price with or without VAT, a rating on two scales, two kinds of crossed-out price) and `Page logic` (what the page's own logic means: which of two blocks holds the value, what a variant selector or a pagination element means). Each is one `AskUserQuestion` call built from the evidence and `<session folder>/profile.json`: the recommended option first with "(Recommended)" and the reason in its description, the evidence in the first option's `preview` (for `Reading` and `Page logic`: each candidate value and where it sits on the page), never an "Other" option (Claude Code adds free text). Recommend approving a `Samples` table only when the evidence backs every value: no value is null, and none looks wrong against its field's description or the other pages. When values are doubtful, put "Correct some values (Recommended)" first, name those values in the question and show them first in its preview. Offer approval as another choice. Prose questions are only for open input (pasting URLs, describing a fix).

A `NEEDS_DECISION` block from a sample extractor or a field coder that asks for a reading or a page's logic comes to you: decide it from the schema, the page and the profile (Recommended settings), or ask `Reading` or `Page logic` (Personalized settings), then run that worker again with `Decision: <the answer>`.

## Flow

Resolve the dataset and source from the arguments or the state above (when several match, take the one whose next stage is the parser and say which). Read `schema.json` to know every field. With `fix <field>...` in the arguments the fixtures are already captured: skip steps 1-2. The test or drift stage just promoted failing pages to fixtures (the `page_N` stems `net.fetch` returned; any fixture missing from the `files` of `validate(kind="expected")` has no expected data), which makes the earlier approval stale. Run steps 3-4 for only those pages first (extract, then step 4: approve after the user's answer with Personalized settings, after your own check with Recommended settings), then step 6 for the named fields. Without expected values on the promoted pages a coder that still returns null there would pass validation and the field would stay weak.

### 1. Choose fixtures

Call `mcp__plugin_gather_lab__pick_fixtures(dataset, source, n=6)`. It uses only the latest successful crawl test and spreads picks across URL templates. Use the pages it suggests and say so: "Using the 6 suggested fixture pages, spread across the page templates of the crawl test (paste URLs, or say 'first 6 discovered', to change)." Take the first 6 discovered (the first URLs the crawler emitted) only when the user asks for them. URLs the user pastes replace the set; only accept URLs on the source's `domains`.

### 2. Capture

Announce it ("fetching 6 pages raw and rendered, about 2 minutes"), then call `mcp__plugin_gather_net__fetch(dataset, source, urls, mode="fixture")`. If the call moves to the background, wait for its completion notice before going on. Pages that failed both variants are dropped and named to the user.

Already-captured URLs are not fetched again: use the saved pages (no requests). Refetch only when the fetch profile changed since capture: the URL's `profile` in `fixtures/url_map.json` differs from `source.yaml` `fetch` in anything but `render` (a fixture keeps both the raw and the rendered page). Refetch also the saved pages the user says are outdated or broken. Say it: "Refetching 3 saved pages: they were captured with geo_location US and the source now uses DE."

Refetch: `mcp__plugin_gather_net__fetch(dataset, source, urls=<those URLs>, mode="fixture", force=true)`. It fetches raw and rendered again and overwrites the saved pages; later stages go stale. Each page keeps its `page_N` stem; expected data and field validation for them must be checked again.

### 3. Extract sample data

Pick up to **3** fixtures with both variants (lowest page numbers first; with `fix`, the pages without expected data). Spawn one `gather:sample-extractor` agent per page, all in one message:

> Dataset `<ds>`, source `<src>`, fixture `<stem>` (`<url>`). Schema: `<root>/datasets/<ds>/schema.json`. Page: `<root>/datasets/<ds>/sources/<src>/fixtures/<stem>.md`. Fields: <name: type - description, one per field>. Extract the expected values for every field.

Replace `<root>` with the absolute `workspace` path from `mcp__plugin_gather_lab__status`; the Read tool takes only absolute paths, and an extractor left to guess the root reads the wrong folder. The agent Reads `fixtures/<stem>.md` (the app's extractor input: source URL, rendered markdown and a `<structured_data>` block), takes fields with a hint from `mcp__plugin_gather_lab__page(dataset, source, stem_or_url=<stem>, view="hints")` (the subtree each hint XPath points at; the primary source for that field), and returns only `{"data": {...}, "truncated": {field: "Showing X of Y"}}`.

Why 3 and not all: extraction is the slow part, and 2-3 pages are enough to spot per-field discrepancies. The coders still test against every fixture.

For each result, call `mcp__plugin_gather_lab__expected(dataset, source, op="save", stem, data=<result.data>)` and keep `truncated` for the review ("Showing X of Y"). A schema error comes back in the result: re-run that extractor once with the error. A result that ends with a `NEEDS_DECISION` block saves its JSON as it is. A block about a field the page offers in two readings (a price with or without VAT, two kinds of crossed-out price) is a `Reading`, one about what part of the page means (which of two price blocks, what a variant selector or a pagination element means) is a `Page logic`: with Recommended settings decide it from the schema, the page and the profile (the reading closest to the user's words), say it in one line ("Old price: only the shop's own price cuts (say 'include list prices' to change)."), and re-run that extractor with `Decision: <the answer>`. With Personalized settings ask `Reading` or `Page logic`: one question each, the readings as options with the one closest to the user's words first, "(Recommended)", and the candidate values on the page in its `preview`; then re-run with `Decision: <the answer>`. For a `Reading`, call `mcp__plugin_gather_lab__validate(dataset, source, kind="schema", name=<field>, field_description=<complete updated description>)` before sample approval. Check that it passes. This saves the agreed interpretation for the next steps. A block about what a field is in the schema (not which reading of it) goes back to `/gather:schema` (rule 1).

### 4. Samples

Pick the surface:
- **Flat schema** (top-level scalars or arrays of scalars) and 3 pages or fewer: a fields × pages table (in your reply with Recommended settings, in the preview of the first option with Personalized settings). Truncate cells to about 40 characters; mark arrays "Showing X of Y".
- **Listing or nested schema, or more than 3 pages:** the review board artifact (`${CLAUDE_SKILL_DIR}/REVIEW_BOARD.md`) when `dataset.yaml` has `artifacts: true`. Without the `Artifact` tool, or without `artifacts: true` (the default), write the local report with `mcp__plugin_gather_lab__report(dataset, fmt="html")` and give its path; with Recommended settings also show the top-level fields of the first 3 pages as a table, with Personalized settings ask the same question in the terminal.

A value the extractor didn't find shows as `null: not found on the page`, so the reader can tell missing from wrong. Approving keeps it null; a hint or the picker fills it.

**Recommended settings: decide, show, go on.** Check the evidence: no value is null where the page shows one, and none looks wrong against its field's description or the other pages. Repair what you can first, in one round: a value you can read on the page yourself (find it with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`) goes in with `expected(op="patch", stem, data={field: value}, reviewer="agent")`, and a described fix re-runs the extractor for the affected pages as below. Then approve with `mcp__plugin_gather_lab__expected(op="approve", stem=<each stem>, reviewer="agent")` and run `mcp__plugin_gather_lab__validate(kind="expected")`; don't go on until it passes. Show the table in your reply and do not wait for an answer. What stays doubtful (a null the page may hold, a value that doesn't fit its description) is listed first in the table and named in one line, with how to change it: "Samples approved as shown: 3 pages, 8 fields; color is null on 2 of 3 pages because they don't show it (say 'price on the second page is 89.00', or 'show me on the page', to change a value)." A correction the user makes afterwards is patched in the same way, and `/gather:parser fix <field>` recodes that field.

**Personalized settings: ask `Samples`.**

```yaml
# AskUserQuestion
questions:
  - question: "Review the extracted samples across pages. Approve to start building the parser?"
    header: "Samples"
    multiSelect: false
    options:
      - label: "Approve these values (Recommended)"
        description: "Every field is filled on both pages and fits its description; coding starts from these values."
        preview: "| field | /p/trail-runner-2 | /p/road-pro |\n|---|---|---|\n| title | Trail Runner 2 | Road Pro |\n| price | 129.95 | 89.00 |"
      - label: "Correct some values"
        description: "Type the right value, or say where it is on the page or what to change; I fix only those fields."
      - label: "Show me on the page"
        description: "The page opens in your browser; click where a wrong or missing value really is."
```

- **Corrections with typed values** ("price on the second page is 89.00"): `mcp__plugin_gather_lab__expected(op="patch", stem, data={field: value}, reviewer="user")`.
- **"Show me on the page", or "it's somewhere else on the page"** (the extractor took the old price, only the first size, or found nothing; with Recommended settings only when the user says so): invoke `gather:pick` with that field so the user clicks the right value on each sample page, then re-extract that field with the picks as hints.
- **Described fixes and hints** ("titles should not include the brand", "the color is in the specs table"): re-run the extractor for the affected pages with "PREVIOUS RESULT: <json>" and "CORRECTION INSTRUCTIONS: fix only <fields>: <instruction>"; it copies every other field unchanged. Save with `op="save"`.
- After any correction, show the table again and, with Personalized settings, ask again.
- **On approval** (the user's answer with Personalized settings, your own check above with Recommended): `mcp__plugin_gather_lab__expected(op="approve", stem=<each stem>, reviewer="user")` (`reviewer="agent"` when you approve), then `mcp__plugin_gather_lab__validate(kind="expected")`. Don't go on until it passes. Sample extraction is now done for this round: never re-extract pages that already have approved expected data.

### 5. Plan the coders

Group fields: all scalar fields (strings, numbers, booleans, arrays of scalars) into groups of up to 4; every array of objects and every nested object gets its own coder. Every schema field gets coded, including fields whose sample values are null (other pages may have them). Tell the user the plan: "<N> fields, <K> coding agents (Sonnet), validated one by one."

### 6. Code fields

Launch at most 5 `gather:field-coder` agents in one message (more groups go in a second wave):

> Workspace root `<root>`. Dataset `<ds>`, source `<src>`. Fields: <field> (for a scalar group: <f1>, <f2>, <f3>; one module and one validation per field). Submit each complete field module through `mcp__plugin_gather_lab__validate(dataset, source, kind="field", name=<field>, implementation=<code>)` until it passes on every fixture. If a field is genuinely absent from every page, write a stub returning None and explain which selectors you checked. <instruction, for fixes: what is wrong and the failing URLs>

The agent already knows where the schema, expected files and hints live.

Wait for the completion notices; don't ask the user anything while coders are running.

### 7. Validate on the main thread

For each finished field: `mcp__plugin_gather_lab__validate(dataset, source, kind="field", name=<field>)`.
- Passed: note `requires_rendered` from the result.
- Failed: re-spawn one coder for the failing fields with `model: "sonnet"`, listing the failing fixtures and errors from the result ("returned None on https://... where the expected value is ..."). Validate again.
- Still failing, or a coder stubbed the field as absent: no question of its own. When the approved samples are null for that field on every page, null is already approved: keep the stub and name it in the report. Otherwise:
  - **Recommended settings:** find the approved value on the page with `mcp__plugin_gather_lab__probe`, record a hint (below) and re-run that coder once. When it still fails, leave every approved value as it is (never patch an approved value to null or to the parser's value: it may be one the user corrected), keep the coder's last version or the stub, go on, and say in one line which field still differs from the approved value on which pages, with how to change it ("price on the second page: approved 89.00, the parser returns nothing; say 'show me on the page' for price").
  - **Personalized settings:** show the step 4 `Samples` question again for those fields only: per page, the approved value against `null: <the coder's reason>` (the selectors it checked), with no "(Recommended)". The answer decides: approving keeps the field null on those pages, a hint or a pasted value goes to that field's coder, "Show me on the page" opens the picker.
- A coder that ends with a `NEEDS_DECISION` block: if it asks for a reading or a page's logic, handle it as in step 3 (decide it, or with Personalized settings ask `Reading` or `Page logic`) and run it again with its task plus `Decision: <the answer>`; do not edit the schema now (it would make the sample approval stale), and a reading that contradicts an approved sample goes through step 4. Any other block you answer from the schema, the approved samples and the profile, and run again the same way. What the schema's field means goes back to `/gather:schema` (rule 1); a value that contradicts an approved sample goes through step 4.

"Show me on the page" loads the `gather:pick` skill with the field name (`mcp__plugin_gather_lab__pick(dataset, source, field=<field>)`): the user clicks the value on 1-3 saved pages, the clicks become hints, and that field's coder re-runs. A pasted example value instead: find it with `mcp__plugin_gather_lab__probe` (`//*[contains(text(), '<value>')]`), record `{url, xpath, note}` in `fixtures/field_hints.json` by calling `lab.pick(dataset, source, record=[{"stem": "<page>", "xpath": "<matched xpath>", "field": "<name>"}], open_browser=false)`, and re-run that field's coder with the hint.

### 8. Assemble and check

`mcp__plugin_gather_lab__assemble(dataset, source)`, then `mcp__plugin_gather_lab__validate(kind="parser")` (single module, allowed imports, 2-argument `parse`, runs on every fixture from a temp copy). Fix failures through the field modules, never in `parser.py`.

### 9. Evaluate and fix

`mcp__plugin_gather_lab__evaluate(dataset, source)` compares expected with actual on every fixture (per-field precision, recall, F1). For fields that fail: re-run their coder with an instruction that says exactly what is wrong ("labels should keep trailing colons"), validate, assemble, evaluate again. Fix only failing fields; never re-run all fields. Stop after two rounds: fields still failing are handled as in step 7 (decided with Recommended settings, shown in the `Samples` question with Personalized settings), with the approved value against the parser's on each page.

Then check `source.yaml` `fetch.render`: it must be pinned (`html` when any field requires rendered HTML, otherwise null), never `auto`. The engine sets it at assembly; if it is still `auto`, apply the value from `parser/parser_config.json` with `lab.save_document(dataset, source, document="source.yaml", old_text=<current render line>, content=<revised line>)` and check the spec with `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate` as its own Bash call.

### 10. Report

Tell the user, in URLs: which pages were tested and how they scored, fields stubbed as unextractable or still differing from an approved value (with the coder's reason), and the JS recommendation: "Recommended: use WITHOUT JS rendering (faster)" or "Recommended: use WITH JS rendering (required for this page's dynamic content)".

## Next stage

After the report, say in one line that the parser is ready and invoke the `gather:test` skill with `<ds> <src>`: it runs the crawler and parser on about 20 URLs and checks coverage. Do the same after a `fix`. When the user says to stop here, stop; `/gather:status` shows where to resume.
