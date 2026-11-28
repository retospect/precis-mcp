// Run directly with node; the Python wrapper also includes this in the suite.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../../..');
require(path.join(root, 'src/precis_web/static/pathway-environment.js'));
const template = fs.readFileSync(path.join(root,
  'src/precis_web/templates/refs/pathway_detail.html.j2'), 'utf8');
function source(name) {
  const match = template.match(new RegExp(`  function ${name}\\([^)]*\\) \\{.*?\\n  \\}`, 's'));
  assert.ok(match, `template contains ${name}`);
  return match[0];
}

const initialBankBlock = template.match(/  if \(typeof PWEnvironment !== 'undefined'\) \{.*?\n  \}/s);
assert.ok(initialBankBlock, 'template contains the initial bank mount');

function controller(record, u, ph) {
  const elements = {};
  const host = {
    dataset: {}, addEventListener() {}, querySelectorAll: () => [],
    querySelector: selector => elements[selector] ||= {
      textContent: '', dataset: {}, addEventListener() {},
    },
  };
  return PWEnvironment.mount(host,
    {record, controls: {}, lookup: {status: 'none'}},
    {u, ph, onChange: () => assert.fail('mount must not change the point')});
}

function navigate(record, visibleU, visiblePh = 7) {
  const before = JSON.stringify(record);
  const box = controller(record, visibleU, visiblePh);
  const context = vm.createContext({
    URLSearchParams, environmentBox: box, currentU: visibleU,
    V: {environment: null, stateIds: [], diagram: null},
    selected: null, selectedPath: null, phInput: {value: String(visiblePh)}, uSlider: null,
    layerSelection: {}, filterState: {}, pwWriteLayers() {}, pwReadLayers: () => ({}),
    PathwayFilters: {write() {}, read: () => ({})},
    window: {location: {search: ''}},
    showLinkNote: text => assert.fail(text),
  });
  vm.runInContext(source('pwQueryString') + '\n' + source('applyUrlSelection'), context);
  const query = vm.runInContext('pwQueryString()', context);
  const params = new URLSearchParams(query);
  const copied = JSON.parse(params.get('env'));
  assert.deepEqual(copied, record, 'copy preserves the environment record');
  assert.equal(params.has('ph'), false, 'copy does not invent pH');
  assert.equal(JSON.stringify(record), before, 'serialization does not mutate the input');
  assert.deepEqual(box.record(), record, 'serialization does not mutate the controller');

  // The next candidate has a different U_opt. Use the template's real entry
  // reader to prove that the carried view wins over that candidate's default.
  context.currentU = -1.0;
  context.V.environment = copied;
  context.window.location.search = query;
  vm.runInContext('applyUrlSelection()', context);
  assert.equal(context.currentU, visibleU, 'candidate navigation keeps visible U');
  const nodes = {};
  const node = id => nodes[id] ||= {
    textContent: '', dataset: {}, classList: {remove() {}}, addEventListener() {},
  };
  const host = {dataset: {}, addEventListener() {}, querySelectorAll: () => [], querySelector: node};
  const initial = {record: copied, controls: {}, lookup: {status: 'none'},
    profile_available: true, profile_shifts: {}};
  context.V.environmentBox = initial;
  Object.assign(context, {
    PWEnvironment, URL, urlSyncLive: false, environmentUDirty: false, environmentPhDirty: false,
    _uDefault: {v: -1}, environmentProfile: initial, filterEnvironment: {},
    document: {getElementById: id => id === 'pw-environment-box' ? host : node(id)},
    updateUReadout() {}, renderDiagram() {}, syncUrl() {},
    history: {replaceState() { assert.fail('initialization must not rewrite history'); }},
  });
  context.window.location.href = 'https://example.test/refs/pathway/171696';
  node('pw-environment-map').href = 'https://example.test/pourbaix/st1?pathway=pw171696&env=' + encodeURIComponent(JSON.stringify(copied));
  vm.runInContext(source('syncUrl') + '\n' + source('environmentChanged') + '\n' + initialBankBlock[0]
    + '\nenvironmentChanged(environmentBox.record(), V.environmentBox, false);', context);
  assert.equal(context.currentU, visibleU, 'full initialization keeps the carried visible U');
  assert.equal(context.phInput.value, String(visiblePh), 'full initialization keeps the display pH hint');
  assert.deepEqual(context.environmentBox.record(), copied, 'mount does not invent a missing U');
  const summaryMap = new URL(node('pw-environment-map').href, context.window.location.href).searchParams;
  assert.deepEqual(JSON.parse(summaryMap.get('env')), copied, 'summary map preserves canonical state');
  if (!copied.electrochemical) {
    assert.equal(summaryMap.get('display_u'), String(visibleU), 'summary map carries U before any interaction');
    assert.equal(summaryMap.get('display_ph'), String(visiblePh), 'summary map carries pH before any interaction');
  }
  return params;
}

