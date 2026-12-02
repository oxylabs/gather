---
name: pick
description: Open the click-to-select picker for a Gather source - a saved page shown in the user's own browser, styled like the live site, where they click the values they want extracted (title, price, every size of a list), name and type them, switch between saved pages, and review or remove their picks. Use when the user wants to point at, click, select or show values on a page; when choosing a schema's fields from what a page shows; and when a parsed value is wrong or missing and the user can show where it really is. Where no browser can open (SSH, a cloud session) it immediately lists numbered values from the saved page for the user to select.
argument-hint: "[dataset] [source] [field]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__pick mcp__plugin_gather_lab__page Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief)
---

# Pick values on a page

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says which questions you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

The picker shows a saved page of a source in the user's browser. Its scripts are removed, so links and buttons do nothing, but the shop's own CSS and images load, so it looks like the live page. The user clicks values and Claude turns each click into a named, typed field with a hint for the parser.

## Offer it when

- **Personalized:** "Click them on a page" is the first option of the `Fields` question, in the start interview and in the schema stage. Picking it (or saying "I'll show you") runs this skill from the schema stage; the start interview only records `start.pick: true`, because the workspace does not exist yet. The saved pages are fetched here, without a question.
- **Recommended:** when website fields are missing, recommend the picker first in the start interview, followed by the option to use a preset directly. A picker choice (browser or numbered list) sets `start.pick: true`. Honor it at schema time. Also open the picker when the user asks directly.
- **Parser stage, sample review and test review (either mode):** the user says a value is wrong, empty or taken from the wrong place (the old price instead of the sale price, the first size only) and can show where it is. Re-picking that field on 2-3 pages is the fastest fix. Pass the field name, so the picker pre-fills it.

Don't offer it for sources without HTML pages (`target`/`serp` sources).

## Non-negotiable rules

1. **Saved pages only.** The picker shows fixtures (`page_N`). If the source has none, fetch 1-3 target pages yourself first, without a question, with `mcp__plugin_gather_net__fetch(dataset, source, urls, mode="fixture")`, using item URLs from the latest crawl test or from explore, never guessed ones.
2. **The user's names win.** A pick the user named in the page keeps its name. A type they chose is kept, and a pick marked as a list becomes an array. Propose names only for unnamed picks.
3. **Hints are never reset.** Picks the user named are already in `fixtures/field_hints.json`. Use `lab.pick` to name each remaining pick and save its hint.
4. **Gates:** a dismissed or auto-resolved question, or an empty answer, is **not approval**. Stop and say what is waiting.
5. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

In both modes, the browser's **Done** button submits the chosen fields. The numbered fallback uses the host question tool for the candidate selection. Use the selected values for the schema's `Fields` question or the parser correction.

## Flow

### 1. Open it

Find the dataset and source from the arguments or the status line. When several sources are possible, take the one the current stage works on and say so: "Picking on <src> (say 'use <other>' to change)." Then call `mcp__plugin_gather_lab__pick(dataset, source)`, adding `field=<name>` when one field is being fixed. The engine starts the picker once per source and opens it in the default browser, except where the session has no browser the user can see (SSH, Linux without a display, a text browser): there it opens nothing and the result says `opened: false`.

**When the initial call returns `opened: false`, go directly to the numbered text selection below.** Use the returned `candidates`. If the user reports the opened browser is unreachable, use the same fallback. Give the optional forwarding command and link only if the user specifically wants a remote browser.

When the browser opens, tell the user in a few lines how it works:
- **Select** (on by default): click a value. A small form opens with an editable suggested field name based on the clicked element (clear it to let Claude name it later), the type (optional), and "A list" for a value that repeats, like sizes or images. Press Add.
- **Hide** removes a popup or anything in the way; **Interact** scrolls and opens tabs as usual.
- The **page menu** switches between saved pages. Picking the same field on 2-3 pages makes the parser more robust.
- **Picks** lists every pick, with Show, rename and Remove.
- If a value only appears after scripts run, the Picks panel says the page is a plain copy. Offer to fetch a rendered copy.

