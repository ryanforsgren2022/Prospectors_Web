import { createHmac } from 'node:crypto';
import { neon } from '@neondatabase/serverless';
import { MIDWEST_MAP, WESTERN_MAP, mapForPath } from '../../lib/map-access.js';

import {
  SESSION_COOKIE,
  readCookie,
  hashToken,
  createAccessPayload,
  accessCookie,
  clearAccessCookie,
  clearDataAccessCookie,
  createDataAccessPayload,
  dataAccessCookie,
  clearSessionCookie,
} from '../../lib/auth.js';

function safeReturnPath(value) {
  if (
    typeof value !== 'string' ||
    !value.startsWith('/') ||
    value.startsWith('//')
  ) {
    return '/';
  }

  return value;
}

function encode(value) {
  return Buffer
    .from(JSON.stringify(value))
    .toString('base64url');
}

function sign(payload, secret) {
  return createHmac('sha256', secret)
    .update(payload)
    .digest('base64url');
}

function redirect(res, location, cookies = []) {
  res.statusCode = 302;
  res.setHeader('Location', location);
  res.setHeader('Cache-Control', 'no-store');

  if (cookies.length) {
    res.setHeader('Set-Cookie', cookies);
  }

  res.end();
}

function hubLoginUrl(returnPath) {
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

  return hubUrl.toString();
}

export default async function handler(req, res) {
  if (req.method !== 'GET') {
    res.statusCode = 405;
    res.setHeader('Allow', 'GET');
    res.end('Method Not Allowed');
    return;
  }

  const returnPath =
    safeReturnPath(req.query?.return || '/');
  const requestedMap = mapForPath(returnPath);

  const sessionToken =
    readCookie(
      req.headers.cookie || '',
      SESSION_COOKIE
    );

  if (!sessionToken) {
    redirect(
      res,
      hubLoginUrl(returnPath),
      [clearAccessCookie(), clearDataAccessCookie()]
    );
    return;
  }

  const databaseUrl =
    process.env.DATABASE_URL ||
    process.env.POSTGRES_URL;

  const accessSecret =
    process.env.ACCESS_COOKIE_SECRET;
  const dataSecret = process.env.DATA_ACCESS_SECRET;

  if (!databaseUrl || !accessSecret || !dataSecret) {
    res.statusCode = 500;
    res.end('Authentication configuration unavailable');
    return;
  }

  try {
    const sql = neon(databaseUrl);
    const tokenHash = hashToken(sessionToken);

    const rows = await sql`
      SELECT
        s.user_id,
        s.expires_at,
        s.revoked_at,
        u.status AS user_status
      FROM sessions s
      JOIN users u
        ON u.id = s.user_id
      WHERE s.token_hash = ${tokenHash}
      LIMIT 1
    `;

    const row = rows[0];
    const now = new Date();

    const validSession =
      row &&
      !row.revoked_at &&
      new Date(row.expires_at) > now &&
      row.user_status === 'active';

    if (!validSession) {
      redirect(
        res,
        hubLoginUrl(returnPath),
        [
          clearSessionCookie(),
          clearAccessCookie(),
          clearDataAccessCookie()
        ]
      );
      return;
    }

    const activeRows = await sql`
      SELECT map_slug, expires_at FROM map_entitlements
      WHERE user_id = ${row.user_id}
        AND status = 'active'
        AND starts_at <= NOW()
        AND (expires_at IS NULL OR expires_at > NOW())
    `;
    const midwest = activeRows.find(item => item.map_slug === MIDWEST_MAP);

    if (requestedMap === MIDWEST_MAP && !midwest) {
      res.statusCode = 403;
      res.setHeader(
        'Set-Cookie',
        [clearAccessCookie(), clearDataAccessCookie()]
      );
      res.end('Access to this map is not active.');
      return;
    }

    const access = createAccessPayload(row.user_id, requestedMap);
    const maps = activeRows.map(item => item.map_slug);
    maps.push(WESTERN_MAP);
    const data = createDataAccessPayload(row.user_id, maps);
    if (midwest?.expires_at) {
      const expires = Math.floor(new Date(midwest.expires_at).getTime() / 1000);
      data.expires = Math.min(data.expires, expires);
      access.expires = Math.min(access.expires, expires);
    }
    const accessPayload = encode(access);

    const accessToken =
      accessPayload +
      '.' +
      sign(accessPayload, accessSecret);

    const dataPayload = encode(data);
    const dataToken = dataPayload + '.' + sign(dataPayload, dataSecret);

    await sql`
      UPDATE sessions
      SET last_seen_at = NOW()
      WHERE token_hash = ${tokenHash}
    `;

    redirect(
      res,
      returnPath,
      [accessCookie(accessToken), dataAccessCookie(dataToken)]
    );

  } catch (error) {
    console.error('Authorize error:', error);
    res.statusCode = 500;
    res.end('Unable to authorize map access');
  }
}
