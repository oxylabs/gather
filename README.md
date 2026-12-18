[![Oxylabs Gather with Web API](https://github.com/oxylabs/gather/blob/main/27-Oxylabs-Gather.png)](https://oxylabs.io/products/web-api?utm_source=github&utm_medium=referral&utm_content=gather&utm_campaign=banner&groupid=877)

<p align="left">
  <a href="https://oxylabs.io/?utm_source=github&utm_medium=referral&utm_content=gather&utm_campaign=banner&groupid=877"><img src="https://img.shields.io/badge/%F0%9F%9A%80_Get_Started-FF6B35?style=for-the-badge" alt="Get started"></a>
  <a href="https://developers.oxylabs.io/products/web-api?utm_source=github&utm_medium=referral&utm_content=gather&utm_campaign=banner&groupid=877"><img src="https://img.shields.io/badge/%F0%9F%93%9A_Documentation-4A90E2?style=for-the-badge" alt="Documentation"></a>
  <a href="https://dashboard.oxylabs.io/?utm_source=github&utm_medium=referral&utm_content=gather&utm_campaign=banner&groupid=877"><img src="https://img.shields.io/badge/%F0%9F%93%8A_Dashboard-2EA44F?style=for-the-badge" alt="Dashboard"></a>
  <a href="https://discord.gg/Pds3gBmKMH"><img src="https://img.shields.io/badge/%F0%9F%92%AC_Discord-5865F2?style=for-the-badge" alt="Discord"></a>
  <a href="https://www.youtube.com/@oxylabs"><img src="https://img.shields.io/badge/%E2%96%B6%EF%B8%8F_YouTube-FF0000?style=for-the-badge" alt="YouTube"></a>
</p>

# Oxylabs Gather: AI Dataset Builder

Oxylabs Gather is an AI dataset builder that turns websites into structured datasets in CSV, JSONL or Parquet, powered by [Oxylabs Web API](https://oxylabs.io/products/web-api?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877). Describe the data you want with a single prompt, and Gather explores the site, builds the crawler and parser, and exports the file. It runs as a plug-in in Claude Code and Codex.

- [How Oxylabs Gather works](#how-oxylabs-gather-works)
- [Key features](#key-features)
- [Install](#install)
- [Build your first dataset](#build-your-first-dataset)
- [Commands](#commands)
- [Use cases](#use-cases)
- [Pricing](#pricing)
- [FAQ](#faq)
- [Learn more](#learn-more)
- [Contact us](#contact-us)
- [License](#license)

## How Oxylabs Gather works

You don’t need to write any code to build a dataset from a website. You tell Oxylabs Gather what you want in plain language, and it walks through the steps for you.

1. **Describe the data.** Give Gather a URL or a topic, the fields you want, how many items, and the file format. One line is enough, and Gather asks for anything you left out.
2. **Pick your settings.** Choose **Recommended** settings and Gather makes the build decisions itself, telling you each one in a line. Choose **Personalized** settings and it checks in with you at every step that requires a decision.
3. **Choose your fields.** Name them in the chat, or open a saved copy of the page in your browser and click the values you want. That’s the field picker.
4. **Review a sample.** Gather explores the site, finds the pages that hold your data, and extracts a small sample for you to check before anything else runs.
5. **Let it build and test.** Gather writes a crawler to find the right pages and a parser to extract the data from them, then tests both on real pages.
6. **Run and export.** Gather collects the full dataset and exports the file. A progress dashboard in your browser shows how the run is going and a sample of the records as they come in.

## Key features

- **One-line builds.** Go from a single request, such as a URL, fields, a count and a format, to a finished file.
- **Two settings modes.** Recommended runs on its own. Personalized asks you about each detail that shapes the data.
- **Field picker.** Choose your fields three ways: name them yourself, go with the fields Gather suggests, or open a saved copy of the page in your browser and click the values you want.
- **Sample review before the full run.** You see real records before Gather collects at scale, so you can apply fixes before the full run.
- **Quality checks during the run.** Gather checks a sample of records at regular checkpoints, and if a field breaks, it fixes the parser and re-parses the saved pages without new requests.
- **CSV, JSONL and Parquet export.** Get the structured data in the format your spreadsheet, notebook or pipeline expects.
- **An exportable pipeline.** Export the crawler, parser and runner as a standalone project with a Dockerfile, and rerun it to refresh the data or add it to your own code.
- **Runs locally on your machine.** Gather works in your project folder, and your dataset files stay there.
- **Missing-items check.** At the end of each run, Gather compares the number of items collected with the count shown on the site, and flags any gaps.
- **Resume, retry and re-parse.** With Gather, a stopped run picks up where it left off, a finished run can retry only its failed pages, and a fixed parser re-reads the saved pages without new requests.
- **Multi-source datasets.** Combine several websites, Oxylabs dedicated scrapers such as Amazon or Walmart, and Google search results in one dataset. Gather matches the same item across sources by a shared key such as a GTIN, asks you to confirm likely matches, and shows how complete each field is per source.
- **Country-aware fetching.** Gather fetches each page from the country of the site's domain, such as Germany for a .de shop, so the prices and language match what local visitors see. To keep runs efficient, it renders JavaScript only on pages that need it.
- **Cockpit in Claude Code.** The status line shows the current stage and a running crawl's progress with its QA state. /gather opens a pane with the next step and a button to stop a run, and /gather review lets you mark each sample value as right or wrong and send the corrections back.

## Install

You need Claude Code 2.1.287 or later, or Codex CLI 0.167.2 or later. Gather starts its local Python engine with uv and offers to install uv during setup. Fetching data requires an Oxylabs Web API key: create a Web API instance in the [Oxylabs dashboard](https://dashboard.oxylabs.io/?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877) and copy its key.

### Install in Claude Code

Gather installs as a Claude Code plugin. Run these commands in a terminal.

```bash
claude plugin marketplace add oxylabs/gather
claude plugin install gather@datasets
```

Open Claude Code in your project and enter `/gather:start`. To store your API key in Claude Code, run `/plugin configure gather@datasets`, set `web_api_key`, and enter `/reload-plugins`. The same screen sets max_concurrency, the number of parallel Web API requests in local runs (8 by default, up to 100).

### Install in Codex

Gather installs as a Codex plugin. Run these commands in a terminal.

```bash
codex plugin marketplace add oxylabs/gather
codex plugin add gather@datasets
```

Open Codex in your project and enter `$gather:start`. Choose **Project file** to create `.env.gather`. Gather adds the filename to the project’s `.gitignore` and gives you an editor command. Paste the key after `OXYLABS_WEB_API_KEY=`, save, and tell Codex you’re ready. Existing projects can still use `.env.dsb` when `.env.gather` is absent.

Both clients can also read `OXYLABS_WEB_API_KEY` from the environment in which you launch them.

If you installed an earlier version from the old marketplace, disable that installation before enabling `gather@datasets`. In Claude Code, re-enter any key saved under the old plugin ID with `/plugin configure gather@datasets`.

## Build your first dataset

For example, enter this in Claude Code. In Codex, start the same request with `$gather:start`.

```text
/gather:start Collect 30 products from https://sandbox.oxylabs.io/products.
Include the title, price, and product URL. Export as CSV.
```

Gather checks your setup, discovers product pages, and extracts a sample for review. You can describe fields in the terminal or select them on a saved page in your browser. After reviewing the sample, continue to the full run or finish with the sample file.

The first rows of the CSV look like this:

```csv
title,price,url
The Legend of Zelda: Ocarina of Time,91.99,https://sandbox.oxylabs.io/products/1
Super Mario Galaxy,91.99,https://sandbox.oxylabs.io/products/2
Super Mario Galaxy 2,91.99,https://sandbox.oxylabs.io/products/3
Metroid Prime,89.99,https://sandbox.oxylabs.io/products/4
Super Mario Odyssey,89.99,https://sandbox.oxylabs.io/products/5
```

Column names and value formats follow the schema you approve, so your file may differ.

Gather saves everything in your project folder:

| Folder | What it holds |
|---|---|
| `datasets/` | Dataset definitions: the sources, the schema and saved sample pages |
| `.dataset-builder/` | Run state |
| `exports/` | Finished files, and the standalone project when you export one |

Use `/gather:status` in Claude Code or `$gather:status` in Codex to see where a project stands. You can also ask Gather to export a standalone project containing the crawler or mapper, parser, and runner.

## Commands

`start` runs every stage for you. Each stage is also a command of its own, so you can work on one step without a full run: add a source, check a parser for drift, connect Gather to your own code, or re-run the pipeline. Run commands as `/gather:<command>` in Claude Code or `$gather:<command>` in Codex.

| Command | What it does |
|---|---|
| `start` | Builds a whole dataset from one line (e.g. “this URL – title, price, 30 items, CSV”) or from nothing. It checks the setup (uv, Web API key), lets you pick Recommended or Personalized settings, then runs every stage through to the exported file. |
| `new` | Starts a new dataset: creates `datasets/<name>/` with its first source and chooses between build mode (standalone dataset) and integrate mode (your own codebase). It then hands over to exploration. |
| `source` | Adds another source to a dataset: a website (crawler + parser), an Oxylabs dedicated scraper (e.g. `amazon/product`), or Google search results. It can also find candidate sources for a topic, so one dataset can draw on several sites. |
| `explore` | Explores a website to learn how it’s laid out: page types, links, how pagination works, and any API behind pages built with JavaScript. It writes a validated crawl plan with a diagram and notes. |
| `crawler` | Builds URL discovery from the crawl plan. It uses a simple setup (sitemap, listing or URL list) when that’s enough, and otherwise generated Python code. It then test-crawls and checks pagination. |
| `schema` | Defines and approves the dataset’s JSON schema (the fields and their types). You can start from a template, a description, a scraper’s output, an existing model in your code, a pasted schema, or values you clicked on a page. |
| `pick` | Opens a saved page in your browser so you can click the values you want extracted, then name and type them. It’s handy for choosing fields or showing where a wrongly parsed value really is. Without a browser, it gives you a numbered list to pick from instead. |
| `parser` | Builds the HTML parser: captures sample pages (fixtures), extracts reference values for your approval, and codes each field with subagents. It then assembles `parser.py` and scores it against those approved values. |
| `map` | For scraper and search-result sources: maps their structured output onto your schema with `map.py`. After a run, it also lets you review which records from different sources are the same item, and how well each field is filled. |
| `test` | Runs crawler + parser end to end on a small sample and reviews field coverage, failures and records. It can also test the parser on any URL and save good ones as new fixtures. |
| `run` | Runs the full-scale collection: estimates requests, time and disk, then follows progress. At quality checkpoints it checks a sample, fixes a broken field or a failed fetch, re-parses and continues. It also handles resume, re-parse and QA review afterwards. |
| `export` | Exports run results as CSV (or Parquet or JSONL) and, if you want, a standalone runnable project: crawler, parser, `run.py` with local/S3/Kafka output, Dockerfile and README, with no secrets inside. It never overwrites earlier exports. |
| `drift` | Checks whether a parser still works by re-running it on saved fixtures and fresh live pages and comparing fill rates against the baseline. It sends any drops to a parser fix, so it’s useful before a scheduled re-run. |
| `status` | Shows where every dataset and source stands, which stages are out of date, recent runs and the next step. When you ask, it can also reset a stage or delete a run or dataset, after you confirm. |
| `integrate` | Builds data collection directly into your existing codebase in its own language: client, extraction and mapping code, checked by your tests plus a conformance check against the approved values. It leaves a runbook behind. |

### Workflows

Two commands hand larger jobs to several agents working in parallel:

| Workflow | What it does |
|---|---|
| `build-parser` | Writes one `parse_<field>.py` per schema field, running up to five field-coder agents at a time, and returns their reports. When a coder needs a decision, the question goes up to the main agent, which then re-checks every field. `parser` calls it so coding many fields doesn’t fill the main conversation. |
| `onboard-sources` | Checks several candidate sites at once with source-scout agents, up to five at a time: sitemap, whether it needs JavaScript, whether a dedicated scraper exists, and rough size. You then review all the results in one go. source uses it when adding several sources. |

## Use cases

Gather is built for people who need data to back a decision. It automates data collection from start to finish, so anyone can make data-backed decisions without building a pipeline themselves.

- **E-commerce category research.** Collect titles, prices, ratings and sellers across a category before you launch a product.
- **Competitor price tracking.** Turn competitor product pages into a price dataset, then rerun the exported pipeline to keep it fresh. You get the price data you need, without writing or maintaining any code.
- **Market research data for new products or channels.** Test an idea quickly with real data before you commit to a long research project.
- **Real estate price comparison.** Collect listing prices, sizes and locations to see how a property compares with its market.
- **Job market and hiring research.** Compare job titles, requirements and salary ranges for a role across job boards.
- **Analysis-ready datasets.** Build clean, structured data from public pages for reports, dashboards and models.

## Pricing

Gather is free and open source under the MIT License. You pay only for the Oxylabs Web API requests it makes. See [Web API pricing](https://oxylabs.io/products/web-api/scrape/pricing?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877) for current plans. Before a full run, Gather estimates how many requests it will send. The estimate also covers the time and disk space the run needs. Unless you ask for a size, the first run collects 30 items for you to check before you pay for the rest. A circuit breaker stops a run when too many pages fail or come back blocked, so failing requests don't pile up.

## FAQ

### How do I build a dataset from a website without coding?

Install Gather in Claude Code or Codex and describe what you want, for example “30 products from this URL, with title and price, as CSV”. Gather explores the site, builds and tests the crawler and parser, shows you a sample, and exports the file. If you’re wondering how to create a dataset from scratch, this is the shortest route: you answer questions, and the agent writes the code.

### What does Oxylabs Gather cost?

Gather itself is free and open source. The pages it collects are fetched through Oxylabs Web API, so a build uses your Web API requests. See [Web API pricing](https://oxylabs.io/products/web-api/scrape/pricing?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877).

### Which AI agents does Gather work with?

Claude Code and Codex. If you're looking into Claude web scraping, Gather takes care of it inside Claude Code: it fetches pages through Oxylabs Web API and turns them into a structured dataset.

### Which export formats does Gather support?

CSV, JSONL and Parquet. CSV is the default, and you can ask for more than one format from the same run.

### Can I reuse the crawler and parser outside Gather?

Yes. Ask Gather to export a standalone project. It contains the crawler or mapper, the parser, a runner with a Dockerfile and a README, and no secrets. Run it with Python or Docker and your own `OXYLABS_WEB_API_KEY`, or add the code to your own project.

### What’s the difference between Gather and Oxylabs Web API?

Web API is the API that fetches web pages for your own code. Gather is an AI dataset builder that uses Web API to build the dataset for you.

### Is web scraping legal?

It depends on the website, the data you collect and the laws that apply to you. Collect public data only, check the website’s terms, and consult a legal expert before you start a project.

## Learn more

- [Oxylabs Web API](https://oxylabs.io/products/web-api?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877)
- [Web API documentation](https://developers.oxylabs.io/products/web-api?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877)
- [Web API pricing](https://oxylabs.io/products/web-api/scrape/pricing?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877)
- [Web API repository](https://github.com/oxylabs/web-api)

## Contact us

Questions about Gather or Web API? We’re here to help.

- Email: support@oxylabs.io
- Live chat: in the [Oxylabs dashboard](https://dashboard.oxylabs.io/?utm_source=github&utm_medium=referral&utm_content=gather&groupid=877)
- Discord: [join the community](https://discord.gg/Pds3gBmKMH)
- YouTube: [Oxylabs](https://www.youtube.com/@oxylabs)

## License

Oxylabs Gather is available under the [MIT License](https://github.com/oxylabs/gather/blob/main/LICENSE). Bundled fonts have their own licenses in [gather/templates/brand](https://github.com/oxylabs/gather/tree/main/gather/templates/brand).

Made by Oxylabs. If this repository helped you, consider giving it a ⭐

