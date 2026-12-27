import { next, rewrite } from '@vercel/functions';
import { hasMapAccess, mapForPath } from './lib/map-access.js';

function redirect(location, status = 302) {
  return new Response(null, {
    status,
    headers: {
      Location: location
    }
  });
}

const BETA_PATH =
  '/beta-404b87eaa6a7b90cc88f57111d565a25';

const ACCESS_COOKIE =
  '__Secure-prospectors_access';
const DATA_ACCESS_COOKIE = '__Secure-aem_data_access';

function getCookie(request, name) {
  const header = request.headers.get('cookie') || '';

  for (const pair of header.split(';')) {
    const separator = pair.indexOf('=');

    if (separator === -1) continue;

    const key = pair.slice(0, separator).trim();
    const value = pair.slice(separator + 1).trim();

    if (key === name) {
      return value;
    }
  }

  return '';
}

function base64UrlToBytes(value) {
  const normalized = value
    .replace(/-/g, '+')
    .replace(/_/g, '/');

  const padding =
    '='.repeat((4 - normalized.length % 4) % 4);

  const binary = atob(normalized + padding);

  return Uint8Array.from(
    binary,
    character => character.charCodeAt(0)
  );
}

function decodePayload(value) {
  const bytes = base64UrlToBytes(value);
  const text = new TextDecoder().decode(bytes);

  return JSON.parse(text);
}

async function verifiedPayload(value, secret) {
  try {
    if (!secret || !value) return null;
    const pieces = value.split('.');
    if (pieces.length !== 2) return null;
    const [payload, signature] = pieces;
    const key = await crypto.subtle.importKey(
      'raw', new TextEncoder().encode(secret),
      { name: 'HMAC', hash: 'SHA-256' }, false, ['verify']
    );
    const valid = await crypto.subtle.verify(
      'HMAC', key, base64UrlToBytes(signature), new TextEncoder().encode(payload)
    );
    if (!valid) return null;
    const data = decodePayload(payload);
    if (!data.userId || !Number.isFinite(data.expires) ||
        data.expires <= Math.floor(Date.now() / 1000)) return null;
    return data;
  } catch {
    return null;
  }
}

export async function verifyAccessCookie(value, expectedMap) {
  const data = await verifiedPayload(value, process.env.ACCESS_COOKIE_SECRET);
  return Boolean(data && data.map === expectedMap);
}

export async function verifyDataAccessCookie(value) {
  const data = await verifiedPayload(value, process.env.DATA_ACCESS_SECRET);
  return Array.isArray(data?.maps);
}

function isProspectorsHost(hostname) {
  return (
    hostname === 'prospectors.americanexplorationmaps.com' ||
    hostname.endsWith('.vercel.app')
  );
}

function loginRedirect(request, returnPath) {
  const returnUrl = new URL(
    returnPath,
    'https://prospectors.americanexplorationmaps.com'
  );

  const hubUrl = new URL(
    'https://americanexplorationmaps.com/'
  );

  hubUrl.searchParams.set(
    'return',
    returnUrl.toString()
  );

  return redirect(hubUrl.toString(), 302);
}

export default async function middleware(request) {
  const url = new URL(request.url);
  const pathname = url.pathname;
  const hostname =
    (request.headers.get('host') || '')
      .split(':')[0]
      .toLowerCase();

  /*
   * Do not interfere with authentication endpoints,
   * the login page, or unrelated site files.
   */
  if (
    pathname.startsWith('/api/auth/') ||
    pathname === '/favicon.ico'
  ) {
    return next();
  }

  const prospectorsHost =
    isProspectorsHost(hostname);

  const cleanProspectorsRoot =
    prospectorsHost &&
    pathname === '/';

  const midwestRequest =
    prospectorsHost &&
    (pathname === '/midwest' || pathname.startsWith('/midwest/'));

  const protectedDataRequest =
    prospectorsHost && pathname.startsWith('/api/map/');

  const betaRequest =
    pathname === BETA_PATH ||
    pathname.startsWith(BETA_PATH + '/');

  if (midwestRequest && pathname === '/midwest') {
    return redirect('/midwest/' + url.search);
  }
  const mapPath = midwestRequest ? pathname.slice('/midwest'.length) : pathname;
  const mapPage = cleanProspectorsRoot || (midwestRequest && mapPath === '/');
  const cleanMapAsset =
    prospectorsHost &&
    (
      mapPath.startsWith('/data/') ||
      mapPath.startsWith('/vendor/') ||
      mapPath.startsWith('/images/') ||
      /^\/map\.[a-f0-9]+\.js$/.test(mapPath) ||
      /^\/map\.[a-f0-9]+\.css$/.test(mapPath) ||
      /^\/styles\.[a-f0-9]+\.css$/.test(mapPath)
    );

  if (
    !mapPage &&
    !midwestRequest &&
    !protectedDataRequest &&
    !betaRequest &&
    !cleanMapAsset
  ) {
    return next();
  }

  if (midwestRequest && !mapPage && !cleanMapAsset) {
    return new Response('Not found', { status: 404 });
  }

  const [access, data] = await Promise.all([
    verifiedPayload(getCookie(request, ACCESS_COOKIE), process.env.ACCESS_COOKIE_SECRET),
    verifiedPayload(getCookie(request, DATA_ACCESS_COOKIE), process.env.DATA_ACCESS_SECRET)
  ]);
  const expectedMap = protectedDataRequest ? access?.map : mapForPath(pathname);
  const authorized = hasMapAccess(access, data, expectedMap);

  if (protectedDataRequest) {
    if (!authorized) return new Response('Sign-in required', { status: 401 });
    return next();
  }

  if (mapPage && !authorized) {
    const authUrl = new URL('/api/auth/authorize', request.url);
    authUrl.searchParams.set('return', pathname + url.search);
    return redirect(authUrl.toString());
  }

  if (!authorized) {
    if (midwestRequest) return new Response('Sign-in required', { status: 401 });
    return loginRedirect(request, pathname + url.search);
  }

  if (mapPage || cleanMapAsset) {
    const destination = new URL(BETA_PATH + mapPath, request.url);
    destination.search = url.search;
    return rewrite(destination.toString());
  }

  return next();
}

export const config = {
  matcher: [
    '/',
    '/midwest',
    '/midwest/:path*',
    '/api/map/:path*',
    '/data/:path*',
    '/vendor/:path*',
    '/images/:path*',
    '/map.:path*.js',
    '/map.:path*.css',
    '/styles.:path*.css',
    '/beta-404b87eaa6a7b90cc88f57111d565a25/:path*'
  ]
};
