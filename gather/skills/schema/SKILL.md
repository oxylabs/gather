---
name: schema
description: Define and approve the dataset's JSON schema for Gather - from a template, a description, a Web API dedicated-scraper output, an existing data model in the repo, a pasted schema, or values picked on a page. Use before building parsers, or to change fields.
argument-hint: "[dataset] [source]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) mcp__plugin_gather_lab__save_document Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__session mcp__plugin_gather_lab__validate mcp__plugin_gather_lab__page mcp__plugin_gather_lab__pick Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate)
---

# Schema stage

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says which questions you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

Load the `gather:spec-format` skill if it is not already loaded (schema rules). If this conversation was compacted during this stage, invoke this skill again before continuing.

## Non-negotiable rules

1. **Schema rules** (`spec-format`): object with non-empty `properties`; types string, number, integer, boolean, arrays with one typed `items`, nested objects; no `anyOf`/`oneOf`/`allOf`/`not`/`const`/`pattern`/`patternProperties`/`prefixItems`; lists are arrays directly, never wrapped in a one-property object; `format: uri` for URLs; numbers for prices and counts.
2. **No JSON-Schema `required`.** Required-ness goes into `x-required`. `required` makes extractors invent phantom values.
3. **Ground fields in real pages.** Before proposing fields, read one or two crawled target pages with `mcp__plugin_gather_lab__page` (`structured`, then `markdown`) so every field exists on the site. Fetch them first with `mcp__plugin_gather_net__fetch(mode="explore")` if needed.
4. **Flag personal data.** Fields that hold names, emails, phone numbers, addresses or user-generated profiles are marked `[PII]` in the `Fields` question's preview (Personalized settings) and named in one line, before the question or, with Recommended settings, in the line that says the fields, so the user decides knowingly.
5. **Validation gates approval** (as the app's Approve button does). Choosing the fields is the approval: on the `Fields` answer (with Recommended settings, once you have decided them), save the chosen fields through the lab tools in step 3. Validation runs before the engine replaces the approved schema. On errors, fix the draft. With Personalized settings show the errors and ask `Fields` again. With Recommended settings validate the corrected draft and say in one line what changed. A later change marks the parser stale: only the affected fields are rebuilt.
6. **Gates:** a dismissed or auto-resolved question, or an empty answer, is **not approval**. Stop and say what is waiting.
7. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

In either mode a picker choice in the interview supplies the fields through the picker. Otherwise, with Recommended settings this stage decides `Fields` (the fields the start line or interview named, else the fields the pages offer for the stated goal) and says them in one line. With Personalized settings it asks one question, `Fields`: which fields to extract. Choosing them is the approval of the schema, so there is no second question. It is one `AskUserQuestion` call built from the pages you read, the request and `<session folder>/profile.json`: recommend the fields the user already named, or recommend "Click them on a page" when the fields are open. Show the proposed schema in the proposal’s `preview`, never an "Other" option (Claude Code adds free text). Put "(Recommended)" on the first option. When the user already chose the picker, take their field selections there. Decide everything else yourself (names, types, descriptions, `x-required`, the entity key) and say the choice in one line with how to change it. A field the pages offer in two readings (a price with or without VAT, a rating on two scales, two kinds of crossed-out price) is `Reading`: with Personalized settings ask it in one `AskUserQuestion` call, the reading closest to the user's words first with "(Recommended)" and both values from the page in its `preview`; with Recommended settings take that reading, write it into the field's `description` and say it in one line. Blocked or empty pages, more items than asked for and duplicates are never asked.

## Flow

### 1. Propose the fields

Read one or two crawled target pages first (rule 3) and the profile's `goal` and `use`.

Fields the user already named (in the request, the arguments, the dataset README or earlier in this conversation) are the proposal: exactly those, plus `url` as the record key unless they excluded it. A short list never grows into a template's full field set.

When they have not named any, propose the smallest set that still makes a useful record for the page type (product: `title`, `price`, `currency`, `availability`, `url`; article: `title`, `author`, `published_at`, `body`, `url`; listing: an `items` array of `title`, `url`, `price`), plus what the request or the profile's `goal` needs and the pages actually show (a review goal adds `rating` and `review_count`). `${CLAUDE_PLUGIN_ROOT}/templates/schemas/product-detail.json` and `product-listing.json` are only a vocabulary of names and types to borrow from, never the proposal.

Save the proposal with `lab.session(dataset=<ds>, schema_draft=<schema>)`. The draft belongs to this dataset and conversation. Keep field names snake_case and generic; add short descriptions where fields could be confused. For several sources, draft one canonical schema and build a field × source availability matrix from one `structured` read per source (mark fields a source lacks).

Where the context differs:
- **`target`/`serp` source:** "found on the page" means the dedicated scraper's parsed JSON saved by `mcp__plugin_gather_net__fetch_target`. There is no HTML page to click, so leave out the picker option, and a `start.pick` has nothing to open: say so in one line and settle the fields as the settings mode says.
- **Integrate mode:** the proposal is their data model's fields (read their ORM class, DDL or protobuf; `NOT NULL` becomes `x-required`), as for fields the user already named.
- **Pasted values or a pasted schema** come through free text. Find pasted values with `mcp__plugin_gather_lab__probe` (an XPath such as `//*[contains(text(), '<value>')]`, or a bounded `re:<regex>`: `[^<>]{0,200}<value>`, never `[^<>]*<value>[^<>]*`, which is quadratic on a long run without tags and stopped after 10 s) and name the fields in one batch. A schema wrapped in `openapi_schema`, `json_schema` or `schema` is unwrapped first. "Click them on a page" opens the picker (see "Picker selections" below).

### 2. Decide or ask which fields

If the user asked to click or point at the values (the profile's `start.pick` is true, or their words in this build say so), go straight to the picker (below) in either mode, without a `Fields` question.

Otherwise, with Recommended settings, decide the fields and say them in one line; don't ask. In a one-line build (the profile's `start` block names this dataset), the guidance skill's "One-line builds" section says what the line or the interview named: exactly those fields (plus `url` as the record key); otherwise the proposal from step 1 (the fields the pages offer for the stated goal). Say: "Fields: title, price and url (the record key), as your line said (say 'add <field>' or 'make <field> a number' to change)." A field with personal data (rule 4) that nobody named stays out unless the goal needs it; when it stays in, the line says so: "`seller_name` holds personal data (marked PII; say 'drop seller_name' to remove it)." Then write and validate the fields (step 3).

With Personalized settings, ask `Fields`. If a proposed field holds personal data (rule 4), say so in one line first: "`seller_name` holds personal data (marked PII)." Then:

```yaml
# AskUserQuestion
questions:
  - question: "Which fields do you need?"
    header: "Fields"
    multiSelect: false
    options:
      - label: "Click them on a page (Recommended)"
        description: "Click values on a saved page or choose them by number when a browser cannot open."
        preview: "1. I save 1-3 item pages of the site\n2. You see the page or a numbered text list\n3. You select the values you want\n4. I name and type them: your picks are the fields"
      - label: "These 6 fields"
        description: "The core product fields plus the seller, for your price tracker; add more later and only the new ones are built."
        preview: "title         string\nprice         number\ncurrency      string\navailability  string\nseller_name   string  [PII]\nurl           string  (record key)\n\nx-required: title, price"
      - label: "Everything found on the page"
        description: "All 17 fields this page exposes; more fields mean more parser work."
        preview: "title, description, price, currency,\navailability, in_stock, developer, platform[],\ngenres[], game_type, age_rating, meta_score,\nuser_score, product_id, metacritic_url,\nrelated_products[], url"
      - label: "I'll name them"
        description: "Type the field names, and what each holds, in the free-text answer."
```

The example recommends the picker for open-ended fields. When the user already named fields, move the proposal from step 1 to the first position with "(Recommended)" and offer the picker second. Its description says why in a few words ("the fields you named", "core product fields for your price tracker"); its preview is the proposed schema: each field, its type, a `[PII]` mark where it applies, the record key and `x-required`. When the user already named the fields, it is exactly their fields. The third option's preview lists the fields actually found, with their count. Never make "everything" or a template the recommended option. For several sources, the proposal's preview is the availability matrix instead (with Recommended settings the matrix goes in your message), and the schema stays a draft until the batched sample review.

### 3. Write and validate

The answer, or with Recommended settings your decision, is the field set:
- **The proposal:** the draft as it is.
- **Everything found on the page:** every field found, named and typed like the proposal.
- **Click them on a page:** the picker (below); the fields it returns are the answer.
- **I'll name them, or other free text:** exactly the fields they typed (plus `url` unless they excluded it), typed from the pages; pasted values or a pasted schema as in step 1.

If the selected fields differ from the proposal, stage the final field set with `lab.session(dataset=<ds>, schema_draft=<schema>)`. Then call `mcp__plugin_gather_lab__validate(dataset, source, kind="schema", save_draft=true)`. The tool validates the staged draft and saves `datasets/<ds>/schema.json` only on success. Use this path for initial creation, picker selections and later revisions on both hosts. If the tool is unavailable, reconnect the lab server before retrying. Only a passing validation completes the stage. If `dataset.yaml` `entity.keys` names a field the schema doesn't have (the default is `canonical_url`; the page URL is usually `url`), update the key to a schema field through `lab.save_document(dataset, document="dataset.yaml", old_text=<current entity block>, content=<revised block>)`, then run `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate` as its own Bash call. A key must be as fine as a record: when the site has one page or record per colour or size, `[brand, name]` is shared by several records, so use a key that tells them apart (`gtin`, `sku`, `url`, or the name plus the colour field).

Then say one line: "Schema saved: 6 fields, `url` is the record key (say 'add <field>' or 'make <field> a number' to change it; only the changed fields are rebuilt)."

### Picker selections

Both modes offer the picker in the start interview for HTML sites. Personalized also offers it in the schema’s `Fields` question. Use it when `start.pick` is true or the user asks to point out a value. First make sure the source has 1-3 saved pages: if it has none, fetch them yourself, without asking, with `mcp__plugin_gather_net__fetch(dataset, source, urls, mode="fixture")` (item URLs from the latest crawl test or from explore, never guessed). Then load the `gather:pick` skill and follow it. It opens a saved page in the user's browser with `mcp__plugin_gather_lab__pick(dataset, source)`, waits until they are done, turns each pick into a named, typed field (the element's subtree from `mcp__plugin_gather_lab__page(view="element")`), and records the hints in `fixtures/field_hints.json`. Its fields come back here as the answer to `Fields`: write and validate them (step 3) without a second `Fields` question. When the browser cannot open, the pick skill presents a numbered list of saved page values immediately and uses the submitted choices as the field set.

## Next stage

Once the schema validates, hand over at once: invoke `gather:parser` for a `site` source, or `gather:map` for `target` and `serp` sources, with `<ds> <src>`.
