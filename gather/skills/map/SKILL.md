---
name: map
description: Map Web API dedicated-scraper output (target and serp sources) onto the dataset's canonical schema with map.py, and review multi-source entity links and coverage after a run. Use for Amazon, Walmart, Google Shopping or Google search sources, and for multi-source datasets.
argument-hint: "[dataset] [source | entities <run_id>]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) Grep mcp__plugin_gather_lab__status mcp__plugin_gather_lab__observations mcp__plugin_gather_lab__entities mcp__plugin_gather_lab__report Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief)
---

# Map stage

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says which questions you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

If this conversation was compacted during this stage, invoke this skill again before continuing.

## Non-negotiable rules

1. **`map.py` is small and pure.** `datasets/<ds>/sources/<src>/map.py` defines `map(parsed: dict, url: str = "") -> dict | list[dict]`, turning the endpoint's parsed JSON (the Web API's `results[0].json`) into canonical records. Standard library only; no network, no file access.
2. **Never invent values.** A canonical field without a source value is null. No currency conversion (it needs external rates): keep the original currency field.
3. **Tested on saved target JSON**, not live calls: the samples saved by `mcp__plugin_gather_net__fetch_target` are the fixtures, and `mcp__plugin_gather_lab__evaluate(dataset, source)` runs `map.py` over them.
4. **Exact keys link entities; similarity only proposes.** `observations` links records by the `entity.keys` in `dataset.yaml` (GTIN/EAN, brand + MPN, canonical URL). A fuzzy match is only a candidate: it stays a separate entity unless the user names it for merging; never merge on similarity alone.
5. **Gates:** a dismissed or auto-resolved question, or an empty answer, is **not approval**. Stop and say what is waiting.
6. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

