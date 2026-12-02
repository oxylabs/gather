---
name: export
description: Export a Gather dataset - the result file from a run (CSV by default; Parquet or JSONL when asked) and, when wanted, a standalone runnable project (crawler, parser or map.py, pinned fetch profile, run.py with local/S3/Kafka output, Dockerfile, README) with no secrets in it. Nothing is ever overwritten. Use when the user wants the data or a project to run elsewhere.
argument-hint: "[dataset] [out_dir]"
model: claude-opus-5-5
effort: xhigh
allowed-tools: Skill(gather:*) Read(/${CLAUDE_PLUGIN_ROOT}/skills/**) Read(/${CLAUDE_PLUGIN_ROOT}/templates/**) mcp__plugin_gather_lab__status mcp__plugin_gather_lab__report Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief) Bash("${CLAUDE_PLUGIN_ROOT}/scripts/gather" export * --run *)
---

# Export

Current state: !`"${CLAUDE_PLUGIN_ROOT}/scripts/gather" status --brief`

Arguments: $ARGUMENTS

Load the `gather:guidance` skill if it is not already loaded: it says what you ask the user in each settings mode, how to recommend from the user profile, and how workers escalate. On Codex, read `${CLAUDE_PLUGIN_ROOT}/skills/guidance/CODEX.md` first (`${CLAUDE_PLUGIN_ROOT}` is two folders above this file).

## Non-negotiable rules

1. **No secrets in exports.** The engine excludes `.env*` and runs a secret scan; if the scan reports anything, show it and stop. Never add a key, a `.env` or a session cookie to the output.
2. **Nothing is overwritten.** The engine gives a taken name a `-2`, `-3` (the project goes to `project-2`): there is no question about replacing anything, and you never delete an export to make room.
3. **Export what exists.** A source without a passing parser or `map.py` is left out and named, never stubbed.
4. **Gates:** with Personalized settings a dismissed or auto-resolved question, or an empty answer, is **not approval**: stop and say what is waiting.
5. **Files and commands.** Save dataset and source specs, the dataset README and exploration files through `lab.save_document`. Use the lab tools for session updates, schemas, field hints and generated modules. Use the native file editor for application code; never with Bash heredocs, `cat >`, `sed -i` or inline Python (each raises a scary approval prompt). Read files with Read, never `cat` or `cd`, and read bundled docs by absolute path (`${CLAUDE_SKILL_DIR}/<FILE>.md`, or `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/<FILE>.md` for another skill's). Search pages with `mcp__plugin_gather_lab__probe` or `mcp__plugin_gather_lab__page`, and other files with the Grep tool or, in a session without it, one plain `grep` or `rg` per Bash call on a workspace file (piping it into `sort`, `uniq`, `wc` or `head` is fine): no heredoc, variable, loop, `$(...)`, `{m,n}` in the pattern, `sed`, `awk`, `gzip` or `zgrep` (read `.html.gz` pages through the lab tools). Keep drafts and scratch files in `<session folder>/drafts/`, never `/tmp`: anything else in Bash, and any write outside the workspace, is a permission prompt the user must answer. Run `dsb` only as `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" <subcommand> ...` in its own Bash call: no `cd` first, no `&&` chaining.

## Asking the user

Both modes offer the collection choices in “Done” after a capped sample. With Recommended settings the agent decides the export details. Decide what to export and the runner's default output from the request and `<session folder>/profile.json`, and say each choice in one line with how to change it. With Personalized settings, ask `Export` (which formats, and the standalone project too; multiSelect, requested format or CSV first with "(Recommended)", and the reason in its description) and, when the project is exported, `Output` (local files first, "(Recommended)", then S3 and Kafka), as the guidance skill's "Settings mode" section describes. Nothing about replacing a file or folder is ever asked (rule 2), and the facts the manifest reports (repeats removed, pages left out, shared keys) are never asked about either.

## Flow

**What to export.** In Personalized mode, present the following defaults as labeled recommendations and use the submitted formats, project choice and output destination. In Recommended mode, apply the defaults directly. By default, one file from the latest run, in one format: CSV unless the user named another (`start.format` in a one-line build, else the profile's `formats`); listing schemas can explode items into rows. More formats only when the user asked for them: one file each, same name. Add the standalone project (crawler, parser or map.py, pinned fetch profile, run.py, Dockerfile and README) when the user asked for one, or the profile says `use: recurring`. Say: "Exporting run 20261022T101500123Z-a1b2c3 as one CSV file (say 'also Parquet' for another format), plus a standalone project because you need this data regularly (say 'data only' to skip the project)." Without the project, end the line with "(say 'also the project' for a runnable copy)".

**Output sink** (the project only): the default sink of its `run.py` (the app's parser output sinks; `--storage-type` overrides it per run) is local files, `output/<source>.jsonl` with nothing else to set up. Use `s3` only when the user named S3 (also uploads each source's file to S3_BUCKET; needs boto3 and AWS credentials) and `kafka` only when they named Kafka (also publishes each new record to KAFKA_TOPIC; needs confluent-kafka). Say: "run.py writes local files by default (say 'S3' or 'Kafka' to change)."

- **The result file:** `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" export <dataset> --run <run_id>` as its own Bash call, with `--formats csv,parquet` added only when the user asked for more than the default. Always give `--run` and never `--out`. Without `--formats` the dataset's `outputs` apply (`csv` by default); never edit `dataset.yaml` just to export another format.
  - It writes `<dataset>-<YYYY-MM-DD>.<format>` into `<workspace>/exports/`, a visible folder next to `datasets/` (not the hidden `.dataset-builder/`; `exports/` is added to `.gitignore`), and records the manifest in `.dataset-builder/runs/<run_id>/export.json`. A taken name gets `-2`, `-3`: nothing is overwritten. `<run_id>` is the run the user named, else the newest run in `runs` from `mcp__plugin_gather_lab__status` that is not `running` (name it in the "What to export" line); `<workspace>` is its `workspace` field.
  - The command prints the manifest: `dir` is the folder, every entry of `files` has an absolute `path`, `rows` and `size`, and `partial: true` means the run did not complete (its successful records are exported: say so). `quarantined_excluded` and `duplicates_removed` count what quality control left out (blocked or soft-404 pages, extra copies of one page, and repeats of one record). `key_collisions` (`keys`, `records`, `examples`) counts entity keys shared by records that differ, such as one record per colour under `[brand, name]`. The export keeps all of them. These facts go into the final line only when they matter, as one short clause each (see "Final message"), and are never asked about. A wider `entity.keys` in `dataset.yaml` or an entity merge in `gather:map` would change what the dataset is, so change nothing unless the user asks.
  - A listing dataset (`preferences.page_type: Product Listing Page`: one record per listing page, its items in one list field such as `items`) gets `--explode <that field>` on the same command, so CSV and Parquet have one row per item, the spreadsheet a user expects. Say it in one line: "One row per guitar (say 'one row per page' to change)."
  - Parquet works out of the box (the engine ships `pyarrow`). For a multi-source run `files` also lists an `entities` file when the map skill's entity review merged it (`runs/<run_id>/entities.jsonl`, one record per entity); add it to the final line, or say in a short clause that the run was never merged (`gather:map entities <run_id>`).
- **Standalone project:** leave `out_dir` out: the default is `<workspace>/exports/<dataset>/project/`, and `project-2`, `project-3` when that folder already holds anything (an earlier export, its `output/` and `.env` stay untouched: nothing is replaced, so nothing is asked). Pass `out_dir` only when the user names another folder. Call `mcp__plugin_gather_lab__export(dataset, storage_type=<local|s3|kafka>)`; its result holds the project's absolute path. `site` sources run crawler plus parser (declarative `sitemap`, `listing` and `url_list` sources are discovered by `run.py` itself, with no crawler code); `target` and `serp` sources run their Web API dedicated scraper (`endpoint`, parsed JSON) plus `map.py`. A source without a runnable pipeline is named in the result, and `run.py --source <it>` exits 2.

When the profile says `role: developer`, a project export also reports its tree, the secret-scan result, and how the user runs it in their own terminal (these lines are for them, never for you to run):

```
cd exports/<dataset>/project
cp .env.example .env        # shipped with the export (names only); add OXYLABS_WEB_API_KEY
pip install -r requirements.txt
python run.py --max-urls 100                       # add --storage-type s3|kafka to override the default
docker build -t <dataset> . && docker run --env-file .env <dataset>
```

For S3 or Kafka, list the settings it reads from the environment (in `.env` or the container's env), as in the exported README:
- S3: `S3_BUCKET` (required), `S3_KEY` (default `{source}.jsonl`, `{source}` is replaced), `AWS_DEFAULT_REGION`, `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY` (or the default AWS credential chain); `pip install boto3` (already in `requirements.txt` when S3 is the default sink).
- Kafka: `KAFKA_BOOTSTRAP_SERVERS` (default `localhost:9092`), `KAFKA_TOPIC` (default `parsed-results`), `KAFKA_SECURITY_PROTOCOL` (`PLAINTEXT`, `SASL_PLAINTEXT` or `SASL_SSL`), `KAFKA_SASL_MECHANISM`, `KAFKA_SASL_USERNAME`, `KAFKA_SASL_PASSWORD`; `pip install confluent-kafka` (already in `requirements.txt` when Kafka is the default sink). A failed publish is retried by the next run.

`output/<source>.jsonl` is always written; a sink failure is reported per source and exits non-zero. Never put these secrets in the chat or in files under `datasets/`.

`parse(html, url)` is called with both arguments, list-returning parsers are handled, and the pinned render setting is honoured.

## Final message

The final message of a build is one plain line: "Done: /abs/path/exports/sandbox-products-2026-11-18.csv (30 rows)." Take the absolute path and the row count from the command's own output (`files[].path`, `rows`), for a `/gather:new` build too. With more than one format, list each path with its rows in that line. Add a short clause only for something the reader must know, each from the manifest and only when it is true: `partial: true` ("from a stopped run"), `quarantined_excluded` ("3 pages left out by quality control"), `duplicates_removed` ("2 repeats removed"), `key_collisions` with `keys` not 0 ("5 records share a key but differ; all kept"), and a source left out for want of a parser. With a standalone project, add its absolute path to the line. No file tree and no run summary.

When `<session folder>/profile.json` does not say `role: developer`, keep commands out of it: describe the project in one line ("a standalone copy, for your IT team or a scheduler; its README says how") and say that the data is refreshed by asking here again ("say 'run it again' in this folder").

## Done

When a capped sample export is ready and more eligible records may remain, give the file path and offer one selectable question through the host question tool in **both** settings modes. Include the path and row count with the `Collection` question so the user can inspect the sample before deciding.

```yaml
# AskUserQuestion
questions:
  - header: "Collection"
    question: "What would you like to do with this sample?"
    multiSelect: false
    options:
      - label: "Finish with this sample (Recommended)"
        description: "Keep the exported file and finish here."
      - label: "Collect remaining"
        description: "Collect the full scope using the same fields and sources."
      - label: "Needs improvements"
        description: "Change the fields or collection and review another sample first."
```

On “Needs improvements”, ask what should change, route to the affected stage, then collect and export another bounded sample for review. Wait for a submitted choice. A dismissed dialog leaves the sample available and starts no run. On “Collect remaining”, pass the explicit full scope to `gather:run` for a new estimate and run. For a one-line build, save the full current `start` block with `items` set to `"all"` before handing over. Keep the profile’s sample-size preference for future builds. Preserve the original export. Give an exact remaining count only when distinct eligible items are known. Keep the current build context while the choice is pending. Skip this question for internal tests, an explicitly final limit, an export covering all eligible results, or a standalone re-export of an old file. On completion or “Finish with this sample”, remove the profile's `start` block with `lab.session(profile={"start": null})`.
