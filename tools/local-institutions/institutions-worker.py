#!/usr/bin/env python3
"""Standalone Midwest institutions acquisition and offline build worker; no AI calls."""
import argparse
import collections
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = '1.1.0'
CODE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
UUID = '659a5ffc-7124-4da1-b7ab-873c8e97c14c'
MOUNT = Path('/media/ryan') / UUID
WORK = MOUNT / 'AEM/local/state/acquisition/historic-institutions'
LEGACY_WORK = MOUNT / 'AEM/local/state/acquisition/institutions-worker'
DATA = MOUNT / 'AEM/historic-institutions'
LAYER_NAME = 'Historic Institutions'
LOCAL = Path(__file__).resolve().parent
STATE_CODES = ('ia', 'il', 'in', 'ks', 'mi', 'mn', 'mo', 'nd', 'ne', 'oh', 'sd', 'wi')
CATEGORIES = ('psychiatric_institution', 'asylum', 'jail', 'prison')
SITE_STATUS = ('current', 'closed', 'abandoned', 'repurposed', 'demolished')
STOP = False
LAST_REQUEST = 0.0


class Paused(RuntimeError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()


def value_hash(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = canonical(value) + b'\n'
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', suffix='.part', delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    temporary.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def storage(config, reserve=True):
    if not MOUNT.is_mount() or not os.access(MOUNT, os.W_OK):
        raise Paused('Second SSD is unavailable or not writable; worker stopped')
    mounts = subprocess.check_output(['findmnt', '-rn', '-T', str(MOUNT), '-o', 'UUID'], text=True).split()
    if UUID not in mounts:
        raise Paused('Second SSD UUID does not match; worker stopped')
    # No alternate output root can silently redirect processing to the main SSD.
    for root in (WORK, DATA):
        parent = root
        while not parent.exists():
            parent = parent.parent
        if parent.resolve().stat().st_dev != MOUNT.stat().st_dev or not parent.resolve().is_relative_to(MOUNT.resolve()):
            raise Paused('Processing and dataset directories must be on the second SSD')
    free = shutil.disk_usage(MOUNT).free
    if free < 15_000_000_000:
        print('WARNING: second SSD has less than 15 GB available', file=sys.stderr, flush=True)
    if reserve and free < config['acquisition']['reserve_free_bytes']:
        raise Paused('Second SSD below the configured 25 GB reserve; worker paused')
    return free


def guard(config, network=False):
    storage(config)
    if STOP or (WORK / 'pause').exists():
        raise Paused('Worker paused; retained source pages and previous builds are preserved')
    if network and (LOCAL / 'state/offline').exists():
        raise Paused('AEM offline mode blocks acquisition; offline build remains available')


def status(code, phase, **details):
    row = dict(state=code, phase=phase, updated=now(), **details)
    write_json(WORK / 'status' / f'{code}.json', row)
    print(json.dumps(row, ensure_ascii=False), flush=True)


def config_load(path):
    config = read_json(path)
    if config.get('schema_version') != 1 or set(config.get('states', {})) != set(STATE_CODES):
        raise ValueError('Expected the twelve Midwest states and schema_version 1')
    if (config.get('dataset'), config.get('source_layer'), config.get('discovery_group')) != (
            'historic-institutions', 'historic_institutions', 'historicInstitutions'):
        raise ValueError('Dataset identifiers do not match the institutions contract')
    b = config['build']
    if not 0 <= b['minzoom'] <= b['maxzoom'] <= 18 or not 8 <= b['full_detail'] <= 16:
        raise ValueError('Invalid build zoom/detail settings')
    if (b.get('geometry'), b.get('format'), b.get('drop_features'), b.get('cluster')) != ('Point', 'mbtiles', False, False):
        raise ValueError('Only lossless, unclustered point MBTiles builds are supported')
    policy = config['review_policy']
    for key in ['all_inclusions_require_explicit_record_review',
                'current_facilities_require_explicit_current_approval', 'unknown_current_status_blocks_inclusion']:
        if policy.get(key) is not True:
            raise ValueError('Required explicit-review policy cannot be disabled')
    a = config['acquisition']
    if not 1 <= a['page_size'] <= 1000 or not 1 <= a['entity_batch_size'] <= 50:
        raise ValueError('Invalid source page size')
    if b.get('threads') != 1 or b.get('preserve_source_fields') is not True or b.get('validate_every_maxzoom_feature_id') is not True:
        raise ValueError('Single renderer thread, native source retention and ID verification are required')
    if not 1 <= a['attempts'] <= 5 or not 1 <= a['request_timeout_seconds'] <= 60:
        raise ValueError('Invalid network retry settings')
    if a['reserve_free_bytes'] < 15_000_000_000 or a['request_interval_seconds'] < 1:
        raise ValueError('Storage reserve and source request pacing must be preserved')
    wd = config['sources']['wikidata']
    if wd.get('discovery_method') not in ('sparql', 'wikipedia_categories'):
        raise ValueError('Unsupported source discovery method')
    if not 0 <= config['sources']['wikipedia']['maximum_category_depth'] <= 4:
        raise ValueError('Category discovery depth must be bounded to 0–4')
    for state, items in wd['additional_items'].items():
        if state not in STATE_CODES or not isinstance(items, list):
            raise ValueError('Invalid additional Wikidata item list')
        for item in items:
            if not re.fullmatch(r'Q[1-9][0-9]*', item['qid']) or item['family'] not in (
                    'psychiatric_institution', 'correctional_institution'):
                raise ValueError('Invalid additional item identity/family')
    for stream in wd['discovery_streams']:
        if not re.fullmatch(r'[a-z][a-z-]*', stream['key']) or not re.fullmatch(r'Q[1-9][0-9]*', stream['root_class']):
            raise ValueError('Invalid source stream identity')
    return config


def wait_interruptible(seconds, config, network=False):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        guard(config, network=network)
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))


