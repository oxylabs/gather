---
name: start
description: Start Gather (Oxylabs Web API) and build a whole dataset, from one line or none - check that everything is set up (uv, the Web API key) and walk the user through whatever is missing, always let them pick Recommended or Personalized settings, collect the site or topic, fields, item count and format, then go through every stage by itself (new, explore, crawler, schema, parser, test, run, export) up to the exported file. Recommended settings use the start answers, including an optional browser or numbered field picker for websites. Personalized settings also ask about pages, fields, samples and each detail. Use when the user starts or sets up the plugin, or gives a site and what to collect in one line, such as "https://sandbox.oxylabs.io/products - title, price, 30 products, CSV".
argument-hint: "[<url | topic> - <fields>, <how many>, <format>]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief --for-start) mcp__plugin_gather_net__check_key mcp__plugin_gather_net__configure_key
---

# Start: setup, then one line to an export

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief --for-start`

Arguments: $ARGUMENTS

Check the Current state above first. If the host shows the literal command instead of its output (Codex), your first tool call runs `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief --for-start` in the project's current environment. Resolve the plugin root from this skill’s path. If the first line starts with `Gather needs uv`, ask the install question in step 1 immediately and wait for the user’s answer. This also applies if the host has already reported MCP startup failures. A session folder in the output allows setup to continue.

After this check, load the `gather:guidance` skill if it is not already loaded: it says which questions you ask the user in each settings mode ("Settings mode"), how to recommend from the user profile, and how workers escalate. Its "One-line builds" section holds the rules this build follows in every stage until the export. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

## Non-negotiable rules

1. **Drive the stage skills; never do their work here.** This skill checks the setup, reads the line, asks the settings mode and what the line didn't give, and hands over to `gather:new`. From there each stage hands over to the next by itself, with its own rules and gates unchanged.
2. **Credential handling.** In Codex, offer a project `.env.gather` file or session-only entry. Pass a supplied key only to `net.configure_key` and persist it only when the user chooses the file. Keep the key out of replies, shell commands and worker prompts. Let the net server read the key file. In Claude Code, direct the user to the host-specific key setup below.
3. **Never guess.** Use the URL as the user gave it. What the line does not say stays unsaid: the stages decide it as they always do, and it is never recorded as the user's answer.
4. **Gates:** a dismissed or auto-resolved question, or an empty answer, is **not approval**. Stop and say what is waiting.
5. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

Once setup is ready, ask the user two things in order in both settings modes. First ask the `Settings` mode (step 3), even when the line or the profile names one. Then run the start interview (step 4), using the host question tool for the applicable inputs (one question at a time in Codex). Recommended asks only for missing inputs. Personalized asks all four and suggests the supplied values. A bare `/gather:start` opens the interview. After the interview, the build with Recommended settings uses any requested picker selections. Otherwise it decides `Pages`, `Fields` and `Samples` itself and says each in one line (the `Samples` table is shown, not waited on), a topic-only start takes the top site, a `QA stop` takes the recommended option, and a build that cannot finish exports what it has. With Personalized settings it also asks `Pages`, `Fields`, `Samples`, the stage questions the guidance skill lists and, while collecting, `Reading` and `Page logic`. When the user chooses to pick, Done in the browser submits the picks. In the text fallback the `Picker` question takes numbered choices.

## Flow

### 1. Check the setup

Check these in order. If setup needs a host restart, give the user the steps and ask them to send the same `/gather:start` line afterward. For Codex key entry, wait for the next chat message and continue the original request in the same session.

- **Missing uv.** If the status starts with `Gather needs uv`, setup pauses before binding or checking the key. Ask “Gather needs uv. Would you like me to download and install it for your account?” Offer **Install uv (Recommended)** and **Skip installation**. Use the host’s callable question tool (Claude Code: `AskUserQuestion`; Codex: `request_user_input_async` or a callable equivalent). If none is callable, ask in chat. Wait for an explicit answer. Leave PATH and cache settings alone and skip MCP diagnostics.
  - On **Install uv** or an explicit yes, run `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" install-uv` yourself. This downloads Astral’s official installer and checks `uvx --version` when it is reachable. If it prints a verified version, rerun the status check in the same environment and continue the original request when ready. If a new terminal is needed, tell the user to verify `uvx --version` there, restart their CLI in the same project and retry `$gather:start` in Codex or `/gather:start` in Claude Code. If installation fails, report the error and give the [uv installation instructions](https://docs.astral.sh/uv/getting-started/installation/).
  - On **Skip installation**, a dismissal or an ambiguous reply, keep setup paused. A pending question or preselected option does not authorize running the installer. Resume setup when the user asks.

