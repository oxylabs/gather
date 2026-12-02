export const meta = {
  name: 'build-parser',
  description: 'Code one parse_<field>.py per schema field of a source with field-coder agents, five at a time, and return their reports, with any coder\'s NEEDS_DECISION block passed up for the main thread to answer. The main thread validates every field afterwards.',
  whenToUse: 'After the sample data of a source is approved, to code many fields without filling the main context. Pass args {dataset, source, fields, model?}; re-run a field that came back with needs_decision as {name, decision}.',
  phases: [{ title: 'Fields' }],
}

// args: { dataset, source, fields: ['title', { name: 'price', hint: '...', failures: ['page_2: None, expected 69.99'], decision: '...' }], model?: 'sonnet' }
// A field with `failures` is a retry: the prompt names what failed, as the app's retry prompt did.
const fields = args.fields.map((f) => (typeof f === 'string' ? { name: f } : f))
const dir = `datasets/${args.dataset}/sources/${args.source}`

function prompt(f) {
  const lines = [
    `Implement extraction for the single field '${f.name}' only. Dataset: ${args.dataset}. Source: ${args.source}.`,
    '',
    `1. Read ${dir}/fixtures/page_*_expected.txt for the expected value of '${f.name}' per page, and datasets/${args.dataset}/schema.json for its type and description.`,
    `2. Read ${dir}/fixtures/field_hints.json if it exists: a hint for '${f.name}' is a starting point.`,
    `3. Implement parse_${f.name}(html_text: str, url: str = "") in ${dir}/parser/fields/${f.name}/parse_${f.name}.py using lxml.`,
    `4. Submit the complete module through mcp__plugin_gather_lab__validate (kind "field", name "${f.name}", implementation = the code). Revise it through that same call until it passes on every fixture, raw and rendered.`,
    `5. End with 'Done. parse_${f.name}.py saved. raw_html_works=true' or 'requires_rendered=true', or with a NEEDS_DECISION block when you stop for a decision.`,
  ]
  if (f.hint) lines.push('', `User hint: ${f.hint}`)
  if (f.decision) lines.push('', `Decision: ${f.decision}`)
  if (f.failures?.length) {
    lines.push('', 'IMPORTANT: the previous attempt failed validation on these fixtures:', ...f.failures.slice(0, 6).map((x) => `- ${x}`),
      'The parser MUST return the actual value: returning None is not acceptable when the data exists on the page.')
  }
  return lines.join('\n')
}

phase('Fields')
const reports = []
// shortcut: chunks of 5 wait for the slowest agent in each chunk; switch to pipeline() if field counts grow large.
for (let i = 0; i < fields.length; i += 5) {
  const chunk = fields.slice(i, i + 5)
  const done = await parallel(chunk.map((f) => () =>
    agent(prompt(f), { label: `field:${f.name}`, phase: 'Fields', agentType: 'gather:field-coder', ...(args.model ? { model: args.model } : {}) })))
  reports.push(...done)
}

function splitDecision(text) {
  const at = text.indexOf('NEEDS_DECISION')
  return at < 0 ? { text } : { text: text.slice(0, at).trimEnd(), decision: text.slice(at).trim() }
}

return fields.map((f, i) => {
  if (!reports[i]) return { field: f.name, report: null }
  const { text, decision } = splitDecision(String(reports[i]))
  return { field: f.name, report: text.slice(-1200), ...(decision ? { needs_decision: true, decision } : {}) }
})