for (const u of [-0.4, 0, -0.456789]) {
  const params = navigate({T: 350}, u);
  assert.equal(params.get('display_u'), String(u), 'missing U carries only a display hint');
  assert.equal(params.has('u'), false, 'displayed U must not change the canonical environment');
}
const explicit = navigate({T: 350, electrochemical: {U_vs_RHE: -0.65}}, -0.65);
assert.equal(explicit.has('u'), false, 'explicit environment U needs no competing alias');
navigate({T: 350}, -0.4, 4);

function fallbackCopy(record) {
  const nodes = {};
  const node = id => nodes[id] ||= {
    textContent: '', dataset: {}, classList: {remove() {}}, addEventListener() {},
  };
  const host = {dataset: {}, addEventListener() {}, querySelectorAll: () => [], querySelector: node};
  const initial = {record, controls: {}, lookup: {status: 'none'},
    stored_view: true, profile_available: true, profile_shifts: {}};
  const context = vm.createContext({
    URLSearchParams, PWEnvironment, environmentBox: null, currentU: -0.4,
    V: {environment: null, environmentBox: initial, stateIds: [], diagram: null},
    _uDefault: {v: -1}, environmentProfile: initial, filterEnvironment: {},
    selected: null, selectedPath: null, phInput: {value: '7'}, uSlider: null,
    layerSelection: {}, filterState: {}, pwWriteLayers() {}, pwReadLayers: () => ({}),
    PathwayFilters: {write() {}, read: () => ({})},
    window: {location: {search: '?u=-0.4'}},
    document: {getElementById: id => id === 'pw-environment-box' ? host : node(id)},
    updateUReadout() {}, renderDiagram() {}, syncUrl() {},
    showLinkNote: text => assert.fail(text),
  });
  const savedSetTimeout = globalThis.setTimeout, savedClearTimeout = globalThis.clearTimeout;
  let scheduled = 0;
  globalThis.setTimeout = () => ++scheduled;
  globalThis.clearTimeout = () => {};
  try {
    vm.runInContext(source('pwQueryString') + '\n' + source('applyUrlSelection') + '\n'
      + source('environmentChanged') + '\n' + initialBankBlock[0], context);
    assert.equal(context.environmentBox.initialPending, false, 'carried U does not request a fallback solve');
    assert.equal(scheduled, 0, 'carried U schedules no lookup');
    vm.runInContext('environmentChanged(environmentBox.record(), V.environmentBox, false)', context);
    assert.equal(node('pw-diagram').hidden, false, 'reopening the fallback keeps its stored graph');
    const params = new URLSearchParams(vm.runInContext('pwQueryString()', context));
    assert.equal(params.has('env'), false, 'unchanged fallback copy keeps stored entry mode');
    assert.equal(params.get('u'), '-0.4', 'fallback copy carries visible U even if its controls contain U');
    assert.equal(params.has('ph'), false, 'fallback copy does not invent a pH correction');
    const map = new URL(node('#pw-env-map-link').href, 'https://example.test').searchParams;
    assert.equal(map.has('env'), false, 'map links also retain unprojectable stored entry mode');
    assert.equal(map.get('u'), '-0.4', 'map links retain the explicitly carried U');
    context.window.location.search = '?' + params;
    context.currentU = -1;
    vm.runInContext('applyUrlSelection()', context);
    assert.equal(context.V.environment, null, 'fallback copy remains a stored view');
    assert.equal(context.currentU, -0.4, 'fallback copy overrides the next candidate default');

    context.environmentBox.setCoordinate('T', 400);
    const edited = new URLSearchParams(vm.runInContext('pwQueryString()', context));
    assert.equal(JSON.parse(edited.get('env')).T, 400, 'explicit control edit writes an environment');
    assert.equal(scheduled, 1, 'explicit control edit requests lookup');
  } finally {
    globalThis.setTimeout = savedSetTimeout;
    globalThis.clearTimeout = savedClearTimeout;
  }
}
fallbackCopy({T: 350});
fallbackCopy({T: 350, electrochemical: {U_vs_RHE: -0.65}});