def checked_url(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Source and evidence URLs must be absolute HTTPS URLs')
    return url


def fetch_json(path, url, params, config):
    """Checksum-bound retained page; a failed request is never treated as an empty result."""
    global LAST_REQUEST
    url = checked_url(url)
    params = {str(k): str(v) for k, v in params.items()}
    request = dict(url=url, parameters=params)
    receipt = path.with_suffix('.receipt.json')
    if path.exists() or receipt.exists():
        if not path.is_file() or not receipt.is_file():
            raise ValueError(f'Incomplete retained page {path}; retain it and start --refresh')
        saved = read_json(receipt)
        if saved['request'] != request or file_hash(path) != saved['sha256']:
            raise ValueError(f'Retained source checksum/request mismatch: {path}')
        return read_json(path)
    options = config['acquisition']
    for attempt in range(options['attempts']):
        guard(config, network=True)
        delay = options['request_interval_seconds'] - (time.monotonic() - LAST_REQUEST)
        if delay > 0:
            wait_interruptible(delay, config, network=True)
        req = urllib.request.Request(url + '?' + urllib.parse.urlencode(params), headers={
            'User-Agent': options['user_agent'], 'Accept': 'application/json, application/sparql-results+json'})
        try:
            LAST_REQUEST = time.monotonic()
            with urllib.request.urlopen(req, timeout=options['request_timeout_seconds']) as response:
                checked_url(response.url)
                body = bytearray()
                while True:
                    guard(config, network=True)
                    block = response.read(65536)
                    if not block:
                        break
                    body.extend(block)
                    if len(body) > options['maximum_response_bytes']:
                        raise ValueError('Source response exceeds the configured limit')
                headers = {key: response.headers.get(key) for key in ['ETag', 'Last-Modified', 'Content-Type']}
            data = json.loads(body)
            if not isinstance(data, dict) or data.get('error') or data.get('errors'):
                raise ValueError(f'Source returned an API error: {str(data)[:350]}')
            path.parent.mkdir(parents=True, exist_ok=True)
            # Preserve the original response, including native claims and references.
            part = path.with_suffix('.part')
            with part.open('wb') as out:
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
            part.replace(path)
            write_json(receipt, dict(request=request, acquired=now(), bytes=len(body),
                                     sha256=file_hash(path), response_headers=headers))
            return data
        except Paused:
            raise
        except (OSError, ValueError) as error:
            if attempt + 1 == options['attempts']:
                raise RuntimeError(f'Acquisition failed after {attempt + 1} attempts: {error}') from error
            retry = min(30, 2 ** (attempt + 1))
            if isinstance(error, urllib.error.HTTPError):
                if error.code in (400, 401, 403, 404):
                    raise RuntimeError(f'Source HTTP {error.code}: {url}') from error
                try:
                    retry = min(60, max(retry, int(error.headers.get('Retry-After', retry))))
                except ValueError:
                    pass
            print(f'Retrying {urllib.parse.urlparse(url).hostname} after {type(error).__name__}', flush=True)
            wait_interruptible(retry, config, network=True)


def discovery_query(state_qid, stream, cursor, page_size):
    pattern = stream.get('english_pattern')
    text = ''
    if pattern:
        text = ('?item rdfs:label|schema:description ?text . '
                'FILTER(LANG(?text) = "en" && REGEX(STR(?text), ' + json.dumps(pattern) + ', "i"))')
    after = '' if not cursor else f'FILTER(STR(?item) > "http://www.wikidata.org/entity/{cursor}")'
    return f'''PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX schema: <http://schema.org/>
SELECT DISTINCT ?item WHERE {{
 ?item wdt:P31/wdt:P279* wd:{stream['root_class']} .
 ?item wdt:P131* wd:{state_qid} .
 {text}
 {after}
}} ORDER BY STR(?item) LIMIT {page_size}'''


def discover_sparql(code, directory, config):
    wd = config['sources']['wikidata']
    found = collections.defaultdict(set)
    for stream in wd['discovery_streams']:
        cursor = ''
        page = 0
        stream_seen = set()
        while True:
            guard(config, network=True)
            query = discovery_query(config['states'][code]['wikidata'], stream, cursor,
                                    config['acquisition']['page_size'])
            payload = fetch_json(directory / stream['key'] / f'{page:05d}.json', wd['sparql_endpoint'],
                                 {'query': query, 'format': 'json'}, config)
            if payload.get('head', {}).get('vars') != ['item'] or not isinstance(payload.get('results', {}).get('bindings'), list):
                raise ValueError('SPARQL response is missing the requested item inventory')
            rows = payload['results']['bindings']
            ids = []
            for row in rows:
                item = row.get('item', {})
                match = re.fullmatch(r'https?://www\.wikidata\.org/entity/(Q[1-9][0-9]*)', item.get('value', ''))
                if item.get('type') != 'uri' or not match:
                    raise ValueError('SPARQL returned an invalid item identity')
                ids.append(match[1])
            if ids != sorted(set(ids)) or any(qid <= cursor or qid in stream_seen for qid in ids):
                raise ValueError('Duplicate, unordered or nonadvancing source inventory')
            stream_seen.update(ids)
            for qid in ids:
                found[qid].add(stream['family'])
            print(code, stream['key'], 'discovered', len(stream_seen), flush=True)
            if len(rows) < config['acquisition']['page_size']:
                break
            cursor = ids[-1]
            page += 1
    for item in wd['additional_items'].get(code, []):
        found[item['qid']].add(item['family'])
    return {qid: sorted(families) for qid, families in sorted(found.items())}


def discover_categories(code, directory, config):
    """Use bounded facility-category traversal, never article text, as discovery leads."""
    options = config['sources']['wikipedia']
    found = collections.defaultdict(set)
    leads = collections.defaultdict(list)
    unresolved = []
    denied = re.compile(r'people|prisoners|inmates|wardens|escapes|executions|suicides|deaths|burials|staff|physicians|lists of', re.I)
    facility = re.compile(r'hospital|asylum|prison|jail|penitenti|correctional|detention', re.I)
    for index, root in enumerate(options['roots']):
        title = 'Category:' + root['title'].format(state=config['states'][code]['name'])
        queue = collections.deque([(title, 0)])
        visited = set()
        while queue:
            category, depth = queue.popleft()
            if category in visited:
                continue
            visited.add(category)
            token = None
            tokens = set()
            page = 0
            while True:
                params = dict(action='query', generator='categorymembers', gcmtitle=category,
                    gcmnamespace='0|14', gcmtype='page|subcat', gcmlimit=200,
                    prop='pageprops', ppprop='wikibase_item', format='json', formatversion=2, maxlag=5)
                if token:
                    params['gcmcontinue'] = token
                key = value_hash(category)[:16]
                payload = fetch_json(directory / f'{index}-{key}' / f'{page:04d}.json',
                                     options['endpoint'], params, config)
                if 'batchcomplete' not in payload and 'continue' not in payload:
                    raise ValueError('Category response has no completion/continuation marker')
                pages = payload.get('query', {}).get('pages', [])
                if not isinstance(pages, list):
                    raise ValueError('Invalid category page schema')
                seen_pages = set()
                for item in pages:
                    if item.get('pageid') in seen_pages or item.get('ns') not in (0, 14) or not item.get('title'):
                        raise ValueError('Invalid/duplicate category member')
                    seen_pages.add(item['pageid'])
                    if item['ns'] == 14:
                        if depth < options['maximum_category_depth'] and facility.search(item['title']) and not denied.search(item['title']):
                            queue.append((item['title'], depth + 1))
                        continue
                    qid = item.get('pageprops', {}).get('wikibase_item')
                    lead = dict(title=item['title'], pageid=item['pageid'], category=category,
                                family=root['family'], requires_psychiatric_text=root.get('requires_psychiatric_text', False))
                    if not isinstance(qid, str) or not re.fullmatch(r'Q[1-9][0-9]*', qid):
                        unresolved.append(lead)
                        continue
                    found[qid].add(root['family'])
                    leads[qid].append(lead)
                continuation = payload.get('continue', {}).get('gcmcontinue')
                if not continuation:
                    break
                if continuation in tokens:
                    raise ValueError('Nonadvancing category continuation')
                tokens.add(continuation)
                token = continuation
                page += 1
            print(code, category, 'candidate items', len(found), flush=True)
    write_json(directory / 'leads.json', dict(items=dict(leads), unresolved=unresolved,
        skipped_category_policy='Bounded facility categories only; person-related categories excluded',
        metadata_license=options['metadata_license'], source=options['endpoint']))
    for item in config['sources']['wikidata']['additional_items'].get(code, []):
        found[item['qid']].add(item['family'])
    return {qid: sorted(families) for qid, families in sorted(found.items())}


def discover(code, directory, config):
    method = config['sources']['wikidata']['discovery_method']
    if method == 'wikipedia_categories':
        return discover_categories(code, directory, config)
    if method == 'sparql':
        return discover_sparql(code, directory, config)
    raise ValueError('Unsupported discovery method')


def snapshot_validate(directory, config):
    receipt = read_json(directory / 'snapshot.json')
    if receipt['config_sha256'] != value_hash(config):
        raise ValueError('Source configuration changed; acquire a new snapshot with --refresh')
    if not receipt.get('inventory_rechecked'):
        raise ValueError('Source snapshot has not passed the final inventory check')
    for name, expected in receipt['files'].items():
        path = (directory / name).resolve()
        if not path.is_relative_to(directory.resolve()) or file_hash(path) != expected:
            raise ValueError(f'Source snapshot checksum mismatch: {name}')
    expected_files = {str(p.relative_to(directory)) for p in directory.rglob('*.json') if p.name != 'snapshot.json'}
    if expected_files != set(receipt['files']):
        raise ValueError('Source snapshot file inventory changed')
    if receipt['state'] not in config['states']:
        raise ValueError('Source snapshot has an invalid state identity')
    return receipt


def atomic_link(target, link):
    link.parent.mkdir(parents=True, exist_ok=True)
    temporary = link.with_name(link.name + '.new')
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(os.path.relpath(target, link.parent))
    temporary.replace(link)


def acquire(code, config, refresh=False):
    guard(config, network=True)
    root = WORK / 'sources' / code
    current = root / 'current'
    pending = root / 'pending'
    if current.is_symlink() and not refresh:
        snapshot_validate(current.resolve(), config)
        print(code, 'using verified retained snapshot; --refresh requests a new acquisition', flush=True)
        return current.resolve()
    if pending.is_symlink() and not refresh:
        directory = pending.resolve()
        if read_json(directory / 'config.json') != config:
            raise ValueError('Pending snapshot configuration differs; use --refresh')
    else:
        stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        directory = root / stamp
        directory.mkdir(parents=True)
        write_json(directory / 'config.json', config)
        atomic_link(directory, pending)
    status(code, 'acquiring', snapshot=str(directory))
    boundary = fetch_json(directory / 'boundary.json', config['sources']['boundaries']['endpoint'], {
        'where': f"STATE='{config['states'][code]['fips']}'", 'outFields': 'STATE,STUSAB,NAME',
        'returnGeometry': 'true', 'outSR': '4326', 'f': 'geojson', 'geometryPrecision': '7'}, config)
    boundary_shape(boundary, code, config)
    inventory = discover(code, directory / 'inventory-before', config)
    write_json(directory / 'inventory.json', inventory)
    wd = config['sources']['wikidata']
    ids = sorted(inventory)
    batch_size = config['acquisition']['entity_batch_size']
    all_entities = {}
    for offset in range(0, len(ids), batch_size):
        batch = ids[offset:offset + batch_size]
        payload = fetch_json(directory / 'entities' / f'{offset:06d}.json', wd['entity_endpoint'], {
            'action': 'wbgetentities', 'format': 'json', 'ids': '|'.join(batch),
            'props': 'info|labels|descriptions|aliases|claims|sitelinks', 'maxlag': '5'}, config)
        entities = payload.get('entities')
        if not isinstance(entities, dict) or set(entities) != set(batch):
            raise ValueError('Entity page does not contain exactly its requested IDs')
        for qid, entity in entities.items():
            if entity.get('id') != qid or 'missing' in entity or not entity.get('lastrevid'):
                raise ValueError('Missing, redirected or revisionless source entity: ' + qid)
        all_entities.update(entities)
        status(code, 'acquiring', snapshot=str(directory), downloaded=len(all_entities), expected=len(ids))
    if set(all_entities) != set(inventory):
        raise ValueError('Acquired entities differ from the source inventory')
    after = discover(code, directory / 'inventory-after', config)
    if inventory != after:
        raise ValueError('Source inventory changed during acquisition; retain snapshot and use --refresh')
    files = {str(p.relative_to(directory)): file_hash(p) for p in sorted(directory.rglob('*.json')) if p.name != 'snapshot.json'}
    write_json(directory / 'snapshot.json', dict(state=code, acquired=now(), worker_version=VERSION,
        config_sha256=value_hash(config), inventory_rechecked=True, source_records=len(ids), files=files,
        consistency='ID membership rechecked; entity revisions retained; not a transactional or complete historical inventory'))
    snapshot_validate(directory, config)
    atomic_link(directory, current)
    pending.unlink(missing_ok=True)
    status(code, 'acquired', snapshot=str(directory), source_records=len(ids))
    return directory


def boundary_shape(data, code, config):
    from shapely.geometry import shape
    features = data.get('features', [])
    if data.get('exceededTransferLimit') or len(features) != 1:
        raise ValueError('Expected one complete Census state boundary')
    feature = features[0]
    props = feature.get('properties', {})
    if props.get('STATE') != config['states'][code]['fips'] or props.get('STUSAB', '').lower() != code:
        raise ValueError('Census boundary state identity mismatch')
    geom = shape(feature['geometry'])
    if geom.is_empty or not geom.is_valid or geom.geom_type not in ('Polygon', 'MultiPolygon'):
        raise ValueError('Invalid state boundary; no guessed attribution permitted')
    return geom


def values(entity, prop):
    """Keep all nondeprecated values; ambiguity is handled explicitly by normalization."""
    return [row['mainsnak']['datavalue']['value'] for row in entity.get('claims', {}).get(prop, [])
            if row.get('rank') != 'deprecated' and row.get('mainsnak', {}).get('snaktype') == 'value'
            and 'datavalue' in row['mainsnak']]


def normalize_entity(qid, entity, families, code, boundary, leads=None):
    from shapely.geometry import Point
    label = entity.get('labels', {}).get('en', {}).get('value')
    description = entity.get('descriptions', {}).get('en', {}).get('value')
    aliases = sorted({x['value'] for x in entity.get('aliases', {}).get('en', [])})
    coordinates = values(entity, 'P625')
    unique = {}
    issues = []
    instance_ids = {item.get('id') for item in values(entity, 'P31') if isinstance(item, dict)}
    if instance_ids & {'Q5', 'Q13406463', 'Q4167836', 'Q4167410'}:
        issues.append('not_an_institution_entity')
    if leads and all(item.get('requires_psychiatric_text') for item in leads):
        text = ' '.join([label or '', description or '', *aliases])
        if not re.search(r'psychiatr|mental hospital|mental institution|asylum', text, re.I):
            issues.append('unconfirmed_psychiatric_scope')
    for coord in coordinates:
        if (coord.get('globe') != 'http://www.wikidata.org/entity/Q2' or
                not all(isinstance(coord.get(k), (int, float)) and math.isfinite(coord[k]) for k in ['longitude', 'latitude']) or
                not -180 <= coord['longitude'] <= 180 or not -85.05112878 <= coord['latitude'] <= 85.05112878):
            issues.append('invalid_or_non_earth_coordinate')
            continue
        unique[(coord['longitude'], coord['latitude'])] = coord
    point = None
    if len(unique) == 1 and not issues:
        lon, lat = next(iter(unique))
        if boundary.covers(Point(lon, lat)):
            point = {'type': 'Point', 'coordinates': [lon, lat]}
        else:
            issues.append('coordinate_outside_source_state')
    elif len(unique) > 1:
        issues.append('multiple_source_coordinates')
    elif not coordinates:
        issues.append('missing_coordinate')
    if not label:
        issues.append('missing_english_name')
    if len(families) != 1:
        issues.append('conflicting_institution_families')
    if issues:
        point = None
    references = set()
    for prop in ['P31', 'P625', 'P571', 'P576', 'P1435', 'P131']:
        for statement in entity.get('claims', {}).get(prop, []):
            for reference in statement.get('references', []):
                for snak in reference.get('snaks', {}).get('P854', []):
                    url = snak.get('datavalue', {}).get('value')
                    if isinstance(url, str) and url.startswith(('https://', 'http://')):
                        references.add(url)
    record = dict(aem_id='wikidata:' + qid, qid=qid, state=code, name=label, description=description,
        aliases=aliases, families=families, geometry=point, issues=sorted(set(issues)),
        source_url='https://www.wikidata.org/wiki/' + qid, source_revision=entity['lastrevid'],
        raw_entity_sha256=value_hash(entity), source_coordinates=coordinates,
        inception=values(entity, 'P571'), dissolution_or_demolition=values(entity, 'P576'),
        heritage_designations=values(entity, 'P1435'), reference_urls=sorted(references),
        source_license='CC0-1.0', discovery_leads=leads or [], site_status='unknown', review_status='unreviewed')
    record['record_sha256'] = value_hash(record)
    return record


def normalized(code, directory, config):
    snapshot_validate(directory, config)
    inventory = read_json(directory / 'inventory.json')
    boundary = boundary_shape(read_json(directory / 'boundary.json'), code, config)
    entities = {}
    for path in sorted((directory / 'entities').glob('*.json')):
        if path.name.endswith('.receipt.json'):
            continue
        batch = read_json(path)['entities']
        if set(batch) & set(entities):
            raise ValueError('Duplicate source entity across pages')
        entities.update(batch)
    if set(entities) != set(inventory):
        raise ValueError('Retained entities do not match the source inventory')
    leads_path = directory / 'inventory-before/leads.json'
    leads = read_json(leads_path)['items'] if leads_path.exists() else {}
    return [normalize_entity(qid, entities[qid], families, code, boundary, leads.get(qid)) for qid, families in inventory.items()]


def review_valid(review, record):
    if not review or review.get('record_sha256') != record['record_sha256']:
        return False
    if review.get('decision') == 'exclude':
        return bool(review.get('note'))
    if (review.get('decision') != 'include' or record['issues'] or
            review.get('category') not in CATEGORIES or review.get('site_status') not in SITE_STATUS or
            review.get('reviewer') != 'Ryan' or not review.get('note') or not review.get('evidence_url')):
        return False
    if review['site_status'] == 'current' and review.get('explicit_current_approval') is not True:
        return False
    try:
        checked_url(review['evidence_url'])
    except (ValueError, TypeError):
        return False
    family = record['families'][0]
    return ((family == 'psychiatric_institution' and review['category'] in ('psychiatric_institution', 'asylum')) or
            (family == 'correctional_institution' and review['category'] in ('jail', 'prison')))


def feature(record, review=None):
    approved = review_valid(review, record) and review['decision'] == 'include'
    properties = dict(aem_id=record['aem_id'], source_id=record['qid'], name=record['name'], state=record['state'],
        feature_type=review['category'] if approved else record['families'][0],
        site_status=review['site_status'] if approved else 'unknown', review_status='included' if approved else 'unreviewed',
        historical_names=json.dumps(record['aliases'], ensure_ascii=False), source_url=record['source_url'],
        source_revision=record['source_revision'], source_license=record['source_license'],
        record_sha256=record['record_sha256'],
        inception=json.dumps(record['inception'], separators=(',', ':')),
        dissolution_or_demolition=json.dumps(record['dissolution_or_demolition'], separators=(',', ':')),
        reference_urls=json.dumps(record['reference_urls'], separators=(',', ':')))
    if approved:
        properties['historical_evidence_url'] = review['evidence_url']
        properties['explicit_current_approval'] = review['explicit_current_approval']
    return dict(type='Feature', id=int(record['qid'][1:]), geometry=record['geometry'], properties=properties)


def review_page(directory, code, rows):
    template = (LOCAL / 'institutions-review.html').read_text()
    payload = json.dumps(dict(state=code, rows=rows), ensure_ascii=False).replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
    (directory / 'review.html').write_text(template.replace('__AEM_REVIEW_DATA__', payload))


def command(args, config, log):
    guard(config)
    env = dict(os.environ, TMPDIR=str(WORK / 'tmp'), SQLITE_TMPDIR=str(WORK / 'tmp'),
               TIPPECANOE_MAX_THREADS='1')
    with log.open('wb') as out:
        child = subprocess.Popen(args, stdout=out, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        try:
            while child.poll() is None:
                guard(config)
                time.sleep(0.5)
            if child.returncode:
                raise RuntimeError(f'Renderer exited {child.returncode}; see {log}')
        except BaseException:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
            raise


def validate_tiles(path, expected, config):
    from mapbox_vector_tile.Mapbox import vector_tile_pb2
    b = config['build']
    expected_by_id = {item['id']: item['properties']['aem_id'] for item in expected}
    if len(expected_by_id) != len(expected):
        raise ValueError('Duplicate feature IDs in normalized build input')
    seen = set()
    zooms = collections.Counter()
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True) as db:
        if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            raise ValueError('MBTiles integrity check failed')
        meta = dict(db.execute('SELECT name,value FROM metadata'))
        if (meta.get('name') != LAYER_NAME or meta.get('aem_dataset') != 'historic-institutions' or
                meta.get('aem_theme') != 'midwest' or
                any(item['properties']['state'] != meta.get('aem_state') for item in expected)):
            raise ValueError('Embedded dataset name, theme or state does not match Historic Institutions')
        layers = json.loads(meta['json'])['vector_layers']
        if [item['id'] for item in layers] != [config['source_layer']]:
            raise ValueError('MVT source-layer identifier mismatch')
        if (int(meta['minzoom']), int(meta['maxzoom'])) != (b['minzoom'], b['maxzoom']):
            raise ValueError('Tile archive zoom metadata differs from the build contract')
        actual_zooms = {z for z, in db.execute('SELECT DISTINCT zoom_level FROM tiles')}
        if actual_zooms != set(range(b['minzoom'], b['maxzoom'] + 1)):
            raise ValueError('Tile archive is missing one or more required zoom levels')
        for z, blob in db.execute('SELECT zoom_level,tile_data FROM tiles'):
            guard(config)
            tile = vector_tile_pb2.tile()
            tile.ParseFromString(gzip.decompress(blob) if blob[:2] == b'\x1f\x8b' else blob)
            if len(tile.layers) != 1 or tile.layers[0].name != config['source_layer']:
                raise ValueError('Unexpected vector layer in tile payload')
            group = tile.layers[0]
            for item in group.features:
                if not item.HasField('id') or item.id not in expected_by_id or item.type != 1:
                    raise ValueError('Missing/extra ID or unexpected geometry in tile payload')
                props = {group.keys[item.tags[i]]: group.values[item.tags[i + 1]] for i in range(0, len(item.tags), 2)}
                if 'aem_id' not in props or props['aem_id'].string_value != expected_by_id[item.id]:
                    raise ValueError('Tile stable identifier does not match the source ledger')
                if z == b['maxzoom']:
                    seen.add(item.id)
            zooms[z] += 1
    if seen != set(expected_by_id):
        raise ValueError(f'Maximum-zoom ID mismatch: missing {len(set(expected_by_id) - seen)}, extra {len(seen - set(expected_by_id))}')
    return dict(integrity='ok', features_verified=len(seen), tiles_by_zoom=dict(sorted(zooms.items())),
                exact_maxzoom_id_match=True, all_tile_payloads_decoded=True)


def render(items, archive, config):
    if not items:
        return dict(empty=True, archive=None, features=0)
    b = config['build']
    input_path = archive.with_suffix('.geojson')
    write_json(input_path, dict(type='FeatureCollection', features=items))
    args = [str(LOCAL / 'bin/tippecanoe'), '-o', str(archive), '-l', config['source_layer'], '-n', LAYER_NAME,
        '-Z', str(b['minzoom']), '-z', str(b['maxzoom']), '--full-detail=' + str(b['full_detail']),
        '--no-feature-limit', '--no-tile-size-limit', '--no-tiny-polygon-reduction',
        '--no-line-simplification', '--drop-rate=1', '-t', str(WORK / 'tmp'), str(input_path)]
    command(args, config, archive.with_suffix('.log'))
    with sqlite3.connect(archive) as db:
        for key, value in {'aem_dataset': config['dataset'], 'aem_theme': 'midwest',
                           'aem_state': items[0]['properties']['state']}.items():
            db.execute('DELETE FROM metadata WHERE name=?', (key,))
            db.execute('INSERT INTO metadata(name,value) VALUES (?,?)', (key, value))
    checks = validate_tiles(archive, items, config)
    return dict(archive=archive.name, sha256=file_hash(archive), bytes=archive.stat().st_size,
                features=len(items), validation=checks, renderer_arguments=args)


def layer_contract(code, config):
    guard(config)
    state_root = DATA / code
    if DATA.is_symlink() or state_root.is_symlink():
        raise ValueError('Dataset roots must be actual directories, not canonical aliases')
    state_root.mkdir(parents=True, exist_ok=True)
    write_json(state_root / f'{code}-{config["dataset"]}.layer.json', dict(
        display_name=LAYER_NAME, dataset=config['dataset'], theme='midwest', state=code,
        discovery_group=config['discovery_group'], source_layer=config['source_layer'],
        tiles_directory=str(state_root / 'tiles')))
    return state_root


def export_build(code, directory, config):
    """Install real, verified files under AEM/<layer>/<state>/tiles, preserving prior files."""
    manifest = verify_build(directory, config)
    state_root = layer_contract(code, config)
    target = state_root / 'tiles'
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise ValueError('Refusing to replace an occupied or aliased tiles path')
    prefix = f'{code}-{config["dataset"]}'
    staging = Path(tempfile.mkdtemp(prefix='.tiles-', dir=state_root))
    files = {}
    for kind, suffix in [('reviewed', ''), ('candidates', '-candidates')]:
        pairs = [(directory / f'{kind}.geojson', staging / f'{prefix}{suffix}.geojson')]
        archive = manifest['outputs'][kind].get('archive')
        if archive:
            pairs.append((directory / archive, staging / archive))
        for src, dst in pairs:
            guard(config)
            shutil.copy2(src, dst)
            if dst.is_symlink() or file_hash(src) != file_hash(dst):
                raise ValueError('Dataset export copy/checksum failure')
            files[dst.name] = file_hash(dst)
    export = {key: manifest[key] for key in ['dataset', 'display_name', 'theme', 'state',
        'discovery_group', 'source_layer', 'minzoom', 'maxzoom', 'generation', 'source_records',
        'accounting', 'coverage', 'current_facilities_policy']}
    export.update(files=files, source_build_manifest=str(directory / 'manifest.json'))
    write_json(staging / f'{prefix}.manifest.json', export)
    previous = None
    if target.exists():
        previous = state_root / 'history' / dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') / 'tiles'
        previous.parent.mkdir(parents=True)
        target.rename(previous)
    try:
        staging.rename(target)
    except BaseException:
        if previous and not target.exists():
            previous.rename(target)
        raise
    verify_export(code, config)
    return target


def verify_export(code, config):
    target = DATA / code / 'tiles'
    prefix = f'{code}-{config["dataset"]}'
    manifest_path = target / f'{prefix}.manifest.json'
    manifest = read_json(manifest_path)
    if (DATA.is_symlink() or (DATA / code).is_symlink() or target.is_symlink() or
            manifest['dataset'] != 'historic-institutions' or manifest['display_name'] != LAYER_NAME or
            manifest['state'] != code or manifest['source_layer'] != 'historic_institutions'):
        raise ValueError('Dataset identity or physical directory layout mismatch')
    names = set(manifest['files']) | {manifest_path.name}
    if {p.name for p in target.iterdir()} != names:
        raise ValueError('Unexpected or stale exported dataset file')
    for name, digest in manifest['files'].items():
        path = target / name
        if not name.startswith(prefix) or '/' in name or 'worker' in name or path.is_symlink() or file_hash(path) != digest:
            raise ValueError('Exported dataset naming, file type or checksum mismatch')
        if name.endswith('.mbtiles'):
            features = read_json(path.with_suffix('.geojson'))['features']
            validate_tiles(path, features, config)
    return manifest


def migrate_layout(config):
    """Local-only physical workspace rename; compatibility path preserves old receipts."""
    if LEGACY_WORK.exists() and not LEGACY_WORK.is_symlink():
        if WORK.exists():
            if {p.name for p in WORK.iterdir()} <= {'tests', 'tmp'}:
                preserved = WORK.with_name(WORK.name + '-preflight-' + dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
                WORK.rename(preserved)
            else:
                raise ValueError('Both workspace directories contain data; refusing to merge or overwrite')
        with (LEGACY_WORK / 'worker.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Stop the legacy worker before migration')
            # Same-SSD rename preserves all bytes and source receipts without reacquisition.
            LEGACY_WORK.rename(WORK)
            LEGACY_WORK.symlink_to(os.path.relpath(WORK, LEGACY_WORK.parent), target_is_directory=True)
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / 'tmp').mkdir(exist_ok=True)
    with (WORK / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        results = {}
        for code in STATE_CODES:
            layer_contract(code, config)
            source = WORK / 'sources' / code / 'current'
            if source.is_symlink():
                build(code, config)
                results[code] = 'rebuilt-and-exported'
            else:
                (DATA / code / 'tiles').mkdir(exist_ok=True)
                results[code] = 'source-incomplete; no dataset fabricated'
        write_json(WORK / 'layout-migration.json', dict(updated=now(), display_name=LAYER_NAME,
            dataset='historic-institutions', states=results, legacy_files_preserved=True))
        print(json.dumps(results), flush=True)


def build(code, config):
    """No networking occurs here: every input is a checksum-verified retained artifact."""
    guard(config)
    source = (WORK / 'sources' / code / 'current').resolve(strict=True)
    receipt = snapshot_validate(source, config)
    rows = normalized(code, source, config)
    reviews_path = WORK / 'reviews' / f'{code}.json'
    reviews = read_json(reviews_path) if reviews_path.exists() else {}
    inputs = dict(worker_version=VERSION, worker_sha256=CODE_SHA256,
                  review_template_sha256=file_hash(LOCAL / 'institutions-review.html'), config_sha256=value_hash(config),
                  snapshot_sha256=file_hash(source / 'snapshot.json'), reviews_sha256=value_hash(reviews))
    generation = value_hash(inputs)[:24]
    root = WORK / 'builds' / code
    directory = root / generation
    if (directory / 'manifest.json').exists():
        verify_build(directory, config)
        export_build(code, directory, config)
        atomic_link(directory, root / 'current')
        status(code, 'ready-for-review', manifest=str(directory / 'manifest.json'), reused=True)
        return directory
    # An interrupted rendering is retained, never used as a completed build.
    if directory.exists():
        directory = root / (generation + '-' + dt.datetime.now(dt.timezone.utc).strftime('%H%M%S%f'))
    directory.mkdir(parents=True)
    status(code, 'building-offline', generation=generation, source_records=len(rows))
    included, candidates = [], []
    accounting = collections.Counter()
    queue = []
    for row in rows:
        review = reviews.get(row['qid'])
        valid = review_valid(review, row)
        if review and not valid:
            accounting['stale_or_invalid_reviews'] += 1
        if valid and review['decision'] == 'exclude':
            accounting['excluded'] += 1
        elif row['issues']:
            accounting['held_geometry_or_identity'] += 1
        elif valid:
            included.append(feature(row, review))
            accounting['included'] += 1
        else:
            candidates.append(feature(row))
            accounting['unreviewed_drawable'] += 1
        queue.append(dict(**row, review=review if valid else None, review_stale=bool(review and not valid)))
    if sum(accounting[k] for k in ['excluded', 'held_geometry_or_identity', 'included', 'unreviewed_drawable']) != len(rows):
        raise ValueError('Source record accounting does not reconcile')
    write_json(directory / 'ledger.json', queue)
    review_page(directory, code, queue)
    write_json(directory / 'reviews.json', reviews)
    write_json(directory / 'config.json', config)
    prefix = f'{code}-{config["dataset"]}'
    # Discovery candidates are a separate artifact, never the reviewed dataset.
    outputs = {
        'reviewed': render(included, directory / (prefix + '.mbtiles'), config),
        'candidates': render(candidates, directory / (prefix + '-candidates.mbtiles'), config)}
    write_json(directory / 'reviewed.geojson', dict(type='FeatureCollection', features=included))
    write_json(directory / 'candidates.geojson', dict(type='FeatureCollection', features=candidates))
    manifest = dict(schema_version=1, worker_version=VERSION, display_name=LAYER_NAME, state=code, theme='midwest',
        dataset=config['dataset'], discovery_group=config['discovery_group'], source_layer=config['source_layer'],
        geometry='Point', minzoom=config['build']['minzoom'], maxzoom=config['build']['maxzoom'],
        generation=generation, created=now(), inputs=inputs, source_snapshot=str(source),
        source_records=receipt['source_records'], accounting=dict(accounting), outputs=outputs,
        coverage='partial discovery; not complete statewide coverage',
        current_facilities_policy='Explicit per-record review by Ryan and --allow-current are mandatory',
        historical_eligibility='Human evidence-based review; no invented age cutoff or inferred abandonment',
        files={str(p.relative_to(directory)): file_hash(p) for p in sorted(directory.iterdir()) if p.is_file()})
    write_json(directory / 'manifest.json', manifest)
    verify_build(directory, config)
    export_build(code, directory, config)
    atomic_link(directory, root / 'current')
    status(code, 'ready-for-review', manifest=str(directory / 'manifest.json'),
           source_records=len(rows), accounting=dict(accounting))
    return directory


def verify_build(directory, config):
    manifest = read_json(directory / 'manifest.json')
    if (manifest['inputs']['config_sha256'] != value_hash(config) or manifest['worker_version'] != VERSION or
            manifest['inputs'].get('worker_sha256') != CODE_SHA256 or
            manifest['inputs'].get('review_template_sha256') != file_hash(LOCAL / 'institutions-review.html')):
        raise ValueError('Build configuration or worker version changed; rebuild required')
    source = Path(manifest['source_snapshot'])
    snapshot_validate(source, config)
    if file_hash(source / 'snapshot.json') != manifest['inputs']['snapshot_sha256']:
        raise ValueError('Build source-snapshot receipt changed')
    for name, expected in manifest['files'].items():
        path = (directory / name).resolve()
        if not path.is_relative_to(directory.resolve()) or file_hash(path) != expected:
            raise ValueError('Build artifact checksum mismatch: ' + name)
    if manifest['inputs']['reviews_sha256'] != value_hash(read_json(directory / 'reviews.json')):
        raise ValueError('Build review evidence checksum mismatch')
    ledger = read_json(directory / 'ledger.json')
    if len(ledger) != manifest['source_records'] or len({r['qid'] for r in ledger}) != len(ledger):
        raise ValueError('Build source ledger count/identity mismatch')
    for kind in ('reviewed', 'candidates'):
        features = read_json(directory / (kind + '.geojson'))['features']
        for item in features:
            row = next((r for r in ledger if r['aem_id'] == item['properties']['aem_id']), None)
            if row is None or row['issues'] or item['geometry'] != row['geometry']:
                raise ValueError('Build feature differs from its source ledger')
            if kind == 'reviewed' and (not review_valid(row.get('review'), row) or row['review']['decision'] != 'include'):
                raise ValueError('Unapproved facility entered the reviewed dataset')
        output = manifest['outputs'][kind]
        if output.get('archive'):
            validate_tiles(directory / output['archive'], features, config)
        elif features:
            raise ValueError('Nonempty dataset is missing its archive')
    return manifest


def record_review(args, config):
    code = args.state[0]
    if len(args.state) != 1:
        raise ValueError('Review exactly one state and one institution at a time')
    source = (WORK / 'sources' / code / 'current').resolve(strict=True)
    rows = normalized(code, source, config)
    record = next((row for row in rows if row['qid'] == args.id), None)
    if not record:
        raise ValueError('Item is absent from this state snapshot')
    if record['record_sha256'] != args.record_sha256:
        raise ValueError('The reviewed record changed; reopen its current review page before deciding')
    if not args.note or not args.note.strip():
        raise ValueError('An explicit review note is required')
    review = dict(qid=args.id, state=code, decision=args.decision, reviewer=args.reviewer,
        reviewed=now(), record_sha256=record['record_sha256'], note=args.note.strip(),
        category=args.category, site_status=args.site_status, evidence_url=args.evidence_url,
        explicit_current_approval=args.allow_current)
    if args.decision == 'include':
        if not args.evidence_url:
            raise ValueError('Inclusion requires a historical evidence URL')
        checked_url(args.evidence_url)
        if not review_valid(review, record):
            raise ValueError('Inclusion requires a mapped record, compatible type, reviewed status and Ryan; current sites also require --allow-current')
    path = WORK / 'reviews' / f'{code}.json'
    reviews = read_json(path) if path.exists() else {}
    if args.id in reviews:
        audit = WORK / 'reviews/history' / code / (args.id + '-' + dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.json')
        write_json(audit, reviews[args.id])
    reviews[args.id] = review
    write_json(path, reviews)
    print('Review saved locally; run build to create a new immutable generation. This is not publication approval.', flush=True)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, default=LOCAL / 'institutions-sources.json')
    sub = p.add_subparsers(dest='action', required=True)
    for action in ['run', 'acquire', 'build', 'verify', 'status', 'review', 'migrate-layout']:
        command = sub.add_parser(action)
        command.add_argument('--state', nargs='+', choices=STATE_CODES, default=list(STATE_CODES))
        if action in ('run', 'acquire'):
            command.add_argument('--refresh', action='store_true', help='start a new source snapshot, retaining prior sources')
        if action == 'review':
            command.add_argument('--id', required=True)
            command.add_argument('--record-sha256', required=True, help='record fingerprint shown in the review page/ledger')
            command.add_argument('--decision', choices=['include', 'exclude'], required=True)
            command.add_argument('--reviewer', choices=['Ryan'], required=True)
            command.add_argument('--category', choices=CATEGORIES)
            command.add_argument('--site-status', choices=SITE_STATUS)
            command.add_argument('--evidence-url')
            command.add_argument('--note', required=True)
            command.add_argument('--allow-current', action='store_true', help='explicit per-site approval by Ryan for a current facility')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    config = config_load(args.config)
    storage(config, reserve=args.action != 'status')
    if args.action == 'migrate-layout':
        migrate_layout(config)
        return 0
    if args.action == 'status':
        for code in args.state:
            path = WORK / 'status' / f'{code}.json'
            print(json.dumps(read_json(path) if path.exists() else dict(state=code, phase='not-started')))
        return 0
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / 'tmp').mkdir(exist_ok=True)
    os.environ.update(TMPDIR=str(WORK / 'tmp'), SQLITE_TMPDIR=str(WORK / 'tmp'))
    tempfile.tempdir = str(WORK / 'tmp')
    with (WORK / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another institutions worker is running')
        if args.action == 'review':
            record_review(args, config)
            return 0
        failed = []
        for code in args.state:
            try:
                guard(config, network=args.action in ('acquire', 'run'))
                if args.action in ('acquire', 'run'):
                    acquire(code, config, args.refresh)
                if args.action in ('build', 'run'):
                    build(code, config)
                elif args.action == 'verify':
                    directory = (WORK / 'builds' / code / 'current').resolve(strict=True)
                    result = verify_build(directory, config)
                    verify_export(code, config)
                    print(code, 'verified', json.dumps(result['accounting']), flush=True)
            except Paused:
                status(code, 'paused', previous_build_preserved=True)
                raise
            except Exception as error:
                status(code, 'failed', error=f'{type(error).__name__}: {error}', previous_build_preserved=True)
                failed.append(code)
        return 1 if failed else 0


def stop_requested(_signum, _frame):
    global STOP
    STOP = True


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, stop_requested)
    signal.signal(signal.SIGINT, stop_requested)
    try:
        sys.exit(main())
    except Paused as error:
        print(str(error), file=sys.stderr)
        sys.exit(75)
    except Exception as error:
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
        sys.exit(1)