With Recommended settings this stage asks nothing: it decides `Samples` itself and shows the sample table in its reply without waiting for an answer. With Personalized settings it asks one question, `Samples`: are the mapped sample records right. It is one `AskUserQuestion` call built from the scraper's real output and `<session folder>/profile.json`, the evidence in the first option's `preview`, never an "Other" option (Claude Code adds free text). Entity review asks nothing in either mode: fuzzy candidates stay separate unless the user asks to merge them (step 2). Decide everything else yourself (field mapping, merge policies) and say the choice in one line with how to change it. A scraper field that comes in two readings (a price with or without VAT, a rating on two scales) is `Reading`: with Personalized settings ask it in one `AskUserQuestion` call before you write `map.py` (the reading closest to the user's words first with "(Recommended)", both values from the saved JSON in its `preview`); with Recommended settings take that reading and say it in one line. A worker's `NEEDS_DECISION` of the `Reading` or `Page logic` kind comes to you and is settled the same way. Empty or blocked scraper results and duplicates are never asked: take the default and report it in one line.

## Source mapping (`target`, `serp`)

1. Make sure 3-6 samples exist: `mcp__plugin_gather_net__fetch_target(dataset, source, endpoint, params)` per query or URL (`params.query` or `params.url`) (each is one request).
2. Read the saved parsed JSON and `schema.json`; submit the complete `map.py` through `lab.evaluate(dataset, source, mapper=<code>)` on the main thread. Example:

```python
def map(parsed: dict, url: str = "") -> dict:
    content = parsed.get("content", parsed)
    price = content.get("price")
    return {
        "title": content.get("title"),
        "brand": content.get("brand") or content.get("manufacturer"),
        "price": float(price) if isinstance(price, (int, float, str)) and str(price).strip() else None,
        "currency": content.get("currency"),
        "gtin": (content.get("product_details") or {}).get("ean"),
        "canonical_url": content.get("url") or url,
    }
```

3. Read the evaluation result. Submit corrected code with the same call until it runs on every sample and fill rates match what the samples contain.
4. `Samples`: build a fields table with the fill rates across all samples and the mapped record from the evaluation's `preview`, each value beside the key it came from in that sample's saved JSON (`fixtures/target/`; Grep it for the key). The evidence backs approving only when each mapped value is the one at its key in the saved JSON (no conversion, nothing invented: rule 2), the evaluation has no `failures`, and no field is null where the samples carry a value. With Recommended settings, show the table in your reply and go on without waiting: when the evidence backs every value, say "Mapping decided: every value matches the scraper's JSON on all 4 samples (say 'correct <field>' to change one)."; otherwise list the doubtful values first, fix `map.py` where the saved JSON shows the right key, leave a field null where it does not (rule 2), and say in one line which. With Personalized settings, ask `Samples` with that table in the first option's `preview`; when the evidence does not back every value, recommend "Correct some values (Recommended)" first. Show the doubtful values in that option’s preview and offer approval separately.

```yaml
# AskUserQuestion
questions:
  - question: "Are these mapped records right? They become the reference for the test run."
    header: "Samples"
    multiSelect: false
    options:
      - label: "Approve the mapping (Recommended)"
        description: "Every value matches the scraper's JSON on all 4 samples; nothing was converted."
        preview: "field          fill  sample 1 (B0CX23V2ZK)  from key\ntitle          4/4   Trail Runner 2         title\nprice          4/4   129.95                 price\ncurrency       4/4   EUR                    currency\nbrand          3/4   Acme                   brand\ngtin           0/4   null                   product_details.ean (absent)\ncanonical_url  4/4   amazon.de/dp/B0CX23V2ZK  url"
      - label: "Correct some values"
        description: "Tell me which values are wrong; I fix map.py for those fields only and show the records again."
```

- **Corrections:** Submit the corrected mapper with the same evaluation call, and show the table again (Personalized settings: ask `Samples` again).
- **On approval, or with Recommended settings once you have said your decision:** go to "Next stage". A dismissed question is not approval (rule 5).

## Entity review (after a run, multi-source)

1. `mcp__plugin_gather_lab__observations(dataset, run_id)` writes `runs/<id>/observations.jsonl` (every record plus `entity_id`, null when no key is filled) and returns counts: `records`, `with_key`, `without_key`, `entities`, `multi_source` (entities seen by two or more sources), `groups_by_key` and `conflicts` (per field, entities whose sources disagree). Show them as a short table. Never Read the file whole: Grep it (`-c '"entity_id": null'`, `-m 5`).
2. **Fuzzy candidates.** `mcp__plugin_gather_lab__entities(dataset, run_id, op="candidates")` returns groups of records from different sources that look like one product (brand + title similarity, `threshold` 0.88 by default; raise it for fewer, safer groups). Don't ask about them: they stay separate entities (no `merges`). List the groups numbered, the first 10 when there are more (members: title, source, URL), and say in one line how to merge: "12 groups look like one product across sources; they stay separate (say 'merge 1, 3' to join groups)." Only groups the user names in a later message are merged: run step 4 again with them as `merges`, a list of entity-id lists. Skip this step when there are no candidates.
3. **Coverage and conflicts.** `entities(dataset, run_id, op="matrix")` returns the field × source fill rates, the value conflicts and the merge policy per field. If the `Artifact` tool is available and `dataset.yaml` has `artifacts: true`, offer the coverage matrix page: load `artifact-capabilities`, copy `${CLAUDE_PLUGIN_ROOT}/templates/artifacts/coverage-matrix.html` to your scratchpad, fill its `#data` script with the result as its header comment describes, and publish it with `capabilities` `db` as `${CLAUDE_PLUGIN_ROOT}/skills/parser/REVIEW_BOARD.md` does. The user's choices come back as `merge/<field>` documents (read them with `ArtifactData`) or as pasted "Copy as prompt" text. Otherwise show a table (`mcp__plugin_gather_lab__report(dataset, run_id)` has the same coverage) and choose each conflicting field's policy yourself (step 4), one line per field: "price: prefer shop_a, then shop_b (say 'use min for price' to change)."
4. **Merge.** Policies per field: `prefer` (a source order; the default follows the dataset's `sources`), `latest`, `min`, `max`, `union`, `keep_all`, `vote`. Where the user chose none, keep the default `prefer` and pick another only when the conflicting values call for it (`union` for lists that differ by source). Then `entities(dataset, run_id, op="merge", policies={...}, merges=[...])` writes `runs/<id>/entities.jsonl`, one record per entity with `_sources`, `_observations` and `_urls`, and `merge_policies.json` beside it. `gather export` lists it as the `entities` file. The per-source exports stay unmerged.

## Next stage

Hand over without asking. After source mapping is approved (or decided, with Recommended settings), say one line ("Mapping approved: 6 fields from 4 samples; starting a test run.") and invoke `gather:test` with `<ds> <src>`. After an entity review, say one line with the merged entity count and invoke `gather:export` with `<ds>`.