- **MCP connection.** Only after the launcher returns a session folder, if the MCP tools are missing or report no connection, check the startup error. Initial startup can take a minute. When a local launch succeeds but this Codex session still cannot call the tools, give these steps in the reply:
  1. In the **Codex prompt**, enter `/quit`.
  2. In the **shell**, from the same project directory, run `codex --no-daemon resume --last`. This reopens the conversation with a fresh backend. If several conversations share this folder, use the session ID from the exit message in place of `--last`.
  3. In **Codex**, enter `/mcp verbose` to check `net` and `lab`, then run `$gather:start` again. Rebind both servers and retry the key check. If either still fails, use the reported startup error to diagnose it.

  In Claude Code, enter `/mcp`, select `plugin:gather:net` and choose **Reconnect**. Repeat for `plugin:gather:lab`.
- **The Web API key.** Call `mcp__plugin_gather_net__check_key()`. It sends a fresh authenticated request every time, so a revoked key fails here (`net.scrapers` can answer from its cache and is no key check).
  - `status` `ok`: say "Setup OK: uv and the Web API key (from <key_from>)." and go on.
  - `missing`, `invalid`, `rejected` (401) or `not_entitled` (403):
    - **Codex:** Offer **Project file (Recommended)** and **This session only** through the host question tool. If the user already chose how to supply the key, use their choice directly. Link to https://dashboard.oxylabs.io if they need a Web API key.
      - **Project file:** Call `net.configure_key(storage="file")` yourself. In this first reply show the returned absolute path and `edit_command` verbatim. Tell the user to run it in a second terminal (over SSH, another shell or tmux pane on the same machine), paste the key after `OXYLABS_WEB_API_KEY=`, save, then reply “ready” here. For nano, give Ctrl+O, Enter, Ctrl+X. The Codex file preview is read-only. On their reply call `net.check_key()`. If the user already supplied a key and chose to save it, call `net.configure_key(storage="file", api_key=<supplied key>)` instead. It validates the key and fills in the file.
      - **This session only:** If the user has not supplied the key, ask them to paste it in chat and mention that their reply stays in chat history. Wait for their chat reply. Call `net.configure_key(api_key=<supplied key>)`.
      - On a successful key check, continue with step 2 using the original request. On `missing`, `invalid`, `rejected` or `not_entitled`, give the reason and let them correct the key using the chosen method. On `unreachable` or `error`, give the tool’s detail and wait for a retry.
    - **Claude Code:** Follow `setup`. For an installed plugin, run `/plugin configure gather@dataset-builder`, set `web_api_key`, then run `/reload-plugins`. For `claude --plugin-dir`, use `export OXYLABS_WEB_API_KEY=<your key>` in the terminal that starts it, then restart Claude Code. The user can get the key for their Web API instance at https://dashboard.oxylabs.io.
  - `unreachable` or `error`: say its `detail` in one line, and stop with the same line to send again.

### 2. Read the line

Read the arguments, or the user's message, in whatever language it is written:
- **Site:** the URL, or a topic without a URL (`new` finds candidate sites: Recommended settings take the top one, Personalized settings let the user pick through the `Pages` question). Otherwise none.
- **Pages:** what one record is, when the line says it: "30 products" on a listing URL means the product pages that listing leads to; "every article under /blog" means those articles. Otherwise none.
- **Fields:** the field names it lists ("title, price"). Otherwise none. When the line says the user wants to click or point at the values ("I'll show you", "let me click them"), that is the picker: no field names, `pick: true`.
- **Items:** how many records it asks for ("30 products", "30 prekių", "first 100"). Otherwise none.
- **Format:** CSV, Parquet or JSONL, as it says. Otherwise none.
- **Settings:** the mode, when the line names it ("personalized", "recommended settings", in any language): the first option of the `Settings` question, never a reason to skip it. Otherwise none.

When there is a line, say what you read in one line: "Read: https://sandbox.oxylabs.io/products, product pages, fields title and price, 30 products (say what to change)." For an HTML site with fields already named, you can include “say ‘let me pick’ to choose values from a sample page” in that same line. With no line at all (the user only started the plugin), say that the setup is ready and go on: steps 3 and 4 ask the rest.

### 3. Settings mode

Use the guidance skill's "Question tools" rule for this question and step 4: call a question tool whenever one is callable in the current host and mode, including Codex's asynchronous tool outside Plan mode. Present open input in the tool too; a pending asynchronous question must receive an answer before you continue.

Always ask the guidance skill's `Settings` question here, first, whatever the line and the profile say: the user picks the mode at every start. Its first option, with "(Recommended)" and the reason, is the mode the line names ("you said personalized"), else the profile's `settings` when `basis.settings` is `said` ("you chose it before"), else Recommended settings. A dismissed or empty answer leaves the mode unchanged. Wait for the submitted choice before continuing. Say the result in one line with how to change it: "Settings: Personalized, so each stage also asks about its details (say 'recommended settings' to ask less)." or "Settings: Recommended, so after your answers I decide the rest and say each choice in one line (say 'personalized settings' to be asked about each detail)."