**Chat fallback (a numbered list instead of the page).** Nothing opens, and there is no separate wait question. The candidate selection uses the question tool when callable (`Picker`); use chat only when none is callable.
1. For open-ended field selection, show a single list of relevant values from the returned `candidates` (e.g. title, price and availability), with short suggested field names. Keep the mapping from each displayed number to its stem and XPath. If the initial list misses relevant values or a specific field is being fixed, read the saved page with `mcp__plugin_gather_lab__page(dataset, source, stem_or_url=<stem>, view="markdown")` and choose 3-8 values on it that could be that field (a price block often holds a few: the sale price, the old price, a unit price). Get the XPath of each with `mcp__plugin_gather_lab__pick(dataset, source, stem=<stem>, candidates=["<text seen on the page>", ...], open_browser=false)`: it returns `candidates` as `{n, xpath, text}`, the deepest element whose text contains each fragment, up to 40. If the fixture has no usable values, check another saved item page or fetch the rendered fixture. If none exposes a value, say so and let the user name their fields.
2. Show the numbered values in the question tool's question text, each line the visible value and where it sits ("2) 79,99 EUR, crossed out, next to the title"), and say how to answer in its free-text field: "Choose one or more numbers, for example '1, 3', or name them 'price 1, title 3'. Add 'list' for a repeated value or 'none' to skip." In either mode, offer candidate choices within the tool’s limits. Mark the best match "(Recommended)" and explain which page value supports it. Keep the full numbered list in the question text. Only when no question tool is callable, put the same selection in one chat message. Wait for the submitted answer before saving picks. The numbers are the user's answer to the `Fields` question or to the wrong value: ask nothing else.
   For example, adapt this question to the actual page and its numbered values:

```yaml
# AskUserQuestion
questions:
  - question: "Which values should I collect? 1) Runner 3, the product title. 2) 59.99 EUR, the displayed price. You can also enter numbers or field names."
    header: "Picker"
    multiSelect: false
    options:
      - label: "Title and price (Recommended)"
        description: "Use both product values from this page."
        preview: "1. Runner 3\n2. 59.99 EUR"
      - label: "Price only"
        description: "Collect the displayed price from this page."
```

Save the submitted numbers with `mcp__plugin_gather_lab__pick(dataset, source, record=[{"xpath": "<xpath>", "field": "<name>", "stem": "<page>"}, ...], open_browser=false)`, adding `repeated: true` for a list and `type` when the user gave one. It writes `fixtures/field_hints.json` and `selections.jsonl` exactly as a click does, and returns every pick in `picks` with the new ids in `recorded`. Name the picks the user did not name. A field answered 'none' is left out: say so in one line.
Continue from step 3 with those `picks`.

### 2. Wait for the browser

Give the picker link and tell the user to click **Done** in the page when they finish. Immediately call `mcp__plugin_gather_lab__pick(dataset, source, wait_for=<picker_id from the opening call>)`. On `waiting`, repeat that call silently with the same ID. Leave the browser open and the turn active. On `done`, continue with the returned `picks` immediately. If the result is clipped, read the complete selection list from `fixtures/selections.jsonl`. On `stopped`, end the picker step and keep the saved picks for later. After Done succeeds the picker tries to close its tab. If the browser keeps it open, the saved confirmation is sufficient. Closing the tab before Done does not submit it. Use the numbered fallback if the user reports they cannot use the page.

### 3. Turn picks into fields

The completion result includes the saved picks: `{id, stem, url, field, type, repeated, xpath, textPreview, suggestedName, isRepeatable}`.

For each pick without a name, or with a name the schema doesn't know yet, call `mcp__plugin_gather_lab__page(dataset, source, stem_or_url=<stem>, view="element", xpath=<xpath>)`. It returns the clicked element with its ancestors' attributes, up to 6000 characters. From it, propose:
- a snake_case, generic name, reusing a schema field when the value is one;
- a type (string, number, integer, boolean, an array of strings, or an array of objects for a repeated block);
- a one-line description.

A click on a word inside a value (the "EU" of "EU 36") means the whole value: say so and use the enclosing element.

Show them all in one batch: field, type, example value, page. The picks are the user's answer, so don't ask again; say in one line how to change them: "Say 'rename <field> to <name>' or 'make <field> a number' to change these." A rename the user asks for is made in the draft, not in the picker.

### 4. Hand back

For each previously unnamed pick, call `lab.pick(dataset, source, name_pick=<pick id>, field=<chosen name>)`. The engine saves the name and its hint together. Then continue where the picker was opened from:
- in the schema stage, the fields are the answer to `Fields`: they go into the draft, which the schema stage writes and validates (`/gather:schema`, step 3);
- for a wrong value, `/gather:parser <dataset> <source> fix <field>`. The hints are the field coder's first source for that field.
