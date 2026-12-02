---
name: guidance
description: How Gather works with the user and its own subagents - the two settings modes (Recommended asks for missing inputs and completes any field picking chosen at the start; Personalized asks about each detail that changes the data), the questions each mode asks, what it never asks or shows (permissions, costs, blocked pages, duplicates), the user profile its recommendations come from, the strong main agent and its cheaper workers, and how a worker's question escalates to the main agent. Read by every step skill before its first question or subagent.
user-invocable: false
---

# Guidance

## Session folder

Use the absolute `Session folder` printed by the skill's `gather status --brief` preamble everywhere a skill says `<session folder>`. Get it again in a new or resumed chat. If the host leaves the preamble unexpanded, run the command in the project shell. On Codex follow `${CLAUDE_SKILL_DIR}/CODEX.md`. Give workers the same folder.

At the first Gather stage in a conversation, bind both `lab.set_workspace` and `net.set_workspace` to the project with the native `session_id` from that folder's name (remove the leading `claude-` or `codex-`). Repeat after a session switch or server reconnect. Each server returns `session_dir`; it must match the preamble before continuing. This also handles Claude Code resuming a chat after its servers started. The profile, drafts and review UI files belong to this folder. Dataset specs, approvals and run history belong to the project.

## Question tools

For `Settings` and every other question allowed by the settings mode, use the host's question tool when available: `AskUserQuestion` in Claude Code, or the callable question tool in the current Codex session (see `${CLAUDE_SKILL_DIR}/CODEX.md`). This includes open input such as a URL or topic, the start interview, sample review, numbered picker candidates. Follow the actual tool's schema and include the context, options, recommendation and evidence inside the question so the user can answer from that dialog alone.

Use the tool's free-text answer for open input; do not put a question in prose just because its answer is free text. Only when no question tool is callable in the current session and mode, ask the same question in chat and wait. An asynchronous question is pending until the user submits an answer: its acknowledgement or preselected option is not an answer, and no dependent step continues while it is pending. Only the main agent asks, and this rule adds no questions to either settings mode.

## Two modes

A build runs in one of two settings modes, chosen once at the start (`Settings`, below):

- **Recommended** is for a user who wants to try the tool out. After `Settings` and the start interview (which asks only what the start line left out: `Site`, `Fields`, `Items`, `Format`), it decides the build details. After a capped sample export, it offers the collection choices in the export skill. The pages to crawl, the fields and the first sample are decided by you, each said in one line. The build ends with the result file's path.
- **Personalized** is for a user who wants exact data. It asks about each detail that shapes the data: the three questions, the stage questions and, while it collects, the factual questions that change the result (tables below).

In Recommended mode, make the detailed decisions and say in one line what you chose, why and how to change it: "Country: DE, from the .de domain (say 'use US' to change it)." In Personalized mode, ask every applicable build question, put the suggested option first with the label "(Recommended)", explain why, and wait for the user to choose. Selecting any option keeps the current mode. Only an explicit settings choice changes it. In both modes, skip "Continue?" between stages: when a stage is done, hand over to the next one, unless the user asked for that stage alone ("just build the parser"); then answer and stop. The same at the end of a build: never ask "What next?". Give the result path. For a capped sample, follow the export skill’s collection question in either mode. A final export ends the build.

