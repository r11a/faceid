"""7.6.19: restore as one step, pictures and settings that are never lost, the order of calibration."""
import io
import json
import random
import sqlite3
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import restore, setup_wizard
from app.audit import AuditStore
from app.backup_util import build_backup_gz, prune_backups, write_backup_file
from app.calibration import _predict
from app.camera_profiles import CameraProfiles, ProfilesUnreadable
from app.decision import DecisionAccumulator, DecisionPolicy
from app.gallery import Gallery
from app.main import restore_audit
from app.webui import build_app
import test_7616 as suite

IMAGE = np.zeros((48, 48, 3), np.uint8)
ADMIN = 'app.access1_admin.require_pairing_admin'
STATIC = Path(__file__).parents[1] / 'static'
FULL = OSError(28, 'No space left on device')


def vector(number):
    return np.eye(1, 512, number, dtype=np.float32)[0]


def archive(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w:gz') as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            if content is None:
                info.type = tarfile.DIRTYPE
            else:
                info.size = len(content)
            tar.addfile(info, io.BytesIO(content or b''))
    return data.getvalue()


class Site:
    """One installation: people, history, camera settings."""
    def __init__(self, root, *people, event=None, cameras=None):
        self.root = root
        self.gallery = Gallery(root)
        for number, name in enumerate(people):
            self.gallery.add_face(self.gallery.create_person(name), IMAGE + number, vector(number))
        if event:
            AuditStore(root / 'audit.db').start_event(event, 'front', 1e9)
        self.profiles = CameraProfiles(root / 'camera_profiles.json')
        if cameras:
            self.profiles.path.write_text(json.dumps(cameras))

    def restore(self, data, merge=False):
        return restore.restore(io.BytesIO(data), data_dir=self.root, gallery=self.gallery, profiles=self.profiles, merge=merge)

    def names(self):
        return sorted(person['name'] for person in self.gallery.persons().values())

    def events(self):
        with closing(sqlite3.connect(self.root / 'audit.db')) as con:
            return sorted(row[0] for row in con.execute('SELECT event_id FROM events'))

    def state(self):
        """Everything a restore may touch, byte for byte."""
        paths = [path.relative_to(self.root) for path in self.root.rglob('*') if path.is_file()]
        return {path.as_posix(): (self.root / path).read_bytes() for path in paths
                if path.parts[0] not in ('backups', 'unknowns') and not path.name.endswith(('-wal', '-shm'))}


class RestoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.live = self.site('live')
        self.other = Site(self.base / 'other', 'Dana', 'Noa', event='then', cameras={'front': {'min_face_px': 60}})
        self.backup = build_backup_gz(self.other.root)

    def site(self, name):
        return Site(self.base / name, 'Dana', event='now', cameras={'front': {'min_face_px': 40}})

    def clean(self):
        self.assertFalse((self.live.root / restore.WORK).exists())
        self.assertFalse((self.live.root / restore.JOURNAL).exists())

    def test_a_merge_adds_only_what_is_missing(self):
        before = self.live.state()
        answer = self.live.restore(self.backup, merge=True)
        self.assertEqual((self.live.names(), answer['kept'], answer['restart_required'], answer['safety_backup']),
                         (['Dana', 'Noa'], ['Dana'], False, None))
        after = self.live.state()
        self.assertEqual({name: after.get(name) for name in before}, before)
        self.assertEqual({name.split('/')[1] for name in set(after) - set(before)}, {'noa'})
        restore_audit(self.live.root)
        self.assertEqual(self.live.events(), ['now'])
        self.clean()

    def test_a_merge_never_brings_a_second_person_of_one_name(self):
        someone = self.other.gallery.create_person('Someone')
        self.other.gallery.rename_person('dana', 'Dani')
        self.other.gallery.rename_person(someone, 'DANA')
        answer = self.live.restore(build_backup_gz(self.other.root), merge=True)
        self.assertEqual((self.live.names(), sorted(answer['kept'])), (['Dana', 'Noa'], ['DANA', 'Dani']))

    def test_a_replacement_takes_everything_and_keeps_a_safety_backup(self):
        old = self.live.root / 'body' / 'old'
        old.mkdir(parents=True)
        (old / 'x.jpg').write_bytes(b'x')
        answer = self.live.restore(self.backup)
        self.assertEqual((self.live.names(), answer['restart_required'], answer['mode']), (['Dana', 'Noa'], True, 'replace'))
        self.assertEqual(self.live.profiles.get('front')['min_face_px'], 60)
        self.assertEqual(list((self.live.root / 'body').iterdir()), [])
        self.assertEqual(self.live.events(), ['now'])           # until the next start
        restore_audit(self.live.root)
        self.assertEqual(self.live.events(), ['then'])
        self.assertEqual(set(Gallery(self.live.root).persons()), {'dana', 'noa'})
        Site(self.base / 'third').restore(Path(answer['safety_backup']).read_bytes())
        self.assertEqual(set(Gallery(self.base / 'third').persons()), {'dana'})
        self.clean()

    def test_an_unusable_file_changes_nothing(self):
        before, newer = self.live.state(), json.dumps({'format': 99}).encode()
        middle = len(self.backup) // 2
        bad = {'no archive': b'text', 'cut short': self.backup[:middle],
               'damaged gzip footer': self.backup[:-8] + bytes([self.backup[-8] ^ 1]) + self.backup[-7:],
               'flipped': self.backup[:middle] + bytes([self.backup[middle] ^ 255]) + self.backup[middle + 1:],
               'no gallery': archive({'manifest.json': b'{}'}), 'newer': archive({'manifest.json': newer, 'persons': None}),
               'settings': archive({'persons': None, 'system/settings.json': b'{"a":'}),
               'cameras': archive({'persons': None, 'system/camera_profiles.json': b'[]'}),
               'history': archive({'persons': None, 'system/audit.db': b'SQLite format 3\0' + b'x' * 5000}),
               'outside': archive({'persons': None, 'persons/../../x': b'x'}), 'absolute': archive({'/persons/x': b'x'}),
               'windows': archive({'persons/..\\..\\x': b'x'}), 'elsewhere': archive({'persons': None, 'connection.json': b'{}'}),
               'code': archive({'persons': None, 'body/model/classifier.pkl': b'x'})}
        for what, data in bad.items():
            for merge in (False, True):
                if what == 'no gallery' and merge:
                    continue            # nothing to add, nothing to lose
                with self.subTest(what, merge=merge):
                    with self.assertRaises(ValueError):
                        self.live.restore(data, merge)
                    self.assertEqual((self.live.state(), self.live.names()), (before, ['Dana']))
                    self.clean()

    def test_a_failure_at_any_point_leaves_the_state_from_before(self):
        real = Path.replace
        for merge, steps in ((False, 8), (True, 2)):
            self.live = self.site(f'fail{merge}')
            before, at = self.live.state(), 0
            while True:
                at += 1
                calls = []

                def replace(path, target):
                    calls.append(path)
                    if len(calls) == at:
                        raise FULL
                    return real(path, target)
                with patch.object(Path, 'replace', replace):
                    try:
                        self.live.restore(self.backup, merge)
                        break
                    except OSError:
                        pass
                self.assertEqual((self.live.state(), self.live.names()), (before, ['Dana']), (merge, at))
                self.clean()
            self.assertGreater(at, steps)
            self.assertEqual(self.live.names(), ['Dana', 'Noa'])

    def test_a_gallery_that_does_not_load_is_taken_back(self):
        before = self.live.state()
        with patch.object(self.live.gallery, 'reload', side_effect=OSError('disk')), self.assertRaises(OSError):
            self.live.restore(self.backup)
        self.assertEqual((self.live.state(), self.live.names()), (before, ['Dana']))
        self.clean()

    def test_a_power_cut_at_any_point_is_undone_at_the_next_start(self):
        class PowerCut(BaseException):
            pass

        real, unlink = Path.replace, Path.unlink
        for merge, steps in ((False, 8), (True, 2)):
            self.live = self.site(f'cut{merge}')
            before, at = self.live.state(), 0
            while True:
                at += 1
                calls = []

                def replace(path, target):
                    calls.append(path)
                    if len(calls) >= at:            # from here on nothing happens any more, no undo either
                        raise PowerCut
                    return real(path, target)

                def remove(path, **options):
                    if len(calls) >= at:
                        raise PowerCut
                    return unlink(path, **options)
                done = False
                with patch.object(Path, 'replace', replace), patch.object(Path, 'unlink', remove):
                    try:
                        self.live.restore(self.backup, merge)
                        done = True
                    except PowerCut:
                        pass
                if done:
                    break
                for _ in range(2):                  # also when the first start is cut off too
                    restore.recover(self.live.root)
                self.assertEqual(self.live.state(), before, (merge, at))
                self.live.gallery = Gallery(self.live.root)         # a new process
                self.assertEqual(set(self.live.gallery.persons()), {'dana'})
                self.clean()
            self.assertGreater(at, steps)
            self.assertEqual(self.live.names(), ['Dana', 'Noa'])

    def test_an_unfinished_restore_is_undone_before_anything_is_opened(self):
        text = (Path(__file__).parents[1] / 'app/main.py').read_text(encoding='utf-8')
        start = text[text.index('def main():'):]
        self.assertLess(start.index('restore.recover(data_dir)'), start.index('restore_audit(data_dir)'))

    def test_damaged_people_stay_out_and_are_named(self):
        (self.other.root / 'persons' / 'noa' / 'meta.json').write_text('{"name":')
        data = build_backup_gz(self.other.root)
        for merge in (True, False):
            answer = self.live.restore(data, merge)
            self.assertEqual((answer['damaged'], self.live.names(), Gallery(self.live.root).damaged), (['noa'], ['Dana'], []))

    def test_a_merge_brings_back_what_is_damaged_here(self):
        whole = self.live.state()
        (self.live.root / 'persons' / 'dana' / 'meta.json').write_text('{"name":')
        self.live.profiles.path.write_text('{"front":')
        self.live.gallery.reload()
        self.assertEqual((self.live.gallery.damaged, self.live.names()), (['dana'], []))
        answer = self.live.restore(self.backup, merge=True)
        self.assertEqual((self.live.gallery.damaged, self.live.names(), answer['kept'], answer['restart_required']), ([], ['Dana', 'Noa'], [], True))
        self.assertEqual(self.live.profiles.get('front')['min_face_px'], 60)
        self.assertEqual(self.live.state()['audit.db'], whole['audit.db'])
        kept = {path.name.split('-', 1)[1]: path for path in (self.live.root / 'backups' / 'damaged').iterdir()}
        self.assertEqual((kept['dana'] / 'meta.json').read_text(), '{"name":')
        self.assertEqual(kept['camera_profiles.json'].read_text(), '{"front":')
        self.clean()

    def test_only_one_restore_at_a_time(self):
        with restore._running, self.assertRaises(restore.Busy):
            self.live.restore(self.backup)
        self.assertEqual(self.live.restore(self.backup)['persons'], 2)

    def test_the_page_gets_the_reason(self):
        with patch('app.webui.register_access1_routes'):
            client = TestClient(build_app({'faceid': {}}, Mock(), self.live.gallery,
                                          Mock(camera_profiles=self.live.profiles, access_control=None), self.live.root, STATIC))

        def post(data):
            return client.post('/api/restore', files={'file': ('b.tar.gz', data)})
        self.assertEqual(post(b'x').status_code, 400)
        with patch('app.restore._swap', side_effect=FULL), self.assertLogs('faceid.web', 'ERROR'):
            self.assertEqual(post(self.backup).status_code, 500)
        with restore._running:
            self.assertEqual(post(self.backup).status_code, 409)
        self.live.profiles.on_change = Mock()
        self.assertEqual(post(self.backup).json()['persons'], 2)
        self.assertTrue(self.live.profiles.on_change.called)

    def test_backups_of_one_second_are_kept_in_order(self):
        folder = self.base / 'b'
        with patch('app.backup_util.time.strftime', return_value='20010101-010101'):
            made = [write_backup_file(self.live.root, folder).name for _ in range(11)]
        later = 'faceid-backup-20010101-010102.tar.gz'
        (folder / later).write_bytes(b'x')
        self.assertEqual(len(set(made)), 11)
        prune_backups(folder, 3)
        self.assertEqual({path.name for path in folder.iterdir()}, {later, *made[-2:]})


class GalleryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.gallery = Gallery(self.root)
        self.slug = self.gallery.create_person('Dana')
        self.folder = self.gallery.persons_dir / self.slug

    def add(self, number):
        return self.gallery.add_face(self.slug, IMAGE + number, vector(number))

    def test_a_photo_that_is_not_saved_is_not_known(self):
        from app import gallery as module
        first = self.add(0)
        for name in ('_atomic_save_npy', '_atomic_write_json', '_save_picture'):
            real, calls = getattr(module, name), []

            def once(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    raise FULL
                return real(*args, **kwargs)
            with patch.object(module, name, once), self.assertRaises(OSError):
                self.add(1)
            for gallery in (self.gallery, Gallery(self.root)):
                entry = gallery._cache[self.slug]
                self.assertEqual((entry['files'], len(entry['emb'])), ([first], 1), name)
            self.assertEqual([path.name for path in self.folder.glob('*.jpg')], [first])
        for fault in (patch('app.gallery.cv2.imencode', return_value=(False, None)), patch.object(Path, 'write_bytes', side_effect=FULL)):
            with fault, self.assertRaises(OSError):
                self.add(1)
            self.assertEqual(self.gallery._cache[self.slug]['files'], [first])

    def test_a_save_cut_off_before_the_list_finds_its_own_photo(self):
        first = self.add(0)
        meta = (self.folder / 'meta.json').read_bytes()
        second = self.add(1)
        (self.folder / 'meta.json').write_bytes(meta)
        again = Gallery(self.root)._cache[self.slug]
        self.assertEqual((again['files'], len(again['emb'])), ([first, second], 2))

    def test_a_missing_photo_is_never_shown_as_another(self):
        names = [self.add(number) for number in range(3)]
        (self.folder / names[1]).unlink()
        for _ in range(2):
            again = Gallery(self.root)
            self.assertEqual((again._cache[self.slug]['files'], len(again._cache[self.slug]['emb'])), (names, 3))
            self.assertEqual(len(list(self.folder.glob('*.jpg'))), 2)
        again.delete_face(self.slug, names[1])
        self.assertEqual(Gallery(self.root)._cache[self.slug]['files'], [names[0], names[2]])

    def test_the_repair_of_double_names_ends(self):
        for name in ('a.jpg', 'a_dup1.jpg', 'a_dup1_1.jpg', 'a_dup1_2.jpg', 'a_dup2.jpg'):
            (self.folder / name).write_bytes(name.encode())
        files, changed = self.gallery._repair_person(self.folder, {'files': ['a.jpg', 'a.jpg', 'a_dup2.jpg', 'a.jpg']}, np.zeros((4, 512)))
        self.assertEqual((files, changed), (['a.jpg', 'a_dup1_3.jpg', 'a_dup2.jpg', 'a_dup3.jpg'], True))
        self.assertEqual([(self.folder / name).read_bytes() for name in files], [b'a.jpg', b'a.jpg', b'a_dup2.jpg', b'a.jpg'])

    def test_one_damaged_person_does_not_stop_the_others(self):
        self.add(0)
        whole = (self.folder / 'meta.json').read_bytes()
        bad = self.gallery.persons_dir / 'bad'
        bad.mkdir()

        def matrix(value):
            data = io.BytesIO()
            np.save(data, value.astype(np.float32))
            return data.getvalue()
        good = matrix(np.zeros((1, 512)))
        for meta, emb in ((b'{"name":', good), (b'[]', good), (b'\xff', good), (b'{"files": 3}', good), (whole, b''), (whole, good[:99]),
                          (whole, b'x'), (whole, matrix(np.zeros((1, 4)))), (whole, matrix(np.full((1, 512), np.nan)))):
            (bad / 'meta.json').write_bytes(meta)
            (bad / 'embeddings.npy').write_bytes(emb)
            with self.assertLogs('app.gallery', 'ERROR'):
                again = Gallery(self.root)
            self.assertEqual((list(again._cache), again.damaged), (['dana'], ['bad']))
            self.assertEqual((bad / 'meta.json').read_bytes(), meta)
        self.assertNotEqual(again.create_person('bad'), 'bad')      # the folder is taken

    def test_a_damaged_ignored_face_is_left_out(self):
        for name, content in (('i1', {'embedding': [0.1]}), ('i2', {}), ('i3', {'embedding': vector(3).tolist()})):
            (self.gallery.ignored_dir / f'{name}.json').write_text(json.dumps(content))
        again = Gallery(self.root)
        self.assertEqual((again._ign_ids, again.match_ignored(vector(3))), (['i3'], 1.0))

    def test_pictures_of_one_millisecond(self):
        names = [self.add(0), self.add(1)]
        with patch('app.gallery.time.time', return_value=1e9):
            made = [self.gallery.save_unknown(IMAGE, vector(number), {}) for number in (5, 6)]
            for name in names:
                self.gallery.unassign_face(self.slug, name)
        self.assertEqual([len(list(self.gallery.unknown_dir.glob(kind))) for kind in ('*.json', '*.jpg')], [4, 4])
        self.gallery.ignore_unknown(made[0])
        (self.gallery.unknown_dir / f'{made[0]}.json').write_text(json.dumps({'embedding': vector(7).tolist()}))
        (self.gallery.unknown_dir / f'{made[0]}.jpg').write_bytes(b'x')
        self.gallery.ignore_unknown(made[0])
        self.assertEqual((len(set(self.gallery._ign_ids)), len(list(self.gallery.ignored_dir.glob('*.jpg')))), (2, 2))

    def test_recognition_goes_on_when_a_review_picture_cannot_be_saved(self):
        with patch('app.gallery._save_picture', side_effect=FULL), self.assertLogs('app.gallery', 'ERROR'):
            self.assertIsNone(self.gallery.save_unknown(IMAGE, vector(1), {}))
            self.gallery._ign_ids, self.gallery._ign_groups, self.gallery._ign_emb = ['i1'], ['g'], vector(1)[None]
            self.assertIsNone(self.gallery.add_ignore_anchor(IMAGE, vector(2)))
        self.assertEqual((list(self.gallery.unknown_dir.iterdir()), self.gallery._ign_ids), ([], ['i1']))


class ProfileTests(unittest.TestCase):
    OWN = {'gpu_decode': True, 'decode_width': 1280, 'decode_step': 2}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'camera_profiles.json'
        self.profiles = CameraProfiles(self.path)

    def site(self, entry, apply=True):
        site = {'format': setup_wizard.SITE_FORMAT, 'version': setup_wizard.SITE_VERSION, 'cameras': {'front': entry}}
        return setup_wizard.import_site({}, self.root, self.profiles, site, ['front'], apply=apply)

    def test_no_save_replaces_a_damaged_file(self):
        p, stream = self.profiles, {'observation_source': 'frigate_restream', 'trust_local_video_network': True}
        ways = {'update': lambda: p.update('front', min_face_px=40, role='entry'), 'role': lambda: p.set_role('front', 'entry'),
                'enabled': lambda: p.set_enabled('front', False), 'keep open': lambda: p.set_keep_open('front', True),
                'wake-up': lambda: p.set_wakeup('front', trigger_fps=3),
                'add': lambda: p.add_direct_camera('yard', 'rtsp://192.168.1.5/1'), 'remove': lambda: p.remove_direct_camera('front'),
                'door on': lambda: p.set_door_use('front', True), 'door off': lambda: p.set_door_use('front', False),
                'import': lambda: self.site({'min_face_px': 50})}
        for body in ({'streams': {'front': 'x'}}, {'cameras': {'front': None}}, {'sources': {'front': stream}}):
            ways[f'setup {list(body)[0]}'] = lambda body=body: setup_wizard.apply_setup(self.root, p, body)
        for content in (b'{"other": {"role":"entry"},', b'[]', b'\xff\xfe', b''):
            self.path.write_bytes(content)
            for name, way in ways.items():
                with self.subTest(name, content=content):
                    with self.assertRaises(ProfilesUnreadable):
                        way()
                    self.assertEqual(self.path.read_bytes(), content)
            self.assertEqual((p.expire_shadows(), p.unreadable(), self.path.read_bytes()), ([], True, content))

    def test_starting_over_keeps_the_damaged_file(self):
        self.assertIsNone(self.profiles.set_damaged_aside())        # missing: nothing to do
        self.profiles.set_enabled('front', True)
        self.assertIsNone(self.profiles.set_damaged_aside())
        self.path.write_bytes(b'{"front":')
        kept = self.profiles.set_damaged_aside()
        self.assertEqual(((self.root / kept).read_bytes(), self.profiles.unreadable()), (b'{"front":', False))
        self.profiles.update('front', min_face_px=40, role='entry')
        self.assertEqual(self.profiles.get('front')['role'], 'entry')

    def test_saving_a_camera_repairs_its_own_entry(self):
        back = {'role': 'exit', 'min_face_px': 70}
        ways = (lambda: self.profiles.update('front', min_face_px=40, role='entry'), lambda: self.site({'min_face_px': 40}),
                lambda: setup_wizard.apply_setup(self.root, self.profiles, {'cameras': {'front': self.OWN}}))
        for damage in (None, [], ['x'], 'x', True, 5):
            for way in ways:
                self.path.write_text(json.dumps({'front': damage, 'back': back}))
                self.profiles.observation_config('front')       # recognition reads it without an error
                way()
                stored = json.loads(self.path.read_text())
                self.assertEqual((stored['back'], type(stored['front']), self.profiles.door_grants()), (back, dict, {}), damage)

    def test_an_import_leaves_the_decoding_it_does_not_mention(self):
        own, other = self.OWN, {'gpu_decode': False, 'decode_width': 0, 'decode_step': 1}

        def put(entry, apply=True):
            self.path.write_text(json.dumps({'front': {'min_face_px': 48, **own}}))
            return self.site(entry, apply)['cameras'].get('front')
        self.assertEqual(put({'min_face_px': 64}), ['min_face_px'])
        self.assertEqual(self.profiles.get('front')['decode'], own)
        put(other)
        self.assertEqual(self.profiles.get('front')['decode'], other)
        self.assertEqual(put({'decode_default': True}, apply=False), sorted(own))
        put({'decode_default': True})
        self.assertIsNone(self.profiles.get('front')['decode'])
        for part in ({'decode_step': 2}, {'decode_step': 2, 'decode_default': True}, {**own, 'decode_step': 99}):
            with self.assertRaises(ValueError):
                put(part)
            self.assertEqual(self.profiles.get('front')['decode'], own)
        for stored in ({'min_face_px': 48}, {'min_face_px': 48, **own}):        # an export gives the same camera back
            self.path.write_text(json.dumps({'front': stored}))
            entry = setup_wizard.export_site({}, self.root, self.profiles, 'x')['cameras']['front']
            put(entry)
            self.assertEqual(self.profiles.get('front')['decode'], own if 'decode_step' in stored else None)

    def test_a_stream_is_saved_only_when_frigate_confirms_it(self):
        from app.access1_admin import require_setup_admin
        from app.setup_api import register
        processor = Mock(camera_profiles=self.profiles)
        app = FastAPI()
        register(app, {'faceid': {}}, Mock(), Mock(), processor, self.root)
        app.dependency_overrides[require_setup_admin] = lambda: 'admin'
        client = TestClient(app)

        def post(alias, camera='front'):
            return client.post('/api/setup/apply', json={'streams': {camera: alias}}).status_code
        full = {'cameras': {'front': {}}, 'go2rtc': {'streams': {'front': [], 'front_sub': []}}}
        for answer, alias, camera, status in ((full, 'front_sub', 'front', 200), ({}, 'front', 'front', 503), (None, 'front', 'front', 503),
                                              ({}, 'front_sub', 'front', 200), (full, 'front', 'yard', 400), (full, 'x', 'front', 400)):
            processor.frigate.config.return_value = answer
            self.assertEqual(post(alias, camera), status, (alias, camera))
            self.assertEqual(self.profiles.restream_map(), {'front': 'front_sub'})
        processor.frigate.config.return_value = {}
        self.assertEqual((post(None), self.profiles.restream_map()), (200, {}))

    def test_the_health_page_shows_damage_and_the_way_out(self):
        gallery = Gallery(self.root)
        gallery.create_person('bad')
        (gallery.persons_dir / 'bad' / 'meta.json').write_text('{')
        gallery.reload()
        self.path.write_text('{')
        processor = Mock(camera_profiles=self.profiles, access_control=None, events={}, audit=None, stream_observations=None)
        processor.history_status.return_value = {}
        processor.setup_missing = []
        with patch('app.webui.register_access1_routes'):
            app = build_app({'faceid': {}}, Mock(), gallery, processor, self.root, STATIC)
        client, health = TestClient(app), next(route.endpoint for route in app.routes if getattr(route, 'path', '') == '/api/health')
        shown = health(Mock(state=Mock(faceid_session={})))
        self.assertEqual((shown['damaged_people'], shown['camera_settings_damaged']), (['bad'], True))
        self.assertEqual(client.post('/api/cameras/settings/start-over').status_code, 403)
        self.assertTrue(self.profiles.unreadable())
        with patch(ADMIN, AsyncMock(return_value='admin')):
            for path, status in (('front/profile', 503), ('settings/start-over', 200), ('settings/start-over', 409), ('front/profile', 200)):
                body = {'min_face_px': 40, 'role': 'entry', 'liveness_mode': 'advisory'} if 'profile' in path else None
                self.assertEqual(client.post(f'/api/cameras/{path}', json=body).status_code, status, path)


class CalibrationOrderTests(unittest.TestCase):
    def test_the_report_decides_as_recognition_does(self):
        """20,000 random events against the recognition's own decision."""
        chance, answers = random.Random(7619), {}
        for _ in range(20000):
            threshold, margin, needed = chance.choice((.4, .44, .5)), chance.choice((0, .08, .2)), chance.choice((1, 2, 3))
            engine = DecisionAccumulator(DecisionPolicy(match_threshold=threshold, match_margin=margin, min_confirmations=needed))
            rows, answer = [], None
            for _ in range(chance.randint(0, 9)):
                person, score = chance.choice(('Alice', 'Bob', 'Carol')), chance.randint(30, 70) / 100
                runner, ignored = round(score - chance.randint(0, 25) / 100, 2), chance.random() < .1
                vote = engine.add(key=str(chance.randint(0, 30)), person=person, slug=person.lower(), score=score, runner_up='x',
                                  runner_up_score=runner, ignore_group='g' if ignored else None, ignore_score=.95 if ignored else 0.)
                rows.append({'status': vote.status, 'person': person, 'score': score, 'margin': score - runner})
                if vote.status in ('recognized', 'ignored'):
                    answer = vote.person if vote.status == 'recognized' else None
                    rows += [{'status': 'recognized_candidate', 'person': 'Later', 'score': .9, 'margin': .5}] * 5
                    break
            self.assertEqual(_predict(rows, threshold, margin, needed), answer, (rows, threshold, margin, needed))
            answers[answer] = answers.get(answer, 0) + 1
        self.assertGreater(min(answers.values()), 500)


class QuickSwapTests(unittest.TestCase):
    """The next known person stands exactly where a recognized one stood."""
    def scene(self, mode):
        scene = suite.CameraTests()
        scene.setUp()
        self.addCleanup(scene.doCleanups)
        self.addCleanup(scene.tearDown)
        scene.mode(mode)
        if mode == 'required':
            scene.door_on()
            scene.a.assign(scene.camera)
            scene.c._report_security_once()
        self.log, start, end = [], scene.w._start, scene.w._end

        def started(person, *args):
            self.log.append(('start', scene.w.last_frame[1]))
            return start(person, *args)

        def ended(person, reason, now=None):
            if person.event:
                self.log.append((reason, scene.w.last_frame[1]))
            return end(person, reason, now)
        scene.w._start, scene.w._end = started, ended
        return scene

    def test_the_picture_that_shows_the_next_person_opens_their_event(self):
        scene = self.scene('local_only')
        scene.look(4.5, scene.ALICE)
        del self.log[:]
        scene.look(2, scene.BOB)
        self.assertEqual([what for what, _ in self.log[:2]], ['face_track_changed', 'start'])
        self.assertEqual(self.log[0][1], self.log[1][1])
        scene.look(4)
        scene.quiet()
        self.assertEqual(scene.people(), ['Alice', 'Bob'])

    def test_a_door_still_needs_three_live_pictures_of_the_next_person(self):
        scene = self.scene('required')
        scene.look(4.5, scene.ALICE)
        self.assertEqual(scene.requests, ['alice'])
        del self.log[:]
        for _ in range(24):
            scene.look(.25, scene.BOB)
            if len(scene.requests) > 1:
                break
        self.assertEqual(scene.requests, ['alice', 'bob'])
        self.assertGreaterEqual(scene.w.last_frame[1] - self.log[1][1] + 1, 3)


if __name__ == '__main__':
    unittest.main()