Use the submitted choice immediately. Claude Code saves the Gather Settings answer automatically. If it was not saved, record the mode and its basis in the session profile before handing over, preserving the other fields.

### 4. Start interview

With Recommended settings ask only for missing inputs and skip the interview when all four are known. With Personalized settings ask all four (`Site`, `Fields`, `Items`, `Format`), putting the user's supplied value first with "(Recommended)" in each question. For a site with HTML pages, offer "Click them on a page" in the start interview in both modes whenever you ask `Fields`. When website fields are unspecified, put the picker first with "(Recommended)" in both modes. Put the field preset second and state that choosing it uses those fields immediately. Describe the choice as clicking example values in a browser or choosing from a numbered text list. If the session is already known to be browserless, label it "Choose from a numbered list". Either label records `pick: true`. A request to pick already supplies the field-selection method. For known API-only sources, offer field names from the response instead. Here is the interview for a bare start in either mode:

```yaml
# AskUserQuestion
questions:
  - question: "Which site should the data come from? Type its URL (a listing, category or product page), or a topic and I'll find sites."
    header: "Site"
    multiSelect: false
    options:
      - label: "Oxylabs sandbox store (Recommended)"
        description: "Try a first build on the demo store at https://sandbox.oxylabs.io/products, or enter your own URL."
      - label: "Find sites for a topic"
        description: "Enter a topic and I can find candidate sites for you to choose from."
  - question: "Which fields should each record have? Type them (for example 'title, price, rating'), or pick one."
    header: "Fields"
    multiSelect: false
    options:
      - label: "Click them on a page (Recommended)"
        description: "Click the values you want on a saved page, or choose them by number if a browser cannot open."
      - label: "Use name, price, availability"
        description: "Use these fields directly and skip the picker. The page URL is the record key."
      - label: "Decide from the pages"
        description: "Gather looks at the site's pages first and picks the fields they offer (Personalized settings ask you with the fields it found)."
  - question: "How many items should the first run collect?"
    header: "Items"
    multiSelect: false
    options:
      - label: "30 first (Recommended)"
        description: "A small first run to check the data; choose whether to collect the rest after reviewing the export."
      - label: "100"
        description: "A bigger first run."
      - label: "All the site has"
        description: "Everything the crawl finds; a big site takes longer."
  - question: "Which file format?"
    header: "Format"
    multiSelect: false
    options:
      - label: "CSV (Recommended)"
        description: "Opens in Excel and Google Sheets."
      - label: "JSONL"
        description: "One JSON record per line, for code and nested fields."
      - label: "Parquet"
        description: "Compact and typed, for data tools such as pandas, Spark or BigQuery."
```

Build the options from what you know, as the guidance skill's "The user profile" section describes: in `Site`, the sites of earlier datasets here first (`mcp__plugin_gather_lab__status`, the profile), as "Same site as before: thomann.de"; in `Fields`, the fields a dataset of the line's kind needs (articles: title, author, date, text); in `Items` and `Format`, the profile's `first_run` and `formats`. Mark the first option "(Recommended)" and give the reason. Recommend a site or topic from the request when given. For a bare first build, suggest the demo store. The user types a free answer in the dialog's own text field (Claude Code adds it; never add an "Other" option).

Read the answers like the line (step 2): what the user typed or picked counts as said. "Find sites for a topic" picked without a topic: ask the topic through the callable host question tool's free-text answer (`Site`) and wait; use one chat line only when none is callable. "Decide from the pages" leaves the fields empty, so the `schema` stage chooses them from what the pages offer (Personalized settings ask `Fields` with them). "Click them on a page" leaves the fields empty too and records `pick: true`: the `schema` stage fetches saved pages and runs the browser or text picker. A dismissed call, or still no site and no topic: ask for the site or topic through the same question-tool rule and wait; the user's next message continues here. Never tell them to send the command again. Then say the whole request in one line: "Building: https://sandbox.oxylabs.io/products, fields title and price, 30 items, CSV (say what to change)."

### 5. Hand over

Invoke `gather:new` with the line updated to reflect the submitted step 4 answers, including any changed values, and `Settings: <recommended | personalized> (said)`. It sets up the dataset and updates `<session folder>/profile.json`, with the settings mode and the `start` block from steps 2 and 4 as the guidance skill describes (a format nobody gave is `csv`; `pick: true` when the user chose the browser or numbered field picker). Every stage after it hands over to the next by itself, up to the export.

## While the build runs

The guidance skill's "One-line builds" section applies in every stage until the export: use the interview answers directly in Recommended mode and as the suggestions at each applicable Personalized stage. With Recommended settings, complete any field selection requested in the interview. Each remaining stage decides, says the choice in one line and goes on. A `QA stop` takes the recommended option, and a build that cannot finish exports what it collected and names that file. The build ends with one plain line: `Done: <absolute path of the file> (<rows> rows).`, plus one short clause for anything left out. When a stage stops the build, it says which stage stopped, why, and the command that continues it.