// Exercise the real default selection and mount together: the server sends
// the bounded summary/snap optimum, but the stored run still carries -5 V.
function optimalInitial(blocked, search, expected) {
  const nodes = {};
  const node = id => nodes[id] ||= {
    textContent: '', dataset: {}, classList: {remove() {}}, addEventListener() {},
  };
  const host = {dataset: {}, addEventListener() {}, querySelectorAll: () => [], querySelector: node};
  const initial = {record: {T: 300, electrochemical: {U_vs_RHE: -5}},
    controls: {}, lookup: {status: 'none'}, profile_available: true, profile_shifts: {}};
  const context = vm.createContext({
    URLSearchParams, PWEnvironment, environmentBox: null,
    V: {environment: null, environmentBox: initial, stateIds: [], diagram: null,
      results: {U_opt: -1, blocked_by: blocked ? ['untrusted barrier'] : []}},
    environmentProfile: initial, filterEnvironment: {},
    selected: null, selectedPath: null, phInput: {value: '7'}, uSlider: {},
    layerSelection: {}, filterState: {}, pwWriteLayers() {}, pwReadLayers: () => ({}),
    PathwayFilters: {write() {}, read: () => ({})},
    window: {location: {search}},
    document: {getElementById: id => id === 'pw-environment-box' ? host : node(id)},
    updateUReadout() {}, renderDiagram() {}, syncUrl() {},
    showLinkNote: text => assert.fail(text),
  });
  const defaults = template.match(/  const PW_U_FALLBACK = .*?let uNote = _uDefault.note;/s);
  assert.ok(defaults, 'template contains the actual bounded/fallback default selection');
  const savedSetTimeout = globalThis.setTimeout, savedClearTimeout = globalThis.clearTimeout;
  let scheduled = 0;
  globalThis.setTimeout = () => ++scheduled;
  globalThis.clearTimeout = () => {};
  try {
    vm.runInContext(defaults[0] + '\n' + source('pwQueryString') + '\n'
      + source('applyUrlSelection') + '\n' + source('environmentChanged')
      + '\napplyUrlSelection();\n' + initialBankBlock[0], context);
    assert.equal(vm.runInContext('currentU', context), expected, 'mount keeps the selected default or carried U');
    assert.equal(context.environmentBox.record().electrochemical.U_vs_RHE, expected, 'copy and controls share initial U');
    assert.equal(context.uSlider.min, '-1.5', 'raw optimum must not widen the slider');
    assert.equal(context.uSlider.max, '0.5');
    assert.equal(context.uSlider.value, String(expected));
    assert.equal(node('pw-u-input').value, String(expected));
    assert.equal(scheduled, 1, 'changed initial footing refreshes stored availability');
    const query = new URLSearchParams(vm.runInContext('pwQueryString()', context));
    assert.equal(JSON.parse(query.get('env')).electrochemical.U_vs_RHE, expected);
    assert.equal(initial.record.electrochemical.U_vs_RHE, -5, 'stored solve stays unchanged');
    // Reopen on a candidate with a different default, then mount its bank.
    const copied = JSON.parse(query.get('env'));
    context.V.environment = copied;
    context.V.environmentBox = {...initial, record: copied};
    context.window.location.search = '?' + query;
    vm.runInContext('currentU = -0.2; applyUrlSelection();\n' + initialBankBlock[0]
      + '\nenvironmentChanged(environmentBox.record(), V.environmentBox, false);', context);
    assert.equal(vm.runInContext('currentU', context), expected, 'candidate navigation keeps initial U');
  } finally {
    globalThis.setTimeout = savedSetTimeout;
    globalThis.clearTimeout = savedClearTimeout;
  }
}
optimalInitial(false, '', -1);
optimalInitial(true, '', -0.5);
optimalInitial(false, '?u=-0.4', -0.4);
optimalInitial(true, '?u=-0.4', -0.4);
console.log('pathway environment navigation: 11 cases passed');
