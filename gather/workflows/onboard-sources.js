export const meta = {
  name: 'onboard-sources',
  description: 'Profile several candidate sources of a dataset in parallel with source-scout agents, five at a time (sitemap, JS need, Web API dedicated scraper, size), and return the profiles for one batched review on the main thread, with any scout\'s NEEDS_DECISION block passed up for it to answer.',
  whenToUse: 'When a dataset gets three or more sources at once. Pass args {dataset, sources: [{id, url}]}; every id must already have a datasets/<dataset>/sources/<id>/source.yaml (a provisional one with the site\'s domains is enough), because the scouts can only fetch through an existing source. Re-run a source that came back with needs_decision as {id, url, decision}.',
  phases: [{ title: 'Profile' }],
}

// args: { dataset, sources: [{ id: 'zalando-de', url: 'https://www.zalando.de/herrenschuhe/', decision?: '...' }] }
// Each source needs its source.yaml first (domains = the site's host): a scout can't fetch a host outside it.
const sources = args.sources

phase('Profile')
const profiles = []
for (let i = 0; i < sources.length; i += 5) {
  const chunk = sources.slice(i, i + 5)
  const done = await parallel(chunk.map((s) => () =>
    agent(
      `Profile one site for dataset ${args.dataset}, source id ${s.id}: ${s.url}\n` +
        'Follow your "Profile a site" steps, starting with net.scrapers(site=...), and return the JSON object with ' +
        'exactly one candidate, followed by a NEEDS_DECISION block only when you escalate.' +
        (s.decision ? `\nDecision: ${s.decision}` : ''),
      { label: `scout:${s.id}`, phase: 'Profile', agentType: 'gather:source-scout' },
    )))
  profiles.push(...done)
}

function splitDecision(text) {
  const at = text.indexOf('NEEDS_DECISION')
  return at < 0 ? { text } : { text: text.slice(0, at).trimEnd(), decision: text.slice(at).trim() }
}

return sources.map((s, i) => {
  if (!profiles[i]) return { source: s.id, url: s.url, profile: null }
  const { text, decision } = splitDecision(String(profiles[i]))
  return { source: s.id, url: s.url, profile: text.slice(0, 3000), ...(decision ? { needs_decision: true, decision } : {}) }
})
