#!/usr/bin/env python3
"""Deterministic Midwest parcel acquisition/build queue. No AI services are used."""
import argparse
import collections
import re
import unicodedata
import datetime as dt
import fcntl
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile

UUID = '659a5ffc-7124-4da1-b7ab-873c8e97c14c'
MOUNT = Path('/media/ryan') / UUID
ACQUISITION = MOUNT / 'AEM/local/state/acquisition'
WORK = ACQUISITION / 'parcel-worker'
LOCAL = Path(__file__).resolve().parent
STATES = ('ia', 'il', 'in', 'ks', 'mi', 'mn', 'mo', 'nd', 'ne', 'oh', 'sd', 'wi')
RESERVE = 25_000_000_000
PAGE_SIZE = 500
# This is the on-disk verification/cache contract. Keep it stable so v3 completed
# archives remain verified and unchanged. Indiana's revised source config separately
# invalidates only its old normalization generation.
VERSION = '3-sequential-verified-cleanup'
RELEASE = '3.1-county-conflict-precision'


class Paused(RuntimeError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def storage(free=True):
    if not MOUNT.is_mount() or not os.access(MOUNT, os.W_OK):
        raise Paused('Processing SSD is not mounted writable; no work performed')
    if ACQUISITION.stat().st_dev != MOUNT.stat().st_dev:
        raise Paused('Acquisition path is not on the processing SSD')
    if free and shutil.disk_usage(MOUNT).free < RESERVE:
        raise Paused('Second SSD below 25 GB free; acquisition/build paused')


def guard(free=True):
    storage(free=free)
    if (WORK / 'pause').exists():
        raise Paused('Paused by parcel-worker/pause')
    if (LOCAL / 'state/offline').exists():
        raise Paused('AEM local offline mode is enabled')


def write_json(path, value):
    storage(free=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    with part.open('w') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    part.replace(path)
    fd=os.open(str(path.parent),os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def digest(path, free=True):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(4 * 1024**2):
            guard(free=free)
            h.update(block)
    return h.hexdigest()


def state_status(state, phase, **details):
    phase, details = reviewed_status(state, phase, details)
    write_json(WORK / 'status' / f'{state}.json',
               dict(state=state, phase=phase, updated=now(), **details))
    print(now(), state, phase, json.dumps(details), flush=True)


def reviewed_status(state, phase, details):
    """Display a human decision only while it matches the current verified archive."""
    if phase != 'ready-for-review':
        return phase, details
    root = WORK / 'builds' / state
    review_path = root / 'review.json'
    manifest_path = root / f'{state}-parcels.manifest.json'
    if review_path.is_file() and manifest_path.is_file():
        review = json.loads(review_path.read_text())
        manifest = json.loads(manifest_path.read_text())
        if (review.get('decision') == 'pass' and review.get('archive_sha256') == manifest.get('sha256')
                and review.get('generation') == manifest.get('generation')):
            phase = 'passed-with-documented-gaps' if review.get('accepted_missing_parcels', 0) else 'passed-partial-coverage'
            details = dict(details, review=review)
    return phase, details


def fetch(url, params=None, attempts=5):
    if urllib.parse.urlparse(url).scheme != 'https':
        raise ValueError('Sources must use HTTPS')
    for attempt in range(attempts):
        guard()
        try:
            body = urllib.parse.urlencode(params).encode() if params else None
            req = urllib.request.Request(url, data=body,
                headers={'User-Agent': 'AEM-local-parcel-worker/1.0', 'Accept-Encoding': 'gzip'})
            with urllib.request.urlopen(req, timeout=90) as response:
                data = response.read()
                if response.headers.get('Content-Encoding') == 'gzip':
                    data = gzip.decompress(data)
            result = json.loads(data)
            if result.get('error'):
                raise ValueError(str(result['error']))
            return result
        except (OSError, ValueError) as exc:
            if attempt == attempts - 1:
                raise
            print(now(), 'source retry', str(exc), flush=True)
            for _ in range(2 ** (attempt + 1)):
                guard()
                time.sleep(1)


def command(args, log, inputs=None):
    """Watch disk and pause state even while a build subprocess is busy."""
    guard()
    failure = []
    stop = threading.Event()
    env = dict(os.environ, TMPDIR=str(WORK / 'tmp'), CPL_TMPDIR=str(WORK / 'tmp'),
               SQLITE_TMPDIR=str(WORK / 'tmp'), TIPPECANOE_MAX_THREADS='6', OMP_NUM_THREADS='1')
    with log.open('a') as stream:
        stream.write('\n' + now() + ' ' + json.dumps(args) + '\n')
        stream.flush()
        child = subprocess.Popen(args, stdout=stream, stderr=stream, env=env,
                                 stdin=subprocess.PIPE if inputs else subprocess.DEVNULL)
        def watch():
            while not stop.wait(1):
                try:
                    guard()
                except Paused as exc:
                    failure.append(exc)
                    child.terminate()
                    try:
                        child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        child.kill()
                    return
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            if inputs:
                try:
                    for path in inputs:
                        with (gzip.open(path, 'rb') if str(path).endswith('.gz') else Path(path).open('rb')) as data:
                            while block := data.read(1024**2):
                                guard()
                                child.stdin.write(block)
                except BrokenPipeError:
                    pass
                finally:
                    child.stdin.close()
            code = child.wait()
        finally:
            stop.set()
            if child.poll() is None:
                child.terminate()
                child.wait()
            watcher.join()
        if failure:
            raise failure[0]
        if code:
            raise RuntimeError(f'Command exited {code}; see {log}')


def feature_ids(features, oid):
    values = [int(f.get('properties', {}).get(oid, f.get('id'))) for f in features]
    if len(values) != len(set(values)):
        raise ValueError('Duplicate source IDs in a page')
    return values


def source_folder(state, config):
    # Original baseline paths are kept so existing ND/NE/OH/WI downloads resume.
    root = WORK / 'sources' / state
    return root if config.get('legacy_storage') else root / config['key']


def acquire_arcgis(state, config):
    base = source_folder(state, config)
    base.mkdir(parents=True, exist_ok=True)
    pointer = base / 'active-acquisition.json'
    folder = base
    if pointer.exists():
        rel = Path(json.loads(pointer.read_text())['folder'])
        if len(rel.parts) != 2 or rel.parts[0] != 'snapshots' or not KEY.fullmatch(rel.parts[1]):
            raise ValueError('Invalid acquisition snapshot pointer')
        folder = base / rel
    folder.mkdir(parents=True, exist_ok=True)
    complete = folder / 'complete.json'
    if complete.exists():
        old = json.loads(complete.read_text())
        if len(list((folder / 'pages').glob('*.geojson.gz'))) != old['pages']:
            # Verified cleanup or a missing local payload requires a fresh acquisition,
            # not reusing stale source inventories and pages.
            tag = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dt%H%M%S%fz').lower()
            rel = Path('snapshots') / tag
            folder = base / rel
            folder.mkdir(parents=True, exist_ok=False)
            write_json(pointer, dict(folder=str(rel), previous_receipt=str(complete)))
            complete = folder / 'complete.json'
    if complete.exists():
        receipt = json.loads(complete.read_text())
        pages = sorted((folder / 'pages').glob('*.geojson.gz'))
        if len(pages) != receipt['pages'] or receipt['source'] != config['url']:
            raise ValueError('Completed acquisition is missing pages or refers to a different source')
        ids_path = folder / 'ids.json'
        if not ids_path.exists() or digest(ids_path) != receipt['source_ids_sha256']:
            raise ValueError('Completed source ID inventory missing or changed')
        ids = json.loads(ids_path.read_text())
        if len(ids) != receipt['records'] or len(ids) != len(set(ids)):
            raise ValueError('Invalid cached source inventory')
        for offset in range(0, len(ids), PAGE_SIZE):
            guard()
            path = folder / 'pages' / f'{offset:010d}.geojson.gz'
            with gzip.open(path, 'rt') as stream:
                body = json.load(stream)
            if sorted(feature_ids(body['features'], receipt['oid'])) != ids[offset:offset+PAGE_SIZE]:
                raise ValueError(f'Cached source page does not match inventory: {path}')
        return pages, receipt
    url = config['url']
    meta_path, ids_path = folder / 'layer.json', folder / 'ids.json'
    if not meta_path.exists():
        meta = fetch(url + '?f=json')
        if meta.get('geometryType') != 'esriGeometryPolygon':
            raise ValueError('Source is not a polygon parcel layer')
        write_json(meta_path, meta)
    meta = json.loads(meta_path.read_text())
    oid = meta.get('objectIdField') or meta.get('objectIdFieldName') or next(
        (f['name'] for f in meta.get('fields', []) if f.get('type') == 'esriFieldTypeOID'), None)
    if not oid or meta.get('geometryType') != 'esriGeometryPolygon':
        raise ValueError('Source lacks a polygon geometry or stable OID field')
    if 'geojson' not in meta.get('supportedQueryFormats', '').lower():
        raise ValueError('Source does not advertise GeoJSON; obtain a verified bulk vector download instead')
    if not ids_path.exists():
        result = fetch(url + '/query', dict(where='1=1', returnIdsOnly='true', f='json'))
        ids = sorted(result.get('objectIds') or [])
        if not ids or len(ids) != len(set(ids)) or result.get('exceededTransferLimit'):
            raise ValueError('Empty, duplicated, or truncated parcel ID inventory')
        write_json(ids_path, ids)
    ids = json.loads(ids_path.read_text())
    pages = folder / 'pages'
    pages.mkdir(exist_ok=True)
    for offset in range(0, len(ids), PAGE_SIZE):
        guard()
        wanted = ids[offset:offset + PAGE_SIZE]
        path = pages / f'{offset:010d}.geojson.gz'
        if path.exists():
            with gzip.open(path, 'rt') as stream:
                result = json.load(stream)
        else:
            result = fetch(url + '/query', dict(objectIds=','.join(map(str, wanted)),
                outFields='*', returnGeometry='true', outSR='4326', f='geojson'))
        features = result.get('features')
        if (result.get('type') != 'FeatureCollection' or not isinstance(features, list)
                or result.get('exceededTransferLimit') or sorted(feature_ids(features, oid)) != wanted):
            raise ValueError(f'Page {offset} does not match the source ID inventory')
        if not path.exists():
            part = path.with_suffix('.part')
            with gzip.open(part, 'wt', compresslevel=1) as stream:
                json.dump(result, stream, separators=(',', ':'), allow_nan=False)
            part.replace(path)
        if offset % 10000 == 0:
            state_status(state, 'acquiring', records=min(offset + PAGE_SIZE, len(ids)), expected=len(ids))
        time.sleep(.25)
    end_ids = fetch(url + '/query', dict(where='1=1', returnIdsOnly='true', f='json'))
    if end_ids.get('exceededTransferLimit') or sorted(end_ids.get('objectIds') or []) != ids:
        raise ValueError('Source ID inventory changed during acquisition')
    end_meta = fetch(url + '?f=json')
    before = meta.get('editingInfo', {}).get('lastEditDate')
    after = end_meta.get('editingInfo', {}).get('lastEditDate')
    if before is not None and after != before:
        raise ValueError('Source changed during acquisition; snapshot requires review before building')
    receipt = dict(source=url, records=len(ids), pages=math.ceil(len(ids) / PAGE_SIZE),
                   oid=oid, source_ids_sha256=digest(ids_path), completed=now(),
                   coverage=config['coverage'], source_last_edit=after)
    write_json(complete, receipt)
    return sorted(pages.glob('*.geojson.gz')), receipt


def acquire(state, config):
    if config['kind'] == 'existing-pages':
        folder = ACQUISITION / config.get('path', f'parcels/{state}')
        receipt_path = folder / 'complete.json'
        pages = sorted((folder / 'pages').glob('*.geojson.gz'))
        receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else None
        if receipt and len(pages) == receipt['pages']:
            return dict(kind='pages', pages=pages, oid=config['oid'], receipt=receipt)
        # Reacquire a complete live snapshot when saved Indiana pages are absent/incomplete.
        live = dict(config, kind='arcgis', url=config.get('fallback_url',config['url']))
        pages, receipt = acquire_arcgis(state,live)
        return dict(kind='pages',pages=pages,oid=receipt['oid'],receipt=receipt)
    if config['kind'] == 'arcgis':
        pages, receipt = acquire_arcgis(state, config)
        return dict(kind='pages', pages=pages, oid=receipt['oid'], receipt=receipt)
    if config['kind'] in ('gpkg', 'local-vector'):
        path = ACQUISITION / config['path']
    elif config['kind'] == 'gdb-zip':
        folder = source_folder(state, config)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'parcels-uncompressed.zip'
        if not path.exists():
            part = path.with_suffix('.part')
            command(['/usr/bin/curl', '--fail', '--location', '--retry', '5', '--retry-delay', '10',
                     '--connect-timeout', '30', '--speed-limit', '1024', '--speed-time', '120',
                     '--continue-at', '-', '--output', str(part), config['url']], folder / 'download.log')
            with zipfile.ZipFile(part) as archive:
                if archive.testzip() is not None:
                    raise ValueError('Downloaded geodatabase ZIP failed CRC validation')
            part.replace(path)
    else:
        raise ValueError('Unknown acquisition kind')
    if not path.is_file():
        if config.get('fallback_url'):
            live = dict(config,kind='arcgis',url=config['fallback_url'])
            pages, receipt = acquire_arcgis(state,live)
            return dict(kind='pages',pages=pages,oid=receipt['oid'],receipt=receipt)
        raise ValueError(f'Bulk source missing: {path}')
    source_hash = digest(path)
    input_path = str(path)
    if config['kind'] == 'gdb-zip':
        with zipfile.ZipFile(path) as archive:
            names = {n.split('.gdb/')[0] + '.gdb' for n in archive.namelist() if '.gdb/' in n}
            if len(names) != 1:
                raise ValueError('Expected exactly one geodatabase in archive')
            database = names.pop()
            extracted = path.parent / 'extracted'
            for entry in archive.infolist():
                guard()
                relative = Path(entry.filename)
                if relative.is_absolute() or '..' in relative.parts:
                    raise ValueError('Unsafe ZIP member path')
                target = extracted / relative
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and target.stat().st_size == entry.file_size:
                    continue
                part = target.with_name(target.name + '.part')
                with archive.open(entry) as src, part.open('wb') as dest:
                    while block := src.read(1024**2):
                        guard()
                        dest.write(block)
                part.replace(target)
            input_path = str(extracted / database)
    import pyogrio
    info = pyogrio.read_info(input_path, layer=config.get('layer'))
    if info['features'] < 1 or not info['crs']:
        raise ValueError('Bulk source lacks feature count or CRS')
    receipt = dict(source=config['url'], path=str(path), sha256=source_hash,
                   records=info['features'], coverage=config['coverage'], checked=now())
    write_json(source_folder(state, config) / 'source-receipt.json', receipt)
    return dict(kind='bulk', path=input_path, layer=config.get('layer'), receipt=receipt)


def clean_value(value):
    if value is None:
        return None
    if hasattr(value, 'item'):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def preserve_assign(attrs, key, value):
    if key in attrs and attrs[key] != value:
        preserved = 'original_' + key
        while preserved in attrs:
            preserved = 'original_' + preserved
        attrs[preserved] = attrs[key]
    attrs[key] = value


def normalize_feature(properties, geometry, fid, state, config):
    from shapely.geometry import shape, mapping
    import shapely
    if geometry is None:
        return None
    geom = shape(geometry) if isinstance(geometry, dict) else geometry
    if geom.is_empty:
        return None
    if not geom.is_valid:
        geom = shapely.make_valid(geom)
    if geom.geom_type == 'GeometryCollection':
        parts = [g for g in geom.geoms if g.geom_type in ('Polygon', 'MultiPolygon')]
        geom = shapely.union_all(parts) if parts else geom
    if geom.geom_type not in ('Polygon', 'MultiPolygon') or geom.is_empty:
        raise ValueError(f'Parcel {fid} cannot be represented as a polygon')
    west, south, east, north = geom.bounds
    if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
        raise ValueError(f'Parcel {fid} has invalid geographic coordinates')
    bounds = config.get('bounds')
    if bounds and (west < bounds[0] - .1 or south < bounds[1] - .1 or
                   east > bounds[2] + .1 or north > bounds[3] + .1):
        raise ValueError(f'Parcel {fid} is outside the configured state envelope')
    geom = shapely.force_2d(geom)
    attrs = {k: clean_value(v) for k, v in properties.items()}
    def assign(key, value):
        preserve_assign(attrs, key, value)
    for target, fields in config.get('aliases', {}).items():
        # AEM fields have string semantics (including leading zeroes in IDs).
        for field in fields:
            value = attrs.get(field)
            if value is not None and str(value).strip():
                assign(target, str(value) if target in CANONICAL else value)
                break
    for target, fields in config.get('compose', {}).items():
        parts = [str(attrs[f]).strip() for f in fields if attrs.get(f) is not None and str(attrs[f]).strip()]
        if parts and not attrs.get(target):
            assign(target, ' '.join(parts))
    for key in CANONICAL:
        if attrs.get(key) is not None:
            assign(key, str(attrs[key]))
        else:
            attrs.setdefault(key, None)
    source_key = config['key']
    for key, value in dict(state_code=state, source=config['attribution'],
                           source_id=str(fid), source_key=source_key,
                           source_uid=f'{state}:{source_key}:{fid}').items():
        assign(key, value)
    return dict(type='Feature', properties=attrs, geometry=mapping(geom))


class TileCoverageError(ValueError):
    def __init__(self, missing, extra):
        self.missing, self.extra = missing, extra
        super().__init__(f'Parcel tile coverage failed: {missing} missing IDs, {extra} extra IDs')


def write_tile_gaps(db, folder, detail, missing, extra):
    # The accounting ledger retains the tile_id -> source_uid mapping. Do not copy
    # owner/address data into diagnostics. Keep full ID lists even for large failures.
    name = f'tile-gaps-detail-{detail}.jsonl.gz'
    path = folder / name
    part = path.with_suffix('.part')
    with gzip.open(part, 'wt') as stream:
        for outcome, query in (
            ('missing', 'SELECT expected.id FROM expected LEFT JOIN seen USING(id) WHERE seen.id IS NULL'),
            ('extra', 'SELECT seen.id FROM seen LEFT JOIN expected USING(id) WHERE expected.id IS NULL')):
            for i, (tile_id,) in enumerate(db.execute(query)):
                if i % 10000 == 0:
                    guard()
                stream.write(json.dumps(dict(tile_id=tile_id, outcome=outcome)) + '\n')
    part.replace(path)
    write_json(folder / f'tile-gaps-detail-{detail}.json', dict(
        missing=missing, extra=extra, full_detail=detail, ids=name, checked=now()))


def validate(archive, normalized, folder, detail=14):
    """Compare every spatial source ID with maximum-zoom vector tile IDs on disk."""
    from mapbox_vector_tile.Mapbox import vector_tile_pb2
    validation_path = folder / 'validation.sqlite'
    validation_path.unlink(missing_ok=True)
    expected_db = sqlite3.connect(validation_path)
    try:
        expected_db.execute('PRAGMA journal_mode=OFF')
        expected_db.execute('PRAGMA cache_size=-32768')
        expected_db.execute('CREATE TABLE expected (id INTEGER PRIMARY KEY)')
        expected_db.execute('CREATE TABLE seen (id INTEGER PRIMARY KEY)')
        for path in normalized['shards']:
            guard()
            with gzip.open(path, 'rt') as stream:
                expected_db.executemany('INSERT INTO expected VALUES (?)',
                                       ((json.loads(line)['id'],) for line in stream))
            expected_db.commit()
        with sqlite3.connect(archive.as_uri() + '?mode=ro&immutable=1', uri=True) as tiles:
            if tiles.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('MBTiles integrity check failed')
            meta = dict(tiles.execute('SELECT name,value FROM metadata'))
            layers = json.loads(meta['json'])['vector_layers']
            if (meta.get('minzoom'), meta.get('maxzoom')) != ('12', '16') or [l['id'] for l in layers] != ['parcels']:
                raise ValueError('Parcel layer/zoom contract mismatch')
            zoom_counts = dict(tiles.execute('SELECT zoom_level,count(*) FROM tiles GROUP BY zoom_level'))
            if set(zoom_counts) != set(range(12,17)):
                raise ValueError('Archive missing required zoom levels')
            total = sum(zoom_counts.values())
            if expected_db.execute('SELECT count(*) FROM expected').fetchone()[0] != normalized['written']:
                raise ValueError('Normalized record count mismatch')
            if not total:
                raise ValueError('Empty parcel archive')
            scanned = 0
            for raw, in tiles.execute('SELECT tile_data FROM tiles WHERE zoom_level=16'):
                if scanned % 100 == 0:
                    guard()
                    expected_db.commit()
                tile = vector_tile_pb2.tile()
                tile.ParseFromString(gzip.decompress(raw) if raw[:2] == b'\x1f\x8b' else raw)
                for layer in tile.layers:
                    if layer.name != 'parcels':
                        raise ValueError('Unexpected vector layer')
                    if any(not f.HasField('id') or f.type != 3 or not f.geometry for f in layer.features):
                        raise ValueError('Parcel lost its stable source ID')
                    expected_db.executemany('INSERT OR IGNORE INTO seen VALUES (?)',
                                            ((int(f.id),) for f in layer.features))
                scanned += 1
            missing = expected_db.execute('SELECT count(*) FROM expected LEFT JOIN seen USING(id) WHERE seen.id IS NULL').fetchone()[0]
            extra = expected_db.execute('SELECT count(*) FROM seen LEFT JOIN expected USING(id) WHERE expected.id IS NULL').fetchone()[0]
            if missing or extra:
                write_tile_gaps(expected_db, folder, detail, missing, extra)
                raise TileCoverageError(missing, extra)
            return dict(tiles=total, maxzoom_tiles_checked=scanned, verified_source_ids=normalized['written'],
                        bounds=meta['bounds'], integrity='ok', tiles_by_zoom=zoom_counts, full_detail=detail)
    finally:
        expected_db.close()



CANONICAL = ('parcel_id', 'parcel_address', 'city', 'county', 'owner_name', 'mailing_address')
COUNTY_COUNTS = dict(ia=99, il=102, in_=92, ks=105, mi=83, mn=87, mo=115, nd=53, ne=93, oh=88, sd=66, wi=72)
COUNTY_COUNTS['in'] = COUNTY_COUNTS.pop('in_')
KEY = re.compile(r'^[a-z0-9][a-z0-9_-]{0,79}$')


def stable_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def load_configuration():
    counties = json.loads((LOCAL / 'midwest-counties.json').read_text())['counties']
    config = json.loads((LOCAL / 'parcel-sources.json').read_text())
    if set(counties) != set(STATES) or set(config) != set(STATES):
        raise ValueError('All twelve Midwest states must be accounted for')
    for state in STATES:
        if len(counties[state]) != COUNTY_COUNTS[state]:
            raise ValueError(f'Incomplete Census jurisdiction inventory: {state}')
        keys, urls = set(), set()
        for source in config[state]['sources']:
            key = source['key']
            if not KEY.fullmatch(key) or key in keys:
                raise ValueError(f'Invalid or duplicated source key: {state}:{key}')
            keys.add(key)
            if source['kind'] not in ('arcgis', 'existing-pages', 'gpkg', 'gdb-zip', 'local-vector'):
                raise ValueError(f'Unsupported source kind: {key}')
            if source.get('fallback_url') and urllib.parse.urlparse(source['fallback_url']).scheme != 'https':
                raise ValueError(f'Fallback source URL must be HTTPS: {key}')
            if urllib.parse.urlparse(source.get('url','')).scheme != 'https':
                raise ValueError(f'Source URL must be HTTPS: {key}')
            if source.get('url') in urls:
                raise ValueError(f'Duplicate source URL: {state}:{key}')
            urls.add(source.get('url'))
            if source.get('path'):
                rel = Path(source['path'])
                if rel.is_absolute() or '..' in rel.parts or rel.parts[:2] != ('parcels', state):
                    raise ValueError(f'Local source must be inside parcels/{state}: {key}')
            if source.get('mode', 'baseline') not in ('baseline', 'fill', 'replace', 'supplement'):
                raise ValueError(f'Invalid merge mode: {key}')
            fixed = source.get('county_fips')
            if fixed and fixed not in counties[state]:
                raise ValueError(f'Unknown county: {fixed}')
            if source.get('mode') in ('replace', 'fill', 'supplement') and not fixed:
                raise ValueError(f'County source requires county_fips: {key}')
            if source.get('mode') == 'replace' and not source.get('replacement_evidence'):
                raise ValueError(f'County replacement requires documented coverage evidence: {key}')
            if source.get('mode') == 'supplement' and not source.get('supplement_evidence'):
                raise ValueError(f'Overlapping supplements require documented compatibility: {key}')
            if source.get('legacy_storage') and source['key'] != 'statewide':
                raise ValueError('Only original statewide source may use legacy storage')
    return config, counties


def name_key(value):
    return ''.join(c for c in unicodedata.normalize('NFKD', str(value).casefold()) if c.isalnum())


def county_evidence(attrs, config, counties):
    # Only use explicitly named FIPS fields. Numeric county IDs are not presumed FIPS.
    codes = set()
    for field in config.get('county_fips_fields', []):
        value = str(attrs.get(field) or '').strip()
        if value in counties:
            codes.add(value)
        elif config.get('county_fips_encoding') == 'three-digit' and value.isdigit() and len(value) <= 3:
            matches = [f for f in counties if f[-3:] == value.zfill(3)]
            codes.update(matches)
    value = attrs.get('county')
    if value:
        key = name_key(value)
        matches = [f for f,n in counties.items()
                   if key in (name_key(n), name_key(n.removesuffix(' County')))]
        if len(matches) == 1:
            codes.add(matches[0])
    fixed = config.get('county_fips')
    if fixed:
        codes.add(fixed)
    return codes


def identify_county(attrs, config, counties):
    codes = county_evidence(attrs, config, counties)
    if len(codes) > 1:
        raise ValueError(f'Conflicting county evidence: {sorted(codes)}')
    return next(iter(codes), None)


def resolve_county(attrs, config, counties, geometry, locator, stats):
    codes = county_evidence(attrs, config, counties)
    if len(codes) > 1:
        # A statewide compilation can contain contradictory tax/geometry county
        # evidence. Never silently choose one, and never relax fixed county
        # source validation or the cross-source overlap gate.
        if (config.get('county_conflict_policy') != 'spatial-or-unassigned'
                or config.get('mode', 'baseline') != 'baseline' or config.get('county_fips')):
            raise ValueError(f'Conflicting county evidence: {sorted(codes)}')
        stats['source_county_conflicts'] += 1
        preserve_assign(attrs, 'county_evidence_conflict', ','.join(sorted(codes)))
        spatial_code = locator(geometry) if locator else None
        if spatial_code in codes:
            stats['source_county_conflicts_resolved'] += 1
            return spatial_code, 'conflict-resolved-census-2025'
        # Preserve all native evidence but do not assert an ambiguous county in
        # canonical fields. Single-source consolidation retains these polygons;
        # multi-source consolidation still holds ambiguous possible overlap.
        stats['source_county_conflicts_unresolved'] += 1
        preserve_assign(attrs, 'county', None)
        return None, 'conflict-unassigned'
    code = next(iter(codes), None)
    assignment = 'source' if code else 'unassigned'
    if locator and (not code or config.get('county_fips')):
        spatial_code = locator(geometry)
        if code and spatial_code and spatial_code != code:
            stats['source_county_disagreements'] += 1
        if not code and spatial_code:
            code = spatial_code
            assignment = 'census-2025-representative-point'
    return code, assignment


COUNTY_BOUNDARY_URL = 'https://www2.census.gov/geo/tiger/TIGER2025/COUNTY/tl_2025_us_county.zip'


class CountyLocator:
    def __init__(self, state, counties):
        from pyogrio.raw import read
        import shapely
        from pyproj import Transformer
        root = WORK / 'sources' / 'census-counties'
        root.mkdir(parents=True, exist_ok=True)
        archive = root / 'tl_2025_us_county.zip'
        if not archive.exists():
            part = archive.with_suffix('.part')
            command(['/usr/bin/curl','--fail','--location','--retry','5','--connect-timeout','30',
                     '--continue-at','-','--output',str(part),COUNTY_BOUNDARY_URL],root/'download.log')
            with zipfile.ZipFile(part) as z:
                if z.testzip() is not None:
                    raise ValueError('County boundary download failed CRC validation')
            part.replace(archive)
        self.sha256 = digest(archive)
        write_json(root/'receipt.json',dict(source=COUNTY_BOUNDARY_URL, sha256=self.sha256, year=2025))
        statefp = next(iter(counties))[:2]
        path = '/vsizip/' + str(archive) + '/tl_2025_us_county.shp'
        # OGR's shapefile filter needs its predicate field loaded. Ignoring
        # STATEFP through the column selection incorrectly returns zero rows.
        meta, _, geometry, fields = read(path, columns=['STATEFP', 'GEOID'], where=f"STATEFP = '{statefp}'")
        by_name = dict(zip(meta['fields'], fields))
        geoids = [str(x) for x in by_name['GEOID']]
        if set(geoids) != set(counties) or len(geoids) != len(counties):
            raise ValueError(f'Census county geometry inventory mismatch: {state}')
        transformer = Transformer.from_crs(meta['crs'],'EPSG:4326',always_xy=True)
        geometries = shapely.transform(shapely.from_wkb(geometry),transformer.transform,interleaved=False)
        self.geo = geoids
        self.tree = shapely.STRtree(geometries)

    def __call__(self, geometry):
        from shapely.geometry import shape
        point = shape(geometry).representative_point()
        matches = self.tree.query(point,predicate='within')
        return self.geo[int(matches[0])] if len(matches) == 1 else None


def raw_jobs(source):
    if source['kind'] == 'pages':
        yield from source['pages']
    else:
        yield from range(0, source['receipt']['records'], 5000)


def raw_records(source, item):
    if source['kind'] == 'pages':
        with gzip.open(item, 'rt') as stream:
            features = json.load(stream)['features']
        ids = feature_ids(features, source['oid'])
        yield from ((f['properties'], f.get('geometry'), fid) for f, fid in zip(features, ids))
    else:
        from pyogrio.raw import read
        import shapely
        from pyproj import Transformer
        meta, fids, wkbs, columns = read(source['path'], layer=source['layer'],
            skip_features=item, max_features=5000, return_fids=True)
        transformer = Transformer.from_crs(meta['crs'], 'EPSG:4326', always_xy=True)
        geometries = shapely.transform(shapely.from_wkb(wkbs), transformer.transform, interleaved=False)
        yield from ((dict(zip(meta['fields'], values)), geom, int(fid))
                    for fid, geom, values in zip(fids, geometries, zip(*columns)))


def snapshot_id(source):
    # Bind normalization to the *bytes* of raw pages, not just their filenames/count.
    receipt = {k:v for k,v in source['receipt'].items() if k not in ('checked', 'completed')}
    if source['kind'] == 'pages':
        h = hashlib.sha256()
        for path in source['pages']:
            h.update(path.name.encode())
            h.update(digest(path).encode())
        receipt['raw_pages_sha256'] = h.hexdigest()
    return stable_hash(receipt)


def source_normalize(state, cfg, source, counties, folder, snapshot, locator=None):
    """Keep each source independently resumable. Raw data remains until archive and source accounting have been verified."""
    folder.mkdir(parents=True, exist_ok=True)
    signature = stable_hash([VERSION, cfg, snapshot, locator.sha256 if locator else None])
    complete = folder / 'complete.json'
    counts = collections.Counter()
    county_counts = collections.Counter()
    field_counts = collections.Counter()
    gaps = collections.Counter()
    shards = []
    for i, item in enumerate(raw_jobs(source)):
        guard()
        dest = folder / f'{i:06d}.geojsonl.gz'
        checkpoint = folder / f'{i:06d}.json'
        if dest.exists() and checkpoint.exists():
            c = json.loads(checkpoint.read_text())
            if c['signature'] != signature or digest(dest) != c['sha256']:
                raise ValueError('Source normalization checkpoint changed')
        else:
            part = dest.with_suffix('.part')
            stats, by_county, native, missing = (collections.Counter() for _ in range(4))
            with gzip.open(part, 'wt', compresslevel=1) as stream:
                for props, geometry, fid in raw_records(source, item):
                    stats['read'] += 1
                    native.update(props.keys())
                    feature = normalize_feature(props, geometry, fid, state, cfg)
                    # All source IDs are accounted for, including nonspatial records.
                    if feature is None:
                        stats['null_geometry'] += 1
                        row = {'source_uid': f"{state}:{cfg['key']}:{fid}", 'feature': None,
                               'nonspatial_attributes': {k:clean_value(v) for k,v in props.items()}}
                    else:
                        attrs = feature['properties']
                        code, assignment = resolve_county(attrs, cfg, counties, feature['geometry'], locator, stats)
                        preserve_assign(attrs, 'county_assignment', assignment)
                        stats['county_assignment_' + assignment] += 1
                        if code:
                            preserve_assign(attrs, 'county', counties[code])
                            preserve_assign(attrs, 'county_fips', code)
                        else:
                            preserve_assign(attrs, 'county_fips', None)
                        stats['written'] += 1
                        by_county[code or 'unassigned'] += 1
                        missing.update(k for k in CANONICAL if not attrs.get(k))
                        row = {'source_uid': attrs['source_uid'], 'feature': feature}
                    stream.write(json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n')
            guard()
            part.replace(dest)
            c = dict(signature=signature, sha256=digest(dest), counts=stats, counties=by_county,
                     native_fields=native, attribute_gaps=missing)
            write_json(checkpoint, c)
        counts.update(c['counts'])
        county_counts.update(c['counties'])
        field_counts.update(c['native_fields'])
        gaps.update(c['attribute_gaps'])
        shards.append(str(dest))
        if i % 50 == 0:
            state_status(state, 'normalizing', source=cfg['key'], records=counts['read'],
                         expected=source['receipt']['records'])
    if counts['read'] != source['receipt']['records'] or counts['read'] != counts['written'] + counts['null_geometry']:
        raise ValueError('Input record accounting failed')
    if cfg.get('county_fips') and counts['source_county_disagreements'] > max(25, counts['written'] * .02):
        raise ValueError('County source assignment disagrees with Census boundary for more than 2% of polygons (minimum 25); review source extent')
    if not counts['written']:
        raise ValueError('No drawable source polygons')
    result = dict(signature=signature, counts=dict(counts), counties=dict(county_counts),
                  native_fields=dict(field_counts), attribute_gaps=dict(gaps), shards=shards,
                  source_snapshot=snapshot, source=source['receipt'])
    write_json(complete, result)
    return result


def select_counties(sources, counties):
    """Choose one full-area source per county; explicit supplements may coexist."""
    selected = {}
    decisions = {}
    for code in counties:
        present = [(cfg, n['counties'].get(code, 0)) for cfg,n in sources if n['counties'].get(code, 0)]
        full = [(c,n) for c,n in present if c.get('mode', 'baseline') == 'replace']
        base = [(c,n) for c,n in present if c.get('mode', 'baseline') == 'baseline']
        fill = [(c,n) for c,n in present if c.get('mode') == 'fill']
        supplements = [(c,n) for c,n in present if c.get('mode') == 'supplement']
        # Never silently displace a baseline with a less complete replacement.
        eligible = [c for c,n in full if n >= max((v for _,v in base), default=0)]
        if len(eligible) > 1 or len(base) > 1 and not eligible:
            raise ValueError(f'{code}: multiple overlapping baseline/replacement sources; set one explicit replacement')
        if eligible:
            primary = eligible[0]
        elif base:
            primary = base[0][0]
        elif fill:
            primary = max(fill, key=lambda pair: pair[1])[0]
        elif full:
            primary = max(full, key=lambda pair: pair[1])[0]
        else:
            primary = None
        keys = ([primary['key']] if primary else []) + [c['key'] for c,_ in supplements]
        selected[code] = set(keys)
        decisions[code] = dict(selected_sources=keys, observed_sources={c['key']:n for c,n in present},
                               held_sources=[c['key'] for c,_ in present if c['key'] not in keys])
    return selected, decisions


def consolidate(state, sources, counties, folder):
    """Produces one archive input with disk-backed source accounting and unique feature IDs."""
    selected, decisions = select_counties(sources, counties)
    # No ambiguous overlapping unassigned data from multiple baselines: hold rather than discard.
    unknown = [c['key'] for c,n in sources if n['counties'].get('unassigned', 0)]
    if unknown and len(sources) > 1:
        raise ValueError('Unassigned county polygons prevent safe overlap resolution across sources; verify county mapping')
    # Primary data must precede supplemental slices for deterministic priority.
    sources = sorted(sources, key=lambda pair: (pair[0].get('mode') == 'supplement', pair[0]['key']))
    dbpath = folder / 'accounting.sqlite'
    dbpath.unlink(missing_ok=True)
    out = folder / 'merged.geojsonl.gz'
    part = out.with_suffix('.part')
    counter = collections.Counter()
    per_source = {}
    per_county = collections.Counter()
    gaps = collections.Counter()
    conflicts = collections.Counter()
    db = sqlite3.connect(dbpath)
    try:
        db.executescript('''
          PRAGMA journal_mode=DELETE;
          PRAGMA cache_size=-32768;
          CREATE TABLE inventory(uid TEXT PRIMARY KEY, outcome TEXT NOT NULL, tile_id INTEGER UNIQUE);
          CREATE TABLE seen_parcel(rid INTEGER PRIMARY KEY, county TEXT NOT NULL, pid TEXT,
            fingerprint TEXT NOT NULL, geom BLOB NOT NULL, src TEXT NOT NULL);
          CREATE INDEX parcel_identity ON seen_parcel(county,pid);
          CREATE VIRTUAL TABLE parcel_extent USING rtree(rid,minx,maxx,miny,maxy);
        ''')
        with gzip.open(part, 'wt', compresslevel=1) as stream:
            for cfg, n in sources:
                stats = collections.Counter()
                key = cfg['key']
                for shard in n['shards']:
                    guard()
                    with gzip.open(shard, 'rt') as rows:
                        for line in rows:
                            row = json.loads(line)
                            uid, feature = row['source_uid'], row['feature']
                            tile_id = None
                            outcome = 'null_geometry'
                            if feature is not None:
                                attrs = feature['properties']
                                county = attrs.get('county_fips')
                                if county and key not in selected[county]:
                                    outcome = 'superseded_or_held'
                                else:
                                    outcome = 'drawable'
                                    pid = attrs.get('parcel_id')
                                    # Only exact matching parcel IDs AND canonicalized geometry across
                                    # different sources may be de-duplicated. Distinct same-source records remain.
                                    if county and len(selected[county]) > 1:
                                        # Compare only across sources in explicitly overlapping counties.
                                        # Any non-identical positive-area overlap requires human review.
                                        import shapely
                                        from shapely.geometry import shape
                                        geom = shapely.normalize(shape(feature['geometry']))
                                        wkb = shapely.to_wkb(geom, output_dimension=2)
                                        fingerprint = hashlib.sha256(wkb).hexdigest()
                                        west,south,east,north = geom.bounds
                                        prior = db.execute('''
                                          SELECT p.pid,p.fingerprint,p.geom FROM seen_parcel p JOIN parcel_extent e USING(rid)
                                          WHERE p.county=? AND p.src<>? AND e.minx<=? AND e.maxx>=?
                                          AND e.miny<=? AND e.maxy>=?
                                        ''',(county,key,east,west,north,south))
                                        for old_pid,old_fp,blob in prior:
                                            if pid and str(pid) == old_pid and fingerprint == old_fp:
                                                outcome = 'duplicate_across_sources'
                                            elif geom.intersection(shapely.from_wkb(blob)).area > 0:
                                                outcome = 'overlap_conflict'
                                                break
                                        if outcome == 'drawable' and pid and db.execute(
                                            'SELECT 1 FROM seen_parcel WHERE county=? AND pid=? AND src<>? LIMIT 1',
                                            (county,str(pid),key)).fetchone():
                                            outcome = 'overlap_conflict'
                                        if outcome == 'overlap_conflict':
                                            conflicts[county] += 1
                                        if outcome == 'drawable':
                                            rid = db.execute('INSERT INTO seen_parcel(county,pid,fingerprint,geom,src) VALUES (?,?,?,?,?)',
                                                       (county,str(pid) if pid else None,fingerprint,wkb,key)).lastrowid
                                            db.execute('INSERT INTO parcel_extent VALUES (?,?,?,?,?)',(rid,west,east,south,north))
                                    if outcome == 'drawable':
                                        tile_id = counter['drawable'] + 1
                                        feature['id'] = tile_id
                                        if 'aem_id' in attrs:
                                            preserved = 'original_aem_id'
                                            while preserved in attrs:
                                                preserved = 'original_' + preserved
                                            attrs[preserved] = attrs['aem_id']
                                        attrs['aem_id'] = tile_id
                                        stream.write(json.dumps(feature, separators=(',', ':'), allow_nan=False) + '\n')
                                        per_county[county or 'unassigned'] += 1
                                        gaps.update(k for k in CANONICAL if not attrs.get(k))
                            db.execute('INSERT INTO inventory VALUES (?,?,?)',(uid,outcome,tile_id))
                            counter[outcome] += 1
                            stats[outcome] += 1
                    db.commit()
                if sum(stats.values()) != n['counts']['read']:
                    raise ValueError(f'Consolidation accounting failed for {key}')
                per_source[key] = dict(stats)
        if not counter['drawable'] or sum(counter.values()) != sum(n['counts']['read'] for _,n in sources):
            raise ValueError('Consolidation accounting failed')
        guard()
        part.replace(out)
    finally:
        db.close()
    report = {}
    for code,name in counties.items():
        decision = decisions[code]
        decision.update(name=name, drawable_records=per_county[code],
                        status='represented-not-proven-complete' if per_county[code] else 'missing',
                        overlap_conflicts=conflicts[code])
        # Do not infer complete cover from the number of represented parcels.
        report[code] = decision
    result = dict(written=counter['drawable'], read=sum(counter.values()), counts=dict(counter),
                  per_source=per_source, county_report=report, unknown_county_records=per_county['unassigned'],
                  attribute_gaps=dict(gaps), owner_name_required=False, shards=[str(out)])
    write_json(folder / 'consolidation.json', result)
    return result


def scoped_file(path, roots):
    """Fail closed on symlinks, path escape, nonregular files or other datasets."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or not any(path.is_relative_to(r) and path != r for r in roots):
        raise ValueError(f'Unsafe cleanup or cache path: {path}')
    if any(p.is_symlink() for p in [path,*path.parents]):
        raise ValueError(f'Symbolic link refused: {path}')
    if path.exists() and not path.is_file():
        raise ValueError(f'Not a regular file: {path}')
    return path


def raw_roots(state):
    return [ACQUISITION/'parcels'/state, WORK/'sources'/state]


def raw_cleanup_plan(state, acquired, sha, generation, config, folder=None):
    """Record exact inputs and checksums, never entire acquisition folders."""
    items = {}
    for cfg, source in acquired:
        if source['kind']=='cached':
            continue
        if source['kind']=='pages':
            if snapshot_id(source) != source['_snapshot']:
                raise ValueError('Raw pages changed after normalization; refuse cleanup')
            targets = source['pages']
        else:
            raw = Path(source['receipt']['path'])
            if digest(raw,free=False) != source['receipt']['sha256']:
                raise ValueError('Raw bulk source changed after normalization; refuse cleanup')
            targets = [raw]
            if cfg['kind']=='gdb-zip':
                db = Path(source['path'])
                targets += [x for x in db.rglob('*') if x.is_file() or x.is_symlink()]
        for filename in targets:
            path = scoped_file(filename,raw_roots(state))
            if not path.is_file():
                raise ValueError(f'Acquired input missing before cleanup plan: {path}')
            entry = dict(path=str(path), bytes=path.stat().st_size, sha256=digest(path,free=False), source=cfg['key'])
            if str(path) in items and items[str(path)] != entry:
                raise ValueError('Multiple sources share a cleanup payload')
            items[str(path)] = entry
    generated=[]
    if folder is not None:
        for path in [folder/'merged.geojsonl.gz',folder/'validation.sqlite',
                     folder/'validation.sqlite-journal',folder/'validation.sqlite-wal',folder/'validation.sqlite-shm']:
            if path.exists() or path.is_symlink():
                path=scoped_file(path,[folder])
                generated.append(dict(path=str(path),bytes=path.stat().st_size,sha256=digest(path,free=False),
                                      source='generated-intermediate'))
        temp=folder/'tile-tmp'
        if temp.exists():
            for path in temp.rglob('*'):
                if path.is_file() or path.is_symlink():
                    path=scoped_file(path,[temp])
                    generated.append(dict(path=str(path),bytes=path.stat().st_size,sha256=digest(path,free=False),
                                          source='generated-intermediate'))
    return dict(state=state,generation=generation,archive_sha256=sha,
                config_sha256=stable_hash(config),files=list(items.values()),generated=generated,created=now())


def verify_completed_archive(archive, receipt):
    if (not archive.is_file() or archive.is_symlink() or archive.stat().st_size != receipt['bytes']
            or digest(archive,free=False) != receipt['sha256']):
        raise ValueError('Verified archive missing or changed; raw data not removed')
    proof = receipt['validation']
    counts = receipt['accounting']
    omissions = counts.get('documented_tile_omission', 0)
    if omissions:
        review = receipt.get('review', {})
        if (review.get('decision') != 'pass' or review.get('archive_sha256') != receipt['sha256']
                or review.get('accepted_missing_parcels') != omissions
                or proof.get('missing_source_ids') != omissions
                or proof.get('expected_source_ids') != receipt['features'] + omissions
                or proof.get('extra_source_ids') != 0):
            raise ValueError('Missing parcel IDs require an exact archive-bound user acceptance')
        report = scoped_file(review['gap_report'], [archive.parent / 'generations' / receipt['generation']])
        if digest(report, free=False) != review.get('gap_report_sha256'):
            raise ValueError('Accepted missing-parcel report changed')
        gaps = json.loads(report.read_text())
        ids = [entry['tile_id'] for entry in gaps.get('missing', [])]
        if (gaps.get('archive_sha256') != receipt['sha256'] or gaps.get('missing_count') != omissions
                or len(ids) != omissions or len(set(ids)) != omissions or gaps.get('extra_count') != 0):
            raise ValueError('Accepted missing-parcel report does not match the exception')
    if (proof.get('integrity')!='ok' or proof.get('verified_source_ids')!=receipt['features']
            or counts.get('drawable')!=receipt['features']
            or sum(counts.values())!=receipt['source_records']
            or counts.get('overlap_conflict',0)):
        raise ValueError('Verified archive/source accounting mismatch')
    if sum(sum(v.values()) for v in receipt['per_source'].values())!=receipt['source_records']:
        raise ValueError('Per-source accounting mismatch')
    for key, src in receipt['sources'].items():
        if sum(receipt['per_source'][key].values()) != src['receipt']['records']:
            raise ValueError('Source receipt count mismatch')
    with sqlite3.connect(archive.as_uri()+'?mode=ro&immutable=1',uri=True) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            raise ValueError('Archive integrity changed')
        meta=dict(db.execute('SELECT name,value FROM metadata'))
        if (meta.get('minzoom'),meta.get('maxzoom'))!=('12','16') or [l['id'] for l in json.loads(meta['json'])['vector_layers']]!=['parcels']:
            raise ValueError('Archive layer or zoom contract changed')
        zooms=dict(db.execute('SELECT zoom_level,count(*) FROM tiles GROUP BY zoom_level'))
        if (set(zooms)!=set(range(12,17)) or sum(zooms.values())!=proof['tiles'] or
                zooms[16]!=proof['maxzoom_tiles_checked'] or
                zooms!={int(k):v for k,v in proof['tiles_by_zoom'].items()}):
            raise ValueError('Archive tile count changed')


def verified_cache(state,cfg,receipt):
    src=receipt.get('sources',{}).get(cfg['key'],{})
    ref=src.get('normalized_cache')
    if not ref or ref.get('config_sha256')!=stable_hash(cfg):
        return None
    root=WORK/'builds'/state/'normalized-sources'/cfg['key']
    complete=scoped_file(ref['path'],[root])
    if digest(complete,free=False)!=ref['sha256']:
        raise ValueError('Normalized cache receipt changed')
    norm=json.loads(complete.read_text())
    if norm['source_snapshot']!=ref['snapshot'] or norm['counts']['read']!=src['receipt']['records']:
        raise ValueError('Normalized cache accounting changed')
    for path in norm['shards']:
        shard=scoped_file(path,[root])
        checkpoint=scoped_file(shard.with_name(shard.name.split('.')[0]+'.json'),[root])
        ck=json.loads(checkpoint.read_text())
        if ck['signature']!=norm['signature'] or digest(shard,free=False)!=ck['sha256']:
            raise ValueError('Normalized cache shard changed')
    return dict(kind='cached',receipt=norm['source'],_snapshot=norm['source_snapshot'],_normalized=norm,
                _cache_ref=ref)


def cleanup_verified(state,config,root,archive,receipt):
    """Re-validate a saved archive before any raw-file deletion; resumable after interruption."""
    guard(free=False)
    if receipt.get('coverage',{}).get('source_errors'):
        return dict(phase='held-source-errors',removed_bytes=0)
    if receipt.get('config_sha256')!=stable_hash(config) or receipt.get('worker_version')!=VERSION:
        raise ValueError('Cleanup manifest does not match current verified build')
    if not re.fullmatch(r'[0-9a-f]{24}',receipt['generation']):
        raise ValueError('Invalid verified build generation')
    folder=root/'generations'/receipt['generation']
    plan_path=folder/'cleanup-plan.json'
    if digest(plan_path,free=False)!=receipt['cleanup_plan_sha256']:
        raise ValueError('Cleanup plan changed; no cleanup performed')
    plan=json.loads(plan_path.read_text())
    if (plan['state']!=state or plan['generation']!=receipt['generation']
            or plan['archive_sha256']!=receipt['sha256'] or plan['config_sha256']!=stable_hash(config)):
        raise ValueError('Cleanup plan is not bound to this verified state archive')
    progress_path=folder/'cleanup-receipt.json'
    progress=json.loads(progress_path.read_text()) if progress_path.exists() else None
    if progress and progress.get('plan_sha256')!=receipt['cleanup_plan_sha256']:
        raise ValueError('Cleanup receipt does not match verified plan')
    if progress and progress.get('phase')=='complete':
        # Once cleanup is complete, avoid rehashing multi-GB archives each timer pass.
        # A changed/missing archive still requires full verification; no more files are deleted.
        if (not archive.is_file() or archive.is_symlink() or archive.stat().st_size!=receipt['bytes']
                or archive.stat().st_mtime_ns!=progress.get('archive_mtime_ns')):
            verify_completed_archive(archive,receipt)
        return progress
    verify_completed_archive(archive,receipt)
    # Preflight every exact input and generated duplicate before deleting anything.
    def targets():
        for entry in plan['files']:
            yield entry,scoped_file(entry['path'],raw_roots(state))
        for entry in plan.get('generated',[]):
            path=scoped_file(entry['path'],[folder])
            if path.parent!=folder and not path.is_relative_to(folder/'tile-tmp'):
                raise ValueError('Generated cleanup outside approved temporary paths')
            if path.parent==folder and path.name not in ('merged.geojsonl.gz','validation.sqlite',
                    'validation.sqlite-journal','validation.sqlite-wal','validation.sqlite-shm'):
                raise ValueError('Generated cleanup target is not expendable')
            yield entry,path
    if progress is None:
        for entry,target in targets():
            if not target.is_file() or target.stat().st_size!=entry['bytes'] or digest(target,free=False)!=entry['sha256']:
                raise ValueError(f'Raw source changed or missing before cleanup: {target}')
        progress=dict(phase='cleaning',plan_sha256=receipt['cleanup_plan_sha256'],removed_bytes=0,removed_files=0,
                      started=now())
        write_json(progress_path,progress)
    state_status(state,'cleaning-verified-inputs',features=receipt['features'])
    removed_bytes=removed_files=0
    raw_bytes=0
    for entry,target in targets():
        guard(free=False)
        if target.exists():
            # Check again in case a prior completed/changed acquisition is now at the same path.
            if target.stat().st_size!=entry['bytes'] or digest(target,free=False)!=entry['sha256']:
                raise ValueError(f'Raw input changed during cleanup: {target}')
            target.unlink()
        removed_bytes+=entry['bytes']
        removed_files+=1
        if entry['source']!='generated-intermediate':
            raw_bytes+=entry['bytes']
    progress.update(phase='complete',removed_files=removed_files,removed_bytes=removed_bytes,raw_bytes=raw_bytes,
                    archive_mtime_ns=archive.stat().st_mtime_ns,completed=now())
    write_json(progress_path,progress)
    return progress


def render_verified(state, normalized, folder, coverage):
    # Minnesota already failed at detail 14 in the v3 run. Other states retain
    # the established Western settings unless a missing-ID failure occurs.
    details = (16,) if state == 'mn' else (14, 16)
    candidate = folder / 'candidate.mbtiles'
    temporary = folder / 'tile-tmp'
    for detail in details:
        guard()
        state_status(state, 'building', features=normalized['written'], full_detail=detail, coverage=coverage)
        # Only this generation's expendable candidate is replaced.
        candidate.unlink(missing_ok=True)
        candidate.with_name('candidate.mbtiles-journal').unlink(missing_ok=True)
        if temporary.exists():
            shutil.rmtree(temporary)
        temporary.mkdir()
        args = [str(LOCAL / 'bin/tippecanoe'), '--force', '-o', str(candidate), '-l', 'parcels',
                '-Z', '12', '-z', '16', '--use-attribute-for-id=aem_id', '--no-feature-limit',
                '--no-tile-size-limit', '--no-tiny-polygon-reduction', '--no-line-simplification',
                f'--full-detail={detail}', '-n', state.upper()+' parcels', '-t', str(temporary)]
        command(args, folder / 'build.log', inputs=normalized['shards'])
        state_status(state, 'validating', features=normalized['written'], full_detail=detail)
        try:
            checks = validate(candidate, normalized, folder, detail=detail)
            return candidate, checks
        except TileCoverageError as exc:
            if exc.extra or detail == details[-1]:
                raise
            print(now(), state, f'{exc.missing} missing IDs at detail {detail}; retrying at detail 16', flush=True)
    raise AssertionError('No tile precision attempt')


def build(state, config, counties):
    root = WORK / 'builds' / state
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / f'{state}-parcels.manifest.json'
    archive = root / f'{state}-parcels.mbtiles'
    prior = json.loads(manifest.read_text()) if manifest.exists() else None
    if prior and prior.get('worker_version')==VERSION:
        if prior.get('config_sha256')==stable_hash(config) and not prior.get('coverage',{}).get('source_errors'):
            progress=cleanup_verified(state,config,root,archive,prior)
            state_status(state,'ready-for-review',archive=str(archive),features=prior['features'],
                         coverage=prior['coverage'],cleanup=progress['phase'],reclaimed_bytes=progress['removed_bytes'])
            return
        # A changed configuration can reuse verified per-source caches. Verify the
        # previous archive before trusting any cache provenance.
        verify_completed_archive(archive,prior)
    acquired, errors = [], {}
    enabled = [c for c in config['sources'] if c.get('enabled', True)]
    for cfg in enabled:
        try:
            guard()
            state_status(state, 'checking-source', source=cfg['key'])
            source=None
            refresh_counties = (prior or {}).get('coverage',{}).get('county_assignment_refresh',{}).get('status') == 'pending-first-update'
            if (prior and not prior.get('coverage',{}).get('county_boundary_sha256')
                    and (root/'identifier-review/county-identifier-resolution.json').is_file()):
                refresh_counties = True
            if (prior and prior.get('worker_version')==VERSION
                    and not prior.get('coverage',{}).get('source_errors') and not refresh_counties):
                try:
                    source=verified_cache(state,cfg,prior)
                except (OSError,ValueError,KeyError) as exc:
                    print(state,cfg['key'],'cached input unavailable; reacquiring:',exc,flush=True)
            if source is None:
                source=acquire(state,cfg)
                source['_snapshot']=snapshot_id(source)
            acquired.append((cfg,source))
        except Paused:
            raise
        except Exception as exc:
            errors[cfg['key']] = f'{type(exc).__name__}: {exc}'
    if not acquired:
        details = dict(state=state, missing_counties=len(counties), unknown_county_records=0,
                       county_report={c:dict(name=n,status='missing') for c,n in counties.items()},
                       source_errors=errors, reason=config.get('reason','No configured source succeeded'))
        write_json(root / 'coverage.json', details)
        state_status(state, 'blocked-source', reason=details['reason'], source_errors=errors,
                     missing_counties=len(counties))
        return

    locator = None
    boundary_error = None
    try:
        locator = CountyLocator(state,counties)
    except Paused:
        raise
    except Exception as exc:
        boundary_error = f'{type(exc).__name__}: {exc}'
        print(state,'Census county fallback unavailable:',boundary_error,flush=True)
    boundary_hash = locator.sha256 if locator else None
    generation = stable_hash([VERSION, config, counties, boundary_hash, [(c['key'],s['_snapshot']) for c,s in acquired]])[:24]
    folder = root / 'generations' / generation
    folder.mkdir(parents=True, exist_ok=True)
    successful = []
    for cfg, source in acquired:
        # Generation-specific normalization can resume without changing raw files.
        # Invalid geometry is a hard source failure; never silently remove those records.
        try:
            if source['kind']=='cached':
                n=source['_normalized']
            else:
                path=root/'normalized-sources'/cfg['key']/stable_hash([VERSION,cfg,source['_snapshot'],boundary_hash])[:24]
                n=source_normalize(state,cfg,source,counties,path,source['_snapshot'],locator)
                source['_cache_ref']=dict(path=str(path/'complete.json'),sha256=digest(path/'complete.json'),
                                          config_sha256=stable_hash(cfg),snapshot=source['_snapshot'])
            successful.append((cfg,n))
        except Paused:
            raise
        except Exception as exc:
            errors[cfg['key']] = f'{type(exc).__name__}: {exc}'

    if not successful:
        raise ValueError('No acquired source normalized successfully: ' + json.dumps(errors))
    if (errors and prior and prior.get('worker_version')==VERSION and prior.get('generation')==generation
            and prior.get('coverage',{}).get('source_errors')==errors
            and set(prior.get('sources',{}))=={c['key'] for c,n in successful}):
        state_status(state,'ready-for-review',archive=str(archive),features=prior['features'],
                     coverage=prior['coverage'],cleanup='held-source-errors',reclaimed_bytes=0)
        return

    normalized = consolidate(state, successful, counties, folder)
    reports = normalized['county_report']
    coverage = dict(total_counties=len(counties),
                    represented_counties=sum(v['drawable_records'] > 0 for v in reports.values()),
                    missing_counties=[c for c,v in reports.items() if not v['drawable_records']],
                    unassigned_drawable_records=normalized['unknown_county_records'],
                    overlap_conflicts=normalized['counts'].get('overlap_conflict',0),
                    source_errors=errors, county_boundary_sha256=boundary_hash, county_boundary_error=boundary_error, complete_statewide=False,
                    statement='County representation does not establish complete parcel coverage.')
    write_json(root / 'coverage.json', dict(state=state, **coverage, county_report=reports))
    if coverage['overlap_conflicts']:
        raise ValueError('Cross-source parcel ID/geometry conflicts require resolution; see coverage.json')
    candidate, checks = render_verified(state, normalized, folder, coverage)
    sha256 = digest(candidate)
    guard()
    cleanup_plan_sha256=None
    if not errors:
        plan=raw_cleanup_plan(state,acquired,sha256,generation,config,folder)
        plan_path=folder/'cleanup-plan.json'
        write_json(plan_path,plan)
        cleanup_plan_sha256=digest(plan_path,free=False)
    # Preserve an older candidate when replacing an archive only after verification.
    if archive.exists():
        previous = root / 'previous'
        previous.mkdir(exist_ok=True)
        tag = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        if manifest.exists():
            shutil.copy2(manifest, previous / f'{tag}.manifest.json')
        # Hard-link previous archive without duplicating disk space.
        os.link(archive, previous / f'{tag}.mbtiles')
    with candidate.open('rb') as stream:
        os.fsync(stream.fileno())
    candidate.replace(archive)
    fd=os.open(str(root),os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    receipt = dict(state=state, generation=generation, worker_version=VERSION, layer='parcels', sourceLayer='parcels',
        minzoom=12, maxzoom=16, stage='local build; awaiting review', archive=str(archive),
        bytes=archive.stat().st_size, sha256=sha256, features=normalized['written'], source_records=normalized['read'],
        coverage=coverage, accounting=normalized['counts'], per_source=normalized['per_source'], worker_release=RELEASE,
        required_attribute_gaps=normalized['attribute_gaps'], owner_name_required=False,
        sources={c['key']:dict(receipt=n['source'], coverage=c['coverage'],
                   attribute_gaps=n['attribute_gaps'], native_fields=n['native_fields'], normalization_counts=n['counts'],
                   normalized_cache=next(src['_cache_ref'] for cfg,src in acquired if cfg['key']==c['key']))
                   for c,n in successful},
        validation=checks, completed=now(),raw_data_policy='delete verified raw inputs only; keep normalized compressed cache',
        cleanup_plan_sha256=cleanup_plan_sha256, config_sha256=stable_hash(config))
    write_json(manifest,receipt)
    progress=cleanup_verified(state,config,root,archive,receipt)
    state_status(state,'ready-for-review',archive=str(archive),features=normalized['written'],
                 coverage=coverage,cleanup=progress['phase'],reclaimed_bytes=progress['removed_bytes'])


STATE_NAMES = dict(ia='Iowa', il='Illinois', **{'in':'Indiana'}, ks='Kansas', mi='Michigan',
                   mn='Minnesota', mo='Missouri', nd='North Dakota', ne='Nebraska',
                   oh='Ohio', sd='South Dakota', wi='Wisconsin')


def discover_sources(config, counties, states):
    """Inventory public ArcGIS catalog candidates for every jurisdiction without enabling them."""
    output = WORK / 'discovery'
    output.mkdir(parents=True, exist_ok=True)
    for state in states:
        state_dir = output / state
        state_dir.mkdir(exist_ok=True)
        configured = {s['url'] for s in config[state]['sources']}
        consecutive_errors=0
        for code,name in sorted(counties[state].items()):
            guard()
            path = state_dir / (code + '.json')
            if path.exists():
                old = json.loads(path.read_text())
                # Resume completed searches, not failed requests.
                if old.get('phase') == 'searched':
                    continue
            county = name.removesuffix(' County')
            query = f'"{county}" AND "{STATE_NAMES[state]}" AND (parcel OR cadastral) AND (type:"Feature Service" OR type:"Map Service") AND access:public'
            try:
                url = 'https://www.arcgis.com/sharing/rest/search?' + urllib.parse.urlencode(
                    dict(q=query, f='json', num=30, sortField='modified', sortOrder='desc'))
                data = fetch(url,attempts=2)
                consecutive_errors=0
                candidates = []
                for item in data.get('results', []):
                    endpoint = item.get('url','')
                    if not isinstance(endpoint,str) or not endpoint.startswith('https://'):
                        continue
                    candidates.append(dict(title=item.get('title'), owner=item.get('owner'),
                        item_id=item.get('id'), url=endpoint, modified=item.get('modified'),
                        tags=item.get('tags'), access_information=item.get('accessInformation'),
                        license_info=item.get('licenseInfo'), already_configured=endpoint in configured,
                        status='candidate-only; verify official publisher, coverage, reuse rights, layer and fields'))
                write_json(path,dict(state=state,county_fips=code,county=name,phase='searched',query=query,
                                    total_catalog_matches=data.get('total'), next_start=data.get('nextStart'),
                                    candidates=candidates, checked=now()))
            except Paused:
                raise
            except Exception as exc:
                write_json(path,dict(state=state,county_fips=code,county=name,phase='error',reason=str(exc),checked=now()))
                consecutive_errors+=1
            print(state, code, name, 'catalog search recorded', flush=True)
            if consecutive_errors>=5:
                print(state,'Catalog temporarily unavailable; continue configured acquisition; retry discovery on next pass.',flush=True)
                break
            time.sleep(.35)
        receipts=[json.loads(f.read_text()) for f in state_dir.glob('*.json') if f.stem.isdigit()]
        write_json(output / f'{state}-summary.json',dict(state=state,county_total=len(counties[state]),
            searches_completed=sum(r['phase']=='searched' for r in receipts),
            candidate_count=sum(len(r.get('candidates',[])) for r in receipts),
            no_match=[r['county_fips'] for r in receipts if r['phase']=='searched' and not r['candidates']],
            errors=[r['county_fips'] for r in receipts if r['phase']=='error']))
    print('Candidate inventory saved to',output,'; discovered leads are not automatically enabled.',flush=True)


def run_queue(config,counties,order):
    for state in order:
        try:
            guard(free=False)
            # Complete verified cleanup even below free-space reserve before searching more.
            root=WORK/'builds'/state
            manifest=root/f'{state}-parcels.manifest.json'
            old=json.loads(manifest.read_text()) if manifest.exists() else {}
            if (old.get('worker_version')==VERSION and old.get('config_sha256')==stable_hash(config[state])
                    and not old.get('coverage',{}).get('source_errors')):
                build(state,config[state],counties[state])
                summary=WORK/'discovery'/f'{state}-summary.json'
                done=json.loads(summary.read_text()).get('searches_completed',0) if summary.exists() else 0
                if done<len(counties[state]):
                    guard()
                    discover_sources(config,counties,[state])
                continue
            guard()
            state_status(state,'discovering-sources')
            discover_sources(config,counties,[state])
            build(state,config[state],counties[state])
        except Paused as exc:
            state_status(state,'paused',reason=str(exc))
            return
        except Exception as exc:
            state_status(state,'error',reason=f'{type(exc).__name__}: {exc}')
    print(now(),'Queue pass finished; see status and coverage reports',flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--record-service-failure', action='store_true')
    parser.add_argument('--state', choices=STATES)
    parser.add_argument('--check-config', action='store_true')
    parser.add_argument('--self-test', action='store_true', help='Run offline regression tests without acquiring data')
    parser.add_argument('--discover', action='store_true', help='Find county catalog candidates without building')
    args = parser.parse_args()
    config, counties = load_configuration()
    if args.self_test:
        import shapely
        import pyogrio
        import pyproj
        from mapbox_vector_tile.Mapbox import vector_tile_pb2
        if not hasattr(shapely, 'make_valid') or not hasattr(shapely, 'force_2d'):
            raise RuntimeError('Shapely 2.x required')
        subprocess.run([str(LOCAL / 'bin/tippecanoe'), '--version'], check=True)
        subprocess.run([sys.executable, str(LOCAL / 'test_parcel_worker.py')], check=True)
        return
    if args.check_config:
        print('Configuration valid:', sum(len(c) for c in counties.values()), 'jurisdictions,',
              sum(len(v['sources']) for v in config.values()), 'configured sources')
        return
    storage(free=False)
    actual = subprocess.check_output(['findmnt','-n','-o','UUID','--target',str(MOUNT)],text=True).strip()
    if actual != UUID:
        raise Paused('Wrong filesystem mounted at processing SSD path')
    if args.record_service_failure:
        result = os.environ.get('SERVICE_RESULT','unknown')
        if result != 'success':
            active = {'discovering-sources','checking-source','acquiring','normalizing','building','validating','cleaning-verified-inputs'}
            for state in STATES:
                path = WORK / 'status' / f'{state}.json'
                if path.exists():
                    previous = json.loads(path.read_text())
                    if previous.get('phase') in active:
                        state_status(state, 'error', reason=f'Service stopped: {result}', interrupted_phase=previous['phase'])
        return
    if args.status:
        for state in STATES:
            path = WORK / 'status' / f'{state}.json'
            data = json.loads(path.read_text()) if path.exists() else dict(state=state,phase='not-started')
            phase, details = reviewed_status(state,data['phase'],{k:v for k,v in data.items() if k!='phase'})
            print(json.dumps(dict(details,phase=phase),indent=2))
        return
    guard(free=False)
    for name in ('tmp','status','sources','builds'):
        (WORK/name).mkdir(parents=True,exist_ok=True)
    os.environ.update(TMPDIR=str(WORK/'tmp'), SQLITE_TMPDIR=str(WORK/'tmp'),
                      CPL_TMPDIR=str(WORK/'tmp'), GDAL_CACHEMAX='64', OMP_NUM_THREADS='1')
    import tempfile
    tempfile.tempdir = str(WORK/'tmp')
    lock = (WORK/'worker.lock').open('a')
    try:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        print('Parcel worker is already running',flush=True)
        return
    if args.discover:
        discover_sources(config, counties, [args.state] if args.state else STATES)
        return
    order = [args.state] if args.state else ['in','mn','wi','nd','ne','oh','ia','il','ks','mi','mo','sd']
    run_queue(config,counties,order)

if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main()
    except Paused as exc:
        print(str(exc),flush=True)
