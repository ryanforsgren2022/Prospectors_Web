import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { WESTERN_STATES } from '../lib/dataset-access.js';
import { MIDWEST_STATES } from '../lib/map-access.js';

const app = readFileSync(new URL('../source-dist/app.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../source-dist/index.html', import.meta.url), 'utf8');

class Element {
  children = [];
  events = {};
  attributes = {};
  append(...children) {
    for (const child of children) { child.parent = this; this.children.push(child); }
  }
  appendChild(child) { this.append(child); }
  remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
  addEventListener(name, handler) { this.events[name] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name]; }
  focus() { this.focused = true; }
}
const descendants = element => element.children.flatMap(child => [child, ...descendants(child)]);

function fixture() {
  const panels = Object.fromEntries(['Prospectors', 'Midwest'].map(name => [`layers${name}Panel`, new Element()]));
  const empty = new Element();
  const tabs = ['Prospectors', 'Midwest'].map(name => {
    const tab = new Element(); tab.setAttribute('aria-controls', `layers${name}Panel`); return tab;
  });
  const document = {
    createElement: () => new Element(),
    getElementById: id => panels[id],
    querySelector: () => empty,
    querySelectorAll: selector => selector.includes('[role="tab"]') ? tabs
      : Object.values(panels).flatMap(descendants).filter(node => node.className === 'aem-regional-layers')
  };
  return { panels, empty, tabs, document };
}

test('Prospectors retains each existing toggle once in its own tab', () => {
  const panel = html.match(/id="layersProspectorsPanel"[\s\S]*?<\/section>/)[0];
  const expected = ['historicMines', 'propertyParcels', 'miningWithdrawals', 'notClosedClaims', 'plssTownships', 'plssSections'];
  assert.deepEqual([...panel.matchAll(/<input id="([^"]+)"/g)].map(match => match[1]), expected);
  for (const id of expected) assert.equal([...html.matchAll(new RegExp(`id="${id}"`, 'g'))].length, 1);
  assert.equal([...html.matchAll(/role="tab" /g)].length, 2);
  assert.ok(html.indexOf('id="layersProspectorsPanel"') < html.indexOf('id="layersSharedPanel"'));
});

test('tab clicks and keyboard navigation change only the active panel', () => {
  const fixtureDom = fixture();
  const start = app.indexOf('const layerTabs =');
  const end = app.indexOf('Object.entries(layerToggleHandlers)', start);
  vm.runInNewContext(app.slice(start, end), { document: fixtureDom.document, updateLayerHints() {} });
  fixtureDom.tabs[0].events.click();
  assert.equal(fixtureDom.panels.layersProspectorsPanel.hidden, false);
  assert.equal(fixtureDom.panels.layersMidwestPanel.hidden, true);
  fixtureDom.tabs[0].events.keydown({ key: 'ArrowLeft', preventDefault() {} });
  assert.equal(fixtureDom.panels.layersMidwestPanel.hidden, false);
  assert.equal(fixtureDom.tabs[1].focused, true);
  fixtureDom.tabs[1].events.keydown({ key: 'Home', preventDefault() {} });
  assert.equal(fixtureDom.panels.layersProspectorsPanel.hidden, false);
});

test('published controls for all 23 states stay in their theme and retain toggle state', () => {
  const fixtureDom = fixture();
  const registry = new Map([...WESTERN_STATES, ...MIDWEST_STATES].map(code => [code, { autoLayers: [{ id: 'test', name: code }] }]));
  const hidden = new Set(); let updates = 0;
  const context = vm.createContext({ document: fixtureDom.document, aemVMRegistry: registry,
    aemVMHidden: hidden, WESTERN_PROSPECTOR_STATES: new Set(WESTERN_STATES),
    syncDynamicVMMapLayers() { updates++; } });
  const start = app.indexOf('function updateMidwestLayersEmpty()');
  const end = app.indexOf('\nasync function refreshDynamicVMMapLayers', start);
  vm.runInContext(app.slice(start, end) + '\naemVMRenderControls();', context);
  for (const [name, codes] of [['Prospectors', WESTERN_STATES], ['Midwest', MIDWEST_STATES]]) {
    const labels = descendants(fixtureDom.panels[`layers${name}Panel`]).filter(node => node.className === 'switch-row');
    assert.deepEqual(labels.map(label => label.children[0].textContent), codes.map(code => `${code.toUpperCase()} · ${code}`));
  }
  const checkbox = descendants(fixtureDom.panels.layersProspectorsPanel).find(node => node.type === 'checkbox');
  checkbox.checked = false; checkbox.events.change();
  assert.equal(updates, 1);
  assert.equal(hidden.has(`${WESTERN_STATES[0]}/test`), true);
  vm.runInContext('aemVMRenderControls()', context);
  const refreshed = descendants(fixtureDom.panels.layersProspectorsPanel).find(node => node.type === 'checkbox');
  assert.equal(refreshed.checked, false);
  assert.equal(fixtureDom.empty.hidden, true);
  for (const code of MIDWEST_STATES) registry.delete(code);
  vm.runInContext('aemVMRenderControls()', context);
  assert.equal(fixtureDom.empty.hidden, false);
  assert.equal(fixtureDom.panels.layersMidwestPanel.children.length, 0);
});
