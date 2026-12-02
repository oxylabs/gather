# Diagram rules and syntax

The crawl diagram lives in `datasets/<ds>/sources/<src>/explore/diagram.mmd`. Include its Mermaid text under `explore/diagram.mmd` in the plan’s `lab.save_document` batch. Include a copy in the plan shown in chat.

## Rule 1: no hardcoded numbers in diagrams

**This is the most common mistake.** The diagram and the plan are consumed by the crawler stage. Any page, product or category count leaks into generated code as an artificial limit.

Estimates are for the **chat message** and `notes.md` only.

Bad:
```
Categories["Categories<br/>~50 items"]
Pagination -->|No| Output[(Collected URLs<br/>~5000 product URLs)]
Listings["Listing Pages<br/>180 total pages"]
```

Good:
```
Categories["Category Pages"]
Pagination -->|No| Output[(Collected Product URLs)]
Listings["Listing Pages"]
```

Bad in `plan.json`: `"expected_count": 50`, `"total_pages_estimate": 180`, `"estimated_total": 5000`.

Good in `plan.json`: `"expected_count": "dynamic - extracted from navigation"`, `"pagination": "follow all pages until no next link"`.

## Mermaid syntax

```
flowchart TB
    Start["Homepage<br/>example.com"] --> Categories["Category Pages"]
    Categories --> Listings["Listing Pages"]
    Listings --> Pagination{More Pages?}
    Pagination -->|Yes| Listings
    Pagination -->|No| Output[(Collected Product URLs)]
```

The final node says "Collected ... URLs": the crawler builds a URL list, it does not scrape data.

- Direction: `TB`/`TD` top to bottom, `LR` left to right.
- Node shapes: `[text]` rectangle; `{text}` diamond, for decisions only; `[(text)]` output; `["text"]` quoted rectangle for special characters.
- Edges: `-->` arrow, `-->|label|` labelled arrow; `<br/>` line break inside labels.
- **Avoid in node text:** curly braces `{}` (they trigger diamond syntax), `()` in the middle of text, `#`, `&`. Write `/pNNNN.html` or `/p[id].html`, not `/p{id}.html`.

## Showing the diagram

- With the plan, describe the flow in one or two sentences and show the Mermaid source of `diagram.mmd` in the message, in a fenced `mermaid` code block: the user reads the plan without having opened the file. The file stays the deliverable.
- When the `Artifact` tool is available and the user has opted in for this dataset, offer the crawl-plan page (`templates/artifacts/crawl-plan.html`), which renders the diagram with a pinned Mermaid build.