**Never asked or shown, in either mode:**
- A permission or consent of any kind. The plugin's own tools and its own files in the workspace run without a prompt; Claude Code and Codex still show their own prompts for arbitrary shell commands, which are not yours to answer or avoid.
- A cost, credit, unit or price: what a request costs differs per user (prices, free trials), so nothing you say or show guesses it. Say how many URLs, how long and how much disk, never what it costs.
- Blocked or empty pages, more items found than requested, duplicates, entity key collisions. Take the recommended default (retry or skip the blocked pages inside the engine's QA repair limit, stop at the requested count, let the export remove the repeats and keep the colliding keys) and report it in one plain line.

**Silent limits.** The engine keeps its own limits (the QA repair limit, the request cap, the circuit breaker). At one, that work stops and you say in one line what was left undone ("12 blocked pages were left as they are"), with no figures of cost. Never work around one.

## Settings mode

Every fresh build asks `Settings` first, even in the same terminal, workspace or chat. A previous choice can order the options. Wait for a new submitted answer. A direct `new` invocation follows the same rule. Reuse the current build’s submitted answer on handoff from `start` or on an explicit resume of that build. Ask:

```yaml
# AskUserQuestion
questions:
  - question: "How much should Gather ask you while it builds this dataset?"
    header: "Settings"
    multiSelect: false
    options:
      - label: "Recommended settings (Recommended)"
        description: "For a quick start, answer any missing setup questions and I handle the details. Pages, fields and the first sample are decided for you and each said in one line; the last thing you read is the result file."
      - label: "Personalized settings"
        description: "For exact data: also asks about each detail (pages, fields, the first sample, page type, country, device, category, navigation, crawl strategy, test URLs and rendering, run size, export formats and output) and about what the pages leave open (a field read two ways, what a page element means). Can pick fields by clicking them on a page."
```

A dismissed or empty Settings answer leaves the mode unchanged. Wait for a submitted choice before continuing this start. An older profile with `basis.settings` set to `default` supplies a suggestion. If the current build has no explicit mode choice, ask `Settings`. Write the choice into the profile as `settings` (`recommended` or `personalized`), with `basis.settings` `said`, and update it whenever the user says so ("ask me more", "stop asking"). Claude Code records a submitted Gather Settings choice in the session profile immediately. On other hosts, save the selected mode before handing over. Every stage uses the user's latest explicit choice, including when the profile is missing or unreadable.

### Recommended (`settings: recommended`)

Asks `Settings`, the applicable start interview inputs and the collection choice after a capped sample export. When the user chooses the picker there, they finish that selection on a saved page after exploration. Apply the mode before composing a question. The three questions are yours to decide, each said in one line, with the "One-line builds" shortcuts:
- **`Pages`:** the plan's pages (what the line said, else the item pages the plan finds). "Collecting the product pages listed under /products (say 'revise the plan' to change)."
- **`Fields`:** the line's or the interview's fields (plus `url` as the record key), else the fields the pages offer for the stated goal. "Fields: title, price and url (the record key) (say 'add <field>' to change)."
- **`Samples`:** show the sample table in your reply and go on without waiting. Approve it only when the evidence backs every value (two independent extractions agree, nothing flagged); otherwise repair what you can first, then show the table with the doubtful values listed first and say so in one line.
- **A stop** (a `QA stop`, a gate that keeps failing, any "stop, don't guess" point) takes the recommended option and continues. When nothing works, finish with what you have: export what was collected and name the file.
- **A topic-only start** takes the top site: the first candidate of `net.search` after the dedicated-scraper check.
- **The picker** is an option of the start interview’s `Fields` question for HTML sites. When website fields are unspecified, recommend "Click them on a page" first. Offer the suggested field set second as a way to continue directly. Use the picker when selected or explicitly requested. If the user already gave field names, use those directly.

### Personalized (`settings: personalized`)

The three questions, never skipped (what a one-line start said becomes their first option), plus these stage questions, each when its stage reaches it:

| Header | The question | Asked in | It sets |
|---|---|---|---|
| `Page type` | What pages are you looking for? | `new` step 2; `source` Add, per site source | `preferences.page_type` |
| `Country` | Which country should pages be fetched from? | `new` step 2 | `fetch.geo_location` |
| `Device` | Should pages be fetched as a desktop or a mobile browser? | `new` step 2 | `fetch.user_agent_type` |
| `Category` | Should the crawler stay in one category? | `new` step 2; `source` Add | `preferences.category` |
| `Navigation` | Any navigation or pagination insights? | `new` step 2; `source` Add | `preferences.navigation_hints` |
| `Strategy` | Does this crawl strategy look right before I generate the crawler? | `crawler` step 1 | the strategy, or a revised plan |
| `URLs` | Which URLs should the parser be tested on? | `test`, before step 1 | a sample run, or the user's URLs (step 3) |
| `Render JS` | Render JavaScript when fetching them? | `test` step 3 | `render` of `net.test_parser` |
| `Scope` | How much should this run cover? | `run` step 2 | the limit to estimate |
| `Export` | Which files should I export? | `export` | `--formats` and the standalone project |
| `Output` | Where should the exported runner send parsed records by default? | `export`, with the project | `storage_type` |
| `Reading` | Which reading of this field do you want? | `parser`, `map`, while a field is coded | the field's `description` and its parser |
| `Page logic` | What does this part of the page mean? | `explore`, `parser`, `test` | the plan, the field's parser |
| `QA stop` | A paused run would change the result: what should it do? | `run` step 5 | the stage that makes the change |

The three questions are `Pages` (which pages to crawl; `explore`, `source`), `Fields` (which fields to extract; `schema`, or the start interview) and `Samples` (is the first parsed sample right; `parser`, `map`). When fields are open, `Fields` offers "Click them on a page" as its first option in the start interview and in `schema`: the pages it needs are fetched automatically first (see "The picker" below).

**During collection** Personalized asks only what changes the result, and only after you looked at the evidence:
- `Reading`: a field the page offers in two readings (a price with or without VAT or shipping, two kinds of crossed-out price, a rating on two scales). Options: the readings, the one closest to the user's words first with "(Recommended)".
- `Page logic`: what the page's own logic means when it changes what is collected (which of two price blocks is the price, what a variant selector or a pagination element means). The same shape.
- `QA stop`: a paused run whose cause would change the schema, what a value means (geo, locale), an approved value, or which category or section counts (the run skill's FUNDAMENTAL cases).
Everything in "Never asked or shown" stays unasked here too.

Build each question like the three: one `AskUserQuestion` call, 2-4 options from the evidence and the profile, the option you would have taken first with "(Recommended)" and why, the evidence in the first option's `preview` on a single-select question (`Export` is multiSelect). Ask it even when you could decide it. For `Scope`, put a previously requested size first as the recommendation and wait for the answer before starting a new run. Recommended decides each of them and says it in one line.

Ask one of the three again only when its answer stopped holding: the site can't deliver the approved pages (`Pages`, with the evidence), a field can't be filled as approved (`Fields`), or a value contradicts an approved sample (`Samples`). The run skill's `QA stop` is that case during a run.

Open input you can neither infer nor find (no site and no topic) also uses the question tool when available. The start interview covers `Site`, `Fields`, `Items` and `Format`. Recommended asks for missing inputs. Personalized presents all four with the values from the request as the first options. In Codex, present one selectable question at a time as described in `${CLAUDE_SKILL_DIR}/CODEX.md`. Claude Code may group the interview questions.

## The picker

The user may point at values on a saved copy of a page in their own browser (`gather:pick`) instead of naming fields. Both modes offer it for HTML sites in the start interview when asking `Fields`. Personalized also offers it at schema time. Picking it: fetch the 1-3 fixture pages it needs automatically first (item URLs from the crawl test or explore; no question, no cost line), then open it. In both modes, wait for the browser’s Done button through `lab.pick(wait_for=picker_id)` and continue with the returned picks. If the browser cannot open, present numbered candidate values immediately in the question tool or, when none is callable, in chat. The submitted numbers complete the selection in either mode.

## The user profile

At stage handoffs, reuse the current plan, diagram, profile and skill instructions already in context. Read missing information once on resume and refresh it after an external change. Use `lab.status(dataset, view="next")` when only the next action is needed. Keep progress messages about what the site showed, what that means for the dataset and what happens next.

Create and revise generated workspace documents through `lab.save_document` on both hosts. It accepts `dataset.yaml`, `README.md`, `source.yaml`, `explore/plan.json`, `explore/diagram.mmd` and `explore/notes.md`. Use `old_text` with replacement text to preserve unrelated YAML settings and comments. If the tool is unavailable, reconnect the lab server and retry.

Recommendations come from what you know about the user, kept in `<session folder>/profile.json`. Use the current profile at each stage. Read it if the settings are missing from the handoff or could have changed. Use `mcp__plugin_gather_lab__session(profile=<changed keys>)` for every profile update on both hosts. A null removes a key. Send the complete new `start` block when replacing it. Stage schema proposals with `lab.session(dataset=<ds>, schema_draft=<schema>)`. Save the approved schema with `lab.validate(dataset, source, kind="schema", save_draft=true)`. Use these tools for every schema creation or revision. The engine maintains state.json. Keep these updates and generated script edits out of progress messages. Report dataset decisions, results and failures that need attention.

When the user resumes a build made by an older plugin and this session has no profile yet, look for the project's original `.dataset-builder/profile.json`. If its `start.dataset` matches the dataset being resumed, copy its settings into the current session profile. A fresh build starts with its own request.

Before the first question in a workspace, fill it without asking:
- **The request:** the goal, fields, size, output format, country, how often the data is needed.
- **The workspace:** a code repository (its language, framework and data models) suggests a developer and makes integrate mode an option; an empty folder suggests a one-off dataset.
- **Earlier datasets here** (`mcp__plugin_gather_lab__status`): the formats, countries and run sizes chosen before.
- **The session:** Claude Code or Codex, the site's domain and language.

```json
{
  "updated": "2026-11-13",
  "host": "claude-code",
  "role": "developer",
  "use": "recurring",
  "goal": "daily competitor prices for running shoes",
  "country": "DE",
  "formats": ["csv"],
  "first_run": 30,
  "artifacts": false,
  "settings": "recommended",
  "basis": {"role": "a Python repo with SQLAlchemy models", "country": ".de domain", "formats": "said", "first_run": "said",
            "settings": "said"}
}
```

`role` is `developer`, `analyst` or `unknown`; `use` is `one-off`, `recurring` or `integrate`; `settings` is the settings mode (above). `basis` says where each value came from: `said`, or what you inferred it from. Update the file whenever the user says something that changes it ("use US", "I need this daily").

Before each question (Personalized), and before each decision you say in a line (Recommended):
1. **Check the options.** Look at the evidence (the pages fetched, the fields found on them, the extracted values), not only the profile.
2. **Recommend.** Build 2-4 options from that evidence. Put the one the evidence and the profile support first, with "(Recommended)" in its label, and say why in a few words in its description ("you asked for CSV", "found on all 6 pages"). For `Samples`, recommend approving only when the evidence backs every value (two independent extractions agree, nothing flagged); otherwise recommend reviewing or correcting the doubtful values and show them first.
3. **Show the evidence** in the first option's `preview`.

## One-line builds

`/gather:start` (the `start` skill) builds a dataset from one line, such as `https://sandbox.oxylabs.io/products - title, price, 30 products, CSV`, or from no line: its interview asks what the line didn't give. The `new` stage records what the line and the interview answered in the profile's `start` block:

```json
"start": {"dataset": "sandbox-products", "pages": "the product pages listed under https://sandbox.oxylabs.io/products",
          "fields": ["title", "price"], "items": 30, "format": "csv"}
```

`pages`, `fields` and `items` are `null` when the line did not say them; `format` is `csv` unless it named another. `pick` is `true` when the user chose "Click them on a page" or "Choose from a numbered list" in the interview (`fields` stays `null`). `new` also sets `formats` to `[<format>]` and `first_run` to `items` (when given), with `basis` `said` (`formats`: `start default` when the line named none). With Personalized settings, use the supplied values as recommendations for `Pages`, `Fields`, `Scope` and `Export`. The user chooses at each stage. Until that dataset's export, every stage working on it follows these rules:
- **`Pages`** (`explore`, step 5): with Recommended settings, decide it: what `start.pages` names when the plan collects exactly those, with every `needs_decision` item decided and pagination validated, else the plan's item pages. Say: "Collecting the product pages listed under /products, as your line said (say 'revise the plan' to change)." Personalized asks `Pages`, with what the line said as the first option when the site offers it.
- **`Fields`** (`schema`, step 2): when `start.pick` is true in either mode, use the picker selections and continue to validation. Otherwise, with Recommended settings, decide it: `start.fields` when every one of them is found on the crawled pages and none holds personal data (write exactly those, plus `url` as the record key), else the fields the pages offer for the stated goal, without personal data. Say: "Fields: title, price and url (the record key), as your line said (say 'add <field>' to change)." In Personalized mode without a picker choice, ask `Fields`, with the line's fields as the recommended option.
- **`Samples`**: Recommended shows the table and goes on; Personalized asks.
- **Size and format:** Use `start.items` and `start.format` directly in Recommended mode. In Personalized mode these are the suggested run size and export format. Apply the submitted answers. A subsequent “Collect remaining” choice supersedes the sample limit for the next run.
- **Stop, don't guess.** When a stage fails and its own rules don't recover it (a gate that keeps failing, an engine error, a dismissed question), or reaches a decision only the user can make: with Recommended settings take the recommended option and continue, and when nothing works finish with what you have (export what was collected, say what is missing in one line, name the file); with Personalized settings, if it is a question this guidance lists, ask it, otherwise stop the build there. Say which stage stopped and why, and the command that continues it: `/gather:<stage> <ds> <src>`. With Personalized settings, never pick an answer for the user to keep going.

The export removes the `start` block with `lab.session(profile={"start": null})` after the final export or when the user chooses to finish with the sample. A `/gather:new` the user runs themselves (not the `start` skill's hand-over) drops a leftover `start` block.

## The result

One file in the chosen format (CSV unless the user named another) at `<workspace>/exports/<dataset>-<YYYY-MM-DD>.<format>` (`-2`, `-3` when that name is taken: nothing is overwritten), for `/gather:new` builds too unless the user asked for more formats. The final message of a build is one plain line with the absolute path and the row count: "Done: /abs/path/exports/sandbox-products-2026-11-18.csv (30 rows)." Add a short clause only for something left out that the user must know (a stopped run, blocked pages that were left).

## Main agent and workers

| Role | Who | Claude Code | Codex |
|---|---|---|---|
| Main agent: manages the build and is the only one who talks to the user | the step skills | `claude-opus-5-5`, effort `xhigh` (each step skill's `model` and `effort`) | `gpt-6.1-sol`, `model_reasoning_effort = "xhigh"` |
| Workers | the `gather:*` agents, also when a workflow starts them | `claude-sonnet-5-5`, effort `high` (each agent file's `model` and `effort`) | `spawn_agent` with `model: "gpt-6.1-terra"`, `reasoning_effort: "high"` |

Give workers the work that fills context or runs in parallel: sample extraction, field coding, crawler coding, scouting sites, reviewing a run. Keep the decisions and the user on the main thread.

## Escalation

Only the main agent asks the user. A worker that reaches a decision it can't make from its task and the files never guesses and never asks the user. It stops and ends its reply with this block:

```text
NEEDS_DECISION
question: <one sentence>
options: <2-4 short options, the one it would pick first>
why: <what it found: file paths, values, pages>
```

1. Its manager (the agent or workflow that started it) answers from its own context when it can: the profile, the specs, the user's earlier answers, the evidence. It then runs the worker again with its original task plus `Decision: <the answer>`.
2. A manager that can't answer, because the answer needs context it doesn't have, passes the block up unchanged and adds what it knows. A workflow returns the block in its result.
3. The main agent is the last manager. It decides itself, unless the decision is one the settings mode lets it ask: with Personalized settings, the three questions, `Reading`, `Page logic` and `QA stop`, or a change to an earlier answer: only then it asks the user. With Recommended settings it never asks: it takes the recommended option and says it in one line. A question about blocked pages, duplicates or counts is always decided, never asked. The answer goes back down the same way to the worker that asked.
