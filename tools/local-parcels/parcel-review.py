#!/usr/bin/env python3
"""Apply Ryan's 2026-12-30 parcel review decisions to exact verified archives."""
import collections
import argparse
import copy
import gc
import gzip
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys

spec = importlib.util.spec_from_file_location('parcel_worker', Path(__file__).with_name('parcel-worker.py'))
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)

# Explicit decisions from this conversation, never a tolerance for future builds.
APPROVED = dict(il=0, ks=0, mi=0, ia=1, mn=108, nd=43, ne=3, wi=64, **{'in':35})
APPROVED_GENERATIONS = dict(il='2ac6b4fd962a29e7f3f0aa7a',ks='322c462d339347f28e69ddbc',
    mi='ea380c3c8804ededd946a65f',ia='bf0b354dc01273274b59ff36',mn='c60193e0d08df5a86a524d4d',
    nd='7c997dd4295c81d00e9ec05c',ne='ccb5e566506f63cd87abcd53',wi='78441c78b0464340a8e26bcb',
    **{'in':'8829e8eeae31ea96a0d3af7f'})


def inspect_candidate(state, archive, ledger, normalized, allowed_missing):
    """Rescan every maximum-zoom feature; do not trust an interrupted seen-ID table."""
    from mapbox_vector_tile.Mapbox import vector_tile_pb2
    before = archive.stat()
    with sqlite3.connect(ledger.as_uri()+'?mode=ro&immutable=1', uri=True) as db:
        expected = {row[0] for row in db.execute("SELECT tile_id FROM inventory WHERE outcome='drawable'")}
        if len(expected) != normalized['written']:
            raise ValueError('Authoritative source-ID ledger count mismatch')
    seen = set()
    with sqlite3.connect(archive.as_uri()+'?mode=ro&immutable=1', uri=True) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('Archive integrity failed')
        meta = dict(db.execute('SELECT name,value FROM metadata'))
        layers = json.loads(meta['json'])['vector_layers']
        zooms = dict(db.execute('SELECT zoom_level,count(*) FROM tiles GROUP BY zoom_level'))
        if ((meta.get('minzoom'),meta.get('maxzoom')) != ('12','16')
                or [layer['id'] for layer in layers] != ['parcels'] or set(zooms) != set(range(12,17))):
            raise ValueError('Archive layer/zoom contract failed')
        for index, (raw,) in enumerate(db.execute('SELECT tile_data FROM tiles WHERE zoom_level=16')):
            if index % 1000 == 0:
                W.guard()
            if index % 20000 == 0:
                print(W.now(),state,'review scan',index,'/',zooms[16],flush=True)
            tile = vector_tile_pb2.tile()
            tile.ParseFromString(gzip.decompress(raw) if raw[:2] == b'\x1f\x8b' else raw)
            for layer in tile.layers:
                if layer.name != 'parcels':
                    raise ValueError('Unexpected vector layer')
                for feature in layer.features:
                    if not feature.HasField('id') or feature.type != 3 or not feature.geometry:
                        raise ValueError('Missing parcel ID or drawable polygon geometry')
                    seen.add(int(feature.id))
    missing, extra = expected-seen, seen-expected
    if len(missing) != allowed_missing or extra:
        raise ValueError(f'Exact user exception does not match: {len(missing)} missing, {len(extra)} extra; approved {allowed_missing}')
    entries = []
    with sqlite3.connect(ledger.as_uri()+'?mode=ro&immutable=1',uri=True) as db:
        for tile_id in sorted(missing):
            uid = db.execute('SELECT uid FROM inventory WHERE tile_id=? AND outcome=\'drawable\'',(tile_id,)).fetchone()
            if uid is None:
                raise ValueError('Missing parcel has no source provenance')
            entries.append(dict(tile_id=tile_id,source_uid=uid[0],source_key=uid[0].split(':')[1]))
    sha = W.digest(archive)
    after = archive.stat()
    if (before.st_ino,before.st_size,before.st_mtime_ns) != (after.st_ino,after.st_size,after.st_mtime_ns):
        raise ValueError('Candidate changed during review; nothing accepted')
    proof = dict(tiles=sum(zooms.values()),maxzoom_tiles_checked=zooms[16],verified_source_ids=len(seen),
                 expected_source_ids=len(expected),missing_source_ids=len(missing),extra_source_ids=0,
                 bounds=meta['bounds'],integrity='ok',tiles_by_zoom=zooms,
                 validation_policy='exact archive-bound user acceptance',checked=W.now())
    return sha, proof, entries


def boundary_review(state, counties):
    locator = W.CountyLocator(state,counties)
    if set(locator.geo) != set(counties):
        raise ValueError('County inventory still differs')
    return dict(result='matched',counties=len(locator.geo),year=2025,source=W.COUNTY_BOUNDARY_URL,
                sha256=locator.sha256,checked=W.now())


