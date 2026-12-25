import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const app = readFileSync(new URL('../source-dist/app.js', import.meta.url), 'utf8');
const section = (start, end) => app.slice(app.indexOf(start), app.indexOf(end, app.indexOf(start)));
const startup = section('function afterSourceSettles(', 'function addSurfaceManagementMilitaryPattern') +
  section('const enableTerrain =', '// Give imagery') +
  section('const startTerrain =', 'let roadsStarted') + 'startTerrain();';

for (const mode of ['slow', 'ready', 'timeout', 'mobile', 'manual', '2d']) {
  test('satellite startup with ' + mode, () => {
    let listener, timer, transitions = 0;
    const map = {
      on: (_, fn) => { listener = fn; },
      off: () => { listener = null; },
      isSourceLoaded: id => id === 'satellite' && mode === 'ready',
      getTerrain: () => mode === 'manual' ? {} : null,
      setTerrain: () => { transitions++; },
      easeTo() {}
    };
    const window = {
      requestAnimationFrame: fn => fn(),
      setTimeout: fn => { timer = fn; },
      clearTimeout: () => { timer = null; }
    };
    vm.runInNewContext(startup, { map, window, isMobile: mode === 'mobile',
      terrainEnabled: mode !== '2d', DEVICE: {}, syncTwoDHillshade() {} });
    if (!['ready', 'mobile'].includes(mode)) {
      listener({ sourceId: 'roads', isSourceLoaded: true });
      listener({ sourceId: 'satellite', isSourceLoaded: false });
      assert.equal(transitions, 0);
      if (mode === 'timeout') timer();
      else listener({ sourceId: 'satellite', isSourceLoaded: true });
      assert.equal(listener, null);
      assert.equal(timer, null);
    }
    assert.equal(transitions, ['manual', '2d'].includes(mode) ? 0 : 1);
  });
}
