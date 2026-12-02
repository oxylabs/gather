'use strict';
const byId = id => document.getElementById(id);
const number = n => Number.isFinite(n) ? n.toLocaleString() : '—';
const title = value => value ? value[0].toUpperCase() + value.slice(1) : '—';
const phaseNames = {discovery: 'Discovering URLs', fetch: 'Fetching pages', paused: 'Quality check paused the run', done: 'Run summary'};
let current, timer, request;
let selected = new URLSearchParams(location.search).get('run') || '';

function options(select, items) {
  if (select.options.length === items.length && items.every(([value], i) => select.options[i].value === value)) return;
  const previous = select.value;
  select.replaceChildren(...items.map(([value, label]) => new Option(label, value)));
  if (items.some(([value]) => value === previous)) select.value = previous;
}

function cell(row, value, header = false, numeric = false) {
  const node = document.createElement(header ? 'th' : 'td');
  node.textContent = value;
  if (numeric) node.className = 'num';
  row.append(node);
}

function showSamples() {
  const sources = current.sources;
  const select = byId('preview-source');
  options(select, sources.map(s => [s.name, s.name]));
  byId('source-label').hidden = sources.length < 2;
  const source = sources.find(s => s.name === select.value);
  const rows = source?.samples || [];
  const shape = source?.sample_field ? 'One row per item in ' + source.sample_field + '.' : 'One row per saved record.';
  const total = Number.isFinite(current.exported_rows) ? ' Exported rows across all sources: ' + number(current.exported_rows) + '.' : '';
  byId('preview-description').textContent = shape + ' Up to 3 rows before export filtering.' + total;
  const target = byId('samples');
  if (!rows.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'No preview rows available yet.';
    target.replaceChildren(empty);
    return;
  }
  const fields = [...new Set(rows.flatMap(Object.keys))];
  const table = document.createElement('table');
  const head = table.createTHead().insertRow();
  fields.forEach(key => cell(head, key, true));
  const body = table.createTBody();
  for (const record of rows) {
    const row = body.insertRow();
    fields.forEach(key => cell(row, record[key] ?? '—'));
  }
  target.replaceChildren(table);
}

function duration(seconds) {
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 1) return 'under 1 min';
  if (minutes < 60) return minutes + ' min';
  return Math.floor(minutes / 60) + ' h ' + minutes % 60 + ' min';
}

function connection(state, message) {
  document.documentElement.dataset.connection = state;
  byId('connection').textContent = message;
}

function render(data) {
  byId('dataset').textContent = data.dataset;
  document.title = data.dataset + ' · Gather run progress';
  options(byId('runs'), [['', 'Follow latest run'], ...data.runs.map(id => [id, id])]);
  byId('runs').value = selected;
  current = data.run;
  byId('empty').hidden = Boolean(current);
  byId('details').hidden = !current;
  byId('run-id').textContent = current ? current.id : '';
  if (!current) {
    byId('empty').textContent = 'Waiting for the first run to start.';
    return;
  }
  byId('state').textContent = title(current.status);
  byId('state').dataset.state = current.status;
  byId('phase').textContent = phaseNames[current.phase] || 'Run progress';
  const reason = byId('reason');
  reason.hidden = !current.reason;
  reason.textContent = current.reason || '';
  for (const key of ['discovered', 'done', 'records', 'failed']) byId(key).textContent = number(current[key]);
  const bar = byId('bar');
  const known = current.phase !== 'discovery' && Number.isFinite(current.done) && current.total > 0;
  bar.hidden = !known;
  if (known) { bar.max = current.total; bar.value = current.done; }
  byId('completion').textContent = known ? number(current.done) + ' of ' + number(current.total) + ' known URLs processed' :
    current.phase === 'discovery' ? 'Discovering target URLs; the total may grow.' : '';
  const info = [];
  if (current.status === 'running' && Number.isFinite(current.urls_per_second)) info.push(number(current.urls_per_second) + ' URLs/s');
  if (current.status === 'running' && known && Number.isFinite(current.eta_seconds)) info.push('Est. remaining ' + duration(current.eta_seconds));
  byId('performance').textContent = info.join(' · ');
  const qa = current.qa;
  const checks = [];
  if (qa.state) checks.push('QA ' + qa.state);
  if (Number.isFinite(qa.checkpoints)) checks.push(number(qa.checkpoints) + ' checkpoints');
  if (qa.quarantined) checks.push(number(qa.quarantined) + ' quarantined');
  byId('qa').textContent = checks.join(' · ');
  const body = byId('sources');
  body.replaceChildren();
  for (const source of current.sources) {
    const row = body.insertRow();
    cell(row, source.name);
    cell(row, title(source.phase));
    for (const key of ['discovery_pages', 'discovered', 'ok', 'failed', 'records']) cell(row, number(source[key]), false, true);
  }
  showSamples();
  const updated = new Date(current.updated_at || current.started_at);
  byId('updated').textContent = (current.updated_at || current.started_at) && Number.isFinite(updated.getTime()) ?
    (current.updated_at ? 'Updated ' : 'Started ') + updated.toLocaleString() : '';
}

async function refresh() {
  clearTimeout(timer);
  if (request) request.abort();
  const controller = new AbortController();
  request = controller;
  try {
    const response = await fetch('/progress?' + new URLSearchParams(selected ? {run: selected} : {}),
      {signal: controller.signal, cache: 'no-store'});
    if (!response.ok) {
      if (response.status === 404 && selected) {
        selected = '';
        history.replaceState(null, '', '/');
        connection('connecting', 'Run unavailable · returning to latest');
        return;
      }
      throw new Error('unavailable');
    }
    const snapshot = await response.json();
    if (request !== controller) return;
    render(snapshot);
    connection('live', 'Live updates');
  } catch (error) {
    if (request === controller && error.name !== 'AbortError') connection('offline', 'Connection lost · retrying');
  } finally {
    if (request === controller) timer = setTimeout(refresh, 2500);
  }
}

byId('runs').addEventListener('change', e => {
  selected = e.target.value;
  connection('connecting', 'Loading run…');
  history.replaceState(null, '', selected ? '/?' + new URLSearchParams({run: selected}) : '/');
  refresh();
});
byId('preview-source').addEventListener('change', showSamples);
refresh();
