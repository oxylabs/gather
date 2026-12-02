---
name: source
description: Add a source to a Gather dataset - a website (crawler plus parser), a Web API dedicated scraper such as amazon/product or walmart/product (target), or Google search results (serp) - or scout candidate sources for a topic. Use for multi-source datasets.
argument-hint: "[dataset] [add <url|endpoint> | scout <topic>]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) mcp__plugin_gather_lab__save_document Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate)
---

# Add or scout sources

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says which questions you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

Load the `gather:spec-format` and `gather:fetch-policy` skills if they are not already loaded.

## Non-negotiable rules

1. **Source kinds:** `site` (crawler plus parser), `target` (a Web API dedicated scraper `endpoint` returning parsed JSON, plus `map.py`), `serp` (the `google/search` endpoint, plus `map.py`). There is no AI-extraction kind.
2. **Prefer a dedicated scraper** when the Web API has one for the site (Amazon, Walmart, Google Shopping, ...): no crawler or parser to maintain. Ask `mcp__plugin_gather_net__scrapers(site=<url>)` first, for every site.
3. **Never guess URLs or source names.** Candidate sites come from `mcp__plugin_gather_net__search` or the user; endpoint names and their params come from `mcp__plugin_gather_net__scrapers` (`site=<url>` for a site's endpoints, `endpoint=<name>` for its parameters); an unknown endpoint is refused, with the similar names.
4. **Gates:** a dismissed or auto-resolved question, or an empty answer, is **not approval**. Stop and say what is waiting.
5. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

With Recommended settings this skill asks nothing: it decides `Pages` itself, which sites and which Web API scrapers this dataset collects from (Scout, step 3), and says it in one line. With Personalized settings it asks `Pages` when scouting leaves a choice, and also `Page type`, `Category` and `Navigation` for each new `site` source (Add), as the guidance skill's "Settings mode" section describes. Decide everything else yourself from the request, the evidence and `<session folder>/profile.json`, and say each choice in one line with how to change it. A scout's `NEEDS_DECISION` is yours to decide and say in one line (with Personalized settings it becomes an option of `Pages`, or a `Reading` or `Page logic` question when it is about a field's two readings or the page's own logic). The `Pages` question is one `AskUserQuestion` call built from the evidence: the recommended option first with "(Recommended)" and the reason, never an "Other" option (Claude Code adds free text automatically). Its questions are multiSelect, which takes no `preview`: put each candidate's evidence in its description, and show the shortlist (site, kind, what the search or the scout found) in your message before the call. For open input you can neither infer nor find, follow guidance's "Question tools" rule: use the callable question tool's free-text answer; chat only when none is callable.

## Scout (`scout <topic>`)

1. `mcp__plugin_gather_net__search(query, geo_location)` with 1-2 queries. Pick the candidate sites from the results, and check each with `mcp__plugin_gather_net__scrapers(site=<url>)`.
2. **Profile them (optional, needs the dataset to exist).** `net.fetch` only works through an existing source and refuses hosts outside that source's `domains`, so a scout can't probe a bare candidate. For each candidate first use `lab.save_document(dataset, source=<slug>, document="source.yaml", content=<spec>)` to create a provisional `datasets/<ds>/sources/<slug>/source.yaml` yourself (`spec-format`: `kind: site`, `start_url` the search hit, `domains` its registrable domain, `fetch: {render: auto}`; no `dataset.yaml` entry yet). Then spawn one `gather:source-scout` per candidate with `{dataset, source id, url}` (three or more: the `onboard-sources` workflow, five at a time). It checks sitemaps, JS need and rough catalogue size and returns a JSON profile. With no dataset yet (the `new` skill), skip profiling and shortlist from the search results.
3. Choose which sites and scrapers to collect from. Put the candidate the evidence and the profile support most first (a dedicated scraper that covers the target pages before a site to crawl). With Recommended settings take it, and a topic-only start takes just that top site (more only when the request names several): show the shortlist, then say it in one line ("Sites: zalando.de, server-rendered with a product sitemap (say 'also bergfreunde.de' or 'use the Amazon DE scraper' to change)."). With Personalized settings ask in one call: one multiSelect question per kind (sites to crawl, Web API scrapers), each with header `Pages` and up to 4 options; leave out a kind with no candidate. The top candidate of each kind goes first, with "(Recommended)" and why:

```yaml
# AskUserQuestion
questions:
  - question: "Which shops should be crawled as site sources?"
    header: "Pages"
    multiSelect: true
    options:
      - label: "zalando.de (Recommended)"
        description: "Server-rendered, product sitemap found; the widest range for your request."
      - label: "bergfreunde.de"
        description: "JS listing pages; internal API likely."
  - question: "Which marketplaces should use a Web API dedicated scraper?"
    header: "Pages"
    multiSelect: true
    options:
      - label: "Amazon DE scraper (Recommended)"
        description: "amazon/search + amazon/product: parsed results, no crawler or parser to maintain."
      - label: "Google Shopping DE"
        description: "Offers across shops via google/shopping/search."
```

4. Remove the provisional `datasets/<ds>/sources/<slug>/` folder of every candidate that was not chosen (each holds only that `source.yaml`); a leftover would show up in `lab.status` as a source still to explore. The chosen ones continue in Add below.

## Add

With `add <url|endpoint>` the user already chose the source: no question. When `mcp__plugin_gather_net__scrapers(site=<url>)` lists an endpoint that covers the target pages, make it a `target` source with that endpoint and say so: "amazon.de: using the amazon/product scraper, no crawler or parser to maintain (say 'crawl the site instead' to change)."

For each chosen source, use `lab.save_document` to create or complete its `source.yaml` (`spec-format`). Update the `sources` list with `lab.save_document(dataset, document="dataset.yaml", old_text=<current sources block>, content=<revised block>)`:
- `site`: `start_url`, `domains`, fetch profile with `render: auto`, `discovery: {strategy: code}` until the crawler stage decides, and the crawl `preferences` (below).
- `target`: `discovery` (`target_search` with `endpoint`, `params`, `queries`, `pages`, or a `url_list` of IDs/URLs) and `extract` (`endpoint`, `params`, `map: map.py`). Fetch one sample with `mcp__plugin_gather_net__fetch_target(dataset, source, endpoint, params)` (`params` has `query` or `url`, never both) so the schema and map stages see real parsed output.
- `serp`: `extract: {endpoint: google/search, params: {...}, map: map.py}`, queries in `discovery`.

**Crawl preferences** (the app's setup wizard; `site` sources only). When `source.yaml` has no `preferences`, decide them without asking, from the request and the profile's `goal`:
- `page_type`: `Product Pages` (one URL per product detail page) unless the request says otherwise. Articles, posts, news or documents are `Other` with what to collect in `page_type_other`; category, search or listing pages are `Product Listing Page`; any other page type the user named is `Other` with their words in `page_type_other`. The explore stage says which pages it collects (Personalized settings: its `Pages` question).
- `category` and `navigation_hints`: only from what the user said ("only running shoes", "?page=N links at the bottom"). Otherwise leave the keys out: the crawl covers every category, and the explore stage maps navigation and pagination itself.

Say it in one line per source, or once for several alike: "zalando.de: product pages, the whole site (say 'listing pages' or 'only running shoes' to change)."

With Personalized settings, ask them instead: `Page type`, `Category` and `Navigation` in one `AskUserQuestion` call per site source, with what you would have decided first, "(Recommended)" and the reason. A free-text answer to `Category` or `Navigation` goes into the preference as the user wrote it.

Then validate the specs with `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate` as its own Bash call (read-only; it prints each invalid `dataset.yaml` or `source.yaml` with its error and exits 1; `lab.status` does not validate specs) and call `mcp__plugin_gather_lab__status(dataset, view="next")`.

## Next stage

Say one line with the sources added, then onboard them one after another: invoke `gather:explore` with `<ds> <src>` for each `site` source, and `gather:schema` once all sources have samples, so the schema review shows the field × source matrix. The user can stop by saying so; `/gather:status` shows where to resume.
