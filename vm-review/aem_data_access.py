"""Shared account gate for Prospectors data routes."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import time

from fastapi import Request
from fastapi.responses import Response

COOKIE = '__Secure-aem_data_access'
WESTERN = frozenset(('az', 'ca', 'co', 'id', 'mt', 'nm', 'nv', 'or', 'ut', 'wa', 'wy'))
MIDWEST = frozenset(('il', 'in', 'ia', 'ks', 'mi', 'mn', 'mo', 'ne', 'nd', 'oh', 'sd', 'wi'))
SHARED = frozenset(('roads', 'boundary'))


def token_payload(token, secret):
    if not token or not secret:
        return None
    try:
        encoded, signature = token.split('.')
        expected = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).digest()
        actual = base64.urlsafe_b64decode(signature + '=' * (-len(signature) % 4))
        if not hmac.compare_digest(expected, actual):
            return None
        data = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
        if (not isinstance(data, dict) or not data.get('userId') or
                not isinstance(data.get('maps'), list) or
                not isinstance(data.get('expires'), (int, float)) or
                data['expires'] <= time.time()):
            return None
        return data
    except (ValueError, UnicodeError, TypeError, binascii.Error, json.JSONDecodeError):
        return None


def service_cookie():
    """Short-lived credential for VM requests to protected R2 archives."""
    secret = os.environ.get('DATA_ACCESS_SECRET')
    if not secret:
        raise RuntimeError('DATA_ACCESS_SECRET is missing')
    data = json.dumps({'userId': 'aem-live-mvt', 'maps': ['prospectors'],
                       'expires': int(time.time()) + 120}, separators=(',', ':')).encode()
    encoded = base64.urlsafe_b64encode(data).rstrip(b'=')
    signature = base64.urlsafe_b64encode(hmac.new(secret.encode(), encoded, hashlib.sha256).digest()).rstrip(b'=')
    return COOKIE + '=' + encoded.decode() + '.' + signature.decode()


def required_map(path):
    parts = path.strip('/').split('/')
    if len(parts) >= 4 and parts[:2] == ['api', 'vm-data']:
        state, group = parts[2:4]
    elif len(parts) >= 2 and parts[0] in WESTERN | MIDWEST:
        state, group = parts[:2]
    else:
        return None
    if state not in WESTERN | MIDWEST or group in SHARED:
        return None
    return 'prospectors' if state in WESTERN else 'prospectors-midwest'


def install_data_access(app):
    @app.middleware('http')
    async def gate_data(request: Request, call_next):
        if os.environ.get('AEM_DATA_GATE_ENFORCED') != '1':
            return await call_next(request)
        if request.method == 'OPTIONS' or request.url.path in ('/health', '/healthz'):
            return await call_next(request)
        data = token_payload(request.cookies.get(COOKIE), os.environ.get('DATA_ACCESS_SECRET'))
        if not data:
            return Response('Sign-in required', status_code=401, headers={'Cache-Control': 'no-store'})
        permission = required_map(request.url.path)
        query_state = request.query_params.get('state', '').lower()
        if query_state in MIDWEST:
            permission = 'prospectors-midwest'
        elif query_state and query_state not in WESTERN:
            return Response('Dataset access denied', status_code=403, headers={'Cache-Control': 'no-store'})
        if permission and permission not in data['maps']:
            return Response('Dataset access denied', status_code=403, headers={'Cache-Control': 'no-store'})
        response = await call_next(request)
        response.headers['Cache-Control'] = 'private, no-store'
        return response
