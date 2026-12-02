# Gather

Gather is an Oxylabs plugin for Claude Code and Codex. Describe the data you want and Gather uses the Oxylabs Web API to find pages, extract the fields you choose, and export the records as CSV, JSONL, or Parquet.

## Install

You need Claude Code 2.1.287 or later, or Codex CLI 0.167.2 or later. Gather starts its local Python engine with uv and offers to install uv during setup. Fetching data requires an Oxylabs Web API key. [Oxylabs dashboard](https://dashboard.oxylabs.io)

### Claude Code

Run these commands in a terminal.

```sh
claude plugin marketplace add oxylabs/gather
claude plugin install gather@datasets
```

Open Claude Code in your project and enter `/gather:start`. To store your API key in Claude Code, run `/plugin configure gather@datasets`, set `web_api_key`, and enter `/reload-plugins`.

### Codex

Run these commands in a terminal.

```sh
codex plugin marketplace add oxylabs/gather
codex plugin add gather@datasets
```

Open Codex in your project and enter `$gather:start`. Choose **Project file** to create `.env.gather`. Gather adds the filename to the project’s `.gitignore` and gives you an editor command. Paste the key after `OXYLABS_WEB_API_KEY=`, save, and tell Codex you’re ready. Existing projects can still use `.env.dsb` when `.env.gather` is absent.

Both clients can also read `OXYLABS_WEB_API_KEY` from the environment in which you launch them.

If you installed an earlier version from the old marketplace, disable that installation before enabling `gather@datasets`. In Claude Code, re-enter any key saved under the old plugin ID with `/plugin configure gather@datasets`.

## Build a dataset

For example, enter this in Claude Code. In Codex, start the same request with `$gather:start`.

```text
/gather:start Collect 30 products from https://sandbox.oxylabs.io/products.
Include the title, price, and product URL. Export as CSV.
```

Gather checks your setup, discovers product pages, and extracts a sample for review. You can describe fields in the terminal or select them on a saved page in your browser. After reviewing the sample, continue to the full run or finish with the sample file.

Dataset definitions are stored in `datasets/`, run state in `.dataset-builder/`, and finished files in `exports/`. Use `/gather:status` in Claude Code or `$gather:status` in Codex to see where a project stands. You can also ask Gather to export a standalone project containing the crawler or mapper, parser, and runner.

## License

Gather is available under the [MIT License](LICENSE). Bundled fonts have their own licenses in [gather/templates/brand](gather/templates/brand).
