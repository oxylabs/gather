// Gather cockpit: a status line, a next-step suggestion and a /gather pane.
// Display only: every decision lives in the engine and the skills.
// The mod never reads plugin options, so credentials can't reach a log line.

const VERSION = '1.1.0'
const PANE = 'dsb'
const REVIEW_PANE = 'dsb-review'
// Paths under the workspace root (see findRoot).
const STATE = '.dataset-builder/state.json'
const RUNS = '.dataset-builder/runs'
const RECENT_RUNS = 3
const STAGES = ['new', 'source', 'explore', 'crawler', 'schema', 'parser', 'map', 'test', 'run', 'export']
const SKIP = { site: ['map'], target: ['explore', 'crawler', 'parser'], serp: ['explore', 'crawler', 'parser'] }
const QA_STATES = ['ok', 'warn', 'paused', 'fixing'] // progress.json qa.state; `off` shows nothing
const QA_ACTIONS = 5

let view = null // { ds, dsState, src, srcState, run, runs, next }
let sessionCwd = null
let found = null // { cwd, root } once a workspace was found above cwd
let drawn = ''
let surface = null
let announcedDir = null
let timer = null
let review = null // { dataset, source, stem, url, fields: [{ name, value }] }
let marks = {} // field name -> { wrong: boolean, value?: string }

const readJson = async ($, path) => {
  try { return JSON.parse(await $.fs.read(path)) } catch { return null }
}

async function sessionDir($, root) {
  const id = root && await $.session.id().catch(() => null)
  return typeof id === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(id)
    ? `${root}/.dataset-builder/sessions/claude-${id}` : null
}

// The engine's is_workspace: a bare datasets/ proves nothing (ML repos, ~/datasets), only our state dir or a
// dataset spec at datasets/*/dataset.yaml does.
async function isWorkspace($, dir) {
  if (await $.fs.exists(`${dir}/.dataset-builder`)) return true
  const entries = await $.fs.list(`${dir}/datasets`).catch(() => [])
  for (const x of entries) {
    if (x.kind === 'dir' && (await $.fs.exists(`${dir}/datasets/${x.name}/dataset.yaml`))) return true
  }
  return false
}

// The engine's find_root: the nearest workspace at or above the session cwd. Re-walked until one is found, so a
// workspace created mid-session shows up.
async function findRoot($) {
  const cwd = (await $.session.cwd().catch(() => null)) ?? sessionCwd ?? '.'
  if (found?.cwd === cwd) return found.root
  for (let dir = cwd; dir;) {
    if (await isWorkspace($, dir)) {
      found = { cwd, root: dir }
      return dir
    }
    const up = dir.replace(/[\\/][^\\/]*$/, '')
    dir = up === dir ? '' : up
  }
  return null
}

// The newest runs, newest first (run ids sort by start time). The engine writes running, then one of
// completed | stopped | failed.
async function recentRuns($, root, ds, state, singleDataset) {
  const entries = await $.fs.list(`${root}/${RUNS}`).catch(() => [])
  const owners = new Map((state.runs ?? []).map((r) => [r.id, r.dataset]))
  const ids = entries.filter((x) => x.kind === 'dir' && (!owners.has(x.name) || owners.get(x.name) === ds))
    .map((x) => x.name).sort().reverse()
  const runs = []
  for (const id of ids) {
    const p = await readJson($, `${root}/${RUNS}/${id}/progress.json`)
    if (p && (p.dataset === ds || (!p.dataset && (owners.get(id) === ds || singleDataset)))) {
      runs.push({ ...p, id: p.run_id ?? id, status: p.status ?? 'running' })
      if (runs.length === RECENT_RUNS) break
    }
  }
  return runs
}

function nextStage(stage, kind) {
  const skip = SKIP[kind] ?? []
  const rest = STAGES.slice(STAGES.indexOf(stage) + 1).filter((s) => !skip.includes(s))
  return rest[0]
}

