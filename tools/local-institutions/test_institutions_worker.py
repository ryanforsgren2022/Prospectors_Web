"""Behavioral checks; all fixtures and renderer work stay on the second SSD."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('institutions_worker', Path(__file__).with_name('institutions-worker.py'))
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)


def snak(value):
    return {'rank': 'normal', 'mainsnak': {'snaktype': 'value', 'datavalue': {'value': value}}}


class WorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = W.config_load(Path(__file__).with_name('institutions-sources.json'))
        W.storage(cls.config)
        cls.base = W.WORK / 'tests'
        cls.base.mkdir(parents=True, exist_ok=True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=self.base))
        self.work_patch = patch.object(W, 'WORK', self.root)
        self.work_patch.start()
        self.data_patch = patch.object(W, 'DATA', self.root / 'AEM/historic-institutions')
        self.data_patch.start()
        (self.root / 'tmp').mkdir()
        self.original_tempdir = tempfile.tempdir
        tempfile.tempdir = str(self.root / 'tmp')
        from shapely.geometry import box
        self.boundary = box(-94, 40, -90, 44)
        self.entity = {'id': 'Q123', 'lastrevid': 456, 'labels': {'en': {'value': 'Test historical jail'}},
            'claims': {'P625': [snak({'longitude': -92.0, 'latitude': 42.0,
                                     'precision': 0.0001, 'globe': 'http://www.wikidata.org/entity/Q2'})]}}

    def tearDown(self):
        tempfile.tempdir = self.original_tempdir
        self.work_patch.stop()
        self.data_patch.stop()
        shutil.rmtree(self.root)

    def record(self, entity=None, families=None):
        return W.normalize_entity('Q123', entity or self.entity,
            families or ['correctional_institution'], 'ia', self.boundary)

    def review(self, record, **changes):
        return dict(record_sha256=record['record_sha256'], decision='include', reviewer='Ryan',
            category='jail', site_status='closed', note='Historical evidence checked',
            evidence_url='https://example.org/history', explicit_current_approval=False, **changes)

    def test_current_requires_site_specific_explicit_approval(self):
        row = self.record()
        review = self.review(row)
        review['site_status'] = 'current'
        self.assertFalse(W.review_valid(review, row))
        review['explicit_current_approval'] = True
        self.assertTrue(W.review_valid(review, row))
        review['reviewer'] = 'worker'
        self.assertFalse(W.review_valid(review, row))

    def test_unknown_status_and_family_mismatch_block_inclusion(self):
        row = self.record()
        review = self.review(row)
        review['site_status'] = 'unknown'
        self.assertFalse(W.review_valid(review, row))
        review['site_status'] = 'closed'
        review['category'] = 'asylum'
        self.assertFalse(W.review_valid(review, row))

    def test_changed_source_invalidates_review(self):
        row = self.record()
        review = self.review(row)
        self.assertTrue(W.review_valid(review, row))
        changed = copy.deepcopy(self.entity)
        changed['lastrevid'] += 1
        self.assertFalse(W.review_valid(review, self.record(changed)))

    def test_missing_ambiguous_outside_and_non_earth_coordinates_are_held(self):
        for mode in ('missing', 'ambiguous', 'outside', 'non-earth'):
            with self.subTest(mode=mode):
                entity = copy.deepcopy(self.entity)
                coords = entity['claims']['P625']
                if mode == 'missing':
                    entity['claims'].pop('P625')
                elif mode == 'ambiguous':
                    other = copy.deepcopy(coords[0])
                    other['mainsnak']['datavalue']['value']['longitude'] = -92.2
                    coords.append(other)
                elif mode == 'outside':
                    coords[0]['mainsnak']['datavalue']['value']['longitude'] = -110
                else:
                    coords[0]['mainsnak']['datavalue']['value']['globe'] = 'http://www.wikidata.org/entity/Q111'
                row = self.record(entity)
                self.assertIsNone(row['geometry'])
                self.assertTrue(row['issues'])

    def test_dissolution_does_not_assert_abandonment_or_closure(self):
        entity = copy.deepcopy(self.entity)
        entity['claims']['P576'] = [snak({'time': '+1920-01-01T00:00:00Z', 'precision': 9})]
        row = self.record(entity)
        self.assertEqual(row['site_status'], 'unknown')
        self.assertEqual(row['review_status'], 'unreviewed')
        self.assertEqual(len(row['dissolution_or_demolition']), 1)

    def test_review_policy_cannot_be_disabled(self):
        config = copy.deepcopy(self.config)
        config['review_policy']['current_facilities_require_explicit_current_approval'] = False
        path = self.root / 'invalid.json'
        W.write_json(path, config)
        with self.assertRaises(ValueError):
            W.config_load(path)

    def test_retained_source_checksum_and_request_are_verified_without_network(self):
        path = self.root / 'page.json'
        W.write_json(path, {'ok': True})
        W.write_json(path.with_suffix('.receipt.json'), {'request': {'url': 'https://example.org/data', 'parameters': {'page': '1'}},
            'sha256': W.file_hash(path)})
        with patch.object(W.urllib.request, 'urlopen', side_effect=AssertionError('network forbidden')):
            self.assertEqual(W.fetch_json(path, 'https://example.org/data', {'page': 1}, self.config), {'ok': True})
            with self.assertRaises(ValueError):
                W.fetch_json(path, 'https://example.org/data', {'page': 2}, self.config)
            W.write_json(path, {'ok': False})
            with self.assertRaises(ValueError):
                W.fetch_json(path, 'https://example.org/data', {'page': 1}, self.config)

    def snapshot(self):
        directory = self.root / 'sources/ia/fixture'
        directory.mkdir(parents=True)
        boundary = {'type': 'FeatureCollection', 'features': [{'type': 'Feature',
            'properties': {'STATE': '19', 'STUSAB': 'IA', 'NAME': 'Iowa'},
            'geometry': {'type': 'Polygon', 'coordinates': [[[-94,40],[-90,40],[-90,44],[-94,44],[-94,40]]]}}]}
        W.write_json(directory / 'boundary.json', boundary)
        W.write_json(directory / 'inventory.json', {'Q123': ['correctional_institution']})
        W.write_json(directory / 'entities/000000.json', {'entities': {'Q123': self.entity}})
        W.write_json(directory / 'snapshot.json', {'state': 'ia', 'config_sha256': W.value_hash(self.config),
            'inventory_rechecked': True, 'source_records': 1,
            'files': {str(p.relative_to(directory)): W.file_hash(p) for p in directory.rglob('*.json')}})
        W.atomic_link(directory, directory.parent / 'current')
        return directory

    def test_real_offline_build_current_gate_exact_tile_ids_and_tamper_detection(self):
        self.snapshot()
        with patch.object(W.urllib.request, 'urlopen', side_effect=AssertionError('offline build attempted networking')):
            first = W.build('ia', self.config)
            manifest = W.verify_build(first, self.config)
            self.assertTrue(manifest['outputs']['reviewed']['empty'])
            self.assertEqual(manifest['outputs']['candidates']['validation']['features_verified'], 1)
            self.assertEqual(manifest['accounting']['unreviewed_drawable'], 1)
            row = W.read_json(first / 'ledger.json')[0]
            review = self.review(row)
            review['site_status'] = 'current'
            W.write_json(self.root / 'reviews/ia.json', {'Q123': review})
            blocked = W.build('ia', self.config)
            blocked_manifest = W.verify_build(blocked, self.config)
            self.assertTrue(blocked_manifest['outputs']['reviewed']['empty'])
            review['explicit_current_approval'] = True
            W.write_json(self.root / 'reviews/ia.json', {'Q123': review})
            included = W.build('ia', self.config)
            included_manifest = W.verify_build(included, self.config)
            self.assertEqual(included_manifest['outputs']['reviewed']['validation']['features_verified'], 1)
            self.assertTrue(included_manifest['outputs']['candidates']['empty'])
            archive = included / included_manifest['outputs']['reviewed']['archive']
            with sqlite3.connect(archive) as db:
                db.execute('DELETE FROM map WHERE zoom_level=16')
            with self.assertRaises(ValueError):
                W.verify_build(included, self.config)

    def test_failed_new_build_does_not_replace_previous_generation(self):
        self.snapshot()
        first = W.build('ia', self.config)
        W.write_json(self.root / 'reviews/ia.json', {'Q123': self.review(W.read_json(first / 'ledger.json')[0])})
        with patch.object(W, 'render', side_effect=RuntimeError('renderer failed')):
            with self.assertRaises(RuntimeError):
                W.build('ia', self.config)
        self.assertEqual((self.root / 'builds/ia/current').resolve(), first)
        W.verify_build(first, self.config)

    def test_wrong_uuid_stops_before_processing(self):
        with patch.object(W.subprocess, 'check_output', return_value='some-other-disk\n'):
            with self.assertRaises(W.Paused):
                W.storage(self.config)

    def test_offline_mode_blocks_acquisition_but_not_build(self):
        with patch.object(W, 'LOCAL', self.root / 'local'):
            (W.LOCAL / 'state').mkdir(parents=True)
            (W.LOCAL / 'state/offline').touch()
            W.guard(self.config)
            with self.assertRaises(W.Paused):
                W.guard(self.config, network=True)

    def test_category_pagination_deduplicates_facility_and_skips_people_categories(self):
        config = copy.deepcopy(self.config)
        config['sources']['wikipedia']['roots'] = [{'title': 'Jails in {state}', 'family': 'correctional_institution'}]
        calls = []
        def fake(path, url, params, _config):
            calls.append(params)
            if params['gcmtitle'] == 'Category:Jails in Iowa' and 'gcmcontinue' not in params:
                return {'continue': {'gcmcontinue': 'page-two'}, 'query': {'pages': [
                    {'pageid': 1, 'ns': 0, 'title': 'Historic Jail', 'pageprops': {'wikibase_item': 'Q123'}},
                    {'pageid': 2, 'ns': 14, 'title': 'Category:Prisoners in Iowa'},
                    {'pageid': 3, 'ns': 14, 'title': 'Category:Historic jails in Iowa'}]}}
            return {'batchcomplete': True, 'query': {'pages': [
                {'pageid': 1, 'ns': 0, 'title': 'Historic Jail', 'pageprops': {'wikibase_item': 'Q123'}},
                {'pageid': 4, 'ns': 0, 'title': 'A page without an item', 'pageprops': {}}]}}
        with patch.object(W, 'fetch_json', side_effect=fake):
            result = W.discover_categories('ia', self.root / 'discovery', config)
        self.assertEqual(result, {'Q123': ['correctional_institution']})
        self.assertEqual(len(calls), 3)
        self.assertTrue(all('Prisoners' not in row['gcmtitle'] for row in calls))
        self.assertEqual(len(W.read_json(self.root / 'discovery/leads.json')['unresolved']), 2)

    def test_general_defunct_hospitals_and_human_entities_are_held(self):
        row = W.normalize_entity('Q123', self.entity, ['psychiatric_institution'], 'ia', self.boundary,
                                 [{'requires_psychiatric_text': True}])
        self.assertIn('unconfirmed_psychiatric_scope', row['issues'])
        entity = copy.deepcopy(self.entity)
        entity['claims']['P31'] = [snak({'id': 'Q5'})]
        self.assertIn('not_an_institution_entity', self.record(entity)['issues'])

    def test_source_change_between_display_and_review_is_rejected(self):
        self.snapshot()
        args = W.parser().parse_args(['review', '--state', 'ia', '--id', 'Q123', '--record-sha256', 'old-record',
            '--decision', 'include', '--reviewer', 'Ryan', '--note', 'Reviewed old data', '--category', 'jail',
            '--site-status', 'current', '--allow-current', '--evidence-url', 'https://example.org/history'])
        with self.assertRaisesRegex(ValueError, 'reviewed record changed'):
            W.record_review(args, self.config)
        self.assertFalse((self.root / 'reviews/ia.json').exists())

    def test_all_twelve_state_contracts_use_historic_institutions_identity(self):
        for code in W.STATE_CODES:
            root = W.layer_contract(code, self.config)
            self.assertEqual(root, W.DATA / code)
            self.assertFalse(root.is_symlink())
            contract = W.read_json(root / f'{code}-historic-institutions.layer.json')
            self.assertEqual(contract['display_name'], 'Historic Institutions')
            self.assertEqual(contract['dataset'], 'historic-institutions')
            self.assertEqual(contract['source_layer'], 'historic_institutions')
            self.assertNotIn('worker', contract['tiles_directory'])

    def test_export_is_real_named_data_and_detects_embedded_wrong_identity(self):
        self.snapshot()
        W.build('ia', self.config)
        export = W.verify_export('ia', self.config)
        tiles = W.DATA / 'ia/tiles'
        archive = tiles / 'ia-historic-institutions-candidates.mbtiles'
        self.assertFalse(tiles.is_symlink())
        self.assertFalse(archive.is_symlink())
        self.assertTrue(archive.is_file())
        self.assertEqual(export['display_name'], 'Historic Institutions')
        with sqlite3.connect(archive) as db:
            self.assertEqual(dict(db.execute('SELECT name,value FROM metadata'))['name'], 'Historic Institutions')
            db.execute("UPDATE metadata SET value='institutions-worker' WHERE name='name'")
        with self.assertRaises(ValueError):
            W.verify_export('ia', self.config)

    def test_layout_migration_preserves_bytes_and_creates_twelve_physical_state_roots(self):
        legacy = self.root / 'legacy'
        active = self.root / 'acquisition/historic-institutions'
        legacy.mkdir()
        active.parent.mkdir()
        payload = b'original retained source bytes\n'
        (legacy / 'retained-source.json').write_bytes(payload)
        with patch.object(W, 'LEGACY_WORK', legacy), patch.object(W, 'WORK', active):
            W.migrate_layout(self.config)
            self.assertFalse(active.is_symlink())
            self.assertEqual((active / 'retained-source.json').read_bytes(), payload)
            self.assertEqual((legacy / 'retained-source.json').read_bytes(), payload)
            for code in W.STATE_CODES:
                self.assertTrue((W.DATA / code / 'tiles').is_dir())
                self.assertFalse((W.DATA / code / 'tiles').is_symlink())


if __name__ == '__main__':
    unittest.main()
