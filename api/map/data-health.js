import { createHmac } from 'node:crypto';
import { DATA_ACCESS_COOKIE, readCookie } from '../../lib/auth.js';
import { verifyDataAccessCookie } from '../../middleware.js';

async function check(url, token, range) {
  try {
    const headers = { Cookie: DATA_ACCESS_COOKIE + '=' + token };
    if (range) headers.Range = range;
    const response = await fetch(url, {
      headers, redirect: 'manual', signal: AbortSignal.timeout(6000)
    });
    const status = response.status;
    const passedEdge = response.headers.get('cache-control')?.includes('private') ?? false;
    await response.body?.cancel();
    return { status, passedEdge };
  } catch {
    return { status: null, passedEdge: null };
  }
}

export default async function handler(req, res) {
  res.setHeader('Cache-Control', 'private, no-store');
  const token = readCookie(req.headers.cookie || '', DATA_ACCESS_COOKIE);
  if (req.method !== 'GET' || req.headers.host !== 'prospectors.americanexplorationmaps.com' ||
      !await verifyDataAccessCookie(token)) {
    return res.status(401).end();
  }
  const discoveryUrl = 'https://tiles.americanexplorationmaps.com/api/states/discover-v2';
  const roadUrl = 'https://data.americanexplorationmaps.com/roads/western-roads-v2.0.pmtiles';
  const secret = process.env.DATA_ACCESS_SECRET;
  const trimmed = secret.trim();
  const trimmedCheck = trimmed === secret ? null : (() => {
    const [payload] = token.split('.');
    const signature = createHmac('sha256', trimmed).update(payload).digest('base64url');
    return check(discoveryUrl, payload + '.' + signature);
  })();
  const [discovery, roads, normalizedDiscovery] = await Promise.all([
    check(discoveryUrl, token), check(roadUrl, token, 'bytes=0-126'), trimmedCheck
  ]);
  return res.status(200).json({ discovery, roads, normalizedDiscovery });
}