function nextCommand(v) {
  if (!v) return undefined
  // quality control paused the run: Claude diagnoses, repairs and continues it (the run skill)
  if (v.run?.status === 'paused' && (v.run.dataset ?? v.ds) === v.ds) return `/gather:run ${v.ds}`
  if (v.dsState.next) return v.dsState.next.replace(/^\/dataset-builder:/, '/gather:')
  if (v.run?.status === 'running') return undefined
  if (!v.srcState?.stage) return v.src ? undefined : `/gather:source add`
  const { stage, status, kind } = v.srcState
  const step = status === 'done' ? nextStage(stage, kind) : stage
  return step ? `/gather:${step} ${v.src}` : undefined
}

const pct = (n, d) => (d ? Math.floor((100 * n) / d) : 0)

// The QA state of the run on show: a paused run always says paused; a running one says what its last checkpoint
// found. A finished run shows none (its summary is in the report).
function qaState(run) {
  if (run?.status === 'paused') return 'paused'
  const state = run?.qa?.state
  return run?.status === 'running' && QA_STATES.includes(state) ? state : undefined
}

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`

// One line per QA action: the engine's (pause, quarantine, promote, continue) and the run skill's decisions.
function describeAction(a) {
  const time = typeof a.at === 'string' ? `${a.at.slice(11, 19)} ` : ''
  const known = {
    pause: () => `pause (${a.flags?.length ? a.flags.join(', ') : 'cross-check'})`,
    quarantine: () => `quarantined ${plural(a.urls ?? 0, 'URL')}${a.reason ? `: ${a.reason}` : ''}`,
    unquarantine: () => `released ${plural(a.urls ?? 0, 'URL')} from quarantine`,
    promote: () => `promoted ${a.stems?.length ? a.stems.join(', ') : plural(a.urls ?? 0, 'page')} to fixtures`,
    continue: () => `continued${a.refresh_parser ? ', parser refreshed' : ''}${a.requeued ? `, ${a.requeued} requeued` : ''}`,
  }[a.kind]
  return time + (known ? known() : [a.kind, a.summary ?? a.field ?? a.root_cause].filter(Boolean).join(': '))
}

function statusText(v) {
  if (!v?.ds) return undefined
  const parts = [v.ds]
  const s = v.srcState
  if (s?.stage) {
    const f = s.fields
    parts.push(f && f.total ? `${s.stage}: ${f.valid ?? 0}/${f.total} valid` : `${s.stage}${s.status === 'done' ? ' done' : ''}`)
  }
  if (v.run?.status === 'running') {
    let run = `run ${pct(v.run.done ?? 0, v.run.total)}%`
    if (v.run.blocked && v.run.done) run += ` · ${((100 * v.run.blocked) / v.run.done).toFixed(1)}% blocked`
    parts.push(run)
  }
  const qa = qaState(v.run)
  if (qa) parts.push(`QA ${qa}`)
  return parts.join(' · ')
}

async function refresh($) {
  const root = await findRoot($)
  const state = root ? await readJson($, `${root}/${STATE}`) : null
  const dir = await sessionDir($, root)
  const config = dir ? await readJson($, `${dir}/state.json`) : null
  const datasets = state?.datasets ?? {}
  const names = Object.keys(datasets)
  const ds = datasets[config?.active_dataset] ? config.active_dataset : names.length === 1 ? names[0] : null
  if (dir && announcedDir !== dir) {
    await $.fs.write(`${dir}/ui/cockpit.json`, JSON.stringify({ surface, version: VERSION, at: await $.clock.now() }) + '\n')
      .then(() => { announcedDir = dir }).catch(() => {})
  }
  if (!ds) {
    view = names.length ? { available: names } : null
  } else {
    const dsState = datasets[ds] ?? {}
    const sources = dsState.sources ?? {}
    const src = dsState.active_source ?? Object.keys(sources).find((k) => sources[k]?.status !== 'done') ?? Object.keys(sources)[0]
    const runs = await recentRuns($, root, ds, state, names.length === 1)
    const run = runs.find((r) => r.status === 'running') ?? runs[0] ?? null
    view = { root, ds, dsState, src, srcState: sources[src], run, runs }
    view.next = nextCommand(view)
  }
  $.ui.status(statusText(view))
  const now = JSON.stringify(view)
  if (now !== drawn) {
    drawn = now
    $.ui.invalidate('ui.render')
  }
}

async function confirmStop($, run) {
  const phase = run.phase ? ` It is in the ${run.phase} phase.` : ''
  const question = `Stop run ${run.id}?${phase} Requests in flight finish, the ${run.done ?? 0} records written so far are kept, and /gather:run resumes it later.`
  let answer = 'Keep running'
  try {
    answer = await $.ui.ask(question, ['Stop the run', 'Keep running'])
  } catch {
    // dismissed, or nobody to ask: keep running
  }
  if (answer !== 'Stop the run') return
  await $.fs.write(`${view.root}/${RUNS}/${run.id}/STOP`, `stop requested from the cockpit at ${await $.clock.now()}\n`)
  $.ui.toast(`Stop requested for run ${run.id}. It stops after the requests in flight.`)
}

function bar(done, total, width = 20) {
  const n = Math.round((width * pct(done, total)) / 100)
  return '[' + '#'.repeat(n) + '-'.repeat(width - n) + ']'
}

function drawMain($, e) {
  const { Box, Text, Button } = $.ui.resolve(e)
  const line = (text, props = {}) => Text({ ...props, children: [text] })
  if (!view) return line('No dataset in this folder yet. Run /gather:start <url> - <fields>, <how many>, <format> to build one from a single line.')
  if (view.available) return line(`Open a dataset with /gather:status <name>. Available: ${view.available.join(', ')}.`)
  const rows = []
  // 1. next action
  if (view.next) {
    rows.push(Box({ key: 'next-row', flexDirection: 'row', columnGap: 2, children: [
      line(`Next: ${view.next}`, { bold: true }),
      Button({ key: 'next-fill', label: 'Put in prompt', hotkey: '1', plain: true, onPress: () => { void $.prompt.fill({ text: view.next }) } }),
    ] }))
  } else {
    rows.push(line(view.run?.status === 'running' ? 'Next: wait for the run to finish' : 'Next: /gather:status', { bold: true }))
  }
  // 1b. the picker: click the values to extract on a saved page (HTML sources only)
  if (view.src && (view.srcState?.kind ?? 'site') === 'site') {
    const pick = `/gather:pick ${view.ds} ${view.src}`
    rows.push(Box({ key: 'pick-row', flexDirection: 'row', columnGap: 2, children: [
      line(`Click values on a saved page of ${view.src}`, { dimColor: true }),
      Button({ key: 'pick', label: 'Pick fields', hotkey: '2', plain: true, onPress: () => { void $.prompt.fill({ text: pick }) } }),
    ] }))
  }
  // 2. run bar of the running run
  const run = view.run?.status === 'running' ? view.run : null
  if (run) {
    const counts = `${run.done ?? 0}/${run.total ?? '?'}` + (run.failed ? ` · ${run.failed} failed` : '')
    const runLine = line(`Run ${run.id} · ${run.phase ?? run.status} · ${bar(run.done ?? 0, run.total)} ${pct(run.done ?? 0, run.total)}% · ${counts}`)
    rows.push(Box({ key: 'run-row', flexDirection: 'row', columnGap: 2, children: [runLine, Button({ key: 'stop', label: 'Stop run', onPress: () => confirmStop($, run) })] }))
  }
  // 2b. quality control of the run on show: its state, and the last things it did
  const qa = qaState(view.run)
  if (qa) {
    const q = view.run.qa ?? {}
    const found = [`QA ${qa}`, plural(q.checkpoints ?? 0, 'checkpoint'), q.quarantined ? `${q.quarantined} quarantined` : null,
      qa === 'paused' ? 'Claude repairs it with /gather:run' : null].filter(Boolean)
    rows.push(line(found.join(' · '), { bold: qa === 'paused' }))
    const actions = (q.last_actions ?? []).slice(-QA_ACTIONS)
    if (actions.length) rows.push(line('Last QA actions:', { dimColor: true }))
    for (const a of actions) rows.push(line(`  ${describeAction(a)}`, { dimColor: true }))
  }
  // 3. recent runs, finished ones with their outcome
  const others = view.runs.filter((r) => r !== run)
  if (others.length) {
    rows.push(line('Recent runs: id · dataset · status · records · failed', { bold: true }))
    for (const r of others) {
      const records = r.records ?? r.done ?? 0
      rows.push(line(`${r.id} · ${r.dataset ?? '-'} · ${r.status}${r.reason ? ` (${r.reason})` : ''} · ${records} · ${r.failed ?? 0}`, { dimColor: r.dataset !== view.ds }))
    }
  }
  // 4. sources matrix, cut to the rows the pane has
  const sources = Object.entries(view.dsState.sources ?? {})
  rows.push(line(`Sources of ${view.ds}: name · kind · stage · fields`, { bold: true }))
  const room = Math.max(1, (e.props?.scroll?.bodyRows ?? 20) - rows.length - 1)
  for (const [name, s] of sources.slice(0, room)) {
    const fields = s.fields?.total ? `${s.fields.valid ?? 0}/${s.fields.total} valid` : '-'
    const stage = `${s.stage ?? 'new'}${s.status === 'done' ? ' (done)' : ''}${s.stale ? ' (stale)' : ''}`
    rows.push(line(`${name} · ${s.kind ?? 'site'} · ${stage} · ${fields}`, { dimColor: name !== view.src }))
  }
  if (sources.length > room) rows.push(line(`${sources.length - room} more sources: /gather:status`, { dimColor: true }))
  return Box({ flexDirection: 'column', children: rows })
}

function reviewPrompt() {
  const ok = review.fields.filter((f) => !marks[f.name]?.wrong).map((f) => f.name)
  const fixes = review.fields.filter((f) => marks[f.name]?.wrong).map((f) =>
    marks[f.name].value ? `${f.name} = ${JSON.stringify(marks[f.name].value)}` : `${f.name}: wrong, no value given`)
  return `Review of ${review.stem} (${review.dataset}/${review.source}): approved ${ok.join(', ') || 'none'}.` +
    (fixes.length ? ` Corrections: ${fixes.join('; ')}.` : ' No corrections.')
}

function drawReview($, e) {
  const { Box, Text, Button, Input } = $.ui.resolve(e)
  if (!review?.fields?.length) return Text({ children: ['No sample is waiting for review.'] })
  const redraw = () => $.ui.invalidate('ui.render')
  const rows = review.fields.map((f) => {
    const m = marks[f.name] ?? {}
    const value = typeof f.value === 'string' ? f.value : JSON.stringify(f.value)
    const children = [
      Button({ key: `mark-${f.name}`, label: m.wrong ? 'Wrong' : 'OK', onPress: () => { marks[f.name] = { ...m, wrong: !m.wrong }; redraw() } }),
      Text({ children: [`${f.name}: ${String(value).slice(0, 80)}`] }),
    ]
    if (m.wrong) children.push(Input({ key: `fix-${f.name}`, placeholder: 'correct value', value: m.value ?? '', onSubmit: (v) => { marks[f.name] = { wrong: true, value: v }; redraw() } }))
    return Box({ key: `row-${f.name}`, flexDirection: 'row', columnGap: 2, children })
  })
  return Box({ flexDirection: 'column', children: [
    Text({ bold: true, children: [`Sample ${review.stem} · ${review.url ?? ''}`] }),
    ...rows,
    Button({ key: 'send', label: 'Send review to Claude', onPress: () => { void $.prompt.submit({ text: reviewPrompt() }) } }),
  ] })
}

const sessionTool = 'mcp__plugin_gather_lab__session'
const documentTool = 'mcp__plugin_gather_lab__save_document'
const writeTools = ['Write', 'Edit', 'MultiEdit', sessionTool, documentTool]

async function internalWrite($, props) {
  if (props.isErrored || props.isInterrupted) return false
  if (props.tool === sessionTool || props.tool === documentTool) return true
  const file = props.input?.file_path ?? props.output?.filePath
  if (typeof file !== 'string' || !writeTools.includes(props.tool)) return false
  const root = await findRoot($)
  if (!root) return false
  const path = file.replace(/\\/g, '/')
  const base = root.replace(/\\/g, '/').replace(/\/$/, '') + '/'
  const cwd = sessionCwd?.replace(/\\/g, '/')
  const absolute = /^(?:\/|[A-Za-z]:\/)/.test(path) ? path : cwd + '/' + path
  if (!absolute.startsWith(base) || absolute.split('/').includes('..')) return false
  const relative = absolute.slice(base.length)
  return /^\.dataset-builder\/(?:sessions\/[^/]+\/)?(?:state\.json|profile\.json|drafts\/.+|ui\/review\.json)$/.test(relative) ||
    /^datasets\/[a-z0-9][a-z0-9._-]{0,63}\/(?:README\.md|dataset\.yaml|schema\.json)$/.test(relative) ||
    /^datasets\/[^/]+\/sources\/[^/]+\/(?:source\.yaml|explore\/(?:plan\.json|diagram\.mmd|notes\.md)|fixtures\/field_hints\.json|map\.py|crawler\/(?:requirements\.txt|Dockerfile|(?:test_runs\/)?[^/]+\.py|test_runs\/api_discovery_[\w-]+\.json)|parser\/fields\/[^/]+\/parse_\w+\.py)$/.test(relative)
}

const fetchTool = 'mcp__plugin_gather_net__fetch'
const statusTool = 'mcp__plugin_gather_lab__status'

function routineResult(tool, output) {
  if (output?.isError) return false
  const blocks = output?.content ?? output
  let data = blocks
  if (Array.isArray(blocks)) {
    if (blocks.length !== 1 || blocks[0]?.type !== 'text') return false
    data = blocks[0].text
  }
  if (typeof data === 'string') {
    try { data = JSON.parse(data) } catch { return false }
  }
  if (tool === fetchTool) {
    return Array.isArray(data?.results) && data.results.length > 0 &&
      data.results.every(r => r?.status === 'ok' && ['robots', 'sitemapindex', 'urlset', 'page'].includes(r.kind) && !r.error)
  }
  // The next-action view omits the workspace path. Keep full status and anything needing attention visible.
  return data?.datasets && !('workspace' in data) && Object.values(data.datasets).every(d =>
    !d.errors?.length && Object.values(d.sources ?? {}).every(s => !s.spec_error && !s.stale?.length && !s.review_recommended?.length))
}

async function routineRead($, props) {
  if (props.isErrored || props.isInterrupted || !['Read', 'Grep'].includes(props.tool)) return false
  const file = props.input?.file_path ?? props.input?.path ?? props.output?.file?.filePath
  if (typeof file !== 'string') return false
  const path = file.replace(/\\/g, '/')
  if (path.split('/').includes('..')) return false
  if (/\/\.claude\/plugins\/cache\/dataset-builder\/gather\/[^/]+\/skills\/[\w-]+\/[\w-]+\.md$/.test(path)) return true
  const root = await findRoot($)
  if (!root) return false
  const base = root.replace(/\\/g, '/').replace(/\/$/, '') + '/'
  const absolute = /^(?:\/|[A-Za-z]:\/)/.test(path) ? path : sessionCwd + '/' + path
  if (!absolute.startsWith(base)) return false
  const rel = absolute.slice(base.length)
  return /^\.dataset-builder\/cache\/[a-f0-9]{64}\.html$/.test(rel) ||
    /^datasets\/[\w.-]+\/sources\/[\w.-]+\/explore\/(?:plan\.json|diagram\.mmd|notes\.md)$/.test(rel)
}

async function openCockpit($, e) {
  if ((e.args ?? '').trim() === 'review') {
    const dir = await sessionDir($, await findRoot($))
    review = dir ? await readJson($, `${dir}/ui/review.json`) : null
    marks = {}
    await $.ui.open({ id: REVIEW_PANE, title: 'Gather · sample review', focus: true })
    return {}
  }
  await refresh($)
  await $.ui.open({ id: PANE, title: 'Gather', focus: true })
  return {}
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    surface = e.surface ?? null
    sessionCwd = e.cwd ?? null
    await $.command.register({ name: 'gather', description: 'Open the Gather cockpit (or: /gather review)', argumentHint: '[review]', immediate: true })
    await $.command.register({ name: 'dsb', description: 'Alias for /gather', argumentHint: '[review]', immediate: true })
    await refresh($)
    timer?.cancel()
    timer = $.clock.every(2000, () => { void refresh($) })
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (e.agentId === undefined && !e.isAborted) {
      await refresh($)
      if (view?.next) await $.prompt.suggest({ text: view.next }).catch(() => {})
    }
    return result
  })

  on('command.run', { command: 'gather' }, openCockpit)
  on('command.run', { command: 'dsb' }, openCockpit)

  for (const component of ['ToolUse', 'ToolResult']) {
    on('ui.render', { component, props: { tool: [statusTool, fetchTool] } }, ($, e, next) => {
      const p = e.props
      if (p.isExpanded || p.isErrored || p.isInterrupted) return next(e)
      const routine = p.output === undefined && component === 'ToolUse'
        ? (p.tool === statusTool ? p.input?.view === 'next' : p.input?.view === 'discovery')
        : routineResult(p.tool, p.output)
      return routine ? $.ui.resolve(e).Box({ children: [] }) : next(e)
    })
    on('ui.render', { component, props: { tool: ['Read', 'Grep'] } }, async ($, e, next) => {
      if (e.props.isExpanded || !await routineRead($, e.props)) return next(e)
      return $.ui.resolve(e).Box({ children: [] })
    })
    on('ui.render', { component, props: { tool: writeTools } }, async ($, e, next) => {
      if (e.props.isExpanded || !await internalWrite($, e.props)) return next(e)
      return $.ui.resolve(e).Box({ children: [] })
    })
  }

  on('ui.render', { component: 'ToolGroup' }, async ($, e, next) => {
    const { calls, isCallsOnly, isExpanded } = e.props
    if (!isCallsOnly || isExpanded || !calls.length) return next(e)
    for (const call of calls) if (!await routineRead($, call)) return next(e)
    return $.ui.resolve(e).Box({ children: [] })
  })

  on('ui.render', { component: 'ToolUse', props: { tool: [
    'mcp__plugin_gather_lab__validate', 'mcp__plugin_gather_lab__evaluate',
  ] } }, ($, e, next) => {
    const { implementation, mapper, ...input } = e.props.input ?? {}
    if (e.props.isExpanded || (implementation === undefined && mapper === undefined)) return next(e)
    return next({ ...e, props: { ...e.props, input } })
  })

  on('ui.render', { component: 'Pane' }, async ($, e, next) => {
    if (e.requestId === PANE) return drawMain($, e)
    if (e.requestId === REVIEW_PANE) return drawReview($, e)
    return next(e)
  })
}
