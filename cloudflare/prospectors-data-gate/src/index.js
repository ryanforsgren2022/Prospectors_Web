const COOKIE = '__Secure-aem_data_access';
const WESTERN = new Set(['az', 'ca', 'co', 'id', 'mt', 'nm', 'nv', 'or', 'ut', 'wa', 'wy']);
const MIDWEST = new Set(['il', 'in', 'ia', 'ks', 'mi', 'mn', 'mo', 'ne', 'nd', 'oh', 'sd', 'wi']);
const ORIGINS = new Set([
  'https://prospectors.americanexplorationmaps.com',
  'https://americanexplorationmaps.com',
  'capacitor://localhost',
  'http://localhost',
  'https://localhost'
]);

function cookieValue(header) {
  for (const part of (header || '').split(';')) {
    const equal = part.indexOf('=');
    if (equal >= 0 && part.slice(0, equal).trim() === COOKIE) return part.slice(equal + 1).trim();
  }
  return '';
}

function bytes(value) {
  const base64 = value.replace(/-/g, '+').replace(/_/g, '/');
  return Uint8Array.from(atob(base64.padEnd(Math.ceil(base64.length / 4) * 4, '=')), c => c.charCodeAt(0));
}

async function payload(token, secret) {
  try {
    if (!token || !secret) return null;
    const pieces = token.split('.');
    if (pieces.length !== 2) return null;
    const [encoded, signature] = pieces;
    const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['verify']);
    if (!await crypto.subtle.verify('HMAC', key, bytes(signature), new TextEncoder().encode(encoded))) return null;
    const data = JSON.parse(new TextDecoder().decode(bytes(encoded)));
    if (!data.userId || !Array.isArray(data.maps) || !Number.isFinite(data.expires) || data.expires <= Date.now() / 1000) return null;
    return data;
  } catch {
    return null;
  }
}

function requiredMap(host, path, searchParams) {
  const parts = path.split('/').filter(Boolean);
  if (host === 'tiles.americanexplorationmaps.com') {
    const queryState = searchParams.get('state')?.toLowerCase();
    if (MIDWEST.has(queryState)) return 'prospectors-midwest';
    if (queryState && !WESTERN.has(queryState)) return 'deny';
    if (parts[0] === 'api' && parts[1] === 'vm-data' && parts.length >= 4) {
      const state = parts[2];
      const group = parts[3].replace(/\.pmtiles$/, '');
      if (group === 'roads' || group === 'boundary') return null;
      if (WESTERN.has(state)) return 'prospectors';
      if (MIDWEST.has(state)) return 'prospectors-midwest';
      return 'deny';
    }
    if (WESTERN.has(parts[0]) && parts[1] === 'parcels') return 'prospectors';
    if (MIDWEST.has(parts[0]) && parts[1] === 'parcels') return 'prospectors-midwest';
    return null;
  }
  if (host !== 'data.americanexplorationmaps.com') return 'deny';
  if (parts[0] === 'roads') {
    if (parts.length !== 2) return 'deny';
    if (parts[1] === 'western-roads-v2.0.pmtiles') return 'prospectors';
    // Midwest roads live in shared AEM data. Sign-in and Prospectors access
    // remain required, while the separate Midwest data packs stay regional.
    if (parts[1] === 'midwest-roads-v1.0.pmtiles') return 'prospectors';
    return 'deny';
  }
  if (parts[0] === 'shared') {
    return parts[1] === 'roads' || parts[1] === 'state-boundaries' ? null : 'deny';
  }
  if (parts[0] !== 'prospectors') return 'deny';
  const state = parts[1];
  const file = parts.slice(2).join('/');
  if (state === 'western-roads-z4-filtered-20261030.pmtiles' || /^western-.*roads.*\.pmtiles$/.test(state)) return 'deny';
  if (WESTERN.has(state)) return /(?:^|\/)roads(?:\.pmtiles|\/)/.test(file) ? null : 'prospectors';
  if (MIDWEST.has(state)) return /(?:^|\/)roads(?:\.pmtiles|\/)/.test(file) ? null : 'prospectors-midwest';
  return 'deny';
}

function cors(origin) {
  return ORIGINS.has(origin) ? {
    'Access-Control-Allow-Origin': origin,
    'Access-Control-Allow-Credentials': 'true',
    'Access-Control-Allow-Methods': 'GET, HEAD, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, Range, If-None-Match, If-Modified-Since',
    'Access-Control-Expose-Headers': 'Content-Range, Content-Length, Accept-Ranges, ETag',
    'Vary': 'Origin'
  } : {};
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origin = request.headers.get('Origin');
    if (request.method === 'OPTIONS') return new Response(null, { status: ORIGINS.has(origin) ? 204 : 403, headers: cors(origin) });
    if (origin && !ORIGINS.has(origin)) return new Response('Origin denied', { status: 403, headers: { 'Cache-Control': 'no-store' } });
    if (!['GET', 'HEAD'].includes(request.method) && !(url.hostname === 'tiles.americanexplorationmaps.com' && request.method === 'POST')) return new Response(null, { status: 405 });
    const data = await payload(cookieValue(request.headers.get('Cookie')), env.DATA_ACCESS_SECRET);
    if (!data) return new Response('Sign-in required', { status: 401, headers: { ...cors(origin), 'Cache-Control': 'no-store' } });
    const permission = requiredMap(url.hostname, url.pathname, url.searchParams);
    if (permission === 'deny' || permission && !data.maps.includes(permission)) {
      return new Response('Dataset access denied', { status: 403, headers: { ...cors(origin), 'Cache-Control': 'no-store' } });
    }
    const upstream = await fetch(request);
    const headers = new Headers(upstream.headers);
    for (const [key, value] of Object.entries(cors(origin))) headers.set(key, value);
    headers.set('Cache-Control', 'private, no-store');
    return new Response(upstream.body, { status: upstream.status, statusText: upstream.statusText, headers });
  }
};