def record_pass(state, receipt, review):
    root = W.WORK/'builds'/state
    W.write_json(root/'review.json',review)
    receipt['review'] = review
    receipt['stage'] = 'local build; passed with documented gaps' if review['accepted_missing_parcels'] else 'local build; passed as partial coverage'
    W.write_json(root/f'{state}-parcels.manifest.json',receipt)
    coverage_path = root/'coverage.json'
    if coverage_path.exists():
        coverage = json.loads(coverage_path.read_text())
        coverage.update(receipt['coverage'])
        coverage['review_decision'] = 'pass'
        coverage['accepted_missing_parcels'] = review['accepted_missing_parcels']
        W.write_json(coverage_path,coverage)
    W.state_status(state,'ready-for-review',archive=receipt['archive'],features=receipt['features'],
                   coverage=receipt['coverage'],accepted_missing_parcels=review['accepted_missing_parcels'])


def accept_existing(state, config, counties):
    root = W.WORK/'builds'/state
    manifest = root/f'{state}-parcels.manifest.json'
    receipt = json.loads(manifest.read_text())
    if receipt.get('generation') != APPROVED_GENERATIONS[state]:
        raise ValueError('This generation has no user approval in these review decisions')
    archive = root/f'{state}-parcels.mbtiles'
    W.verify_completed_archive(archive,receipt)
    if receipt['coverage'].get('source_errors') or receipt['coverage'].get('overlap_conflicts'):
        raise ValueError('Source/overlap errors require separate review')
    inventory = boundary_review(state,counties)
    coverage = json.loads((root/'coverage.json').read_text())
    for target in (coverage, receipt['coverage']):
        target.setdefault('normalization_county_boundary_sha256',target.get('county_boundary_sha256'))
        target['county_boundary_error'] = None
        target['county_reference_sha256'] = inventory['sha256']
        target['county_inventory_review'] = inventory
        target['complete_statewide'] = False
    W.write_json(root/'coverage.json',coverage)
    review = dict(decision='pass',state=state,generation=receipt['generation'],archive_sha256=receipt['sha256'],
        accepted_missing_parcels=0,coverage='partial',complete_statewide=False,
        authorization='Ryan: Illinois correct county inventory if possible, otherwise pass verified parcels; Kansas and Michigan pass partial coverage.',
        county_inventory_review=inventory,reviewed=W.now())
    record_pass(state,receipt,review)
    print(W.now(),state,'PASSED partial; county inventory corrected',flush=True)


