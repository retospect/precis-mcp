const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '../../..');
require(path.join(root, 'src/precis_web/static/pathway-environment.js'));
const template = fs.readFileSync(path.join(root,
  'src/precis_web/templates/refs/pathway_detail.html.j2'), 'utf8');
const source = name => template.match(new RegExp(`  function ${name}\\([^)]*\\) \\{.*?\\n  \\}`, 's'))[0];

// Minimal DOM retains node identity, focus and unfinished input text. The
// mounted production handlers, timers, template serialization and fetches run.
class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.dataset = {}; this.children = []; this.handlers = {};
    this.value = ''; this.disabled = false; this.textContent = '';
    this.classList = {remove() {}};
  }
  appendChild(child) { child.parent = this; this.children.push(child); return child; }
  remove() {
    if (this.querySelectorAll('input').includes(document.activeElement)) document.activeElement = null;
    this.parent.children = this.parent.children.filter(child => child !== this);
  }
  matches(selector) {
    if (selector[0] === '#') return this.id === selector.slice(1);
    const data = selector.match(/^\[data-([\w-]+)(?:="([^"]*)")?\]$/);
    if (data) {
      const key = data[1].replace(/-([a-z])/g, (_, char) => char.toUpperCase());
      return Object.hasOwn(this.dataset, key) && (data[2] === undefined || this.dataset[key] === data[2]);
    }
    return this.tagName === selector;
  }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [child, ...child.querySelectorAll('*')])
      .filter(child => selector === '*' || selector.split(', ').some(part => child.matches(part)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector); }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(key, handler) { (this.handlers[key] ||= []).push(handler); }
  emit(key, target = this) { (this.handlers[key] || []).forEach(handler => handler({target})); }
  focus() { document.activeElement = this; }
  replaceChildren() { this.children.forEach(child => child.remove()); this.children = []; }
}
globalThis.document = {activeElement: null, createElement: tag => new Element(tag)};
const timers = new Map(); let timerId = 0;
globalThis.setTimeout = callback => { timers.set(++timerId, callback); return timerId; };
globalThis.clearTimeout = id => timers.delete(id);
const fire = async () => {
  const callbacks = [...timers.values()]; timers.clear(); callbacks.forEach(callback => callback());
  for (let i = 0; i < 20; i++) await Promise.resolve();
};
const requests = [];
function payload(record) {
  const resolved = JSON.parse(JSON.stringify(record.gases || {}));
  const total = Object.values(resolved).flatMap(table => Object.values(table)).reduce((a, b) => a + b, 0);
  for (const table of Object.values(resolved)) {
    for (const name of Object.keys(table)) table[name] *= record.p_total ? record.p_total / total : 1;
  }
  return {record, resolved_gases: resolved, p_total_value: record.p_total || total,
    gases: Object.entries(resolved).flatMap(([side, table]) => Object.entries(table)
      .map(([name, value]) => ({side, name, value, state: 'stored', text: 'pressure'}))),
    controls: {}, lookup: {status: 'exact'}, profile_available: true, profile_shifts: {}};
}
let respond;
globalThis.fetch = async url => {
  requests.push(new URL(url, 'https://example.test'));
  const query = requests.at(-1);
  if (query.pathname === '/environment') {
    const body = payload(JSON.parse(query.searchParams.get('env')));
    return respond ? respond(body) : {ok: true, json: async () => body};
  }
  return {ok: false, json: async () => ({})};
};
function setup(record, {u = -0.5, implicit = false} = {}) {
  const host = new Element();
  host.dataset = {pathway: '171696', readUrl: '/environment', mapUrl: '/pourbaix'};
  const nodes = {};
  for (const id of ['pw-env-error', 'pw-env-map', 'pw-env-map-note', 'pw-env-scan',
    'pw-env-point', 'pw-env-window-snap', 'pw-env-map-link', 'pw-env-gases',
    'pw-env-profile-note', 'pw-env-availability', 'pw-u-input']) {
    const node = host.appendChild(new Element()); node.id = id; nodes[id] = node;
  }
  const snap = host.appendChild(new Element('button'));
  nodes['pw-u-input'].type = 'number';
  nodes['pw-u-input'].dataset.envAxis = 'U';
  snap.dataset.envSnap = JSON.stringify({T: 400, gases: {inputs: {NO: 2}, inerts: {Ar: 3}}});
  const initial = payload(record);
  const context = vm.createContext({
    URLSearchParams, PWEnvironment, environmentBox: null, currentU: u,
    V: {environment: null, environmentBox: initial, results: {}, stateIds: [], diagram: null},
    _uDefault: {v: -0.5, fallback: implicit}, environmentProfile: initial, filterEnvironment: {},
    selected: null, selectedPath: null, phInput: {value: '7'}, uSlider: {},
    layerSelection: {}, filterState: {}, pwWriteLayers() {}, pwReadLayers: () => ({}),
    PathwayFilters: {write() {}, read: () => ({})},
    window: {location: {search: ''}},
    document: {get activeElement() { return document.activeElement; },
      getElementById: id => id === 'pw-environment-box' ? host : nodes[id]},
    updateUReadout() {}, renderDiagram() {}, syncUrl() {},
  });
  vm.runInContext(source('pwQueryString') + '\n' + source('environmentChanged') + '\n'
    + template.match(/  if \(typeof PWEnvironment !== 'undefined'\) \{.*?\n  \}/s)[0], context);
  const query = () => new URLSearchParams(vm.runInContext('pwQueryString()', context));
  return {host, nodes, snap, context, box: context.environmentBox, query};
}

