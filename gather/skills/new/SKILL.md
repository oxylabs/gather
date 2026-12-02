---
name: new
description: Start a new dataset with Gather (Oxylabs Web API) - work out the setup from the request and the user profile, choose build or integrate mode, create datasets/<name>/ with its first source, and hand over to exploration. Use when the user wants to build a dataset, scrape a site into structured data, or start from a URL or topic.
argument-hint: "[url | topic | integrate]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) mcp__plugin_gather_lab__save_document Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief --for-start) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate)
---

# New dataset

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief --for-start`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says which questions you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

Load the `gather:spec-format` skill if it is not already loaded.

## Non-negotiable rules

1. **Create only `datasets/<name>/`**, plus `<session folder>/profile.json` and a `.gitignore` entry for `.dataset-builder/`, **and say what you created.** Never touch other files in the user's repo in build mode.
2. **Credential setup.** If a tool reports a missing or rejected Web API key, follow step 1 of the `start` skill. In Codex, accept the key through that flow and resume this step after validation. In Claude Code, give the setup steps for the installed plugin (`/plugin configure gather@dataset-builder`) or `claude --plugin-dir` (`OXYLABS_WEB_API_KEY`), then wait for setup to finish.
3. **Never guess URLs**: use the URL the user gave, or search results from `mcp__plugin_gather_net__search`.
4. **Gates:** a dismissed or auto-resolved question, or an empty answer, is **not approval**. Stop and say what is waiting.
5. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

This skill asks the user one thing with Recommended settings: the settings mode (`Settings`, step 1), and only when the `start` skill has not settled it. With Personalized settings it also asks `Page type`, `Country`, `Device`, `Category` and `Navigation` (step 2), as the guidance skill's "Settings mode" section describes; a topic-only start asks `Pages` through the `source` skill (step 3). Decide everything else yourself from the request, the evidence and `<session folder>/profile.json`, and say each choice in one line with how to change it. Every question is one `AskUserQuestion` call, translated to the callable host question tool as guidance's "Question tools" rule describes, the recommended option first with "(Recommended)" and the reason; never add an "Other" option (Claude Code adds free text automatically). Open input you can neither infer nor find (no site and no topic) uses the tool's free-text answer too; prose is the fallback only when no question tool is callable. The plugin's own files (the specs, the profile, the `.gitignore` line) are written without a prompt, so no step here asks about that.

## Flow

### 1. Mode

Read `<session folder>/profile.json` if it exists.

**Settings mode.** When the `start` skill handed over with `Settings: <mode> (<basis>)`, take it. Otherwise settle it as the guidance skill's "Settings mode" section says (ask on every fresh build; saved preferences only suggest an option), before anything else in build mode, and say it in one line with how to change it. Record it in `<session folder>/profile.json` right away (call `lab.session(profile={"settings": <mode>, "basis": {"settings": <basis>}})`), before step 2 asks anything. Preserve the other profile fields. Integrate mode has no settings mode.

- Argument `integrate`, or the user wants acquisition inside an existing codebase: invoke `gather:integrate` and stop here.
- A URL: build mode with that site as the first source.
- A topic and no URL: build mode; find candidate sites in step 3.
- Nothing: ask what data they want and from which site, if they know it, using the callable host question tool's free-text answer (chat only when none is callable).

As soon as a site is known (a URL here, a site named in the answer, or each shortlisted site in step 3), call `mcp__plugin_gather_net__scrapers(site=<url>)` before deciding anything about it. When it lists an endpoint that covers the target pages (Amazon, Walmart, Google Shopping, ...), choose a `target` source with that endpoint: parsed data, no crawler or parser to maintain. Say: "amazon.de has the Web API's amazon/product scraper: using it, so there is no crawler or parser to maintain (say 'crawl the site instead' to change)." On "crawl the site instead", make it a `site` source. A `target` source has no crawl preferences (category, navigation): only the page type and the country apply.

### 2. Settings

Decide these without asking, from the request, the URL and the profile:

- **Page type** (`preferences.page_type`, one of the app's values `Product Pages`, `Product Listing Page` or `Other`): `Product Pages` (one record per product detail page) unless the request says otherwise. Articles, posts, news or documents are `Other` with what to collect in `page_type_other` (one record per article, post or document); category, search or listing pages are `Product Listing Page` (each page a record with an items list); any other page type the user named is `Other` with their words in `page_type_other`. The explore stage says which pages it collects once it has seen the site's pages (Personalized settings: its `Pages` question).
- **Country** (`fetch.geo_location`): a country the user named; else the URL's country TLD (`.de` is `DE`: prices, language and stock as seen from that country); brand TLDs (`.io`, `.ai`, `.co`, `.me`) get no fixed country (leave it out and let the Web API choose); a generic TLD takes the profile's `country`, or no fixed country. `spec-format` has the exceptions for `target` endpoints.
- **Device** (`fetch.user_agent_type`, `desktop` or `mobile`): `mobile` only when the user asked for the mobile site, app or mobile prices; otherwise leave it out, and the Web API fetches as a desktop browser.
- **Category and navigation** (`preferences.category`, `preferences.navigation_hints`; `site` sources only): only from what the user said ("only running shoes", "it loads more on scroll"). Otherwise leave the keys out: the crawl collects target pages from every category, and the explore stage maps navigation and pagination itself.
- **Review pages** (`artifacts` in `dataset.yaml`): `false`, local review, unless the user asked for review pages on claude.ai and the `Artifact` tool is available (`${CLAUDE_PLUGIN_ROOT}/skills/parser/REVIEW_BOARD.md`). Keep it local whenever data residency may matter.

Say them in one line, for example: "Setup: product pages, country DE from the .de domain, desktop, the whole site, review pages local (say 'listing pages', 'use US', 'mobile', 'only running shoes' or 'publish review pages' to change)."

With Personalized settings, ask the page type, the country, the device, the category and the navigation instead (`Page type`, `Country`, `Device`, `Category` and `Navigation`; `Category` and `Navigation` for a `site` source only). On Codex ask one at a time and wait after each. In Claude Code an `AskUserQuestion` call takes at most four questions: ask `Page type`, `Country` and `Device` in one call, then `Category` and `Navigation` in a second. Put what you would have decided above first in each, with "(Recommended)" and the reason (`Device`: "Desktop (Recommended)" unless the request points to mobile, then `Mobile` with what changes on the mobile site); a free-text answer to `Category` or `Navigation` goes into the preference as the user wrote it. Then say the review-pages choice in one line.

### 3. Sources

- **Topic only:** `mcp__plugin_gather_net__search(query, geo_location)`, then invoke `gather:source` with `scout` to shortlist sites from the results. With Recommended settings it takes the top site and says so in one line; with Personalized settings its `Pages` question is where the user picks them. Nothing is profiled yet: a scout can only probe a site that already has a `source.yaml`, which step 4 creates; profile with `source scout` afterwards if the user wants more detail.
- **Shortlisted sites:** check each with `mcp__plugin_gather_net__scrapers(site=<url>)` as in step 1, before one is chosen, and mark the ones a dedicated scraper covers.

### 4. Create the workspace

First update `<session folder>/profile.json` with `lab.session(profile=<changed keys>)`, as the guidance skill describes: the first time in a workspace, fill it from the request, the workspace, earlier datasets (`mcp__plugin_gather_lab__status`) and the session; otherwise Read it and update what this request changes (its `goal`, `country`, `artifacts`, `settings`, `basis`, `updated`). `settings` is the mode from step 1, with `basis.settings` its basis. When the `start` skill handed over to you, write its `start` block with this dataset's slug, as the guidance skill's "One-line builds" section describes (`pick: true` too when the user chose the browser or numbered field picker); otherwise drop a leftover `start` block.

For a new dataset, pick an unused slug (`running-shoes-de`). If the user asked to work on an existing dataset, use its slug. Make one `mcp__plugin_gather_lab__save_document(dataset, source, documents={...})` call. Key the mapping by the three filenames below. The source slug applies to source.yaml. Saving the dataset spec also adds `.dataset-builder/` to the project’s `.gitignore`. Create the following documents:
- `document="dataset.yaml"` with the spec object (`spec_version: 1`, schema path, `entity.keys`, `outputs`, `sources`, `artifacts`); `outputs` is `[csv]` unless the user named other formats;
- `document="source.yaml"` with the source slug and spec object (kind, `start_url`, `domains`, fetch profile with `render: auto`, discovery placeholder, and the `preferences` from step 2 for a `site` source);
- `document="README.md"` with one paragraph describing the dataset.

A successful batch save checks both specs. For an existing workspace reporting a spec-version error, use `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate` to diagnose it. Select the dataset with `mcp__plugin_gather_lab__status(dataset, view="next")`.

Say what you created: "Created the running-shoes-de dataset with Zalando DE as its first source."

### 5. Quick look

When the user asked to see data straight away and gave a single product or article URL, fetch it with `mcp__plugin_gather_net__fetch(mode="explore")` and show up to 3 records from what `mcp__plugin_gather_lab__page` view `structured` already exposes (JSON-LD, hydration data). Otherwise skip it.

## Next stage

Say one line with the result ("Dataset running-shoes-de created; exploring zalando.de next.") and invoke `gather:explore` with `<ds> <src>` for a `site` source, or `gather:schema` for a `target` or `serp` source. The user can stop by saying so; `/gather:status` shows where to resume.