def accept_with_gaps(state, config, counties, allowed):
    root = W.WORK/'builds'/state
    archive = root/f'{state}-parcels.mbtiles'
    manifest = root/f'{state}-parcels.manifest.json'
    if manifest.exists():
        old = json.loads(manifest.read_text())
        if (old.get('generation') == APPROVED_GENERATIONS[state]
                and old.get('review',{}).get('accepted_missing_parcels') == allowed):
            W.verify_completed_archive(archive,old)
            record_pass(state,old,old['review'])
            progress = W.cleanup_verified(state,config,root,archive,old)
            W.state_status(state,'ready-for-review',archive=str(archive),features=old['features'],
                           coverage=old['coverage'],cleanup=progress['phase'],reclaimed_bytes=progress['removed_bytes'])
            print(state,'already accepted',flush=True)
            return
        raise ValueError('Another completed archive requires separate review')
    coverage = json.loads((root/'coverage.json').read_text())
    if coverage.get('source_errors') or coverage.get('overlap_conflicts'):
        raise ValueError('Source/overlap errors are outside this exception')
    generation_candidates = [p.parent for p in (root/'generations').glob('*/consolidation.json')
                             if (p.parent/'candidate.mbtiles').is_file()]
    if len(generation_candidates) != 1:
        raise ValueError('An unambiguous candidate generation is required')
    folder = generation_candidates[0]
    if folder.name != APPROVED_GENERATIONS[state]:
        raise ValueError('Candidate generation differs from the user-approved review snapshot')
    normalized = json.loads((folder/'consolidation.json').read_text())
    acquired, normalized_sources = [], []
    for cfg in config['sources']:
        if cfg['key'] not in normalized['per_source']:
            continue
        matches = []
        for complete in (root/'normalized-sources'/cfg['key']).glob('*/complete.json'):
            n = json.loads(complete.read_text())
            if n['signature'] == W.stable_hash([W.VERSION,cfg,n['source_snapshot'],coverage.get('county_boundary_sha256')]):
                matches.append((complete,n))
        if len(matches) != 1:
            raise ValueError('Source cache does not match this generation and configuration')
        complete,n = matches[0]
        source = W.acquire(state,cfg)
        source['_snapshot'] = W.snapshot_id(source)
        if source['_snapshot'] != n['source_snapshot']:
            raise ValueError('Raw source changed since normalization')
        source['_cache_ref'] = dict(path=str(complete),sha256=W.digest(complete),
                                   config_sha256=W.stable_hash(cfg),snapshot=n['source_snapshot'])
        acquired.append((cfg,source))
        normalized_sources.append((cfg,n))
    generation = W.stable_hash([W.VERSION,config,counties,coverage.get('county_boundary_sha256'),
                                [(cfg['key'],source['_snapshot']) for cfg,source in acquired]])[:24]
    if generation != folder.name:
        raise ValueError('Candidate generation is not bound to the current verified inputs')
    candidate = folder/'candidate.mbtiles'
    sha, proof, missing = inspect_candidate(state,candidate,folder/'accounting.sqlite',normalized,allowed)
    gap_report = dict(state=state,generation=generation,archive_sha256=sha,missing_count=len(missing),extra_count=0,
                      definition='Source parcel IDs absent from maximum zoom 16; explicit user exception.',
                      missing=missing,checked=W.now())
    gap_path = folder/'accepted-missing-parcels.json'
    W.write_json(gap_path,gap_report)
    coverage = {k:v for k,v in coverage.items() if k not in ('state','county_report')}
    coverage.update(complete_statewide=False,accepted_missing_parcels=len(missing),
                    county_count_basis='Normalized source representation before documented maximum-zoom omissions')
    counts = copy.deepcopy(normalized['counts'])
    counts['drawable'] -= len(missing)
    counts['documented_tile_omission'] = len(missing)
    per_source = copy.deepcopy(normalized['per_source'])
    for key,count in collections.Counter(entry['source_key'] for entry in missing).items():
        per_source[key]['drawable'] -= count
        per_source[key]['documented_tile_omission'] = count
    review = dict(decision='pass',state=state,generation=generation,archive_sha256=sha,
        accepted_missing_parcels=allowed,coverage='available source coverage; documented missing parcels',complete_statewide=False,
        authorization=f'Ryan: pass {W.STATE_NAMES[state]} with {allowed} missing parcels documented.',
        gap_report=str(gap_path),gap_report_sha256=W.digest(gap_path),reviewed=W.now())
    plan = W.raw_cleanup_plan(state,acquired,sha,generation,config,folder)
    W.write_json(folder/'cleanup-plan.json',plan)
    receipt = dict(state=state,generation=generation,worker_version=W.VERSION,worker_release=W.RELEASE,
        layer='parcels',sourceLayer='parcels',minzoom=12,maxzoom=16,
        stage='local build; passed with documented gaps',archive=str(archive),bytes=candidate.stat().st_size,sha256=sha,
        features=proof['verified_source_ids'],source_drawable_records=normalized['written'],source_records=normalized['read'],
        coverage=coverage,accounting=counts,per_source=per_source,required_attribute_gaps=normalized['attribute_gaps'],
        owner_name_required=False,sources={cfg['key']:dict(receipt=n['source'],coverage=cfg['coverage'],
            attribute_gaps=n['attribute_gaps'],native_fields=n['native_fields'],normalization_counts=n['counts'],
            normalized_cache=next(source['_cache_ref'] for c,source in acquired if c['key']==cfg['key']))
            for cfg,n in normalized_sources},validation=proof,completed=W.now(),review=review,
        raw_data_policy='Verified raw cleanup; retain all normalized source parcels, including accepted omissions',
        cleanup_plan_sha256=W.digest(folder/'cleanup-plan.json'),config_sha256=W.stable_hash(config))
    # Save resumable promotion evidence before changing the final archive name.
    W.write_json(folder/'reviewed-manifest.json',receipt)
    with candidate.open('rb') as stream:
        os.fsync(stream.fileno())
    candidate.replace(archive)
    W.verify_completed_archive(archive,receipt)
    record_pass(state,receipt,review)
    progress = W.cleanup_verified(state,config,root,archive,receipt)
    W.state_status(state,'ready-for-review',archive=str(archive),features=receipt['features'],coverage=coverage,
                   cleanup=progress['phase'],reclaimed_bytes=progress['removed_bytes'])
    print(W.now(),state,'PASSED with',allowed,'documented missing parcels',flush=True)
    gc.collect()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state',choices=tuple(APPROVED))
    args=parser.parse_args()
    W.guard()
    config,counties = W.load_configuration()
    decisions=W.WORK/'reviews'/'20261230-decisions.json'
    outcomes=json.loads(decisions.read_text()) if decisions.exists() else {}
    selected=[args.state] if args.state else list(APPROVED)
    for state in selected:
        allowed=APPROVED[state]
        try:
            if allowed:
                accept_with_gaps(state,config[state],counties[state],allowed)
            else:
                accept_existing(state,config[state],counties[state])
            outcomes[state] = dict(result='passed',accepted_missing_parcels=allowed)
        except Exception as exc:
            outcomes[state] = dict(result='not passed',reason=f'{type(exc).__name__}: {exc}')
            print(W.now(),state,'NOT PASSED',outcomes[state]['reason'],flush=True)
        W.write_json(W.WORK/'reviews'/'20261230-decisions.json',outcomes)
    if any(value['result']!='passed' for value in outcomes.values()):
        sys.exit(1)


if __name__=='__main__':
    main()
