import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const app = await readFile(new URL('../source-dist/app.js', import.meta.url), 'utf8');

test('Midwest uses the shared road renderer for exactly the twelve supported states', () => {
  const states = app.match(/const MIDWEST_ROAD_STATES = \[([^\]]+)\]/)?.[1]
    ?.match(/'[^']+'/g)?.map(value => value.slice(1, -1));
  assert.deepEqual(states, [
    'illinois', 'indiana', 'iowa', 'kansas', 'michigan', 'minnesota',
    'missouri', 'nebraska', 'north-dakota', 'ohio', 'south-dakota', 'wisconsin'
  ]);

  const helper = app.match(/function regionalRoadStyles\([^)]*\) \{([\s\S]*?)\n\}/)?.[1] ?? '';
  assert.match(helper, /westernRoadStyles\(\)/);
  assert.match(helper, /source: sourceId/);
  assert.match(helper, /stateFilter/);
  assert.match(app, /session\.maps\?\.includes\('prospectors'\)/);
});
