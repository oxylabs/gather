# TypeScript recipe

Adapt to the repo: `fetch`/undici/axios, its config loader, and its test runner (vitest, jest, node:test). Node 18+ is assumed for global `fetch`.

## Client

```ts
export type FetchStatus = "ok" | "not_found" | "failed";

function authHeader(): string {
  const key = process.env.OXYLABS_WEB_API_KEY;
  if (!key) throw new Error("Set OXYLABS_WEB_API_KEY (an Oxylabs Web API key)");
  return `Bearer ${key}`;
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const base = () => (process.env.OXYLABS_BASE_URL ?? "https://webapi.oxylabs.io").replace(/\/$/, "");

async function poll(requestId: string): Promise<Response> {
  for (;;) {  // add an overall deadline in production
    await sleep(5000);
    const res = await fetch(`${base()}/v1/async/scrape/${requestId}`, { headers: { Authorization: authHeader() } });
    if (res.status !== 200) return res;
    const data = await res.clone().json();
    if ((data.state ?? data.status) !== "pending") return res;
  }
}

// profile = the pinned source.yaml fetch values in Web API names: { run_js: boolean, location?: "DE", device?: "desktop" }
export async function webApiFetch(url: string, profile: Record<string, unknown>): Promise<{ status: FetchStatus; html?: string }> {
  const body = JSON.stringify({ url, output: ["html"], ...profile });
  for (let attempt = 0; attempt < 3; attempt++) {
    if (attempt) await sleep(Math.min(2 ** attempt, 8) * 1000 + Math.random() * 1000);
    let res: Response;
    try {
      res = await fetch(`${base()}/v1/scrape`, {
        method: "POST", body,
        headers: { "Content-Type": "application/json", Authorization: authHeader() },
        signal: AbortSignal.timeout(180_000),
      });
      if (res.status === 202) res = await poll((await res.json()).metadata.request_id);
    } catch { continue; }
    if (res.status === 401) throw new Error("Web API rejected OXYLABS_WEB_API_KEY (401)");
    const text = await res.text();
    const data = text ? JSON.parse(text) : {};
    if (res.status === 429 && String(data.title ?? "").toUpperCase().includes("QUOTA")) {
      throw new Error("Web API quota used up (429 QUOTA)");
    }
    if (res.status === 408 || res.status === 429 || res.status >= 500 || data.state === "faulted") continue;
    if (res.status >= 400) return { status: "failed" };  // 400/403/404/405/413: never accepted
    const result = (data.results ?? [{}])[0];
    const code: number | undefined = result.metadata?.statuses?.http_request?.code;
    if (code === 404 || code === 410) return { status: "not_found" };
    if (code !== undefined && (code < 200 || code >= 300)) return { status: "failed" };
    return result.html ? { status: "ok", html: result.html } : { status: "failed" };
  }
  return { status: "failed" };
}
```

Bound concurrency with a small pool (`p-limit` if the repo already has it, otherwise a counter-based semaphore), not with batches.

## Extractor and conformance CLI

```ts
// acquisition/<source>/extract.ts
import { readFileSync } from "node:fs";
import { parseArgs } from "node:util";
import * as cheerio from "cheerio";   // or the repo's HTML library

type Field = ($: cheerio.CheerioAPI, url: string) => unknown;
const FIELDS: Record<string, Field> = {
  title: ($) => $("h1").first().text().trim() || null,
  price: ($) => { const v = $("[itemprop=price]").attr("content"); return v ? Number(v) : null; },
};

export function extract(html: string, url: string): Record<string, unknown> {
  const $ = cheerio.load(html);
  const out: Record<string, unknown> = {};
  for (const [name, fn] of Object.entries(FIELDS)) {
    try { out[name] = fn($, url); } catch { out[name] = null; }
  }
  return out;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const { values } = parseArgs({ options: { html: { type: "string" }, url: { type: "string", default: "" } } });
  process.stdout.write(JSON.stringify(extract(readFileSync(values.html!, "utf8"), values.url!)));
}
```

Conformance: `mcp__plugin_gather_lab__evaluate(dataset, source, cmd="npx tsx acquisition/<source>/extract.ts")`.

## Fixture test (vitest)

```ts
import { gunzipSync } from "node:zlib";
import { readFileSync, readdirSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { extract } from "./extract";

const FIX = "datasets/<ds>/sources/<src>/fixtures";

describe("fixtures", () => {
  for (const f of readdirSync(FIX).filter((n) => n.endsWith("_expected.txt"))) {
    it(f, () => {
      const lines = readFileSync(`${FIX}/${f}`, "utf8").split("\n");
      const url = lines[0].replace("source_url:", "").trim();
      const expected = JSON.parse(lines.slice(2).join("\n"));
      const stem = f.replace("_expected.txt", "");
      const html = gunzipSync(readFileSync(`${FIX}/${stem}_rendered.html.gz`)).toString("utf8");
      const actual = extract(html, url);
      for (const [k, v] of Object.entries(expected)) if (v !== null) expect(actual[k]).not.toBeNull();
    });
  }
});
```

## Live smoke test

`mcp__plugin_gather_net__exec(dataset, source, cmd="npx tsx acquisition/<source>/smoke.ts --limit 2", cwd=<repo dir>)`.
