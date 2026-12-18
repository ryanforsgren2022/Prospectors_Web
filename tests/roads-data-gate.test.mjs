import test from 'node:test';
import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import worker from '../cloudflare/prospectors-data-gate/src/index.js';

const secret = 'worker-test-secret';
function cookie(maps) {
  const payload = Buffer.from(JSON.stringify({ userId: 'user', maps, expires: Date.now() / 1000 + 60 })).toString('base64url');
  const signature = createHmac('sha256', secret).update(payload).digest('base64url');
  return `__Secure-aem_data_access=${payload}.${signature}`;
}

test('shared road archives require sign-in and Prospectors access', async () => {
  const western = new Request('https://data.americanexplorationmaps.com/roads/western-roads-v2.0.pmtiles');
  const midwest = new Request('https://data.americanexplorationmaps.com/roads/midwest-roads-v1.0.pmtiles');
  const secretEnv = { DATA_ACCESS_SECRET: secret };
  assert.equal((await worker.fetch(western, secretEnv)).status, 401);
  assert.equal((await worker.fetch(midwest, secretEnv)).status, 401);
  assert.equal((await worker.fetch(new Request(western, { headers: { Cookie: cookie([]) } }), secretEnv)).status, 403);
  assert.equal((await worker.fetch(new Request(midwest, { headers: { Cookie: cookie([]) } }), secretEnv)).status, 403);

  const originalFetch = globalThis.fetch;
  let forwardedRange = null;
  globalThis.fetch = async request => {
    forwardedRange = request.headers.get('Range');
    return new Response(new Uint8Array([1, 2, 3]), { status: 206 });
  };
  try {
    assert.equal((await worker.fetch(new Request(western, { headers: { Cookie: cookie(['prospectors']), Range: 'bytes=0-99' } }), secretEnv)).status, 206);
    assert.equal(forwardedRange, 'bytes=0-99');
    assert.equal((await worker.fetch(new Request(midwest, { headers: { Cookie: cookie(['prospectors']) } }), secretEnv)).status, 206);
    assert.equal((await worker.fetch(new Request('https://data.americanexplorationmaps.com/roads/other.pmtiles', { headers: { Cookie: cookie(['prospectors']) } }), secretEnv)).status, 403);
  } finally {
    globalThis.fetch = originalFetch;
  }
});
