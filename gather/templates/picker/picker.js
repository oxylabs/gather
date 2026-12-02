/*
 * Gather click-to-select picker. Injected by `gather pick --serve` into a saved,
 * script-stripped rendered fixture (port of frontend/src/lib/htmlPreview.ts).
 *
 * Config: window.DSB_PICKER = {stem, url, field?, highlight?: [xpath, ...], pages: [{stem, url}],
 * rendered, schema_fields: [name], focus?: xpath}, set before this script runs.
 * Modes: Select (a click opens a small form to name the value, give it a type and mark it as a
 * list; Add POSTs {stem, url, field, type, repeated, xpath, selector, tagName, textPreview,
 * suggestedName, isRepeatable} to /select), Hide (click removes popups or any element),
 * Interact (the page behaves normally). The Picks panel lists GET /selections (all saved pages)
 * and renames (POST /selections/<id>) or removes (DELETE /selections/<id>) them; the page
 * menu switches between saved pages.
 */
(function () {
  'use strict';
  var cfg = window.DSB_PICKER || {};
  var mode = 'select';
  var OVERLAY_ATTR = 'data-preview-overlay-pass';

  // ---- page styles (outlines live in the page, the toolbar lives in a shadow root) ----
  var style = document.createElement('style');
  style.textContent =
    '@font-face { font-family: "DSB Picker UI"; src: url("' + location.origin + '/brand/instrument-sans.woff2") format("woff2"); font-weight: 400 600; font-display: swap; }' +
    'body.select-mode * { cursor: crosshair !important; }' +
    'body.select-mode [' + OVERLAY_ATTR + '] { pointer-events: none !important; }' +
    'body.select-mode *:hover:not(:has(*:hover)) { outline: 2px solid #2e73a8 !important; outline-offset: 1px; }' +
    '[data-preview-selected] { outline: 2px solid #297144 !important; outline-offset: 1px; }' +
    '[data-dsb-pending] { outline: 2px dashed #2e73a8 !important; outline-offset: 2px; }' +
    '[data-dsb-flash] { outline: 4px solid #a47432 !important; outline-offset: 3px; transition: outline-color .3s; }' +
    'body.hide-mode * { cursor: crosshair !important; }' +
    '[data-hide-hover] { outline: 2px dashed #ae302d !important; outline-offset: 1px; background-color: rgb(224 64 61 / 8%) !important; }';

  // ---- scroll unlock ----
  var UNLOCK = 'data-preview-scroll-unlocked';
  function unlock(el) {
    if (!el || el.nodeType !== 1 || el.getAttribute(UNLOCK) !== null) return;
    el.setAttribute(UNLOCK, '');
    el.style.setProperty('overflow', 'auto', 'important');
    el.style.setProperty('overflow-x', 'hidden', 'important');
    el.style.setProperty('max-height', 'none', 'important');
    if (el === document.body) {
      el.style.setProperty('position', 'static', 'important');
      el.style.setProperty('height', 'auto', 'important');
      el.style.setProperty('min-height', '100%', 'important');
    }
  }
  function unlockScroll() {
    unlock(document.body);
    var selectors = ['main', '[role="main"]', '#root', '#__next', '#app', '#page', '.main-content'];
    for (var s = 0; s < selectors.length; s++) {
      var nodes = document.querySelectorAll(selectors[s]);
      for (var i = 0; i < nodes.length; i++) {
        if (nodes[i].scrollHeight > nodes[i].clientHeight + 8) unlock(nodes[i]);
      }
    }
  }

  // ---- element helpers ----
  function getElementByXPath(xpath) {
    try {
      return document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
    } catch (e) { return null; }
  }

  function isLargeOverlay(el) {
    if (!el || el === document.body || el === document.documentElement) return false;
    var pos = window.getComputedStyle(el).position;
    if (pos !== 'fixed' && pos !== 'absolute') return false;
    var r = el.getBoundingClientRect();
    return r.width >= window.innerWidth * 0.35 && r.height >= window.innerHeight * 0.35;
  }

  function markOverlaysPassThrough() {
    var all = document.querySelectorAll('body *');
    for (var i = 0; i < all.length; i++) {
      var el = all[i];
      if (el === host) continue;
      if (el.hasAttribute(OVERLAY_ATTR)) el.removeAttribute(OVERLAY_ATTR);
      if (isLargeOverlay(el)) el.setAttribute(OVERLAY_ATTR, '');
    }
  }

  function unmarkOverlays() {
    var all = document.querySelectorAll('[' + OVERLAY_ATTR + ']');
    for (var i = 0; i < all.length; i++) all[i].removeAttribute(OVERLAY_ATTR);
  }

  function slugify(text) {
    return (text || '').trim().replace(/([a-z0-9])([A-Z])/g, '$1_$2').toLowerCase()
      .normalize('NFKD').replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '');
  }

  function getSelector(el) {
    if (!el || el === document.body || el === document.documentElement) return null;
    if (el.id && /^[a-zA-Z][a-zA-Z0-9_-]*$/.test(el.id)) return '#' + el.id;
    var path = [];
    var current = el;
    while (current && current !== document.body) {
      var tag = current.tagName.toLowerCase();
      var siblings = current.parentNode ? Array.from(current.parentNode.children).filter(function (c) { return c.tagName === current.tagName; }) : [];
      var idx = siblings.indexOf(current) + 1;
      path.unshift(tag + (siblings.length > 1 ? ':nth-of-type(' + idx + ')' : ''));
      current = current.parentElement;
    }
    return path.join(' > ');
  }

  function getXPath(el) {
    if (!el || el === document.body || el === document.documentElement) return null;
    var segments = [];
    var current = el;
    while (current && current.nodeType === 1) {
      var tag = current.tagName.toLowerCase();
      var parent = current.parentElement;
      if (!parent) {
        segments.unshift(tag);  // the app emitted '//html/...' here
        break;
      }
      var siblings = Array.from(parent.children).filter(function (c) { return c.tagName === current.tagName; });
      var idx = siblings.indexOf(current) + 1;
      segments.unshift(tag + (siblings.length > 1 ? '[' + idx + ']' : ''));
      current = parent;
    }
    return '/' + segments.join('/');
  }

  // Infer a column name from the page structure. The selected value belongs in the preview.
  var fieldPatterns = [
    ['original_price', /(?:old|original|regular|list|was)_?price|price_(?:old|original|regular)/],
    ['sale_price', /(?:sale|discounted|special)_?price|price_(?:sale|discounted)/],
    ['currency', /currency/], ['price', /price|amount/],
    ['rating_count', /(?:rating|review)_?count/], ['rating', /rating|stars/],
    ['sku', /sku|stock_keeping_unit/], ['brand', /brand|manufacturer/],
    ['availability', /availability|in_stock|stock_status/],
    ['title', /(?:product|article)_(?:name|title)|(?:^|_)title(?:_|$)/],
    ['description', /description/], ['author', /author/], ['category', /category/],
    ['size', /(?:^|_)sizes?(?:_|$)/], ['color', /(?:^|_)colou?rs?(?:_|$)/],
    ['weight', /(?:^|_)weight(?:_|$)/], ['date', /published|publication_date/], ['image', /(?:^|_)(?:image|photo)(?:_|$)/]
  ];

  function matchName(hint, known, allowLabel) {
    var name = slugify(hint);
    if (!name) return '';
    var exact = known.find(function (field) { return slugify(field) === name; });
    if (exact) return exact;
    var padded = '_' + name + '_';
    var matchingField = known.find(function (field) { return padded.includes('_' + slugify(field) + '_'); });
    var semantic = fieldPatterns.find(function (entry) { return entry[1].test(name); });
    if (semantic) {
      if (matchingField && slugify(matchingField).includes(semantic[0])) return matchingField;
      var aliases = known.filter(function (field) {
        return fieldPatterns.find(function (entry) { return entry[1].test(slugify(field)); }) === semantic;
      });
      return aliases.length === 1 ? aliases[0] : semantic[0];
    }
    if (matchingField) return matchingField;
    return allowLabel && /^[a-z][a-z0-9_]{0,47}$/.test(name) ? name : '';
  }

  function labelFor(el, known) {
    var refs = (el.getAttribute('aria-labelledby') || '').split(/\s+/);
    var label = refs.map(function (id) { return document.getElementById(id)?.textContent || ''; }).join(' ').trim();
    if (label) return label;
    if (el.labels && el.labels.length) return el.labels[0].textContent;
    var prev = el.previousElementSibling;
    if (prev && (prev.matches('dt,th,label,strong,.label,[data-label]') || /:\s*$/.test(prev.textContent))) return prev.textContent;
    if (prev && el.parentElement.children.length === 2 && prev.matches('span,div,b') &&
        matchName(prev.textContent, known, false)) return prev.textContent;
    if (el.matches('td')) {
      var header = el.closest('table')?.tHead?.rows[0]?.cells[el.cellIndex];
      if (header) return header.textContent;
    }
    return el.getAttribute('aria-label') || '';
  }

  function getSuggestedName(el, xpath) {
    var prior = picks.find(function (p) { return p.stem === cfg.stem && p.xpath === xpath && p.field; });
    if (prior) return prior.field;
    var known = (cfg.schema_fields || []).concat(picks.map(function (p) { return p.field; }))
      .filter(function (n) { return n && /^[A-Za-z_][A-Za-z0-9_.\[\]]{0,99}$/.test(n); })
      .sort(function (a, b) { return b.length - a.length; });
    var name;
    for (var node = el, depth = 0; node && node !== document.body && depth < 3; node = node.parentElement, depth++) {
      // Avoid borrowing a field name from a surrounding card that holds several independent values.
      if (depth && (node.children.length > 1 && !node.matches('td,dd'))) break;
      var attr = node.getAttribute('data-field') || node.getAttribute('itemprop') || node.getAttribute('name');
      if (attr === 'name' && node.closest('h1,h2,h3') && !known.includes('name')) attr = 'title';
      name = matchName(attr, known, true) || matchName(labelFor(node, known).split(':')[0], known, true) ||
        matchName([node.id, node.getAttribute('class'), node.getAttribute('data-testid')].join(' '), known, false);
      if (name) return name;
    }
    var text = (el.textContent || '').trim();
    var inlineLabel = text.match(/^([^:\n]{1,40}):\s*\S/);
    if (inlineLabel && (name = matchName(inlineLabel[1], known, true))) return name;
    var tagName = el.closest('h1,h2,h3,time,img,a');
    if (/^(?:[$€£¥]\s*\d|\d[\d.,\s]*\s*(?:USD|EUR|GBP|[$€£¥])$)/i.test(text)) name = 'price';
    else if (tagName) name = ({H1:'title', H2:'title', H3:'title', TIME:'date', IMG:'image', A:'url'})[tagName.tagName];
    else name = 'text';
    return matchName(name, known, true);
  }

  // ---- popup hiding (auto on load, manual in Hide mode) ----
  function isModalContainer(el) {
    if (!el || el === document.body || el === document.documentElement || el === host) return false;
    var cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
    var id = (el.id || '').toLowerCase();
    var role = el.getAttribute('role') || '';
    var patterns = ['modal', 'popup', 'dialog', 'overlay', 'cookie', 'consent', 'banner', 'gdpr', 'notice', 'privacy'];
    for (var i = 0; i < patterns.length; i++) {
      if (cls.indexOf(patterns[i]) !== -1 || id.indexOf(patterns[i]) !== -1) return true;
    }
    if (role === 'dialog' || role === 'alertdialog') return true;
    var st = window.getComputedStyle(el);
    return (st.position === 'fixed' || st.position === 'absolute') &&
      el.offsetWidth > window.innerWidth * 0.5 && el.offsetHeight > window.innerHeight * 0.3;
  }

  function findModalContainer(el) {
    var current = el, lastModal = null;
    while (current && current !== document.body && current !== document.documentElement) {
      if (isModalContainer(current)) lastModal = current;
      current = current.parentElement;
    }
    return lastModal;
  }

  function isFullscreenOverlay(el) {
    if (!el || el === document.body || el === document.documentElement || el === host) return false;
    var st = window.getComputedStyle(el);
    if (st.position !== 'fixed' && st.position !== 'absolute') return false;
    var r = el.getBoundingClientRect();
    return r.width >= window.innerWidth * 0.8 && r.height >= window.innerHeight * 0.8;
  }

  function hideEl(el) { el.style.setProperty('display', 'none', 'important'); }

  function hideBackdropsFor(modal) {
    var parent = modal && modal.parentElement;
    if (parent && parent !== document.body) {
      for (var i = 0; i < parent.children.length; i++) {
        var child = parent.children[i];
        if (child !== modal && isFullscreenOverlay(child)) hideEl(child);
      }
      if (isFullscreenOverlay(parent)) hideEl(parent);
    }
    var all = document.querySelectorAll('body *');
    for (var j = 0; j < all.length; j++) {
      var o = all[j];
      if (o !== modal && !modal.contains(o) && isFullscreenOverlay(o)) hideEl(o);
    }
  }

  function autoHidePopups() {
    var roots = [];
    (function walk(el) {
      if (!el || el.nodeType !== 1 || el === host) return;
      if (isModalContainer(el)) {
        for (var p = el.parentElement; p && p !== document.body; p = p.parentElement) {
          if (isModalContainer(p)) return;
        }
        roots.push(el);
        return;
      }
      for (var i = 0; i < el.children.length; i++) walk(el.children[i]);
    })(document.body);
    roots.forEach(function (el) { hideBackdropsFor(el); hideEl(el); });
  }

  // ---- toolbar, popover and picks panel (shadow DOM so page CSS can't restyle them) ----
  var TYPES = ['', 'string', 'number', 'integer', 'boolean', 'array', 'object'];
  var picks = [];  // every pick of this source, all pages (GET /selections)
  var host = document.createElement('div');
  host.setAttribute('data-dsb-picker', '');
  host.style.cssText = 'position:fixed;z-index:2147483647;right:16px;bottom:16px;';
  var root = host.attachShadow({ mode: 'open' });
  root.innerHTML =
    `<style>
:host { all: initial; color-scheme: light dark; }
* { box-sizing: border-box; }
.ui { font: 400 14px/20px "DSB Picker UI", var(--ui-font); color: var(--text); }
.box { background: var(--surface); border: 1px solid var(--control-border); border-radius: 12px; box-shadow: 0 2px 4px rgb(12 10 11 / 6%), 0 8px 24px rgb(12 10 11 / 12%); }
.bar { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; padding: 8px; max-width: calc(100vw - 32px); }
.brand-mark { width: 24px; height: 24px; margin: 0 8px; filter: var(--logo-filter); }
button, select, textarea { font: inherit; border: 1px solid var(--control-border); background: var(--surface); color: var(--text); border-radius: 8px; min-height: 32px; padding: 4px 10px; }
button, select { cursor: pointer; font-weight: 500; }
button:hover, select:hover { background: var(--hover); }
button[aria-pressed=true] { background: var(--surface-2); border-color: var(--text); }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-text); }
button.primary:hover { background: var(--primary-hover); }
button.link { border-color: transparent; background: transparent; text-decoration: underline; }
textarea { resize: none; width: 10em; min-width: 0; padding-inline: 8px; }
input[type=checkbox] { accent-color: var(--text); }
.status { color: var(--muted); margin-inline: 4px; }
.status:empty { display: none; }
.panel { position: absolute; right: 0; bottom: calc(100% + 8px); width: min(440px, calc(100vw - 32px)); max-height: 60vh; overflow: auto; padding: 16px; }
.panel h3 { font-size: 16px; font-weight: 550; margin: 8px 0 4px; }
.row { display: grid; grid-template-columns: minmax(0,1fr) auto; gap: 4px 8px; padding: 8px 0; border-top: 1px solid var(--border); }
.row .preview { grid-column: 1/3; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.note { color: var(--warn); background: var(--warn-bg); border-radius: 8px; padding: 8px; margin: 0 0 8px; }
.pop { position: fixed; width: min(300px,calc(100vw - 16px)); max-height: calc(100vh - 16px); overflow-y: auto; padding: 16px; display: grid; gap: 8px; }
.pop .preview { color: var(--muted); max-height: 4.2em; overflow: hidden; overflow-wrap: anywhere; }
.pop label { display: flex; gap: 8px; align-items: center; }
.pop textarea, .pop select[name=field] { width: 100%; }
.actions { display: flex; gap: 8px; justify-content: flex-end; }
[hidden] { display: none !important; }
    </style>` +
    '<div class="ui">' +
    '<div class="panel box" role="region" aria-label="Your picks" hidden></div>' +
    '<div class="pop box" role="dialog" aria-label="Name this pick" hidden>' +
    '<div class="preview"></div>' +
    '<select name="field" aria-label="Field name"></select>' +
    '<textarea class="custom-field" rows="1" placeholder="Custom field name" aria-label="Custom dataset field name" autocomplete="off" autocapitalize="none" spellcheck="false" hidden></textarea>' +
    '<label>Type <select name="type" aria-label="Field type"></select></label>' +
    '<label><input type="checkbox" name="repeated"> A list: every similar item next to it</label>' +
    '<div class="actions"><button type="button" data-act="cancel">Cancel</button><button type="button" data-act="add" class="primary">Add</button></div>' +
    '</div>' +
    '<div class="bar box" role="toolbar" aria-label="Gather element picker">' +
    '<img class="brand-mark" width="24" height="24" alt="Oxylabs">' +
    '<select class="pages" aria-label="Saved page" hidden></select>' +
    '<button type="button" data-mode="select" aria-pressed="true" title="Click values to pick them">Select</button>' +
    '<button type="button" data-mode="hide" aria-pressed="false" title="Click popups or anything in the way to remove it">Hide</button>' +
    '<button type="button" data-mode="interact" aria-pressed="false" title="Use the page normally">Interact</button>' +
    '<textarea rows="1" class="field" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="field (optional)" aria-label="Field name for the next picks"></textarea>' +
    '<button type="button" class="toggle" aria-expanded="false">Picks</button>' +
    '<button type="button" class="stop" title="Stop without using the picks">Stop</button>' +
    '<button type="button" class="done primary">Done</button>' +
    '<span class="status" role="status" aria-live="polite"></span>' +
    '</div></div>';
  // The fixture's <base> points at the captured site. Load picker assets from our loopback server.
  var brandSheet = document.createElement('link');
  brandSheet.rel = 'stylesheet';
  brandSheet.href = location.origin + '/brand/brand.css';
  root.prepend(brandSheet);
  root.querySelector('.brand-mark').src = location.origin + '/brand/oxylabs-mark.svg';
  var statusEl = root.querySelector('.status');
  var fieldInput = root.querySelector('.field');
  var panel = root.querySelector('.panel');
  var toggle = root.querySelector('.toggle');
  var pop = root.querySelector('.pop');
  var fieldChoice = pop.querySelector('[name=field]');
  var customField = pop.querySelector('.custom-field');
  var typeChoice = pop.querySelector('[name=type]');
  var repeated = pop.querySelector('[name=repeated]');
  var pagesEl = root.querySelector('.pages');
  if (cfg.field) fieldInput.value = cfg.field;
  TYPES.forEach(function (t) {
    var o = document.createElement('option');
    o.value = t; o.textContent = t || 'Choose automatically';
    typeChoice.appendChild(o);
  });
  (cfg.pages || []).forEach(function (p) {
    var o = document.createElement('option');
    o.value = p.stem; o.textContent = p.stem.replace('page_', 'Page ') + (p.url ? ' · ' + p.url.replace(/^https?:\/\//, '') : '');
    o.selected = p.stem === cfg.stem;
    pagesEl.appendChild(o);
  });
  pagesEl.hidden = (cfg.pages || []).length < 2;
  pagesEl.addEventListener('change', function () { go(pagesEl.value); });

  function go(stem, focusXpath) {
    var q = '?stem=' + encodeURIComponent(stem);
    if (fieldInput.value.trim()) q += '&field=' + encodeURIComponent(fieldInput.value.trim());
    if (focusXpath) q += '&focus=' + encodeURIComponent(focusXpath);
    afterChanges().then(function () { location.replace(location.origin + '/' + q); })
      .catch(function (err) { pagesEl.value = cfg.stem; updateStatus('Check your picks: ' + err.message); });
  }

  function setMode(next) {
    mode = next;
    document.body.classList.toggle('select-mode', mode === 'select');
    document.body.classList.toggle('hide-mode', mode === 'hide');
    var buttons = root.querySelectorAll('button[data-mode]');
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].setAttribute('aria-pressed', String(buttons[i].getAttribute('data-mode') === mode));
    }
    if (mode === 'select') {
      setTimeout(markOverlaysPassThrough, 50);
      setTimeout(markOverlaysPassThrough, 300);
    } else {
      unmarkOverlays();
    }
  }

  root.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('button[data-mode]');
    if (b) setMode(b.getAttribute('data-mode'));
  });
  toggle.addEventListener('click', function () {
    panel.hidden = !panel.hidden;
    toggle.setAttribute('aria-expanded', String(!panel.hidden));
    if (!panel.hidden) renderPanel();
  });

  function fromToolbar(e) {
    return e.composedPath && e.composedPath().indexOf(host) !== -1;
  }

  // ---- talking to the local server ----
  function request(method, path, body) {
    return fetch(location.origin + path, {
      method: method,
      headers: { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body)
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    });
  }

  // Preserve the order of adds, renames and removals, including a rename committed by clicking Done.
  var lastChange = Promise.resolve();
  var saveError = null;
  var finishing = false;
  function api(method, path, body) {
    var result = lastChange.then(function () { return request(method, path, body); });
    lastChange = result.catch(function (err) { saveError = err; });
    return result;
  }

  function afterChanges() {
    return lastChange.then(function () {
      if (saveError) {
        var err = saveError;
        saveError = null;
        throw err;
      }
    });
  }

  function showFinished(outcome) {
    finishing = true;
    root.querySelector('.ui').inert = false;
    setMode('interact');
    panel.hidden = true;
    closePopover();
    root.querySelectorAll('.bar button,.bar textarea,.bar select').forEach(function (control) { control.hidden = true; });
    updateStatus(outcome === 'done' ? 'Picks saved. You can close this tab.' : 'Stopped. Your picks are saved.');
  }

  function finish(action) {
    if (finishing) return;
    if (pending && action === 'done') {
      updateStatus('Add or cancel this pick first.');
      (customField.hidden ? fieldChoice : customField).focus();
      return;
    }
    finishing = true;
    root.querySelector('.ui').inert = true;
    updateStatus('Finishing…');
    afterChanges().then(function () { return request('POST', '/' + action); })
      .then(function (r) {
        showFinished(r.outcome);
        if (action === 'done' && r.outcome === 'done') {
          // A browser may keep a user-opened tab. Its saved confirmation stays on screen.
          try { window.close(); } catch (_) {}
        }
      })
      .catch(function (err) {
        finishing = false;
        root.querySelector('.ui').inert = false;
        updateStatus('Could not finish: ' + err.message + '. Check your picks and try again.');
      });
  }

  root.querySelector('.done').addEventListener('click', function () { finish('done'); });
  root.querySelector('.stop').addEventListener('click', function () { finish('stop'); });

  function onThisPage() { return picks.filter(function (p) { return p.stem === cfg.stem; }); }

  function updateStatus(text) {
    var here = onThisPage().length;
    statusEl.textContent = text || (here + ' on this page' + (picks.length > here ? ', ' + picks.length + ' in all' : ''));
    toggle.textContent = 'Picks (' + picks.length + ')';
  }

  function flash(el) {
    if (!el) return;
    el.scrollIntoView({ block: 'center', behavior: 'smooth' });
    el.setAttribute('data-dsb-flash', '');
    setTimeout(function () { el.removeAttribute('data-dsb-flash'); }, 1600);
  }

  // ---- the picks panel: every pick, this page first; rename, show, remove ----
  function renderPanel() {
    panel.textContent = '';
    if (!cfg.rendered) {
      var note = document.createElement('p');
      note.className = 'note';
      note.textContent = 'This is the plain copy of the page: parts a browser loads with scripts may be missing. ' +
        'Ask the agent for a rendered copy if a value is not here.';
      panel.appendChild(note);
    }
    if (!picks.length) {
      var empty = document.createElement('p');
      empty.textContent = 'No picks yet. In Select mode, click a value on the page.';
      panel.appendChild(empty);
      return;
    }
    var stems = [cfg.stem].concat((cfg.pages || []).map(function (p) { return p.stem; }).filter(function (s) { return s !== cfg.stem; }));
    stems.forEach(function (stem) {
      var group = picks.filter(function (p) { return p.stem === stem; });
      if (!group.length) return;
      var h = document.createElement('h3');
      h.textContent = (stem === cfg.stem ? 'This page' : stem.replace('page_', 'Page ')) + ' (' + group.length + ')';
      panel.appendChild(h);
      group.forEach(function (p) { panel.appendChild(pickRow(p)); });
    });
  }

  function pickRow(p) {
    var row = document.createElement('div');
    row.className = 'row';
    var name = document.createElement('textarea');
    name.rows = 1;
    name.autocomplete = 'off';
    name.spellcheck = false;
    name.value = p.field || '';
    name.placeholder = 'unnamed (' + (p.suggestedName || 'field') + ')';
    name.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); name.blur(); }
    });
    name.setAttribute('aria-label', 'Field name of this pick');
    name.addEventListener('change', function () {
      api('POST', '/selections/' + p.id, { field: fieldName(name.value) || null }).then(function (r) {
        p.field = r.selection.field;
        updateStatus('Renamed');
      }).catch(function (err) { updateStatus('Not renamed: ' + err.message); });
    });
    var acts = document.createElement('div');
    var show = document.createElement('button');
    show.type = 'button'; show.className = 'link'; show.textContent = 'Show';
    show.addEventListener('click', function () {
      if (p.stem === cfg.stem) flash(getElementByXPath(p.xpath));
      else go(p.stem, p.xpath);
    });
    var del = document.createElement('button');
    del.type = 'button'; del.className = 'link'; del.textContent = 'Remove';
    del.addEventListener('click', function () {
      api('DELETE', '/selections/' + p.id).then(function () {
        picks = picks.filter(function (x) { return x !== p; });
        if (p.stem === cfg.stem && !onThisPage().some(function (x) { return x.xpath === p.xpath; })) {
          var el = getElementByXPath(p.xpath);
          if (el) el.removeAttribute('data-preview-selected');
        }
        renderPanel();
        updateStatus();
      }).catch(function (err) { updateStatus('Not removed: ' + err.message); });
    });
    acts.appendChild(show);
    acts.appendChild(del);
    var preview = document.createElement('div');
    preview.className = 'preview';
    preview.textContent = [p.type, p.repeated ? 'list' : '', (p.textPreview || '').slice(0, 120)].filter(Boolean).join(' · ');
    row.appendChild(name);
    row.appendChild(acts);
    row.appendChild(preview);
    return row;
  }

  // ---- naming a pick: a small form next to the click ----
  var pending = null;  // {el, payload}
  function fieldName(value) { return value.replace(/[\r\n]+/g, ' ').trim(); }
  fieldInput.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') { e.preventDefault(); fieldInput.blur(); }
  });
  function positionPopover() {
    var w = pop.offsetWidth, h = pop.offsetHeight;
    pop.style.left = Math.max(8, Math.min(pending.x + 12, window.innerWidth - w - 8)) + 'px';
    pop.style.top = Math.max(8, Math.min(pending.y + 12, window.innerHeight - h - 8)) + 'px';
  }
  fieldChoice.addEventListener('change', function () {
    customField.hidden = !!fieldChoice.value;
    positionPopover();
    if (!customField.hidden) customField.focus();
  });
  function openPopover(el, payload, x, y) {
    pending = { el: el, payload: payload, x: x, y: y };
    pop.querySelector('.preview').textContent = '<' + payload.tagName + '> ' + (payload.textPreview || '(no text)').slice(0, 160);
    var suggested = fieldName(fieldInput.value) || payload.suggestedName;
    var names = new Set([suggested].concat(cfg.schema_fields || [], picks.map(function (p) { return p.field; })));
    fieldChoice.replaceChildren();
    names.forEach(function (n) { if (n) fieldChoice.add(new Option(n, n)); });
    fieldChoice.add(new Option('Custom field name…', ''));
    customField.value = '';
    customField.hidden = !!fieldChoice.value;
    typeChoice.value = '';
    repeated.checked = false;
    pop.hidden = false;
    positionPopover();
    (customField.hidden ? fieldChoice : customField).focus();
  }
  function closePopover() {
    if (pending) pending.el.removeAttribute('data-dsb-pending');
    pending = null;
    pop.hidden = true;
  }
  pop.addEventListener('click', function (e) {
    if (e.target.getAttribute && e.target.getAttribute('data-act') === 'cancel') closePopover();
  });
  pop.addEventListener('keydown', function (e) { if (e.key === 'Escape') closePopover(); });
  customField.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); addPick(); }
  });
  pop.querySelector('[data-act=add]').addEventListener('click', addPick);
  function addPick() {
    if (!pending) return;
    var el = pending.el;
    var field = fieldChoice.value || fieldName(customField.value);
    var payload = Object.assign({}, pending.payload, {
      field: field || null,
      type: typeChoice.value || null,
      repeated: repeated.checked
    });
    closePopover();
    updateStatus('Saving…');
    api('POST', '/select', payload).then(function (r) {
      picks.push(r.selection);
      el.setAttribute('data-preview-selected', '');
      if (!panel.hidden) renderPanel();
      updateStatus();
    }).catch(function (err) { updateStatus('Not saved: ' + err.message); });
  }

  var lastHideHover = null;
  document.addEventListener('mouseover', function (e) {
    if (mode !== 'hide' || fromToolbar(e)) return;
    if (lastHideHover) lastHideHover.removeAttribute('data-hide-hover');
    lastHideHover = e.target;
    if (e.target && e.target !== document.body && e.target !== document.documentElement) {
      e.target.setAttribute('data-hide-hover', '');
    }
  }, true);
  document.addEventListener('mouseout', function (e) {
    if (mode === 'hide' && e.target && e.target.removeAttribute) e.target.removeAttribute('data-hide-hover');
  }, true);
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && pending) closePopover();
  }, true);

  document.addEventListener('click', function (e) {
    if (finishing || mode === 'interact' || fromToolbar(e)) return;
    e.preventDefault();
    e.stopPropagation();
    var el = e.target;
    while (el && el !== document.body && el.nodeType !== 1) el = el.parentElement;
    if (!el || el === document.body || el === document.documentElement) return;

    if (mode === 'hide') {
      if (lastHideHover) { lastHideHover.removeAttribute('data-hide-hover'); lastHideHover = null; }
      var modal = findModalContainer(el);
      if (modal) { hideBackdropsFor(modal); hideEl(modal); } else { hideEl(el); }
      return;
    }

    var selector = getSelector(el);
    var xpath = getXPath(el);
    if (!selector && !xpath) return;
    if (pending) closePopover();
    el.setAttribute('data-dsb-pending', '');
    var parent = el.parentElement;
    openPopover(el, {
      stem: cfg.stem || null,
      url: cfg.url || null,
      selector: selector || xpath,
      xpath: xpath,
      tagName: el.tagName ? el.tagName.toLowerCase() : '',
      textPreview: (el.textContent || '').trim().slice(0, 300),
      suggestedName: getSuggestedName(el, xpath),
      isRepeatable: parent ? parent.children.length > 1 : false
    }, e.clientX, e.clientY);
  }, true);

  // ---- start ----
  function start() {
    (document.head || document.documentElement).appendChild(style);
    document.body.appendChild(host);
    unlockScroll();
    (cfg.highlight || []).forEach(function (xp) {
      var el = getElementByXPath(xp);
      if (el) el.setAttribute('data-preview-selected', '');
    });
    setMode('select');
    setTimeout(autoHidePopups, 400);
    if (cfg.outcome && cfg.outcome !== 'waiting') {
      showFinished(cfg.outcome);
      return;
    }
    updateStatus('Loading picks…');
    api('GET', '/selections').then(function (all) { if (!finishing) { picks = all; updateStatus(); } })
      .catch(function () { updateStatus('Picks not loaded'); });
    if (cfg.focus) setTimeout(function () { flash(getElementByXPath(cfg.focus)); }, 600);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
  window.addEventListener('load', function () { setTimeout(unlockScroll, 100); setTimeout(autoHidePopups, 200); });
})();