async function main() {
  if (['copy', 'map', 'copy-optimal'].includes(process.argv[2])) {
    const optimal = process.argv[2] === 'copy-optimal';
    const u = optimal ? -0.65 : -0.5;
    const record = process.argv[3] ? JSON.parse(process.argv[3]) : {T: 300};
    const view = setup(record, {u, implicit: !optimal});
    const query = view.query();
    assert.equal(query.has('u'), false, 'untouched fallback must not become a solve coordinate');
    assert.deepEqual(JSON.parse(query.get('env')), record);
    const mapQuery = new URL(view.nodes['pw-env-map-link'].href, 'https://example.test').searchParams;
    assert.equal(mapQuery.get('display_u'), String(u), 'Pourbaix carries the displayed potential as a hint');
    assert.equal(mapQuery.get('display_ph'), '7');
    assert.equal(mapQuery.has('u'), false);
    assert.equal(mapQuery.has('ph'), false);
    assert.deepEqual(JSON.parse(mapQuery.get('env')), record);
    assert.equal(requests.find(url => url.pathname.endsWith('/map')).searchParams.get('u'), String(u));
    const stateQuery = requests.find(url => url.pathname.endsWith('/states')).searchParams;
    assert.equal(stateQuery.get('display_u'), String(u));
    assert.equal(stateQuery.has('U'), false, 'point verdicts must not change the kinetics footing');
    assert.equal(stateQuery.has('pH'), false);
    view.box.setCoordinate('U', -0.5);
    assert.equal(JSON.parse(view.query().get('env')).electrochemical.U_vs_RHE, -0.5,
      'an explicit choice of the same value is retained');
    console.log((process.argv[2] === 'map' ? mapQuery : query).toString());
  } else if (process.argv[2] === 'snap') {
    const view = setup({T: 300, electrochemical: {U_vs_RHE: -0.2}}, {u: -0.2});
    view.snap.emit('click');
    assert.equal(view.context.currentU, -0.2, 'diagram keeps current U');
    assert.equal(view.query().get('display_u'), '-0.2', 'copied URL keeps current U as a hint after a snap omits U');
    assert.equal(new URL(view.nodes['pw-env-map-link'].href, 'https://example.test').searchParams.get('display_u'), '-0.2');
    await fire();
    for (const endpoint of ['map', 'states']) {
      const query = requests.filter(url => url.pathname.endsWith('/' + endpoint)).at(-1);
      assert.equal(query.searchParams.get(endpoint === 'map' ? 'u' : 'display_u'), '-0.2', endpoint + ' uses current U');
    }
    assert.equal(view.nodes['pw-u-input'].value, '-0.2');
    assert.equal(view.context.currentU, -0.2, 'acknowledgement keeps diagram U');
    // A later explicit snap must become the retained potential too.
    view.snap.dataset.envSnap = JSON.stringify({T: 350, electrochemical: {U_vs_RHE: -0.8}});
    view.snap.emit('click'); await fire();
    view.snap.dataset.envSnap = JSON.stringify({T: 400});
    view.snap.emit('click'); await fire();
    assert.equal(view.query().get('display_u'), '-0.8');
    assert.equal(requests.filter(url => url.pathname.endsWith('/map')).at(-1).searchParams.get('u'), '-0.8');
  } else if (process.argv[2] === 'potential') {
    const view = setup({T: 300}, {implicit: true});
    const input = view.nodes['pw-u-input'];
    input.focus();
    for (const value of ['-', '-0', '-0.', '-0.5']) {
      input.value = value; view.host.emit('input', input);
      assert.equal(input.value, value, 'input handler preserves unfinished text');
      await fire();
      assert.equal(input.value, value, 'acknowledgement preserves unfinished text');
      assert.equal(document.activeElement, input);
    }
    assert.equal(view.context.currentU, -0.5);
    assert.equal(view.box.record().electrochemical.U_vs_RHE, -0.5);
    assert.equal(JSON.parse(view.query().get('env')).electrochemical.U_vs_RHE, -0.5);
    input.value = '-0.50'; view.host.emit('input', input);
    const availability = view.nodes['pw-env-availability'].textContent;
    assert.match(availability, /lookup pending/);
    view.host.emit('change', input);
    assert.equal(input.value, '-0.5', 'change synchronizes the completed input');
    assert.equal(view.nodes['pw-env-availability'].textContent, availability,
      'change must not revive the previous stored-result claim');
    input.value = '-'; view.host.emit('input', input);
    document.activeElement = null; view.host.emit('focusout', input);
    assert.equal(input.value, '-0.5', 'blur restores the last valid potential');
    assert.equal(view.nodes['pw-env-availability'].textContent, availability,
      'blur must not revive the previous stored-result claim');
  } else if (process.argv[2] === 'gas') {
    const view = setup({T: 300, p_total: 10, gases: {inputs: {NO: 1}, inerts: {Ar: 1}}});
    const inputs = () => view.host.querySelectorAll('[data-env-gas]');
    const [slider, number, inertSlider, inert] = inputs();
    number.focus();
    for (const value of ['1', '12']) {
      number.value = value; view.host.emit('input', number); await fire();
      assert.ok(inputs().every(input => !input.disabled), 'typing leaves gas inputs enabled');
      assert.equal(document.activeElement, number);
      assert.equal(number.value, value);
    }
    assert.equal(requests.filter(url => url.pathname === '/environment').length, 0, 'typing is not a commit');
    view.host.emit('change', number);
    assert.ok(inputs().every(input => !input.disabled), 'absolute gas edits retain a valid basis');
    // A second species edit before acknowledgement must retain the first.
    inert.value = '7'; view.host.emit('change', inert);
    assert.deepEqual(view.box.record().gases, {inputs: {NO: 12}, inerts: {Ar: 7}});
    assert.equal(Object.hasOwn(view.box.record(), 'p_total'), false);
    await fire();
    assert.deepEqual(inputs(), [slider, number, inertSlider, inert], 'refresh retains control identity');
    assert.equal(document.activeElement, number, 'refresh retains focus');
    assert.equal(number.value, '12'); assert.equal(slider.value, '12');
    slider.focus();
    for (const value of ['13', '14', '15']) {
      slider.value = value; view.host.emit('input', slider); await fire();
      assert.equal(slider.disabled, false, 'drag remains enabled');
    }
    assert.equal(view.box.record().gases.inputs.NO, 12, 'drag commits on release');
    view.host.emit('change', slider); await fire();
    assert.equal(view.box.record().gases.inputs.NO, 15);
    assert.equal(number.value, '15'); assert.equal(document.activeElement, slider);
    // A response arriving during the next edit must preserve its text/caret.
    let acknowledge;
    respond = body => new Promise(resolve => { acknowledge = () => resolve({ok: true, json: async () => body}); });
    view.box.setCoordinate('T', 350); await fire();
    assert.ok(inputs().every(input => !input.disabled), 'temperature does not invalidate pressures');
    number.focus(); number.value = '15.0'; number.selectionStart = 2; number.selectionEnd = 2;
    view.host.emit('input', number); acknowledge(); await fire();
    assert.equal(document.activeElement, number); assert.equal(number.value, '15.0');
    assert.equal(number.selectionStart, 2); assert.equal(number.selectionEnd, 2);
    respond = null;
    view.box.setCoordinate('p_total', 44);
    assert.ok(inputs().every(input => input.disabled), 'new total invalidates the pressure basis');
    view.box.setCoordinate('U', -0.3);
    assert.ok(inputs().every(input => input.disabled), 'unrelated edits cannot revive a stale basis');
    await fire();
    assert.ok(inputs().every(input => !input.disabled));
    inert.value = '4'; view.host.emit('change', inert);
    assert.deepEqual(view.box.record().gases, {inputs: {NO: 30}, inerts: {Ar: 4}}, 'edit uses acknowledged scaled pressures');
    await fire();
    view.snap.emit('click');
    assert.ok(inputs().every(input => input.disabled), 'composition snap invalidates the basis');
    await fire(); assert.ok(inputs().every(input => !input.disabled));
  } else assert.fail('expected copy, snap, potential or gas');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
