#!/usr/bin/env python3
"""Offline tests for county coverage, merging, retention and accounting."""
import collections
import gzip
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import subprocess
import unittest
from unittest.mock import patch

SPEC=importlib.util.spec_from_file_location('parcel_worker',Path(__file__).with_name('parcel-worker.py'))
W=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(W)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory()
        self.root=Path(self.t.name)
        self.counties={'18001':'Adams County','18003':'Allen County','18005':'Bartholomew County'}
        self.guards=patch.object(W,'guard',lambda *a,**kw:None)
        self.storage=patch.object(W,'storage',lambda *a,**kw:None)
        self.guards.start()
        self.storage.start()
        self.addCleanup(self.guards.stop)
        self.addCleanup(self.storage.stop)
        self.addCleanup(self.t.cleanup)

    def source(self,key,mode,rows,**extra):
        cfg=dict(key=key,mode=mode,**extra)
        file=self.root/(key+'.jsonl.gz')
        counts={}
        with gzip.open(file,'wt') as out:
            for fid, county, pid in rows:
                uid=f'in:{key}:{fid}'
                attrs=dict(source_uid=uid,source_id=str(fid),source_key=key,county_fips=county,parcel_id=pid)
                feature=None if pid is None else dict(type='Feature',properties=attrs,geometry={
                    'type':'Polygon','coordinates':[[[0,0],[1,0],[1,1],[0,0]]]})
                if feature is not None:
                    counts[county or 'unassigned']=counts.get(county or 'unassigned',0)+1
                out.write(json.dumps(dict(source_uid=uid,feature=feature))+'\n')
        norm=dict(counts={'read':len(rows)},counties=counts,shards=[str(file)])
        return cfg,norm

    def test_configuration(self):
        cfg, counties=W.load_configuration()
        self.assertEqual(sum(map(len,counties.values())),1055)
        self.assertEqual(counties['mo']['29510'],'St. Louis city')
        self.assertEqual(len(cfg),12)
        self.assertTrue(all(any(x.get('enabled',True) for x in c['sources']) for c in cfg.values()))

    def test_county_names_and_fips(self):
        self.assertEqual(W.identify_county({'county':'Allen'}, {},self.counties),'18003')
        self.assertEqual(W.identify_county({'county_fips':'18001'}, {'county_fips_fields':['county_fips']},self.counties),'18001')
        self.assertIsNone(W.identify_county({'county':'03'}, {},self.counties))
        self.assertEqual(W.identify_county({'code':'3'}, {'county_fips_fields':['code'],'county_fips_encoding':'three-digit'},self.counties),'18003')
        with self.assertRaises(ValueError):
            W.identify_county({'county':'Allen'}, {'county_fips':'18001'},self.counties)

    def test_county_locator_loads_filter_field_and_uses_named_columns(self):
        import numpy as np
        import shapely
        root=self.root/'sources/census-counties'
        root.mkdir(parents=True)
        (root/'tl_2025_us_county.zip').write_bytes(b'fixture archive')
        polygons=[shapely.geometry.box(-88,41,-87,42),shapely.geometry.box(-89,41,-88,42)]
        result=({'fields':['STATEFP','GEOID'],'crs':'EPSG:4269'},None,
                shapely.to_wkb(polygons),[np.array(['17','17']),np.array(['17031','17043'])])
        with patch.object(W,'WORK',self.root),patch('pyogrio.raw.read',return_value=result) as reader:
            locator=W.CountyLocator('il',{'17031':'Cook County','17043':'DuPage County'})
        self.assertEqual(locator.geo,['17031','17043'])
        self.assertEqual(reader.call_args.kwargs['columns'],['STATEFP','GEOID'])

    def test_statewide_county_conflict_resolved_by_location(self):
        attrs={'county':'Knox County', 'county_fips':'18091', 'tax_county':'Knox County'}
        cfg={'mode':'baseline','county_fips_fields':['county_fips'],
             'county_conflict_policy':'spatial-or-unassigned'}
        counties={'18083':'Knox County','18091':'LaPorte County'}
        stats=collections.Counter()
        code, assignment=W.resolve_county(attrs,cfg,counties,{},lambda _: '18083',stats)
        self.assertEqual((code,assignment),('18083','conflict-resolved-census-2025'))
        self.assertEqual(attrs['county_evidence_conflict'],'18083,18091')
        self.assertEqual(attrs['county_fips'],'18091')
        self.assertEqual(stats['source_county_conflicts_resolved'],1)

    def test_statewide_conflict_unassigned_without_matching_location(self):
        cfg={'county_fips_fields':['county_fips'], 'county_conflict_policy':'spatial-or-unassigned'}
        counties={'18083':'Knox County','18091':'LaPorte County','18001':'Adams County'}
        for locator in (None, lambda _: None, lambda _: '18001'):
            attrs={'county':'Knox County','county_fips':'18091'}
            stats=collections.Counter()
            self.assertEqual(W.resolve_county(attrs,cfg,counties,{},locator,stats),(None,'conflict-unassigned'))
            self.assertIsNone(attrs['county'])
            self.assertEqual(attrs['original_county'],'Knox County')
            self.assertEqual(attrs['county_fips'],'18091')
            self.assertEqual(stats['source_county_conflicts_unresolved'],1)

    def test_fixed_county_conflict_remains_fatal(self):
        cfg={'county_fips':'18001','mode':'fill','county_conflict_policy':'spatial-or-unassigned'}
        with self.assertRaisesRegex(ValueError,'Conflicting county'):
            W.resolve_county({'county':'Allen'},cfg,self.counties,{},lambda _: '18001',collections.Counter())

    def test_unassigned_single_baseline_retained(self):
        source=self.source('statewide','baseline',[(1,None,'conflicting'),(2,'18001','resolved')])
        result=W.consolidate('in',[source],self.counties,self.root)
        self.assertEqual(result['written'],2)
        self.assertEqual(result['unknown_county_records'],1)

    def test_tile_gap_report(self):
        with sqlite3.connect(':memory:') as db:
            db.executescript('CREATE TABLE expected(id INTEGER PRIMARY KEY); CREATE TABLE seen(id INTEGER PRIMARY KEY);'
                             'INSERT INTO expected VALUES (1),(2); INSERT INTO seen VALUES (2),(3);')
            W.write_tile_gaps(db,self.root,14,1,1)
        report=json.loads((self.root/'tile-gaps-detail-14.json').read_text())
        self.assertEqual((report['missing'],report['extra']),(1,1))
        with gzip.open(self.root/report['ids'],'rt') as stream:
            self.assertEqual([json.loads(x) for x in stream],
                [{'tile_id':1,'outcome':'missing'},{'tile_id':3,'outcome':'extra'}])

    def test_precision_retry_on_missing_ids(self):
        with patch.object(W,'state_status'),patch.object(W,'command') as cmd,patch.object(
                W,'validate',side_effect=[W.TileCoverageError(108,0),{'integrity':'ok'}]) as verify:
            W.render_verified('wi',{'written':110,'shards':[]},self.root,{})
        self.assertIn('--full-detail=14',cmd.call_args_list[0].args[0])
        self.assertIn('--full-detail=16',cmd.call_args_list[1].args[0])
        self.assertEqual([x.kwargs['detail'] for x in verify.call_args_list],[14,16])

    def test_minnesota_starts_at_16_and_still_fails_on_missing_ids(self):
        with patch.object(W,'state_status'),patch.object(W,'command') as cmd,patch.object(
                W,'validate',side_effect=W.TileCoverageError(1,0)):
            with self.assertRaises(W.TileCoverageError):
                W.render_verified('mn',{'written':110,'shards':[]},self.root,{})
        self.assertEqual(cmd.call_count,1)
        self.assertIn('--full-detail=16',cmd.call_args.args[0])

    def test_extra_ids_do_not_trigger_precision_retry(self):
        with patch.object(W,'state_status'),patch.object(W,'command') as cmd,patch.object(
                W,'validate',side_effect=W.TileCoverageError(1,1)):
            with self.assertRaises(W.TileCoverageError):
                W.render_verified('wi',{'written':110,'shards':[]},self.root,{})
        self.assertEqual(cmd.call_count,1)

    def test_installed_renderer_detail16(self):
        renderer=W.LOCAL/'bin/tippecanoe'
        if not renderer.is_file():
            self.skipTest('Local Tippecanoe binary unavailable')
        try:
            from mapbox_vector_tile.Mapbox import vector_tile_pb2
        except ImportError:
            self.skipTest('Local MVT decoder unavailable')
        feature=dict(type='Feature',id=1,properties={'aem_id':1},
                     geometry={'type':'Polygon','coordinates':[[[-86,40],[-85.99,40],[-85.99,40.01],[-86,40.01],[-86,40]]]})
        path=self.root/'source.geojsonl.gz'
        with gzip.open(path,'wt') as stream:
            stream.write(json.dumps(feature)+'\n')
        archive=self.root/'test.mbtiles'
        subprocess.run([str(renderer),'-o',str(archive),'-l','parcels','-Z12','-z16',
                        '--full-detail=16','--use-attribute-for-id=aem_id',
                        '--no-feature-limit','--no-tile-size-limit','--no-tiny-polygon-reduction',
                        '--no-line-simplification','-t',str(self.root)],
                       input=(json.dumps(feature)+'\n').encode(),check=True,
                       stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        checks=W.validate(archive,dict(shards=[str(path)],written=1),self.root,detail=16)
        self.assertEqual(checks['verified_source_ids'],1)

    def test_alias_preservation(self):
        props={'source_id':'native','original_source_id':'also-native'}
        W.preserve_assign(props,'source_id','canonical')
        self.assertEqual(props,{'source_id':'canonical','original_source_id':'also-native','original_original_source_id':'native'})

    def test_fill_missing_county_and_unique_ids(self):
        base=self.source('statewide','baseline',[(1,'18001','a'),(2,'18001',None)])
        fill=self.source('allen','fill',[(1,'18003','b')])
        blocked=self.source('adams','fill',[(1,'18001','alternative')])
        result=W.consolidate('in',[base,fill,blocked],self.counties,self.root)
        self.assertEqual(result['counts'],{'drawable':2,'superseded_or_held':1,'null_geometry':1})
        self.assertEqual(result['county_report']['18005']['status'],'missing')
        with gzip.open(result['shards'][0],'rt') as stream:
            features=[json.loads(line) for line in stream]
        self.assertEqual([x['id'] for x in features],[1,2])
        self.assertEqual(len({x['properties']['source_uid'] for x in features}),2)
        self.assertTrue(all(Path(n['shards'][0]).exists() for _,n in [base,fill,blocked]))
        with sqlite3.connect(self.root/'accounting.sqlite') as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inventory').fetchone()[0],4)

    def test_replace_coverage_gate(self):
        base=self.source('statewide','baseline',[(1,'18001','a'),(2,'18001','b')])
        smaller=self.source('replacement','replace',[(1,'18001','c')])
        selected, _=W.select_counties([base,smaller],self.counties)
        self.assertEqual(selected['18001'],{'statewide'})
        larger=self.source('replacement2','replace',[(1,'18001','a'),(2,'18001','b'),(3,'18001','c')])
        selected,_=W.select_counties([base,larger],self.counties)
        self.assertEqual(selected['18001'],{'replacement2'})

    def test_ambiguous_sources_fail_closed(self):
        a=self.source('a','baseline',[(1,'18001','a')])
        b=self.source('b','baseline',[(1,'18001','b')])
        with self.assertRaises(ValueError):
            W.consolidate('in',[a,b],self.counties,self.root)

    def test_unassigned_multi_source_blocks(self):
        a=self.source('a','baseline',[(1,None,'a')])
        b=self.source('b','fill',[(1,'18001','b')])
        with self.assertRaisesRegex(ValueError,'Unassigned'):
            W.consolidate('in',[a,b],self.counties,self.root)

    def test_duplicate_native_source_ids_rejected(self):
        a=self.source('a','baseline',[(1,'18001','a'),(1,'18001','b')])
        with self.assertRaises(sqlite3.IntegrityError):
            W.consolidate('in',[a],self.counties,self.root)

    def test_cross_source_geometry_when_shapely_installed(self):
        try:
            import shapely
        except ImportError:
            self.skipTest('Shapely not installed in offline test environment')
        if not hasattr(shapely,'normalize'):
            self.skipTest('Shapely 2 required')
        a=self.source('a','baseline',[(1,'18001','a')])
        b=self.source('b','supplement',[(1,'18001','a')])
        result=W.consolidate('in',[a,b],self.counties,self.root)
        self.assertEqual(result['counts']['duplicate_across_sources'],1)
        c=self.source('c','supplement',[(1,'18001','different')])
        result=W.consolidate('in',[a,c],self.counties,self.root)
        self.assertEqual(result['counts']['overlap_conflict'],1)

    def test_normalize_geometry_when_shapely_installed(self):
        try:
            import shapely
        except ImportError:
            self.skipTest('Shapely not installed in offline test environment')
        if not hasattr(shapely,'make_valid'):
            self.skipTest('Shapely 2 required')
        cfg=dict(key='county',attribution='Fixture',aliases={'parcel_id':['PIN'],'parcel_address':['addr']})
        geometry={'type':'Polygon','coordinates':[[[-86,40],[-85.99,40],[-85.99,40.01],[-86,40]]]}
        feature=W.normalize_feature({'PIN':'000123','addr':'Test Road','Native':77},geometry,9,'in',cfg)
        self.assertEqual(feature['properties']['parcel_id'],'000123')
        self.assertEqual(feature['properties']['parcel_address'],'Test Road')
        self.assertEqual(feature['properties']['Native'],77)
        self.assertEqual(feature['properties']['source_uid'],'in:county:9')
        self.assertIsNone(feature['properties']['owner_name'])

    def cleanup_fixture(self):
        # Simulated previously validated SQLite archive with five tile zooms.
        # This fixture tests the deletion gate, not MVT rendering.
        acquisition=self.root/'acquisition'
        work=acquisition/'parcel-worker'
        self.addCleanup(patch.stopall)
        patch.object(W,'ACQUISITION',acquisition).start()
        patch.object(W,'WORK',work).start()
        roots=work/'builds'/'in'
        generation='a'*24
        folder=roots/'generations'/generation
        folder.mkdir(parents=True)
        archive=roots/'in-parcels.mbtiles'
        with sqlite3.connect(archive) as db:
            db.execute('CREATE TABLE metadata(name TEXT,value TEXT)')
            db.executemany('INSERT INTO metadata VALUES (?,?)',[('minzoom','12'),('maxzoom','16'),
                ('json',json.dumps({'vector_layers':[{'id':'parcels'}]}))])
            db.execute('CREATE TABLE tiles(zoom_level INTEGER,tile_data BLOB)')
            db.executemany('INSERT INTO tiles VALUES (?,?)',[(z,b'fixture') for z in range(12,17)])
        raw=acquisition/'parcels'/'in'/'pages'/'0000000000.geojson.gz'
        raw.parent.mkdir(parents=True)
        raw.write_bytes(b'raw fixture data')
        other=acquisition/'parcels'/'mn'/'do-not-delete.gpkg'
        other.parent.mkdir(parents=True)
        other.write_bytes(b'other state')
        config={'sources':[{'key':'statewide'}]}
        receipt=dict(state='in',generation=generation,worker_version=W.VERSION,bytes=archive.stat().st_size,
            sha256=W.digest(archive),features=1,source_records=1,coverage={'source_errors':{}},
            validation={'integrity':'ok','verified_source_ids':1,'tiles':5,'maxzoom_tiles_checked':1,
                        'tiles_by_zoom':{z:1 for z in range(12,17)}},
            accounting={'drawable':1},per_source={'statewide':{'drawable':1}},
            sources={'statewide':{'receipt':{'records':1}}},config_sha256=W.stable_hash(config))
        plan=dict(state='in',generation=generation,archive_sha256=receipt['sha256'],
                  config_sha256=receipt['config_sha256'],files=[dict(path=str(raw),
                  bytes=raw.stat().st_size,sha256=W.digest(raw),source='statewide')])
        W.write_json(folder/'cleanup-plan.json',plan)
        receipt['cleanup_plan_sha256']=W.digest(folder/'cleanup-plan.json')
        return config,roots,archive,receipt,raw,other,folder

    def test_verified_cleanup_and_idempotence(self):
        config,root,archive,receipt,raw,other,folder=self.cleanup_fixture()
        result=W.cleanup_verified('in',config,root,archive,receipt)
        self.assertEqual(result['phase'],'complete')
        self.assertFalse(raw.exists())
        self.assertTrue(other.exists())
        self.assertTrue(archive.exists())
        self.assertEqual(W.cleanup_verified('in',config,root,archive,receipt),result)

    def test_missing_parcel_exception_requires_bound_report(self):
        config,root,archive,receipt,raw,other,folder=self.cleanup_fixture()
        receipt['source_records']=2
        receipt['accounting']['documented_tile_omission']=1
        receipt['per_source']['statewide']['documented_tile_omission']=1
        receipt['sources']['statewide']['receipt']['records']=2
        receipt['validation'].update(expected_source_ids=2,missing_source_ids=1,extra_source_ids=0)
        with self.assertRaisesRegex(ValueError,'archive-bound user acceptance'):
            W.verify_completed_archive(archive,receipt)
        report=folder/'accepted-missing-parcels.json'
        W.write_json(report,dict(archive_sha256=receipt['sha256'],missing_count=1,extra_count=0,
                               missing=[dict(tile_id=2,source_uid='in:statewide:2')]))
        receipt['review']=dict(decision='pass',archive_sha256=receipt['sha256'],accepted_missing_parcels=1,
                               gap_report=str(report),gap_report_sha256=W.digest(report))
        W.verify_completed_archive(archive,receipt)
        report.write_text('{}')
        with self.assertRaisesRegex(ValueError,'report changed'):
            W.verify_completed_archive(archive,receipt)
        self.assertTrue(raw.exists())

    def test_review_status_does_not_apply_to_another_archive(self):
        root=self.root/'builds/ia'
        root.mkdir(parents=True)
        W.write_json(root/'ia-parcels.manifest.json',dict(sha256='a',generation='g'))
        W.write_json(root/'review.json',dict(decision='pass',archive_sha256='a',generation='g',accepted_missing_parcels=1))
        with patch.object(W,'WORK',self.root):
            self.assertEqual(W.reviewed_status('ia','ready-for-review',{})[0],'passed-with-documented-gaps')
            W.write_json(root/'ia-parcels.manifest.json',dict(sha256='b',generation='g'))
            self.assertEqual(W.reviewed_status('ia','ready-for-review',{})[0],'ready-for-review')

    def test_candidate_review_enforces_exact_missing_count_and_zero_extras(self):
        from mapbox_vector_tile.Mapbox import vector_tile_pb2
        review_spec=importlib.util.spec_from_file_location('parcel_review',Path(__file__).with_name('parcel-review.py'))
        review=importlib.util.module_from_spec(review_spec)
        review_spec.loader.exec_module(review)
        review.W=W
        archive=self.root/'candidate.mbtiles'
        ledger=self.root/'accounting.sqlite'
        with sqlite3.connect(ledger) as db:
            db.execute('CREATE TABLE inventory(uid TEXT,outcome TEXT,tile_id INTEGER)')
            db.executemany('INSERT INTO inventory VALUES (?,?,?)',[('ia:scott:1','drawable',1),('ia:scott:2','drawable',2)])
        tile=vector_tile_pb2.tile()
        layer=tile.layers.add();layer.name='parcels';layer.version=2;layer.extent=4096
        feature=layer.features.add();feature.id=1;feature.type=3;feature.geometry.extend([9,0,0,26,10,0,0,10,9,0,15])
        raw=gzip.compress(tile.SerializeToString())
        with sqlite3.connect(archive) as db:
            db.execute('CREATE TABLE metadata(name TEXT,value TEXT)')
            db.executemany('INSERT INTO metadata VALUES (?,?)',[('minzoom','12'),('maxzoom','16'),('bounds','0,0,1,1'),
                ('json',json.dumps({'vector_layers':[{'id':'parcels'}]}))])
            db.execute('CREATE TABLE tiles(zoom_level INTEGER,tile_data BLOB)')
            db.executemany('INSERT INTO tiles VALUES (?,?)',[(z,raw) for z in range(12,17)])
        sha,proof,missing=review.inspect_candidate('ia',archive,ledger,{'written':2},1)
        self.assertEqual(proof['verified_source_ids'],1)
        self.assertEqual(missing,[dict(tile_id=2,source_uid='ia:scott:2',source_key='scott')])
        with self.assertRaisesRegex(ValueError,'Exact user exception'):
            review.inspect_candidate('ia',archive,ledger,{'written':2},0)
        feature.id=3
        with sqlite3.connect(archive) as db:
            db.execute('UPDATE tiles SET tile_data=?',(gzip.compress(tile.SerializeToString()),))
        with self.assertRaisesRegex(ValueError,'extra'):
            review.inspect_candidate('ia',archive,ledger,{'written':2},2)

    def test_corrupt_archive_preserves_raw(self):
        config,root,archive,receipt,raw,other,folder=self.cleanup_fixture()
        archive.write_bytes(b'damaged')
        with self.assertRaises(ValueError):
            W.cleanup_verified('in',config,root,archive,receipt)
        self.assertTrue(raw.exists())
        self.assertTrue(other.exists())

    def test_changed_raw_preserved(self):
        config,root,archive,receipt,raw,other,folder=self.cleanup_fixture()
        raw.write_bytes(b'changed acquisition')
        with self.assertRaises(ValueError):
            W.cleanup_verified('in',config,root,archive,receipt)
        self.assertTrue(raw.exists())
        self.assertFalse((folder/'cleanup-receipt.json').exists())

    def test_wrong_state_and_symlink_refused(self):
        config,root,archive,receipt,raw,other,folder=self.cleanup_fixture()
        self.assertRaises(ValueError,W.scoped_file,other,W.raw_roots('in'))
        raw.unlink()
        raw.symlink_to(other)
        with self.assertRaises(ValueError):
            W.cleanup_verified('in',config,root,archive,receipt)
        self.assertTrue(other.exists())

    def test_failed_source_retains_inputs(self):
        config,root,archive,receipt,raw,other,folder=self.cleanup_fixture()
        receipt['coverage']['source_errors']={'additional-county':'failed'}
        result=W.cleanup_verified('in',config,root,archive,receipt)
        self.assertEqual(result['phase'],'held-source-errors')
        self.assertTrue(raw.exists())

    def test_cleanup_resume_after_interrupt(self):
        config,root,archive,receipt,raw,other,folder=self.cleanup_fixture()
        # Simulate interruption following a verified preflight and first deletion.
        W.write_json(folder/'cleanup-receipt.json',dict(phase='cleaning',
             plan_sha256=receipt['cleanup_plan_sha256'],removed_bytes=0,removed_files=0,started=W.now()))
        raw.unlink()
        result=W.cleanup_verified('in',config,root,archive,receipt)
        self.assertEqual(result['phase'],'complete')
        self.assertTrue(other.exists())

    def test_live_fallbacks(self):
        config,_=W.load_configuration()
        with patch.object(W,'ACQUISITION',self.root),patch.object(W,'WORK',self.root/'worker'),patch.object(W,'acquire_arcgis',return_value=([],{'oid':'OID'})) as arc:
            for st in ('in','mn'):
                result=W.acquire(st,config[st]['sources'][0])
                self.assertEqual(result['kind'],'pages')
                self.assertEqual(arc.call_args.args[1]['url'],config[st]['sources'][0]['fallback_url'])

    def test_sequential_progression(self):
        order=[]
        with patch.object(W,'WORK',self.root),patch.object(W,'state_status',lambda *a,**kw:None),patch.object(W,'discover_sources',side_effect=lambda c,co,ss:order.append(('discover',ss[0]))),patch.object(W,'build',side_effect=lambda st,c,co:order.append(('build-verify-clean',st))):
            W.run_queue({'in':{},'mn':{}},{'in':{},'mn':{}},['in','mn'])
        self.assertEqual(order,[('discover','in'),('build-verify-clean','in'),('discover','mn'),('build-verify-clean','mn')])

    def test_first_update_reacquires_instead_of_reusing_uncorrected_county_cache(self):
        root=self.root/'builds/in'
        root.mkdir(parents=True)
        prior=dict(worker_version=W.VERSION,config_sha256='previous-config',
                   coverage={'source_errors':{},'county_assignment_refresh':{'status':'pending-first-update'}})
        W.write_json(root/'in-parcels.manifest.json',prior)
        config={'sources':[{'key':'statewide'}]}
        with patch.object(W,'WORK',self.root),patch.object(W,'verify_completed_archive'), \
             patch.object(W,'verified_cache') as cache,patch.object(W,'acquire',side_effect=ValueError('probe only')) as acquire:
            W.build('in',config,self.counties)
        cache.assert_not_called()
        acquire.assert_called_once()

    def test_pending_county_refresh_does_not_rebuild_unchanged_snapshot(self):
        root=self.root/'builds/in'
        root.mkdir(parents=True)
        config={'sources':[{'key':'statewide'}]}
        prior=dict(worker_version=W.VERSION,config_sha256=W.stable_hash(config),features=1,
                   coverage={'source_errors':{},'county_assignment_refresh':{'status':'pending-first-update'}})
        W.write_json(root/'in-parcels.manifest.json',prior)
        with patch.object(W,'WORK',self.root),patch.object(W,'cleanup_verified',return_value={'phase':'complete','removed_bytes':0}), \
             patch.object(W,'acquire') as acquire:
            W.build('in',config,self.counties)
        acquire.assert_not_called()

    def test_identifier_resolution_report_triggers_fresh_normalization_on_next_update(self):
        root=self.root/'builds/in'
        (root/'identifier-review').mkdir(parents=True)
        W.write_json(root/'identifier-review/county-identifier-resolution.json',{'first_update_action':'apply county corrections'})
        prior=dict(worker_version=W.VERSION,config_sha256='old-config',coverage={'source_errors':{},'county_boundary_sha256':None})
        W.write_json(root/'in-parcels.manifest.json',prior)
        with patch.object(W,'WORK',self.root),patch.object(W,'verify_completed_archive'), \
             patch.object(W,'verified_cache') as cache,patch.object(W,'acquire',side_effect=ValueError('probe only')) as acquire:
            W.build('in',{'sources':[{'key':'statewide'}]},self.counties)
        cache.assert_not_called()
        acquire.assert_called_once()


if __name__=='__main__':
    unittest.main(verbosity=2)
