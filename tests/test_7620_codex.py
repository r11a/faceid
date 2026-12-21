"""7.6.18 independent offline review. Run in the candidate test environment.
Uses FaceID's own temporary profiles, fake catalog and in-memory Access1 fixture.
No real readers, cameras or access requests.
"""
import json
import time
from unittest.mock import patch

import pytest
import test_7618 as release
from test_7617_codex import scenario
from app.camera_profiles import DOOR_KEY


def edit(t, change):
    data = json.loads(t.profiles.path.read_text())
    change(data['front'])
    t.profiles.path.write_text(json.dumps(data))


def test_confirmed_stream_cannot_be_relearned_if_saved_name_is_missing():
    with scenario(release.StreamTests) as t:
        t.assigned()
        assert t.stream() == 'front_main'
        original = t.c.assignment('front')
        edit(t, lambda row: row[DOOR_KEY].pop('stream'))
        t.offer('other_view', 'front_main', 'other_view')
        t.c._report_security_once()
        t.source.wanted()
        t.c._report_security_once()
        selected = t.stream()
        eligible = t.c.door_camera('front')
        print('Missing stream field', selected, eligible, t.c.assignment('front') == original)
        assert not (selected == 'other_view' and eligible)


@pytest.mark.parametrize('field', ('host_blank', 'host_missing', 'rtsp_blank', 'rtsp_missing'))
def test_incomplete_source_is_not_an_explicit_revocation(field):
    with scenario(release.StreamTests) as t:
        if field.startswith('rtsp'):
            t.profiles.update('front', min_face_px=40, role='entry', observation_source='direct_rtsp',
                              direct_rtsp_url='rtsp://192.168.1.9/ch1', trust_local_video_network=True)
        t.assigned()
        original = dict(t.a.assigned)
        def damage(row):
            container, key = ((row, 'direct_rtsp_url') if field.startswith('rtsp')
                              else (row[DOOR_KEY], 'frigate'))
            if field.endswith('blank'):
                container[key] = ''
            else:
                container.pop(key)
        edit(t, damage)
        count = len(t.a.pools)
        ok = t.c._report_security_once()
        print(field, ok, len(t.a.pools)-count, len(t.a.assigned), t.c.damaged_profile)
        assert not ok and len(t.a.pools) == count
        assert t.a.assigned == original and t.c.damaged_profile == 'front'


def test_transient_failed_conflict_write_is_retried():
    with scenario(release.ConflictTests) as t:
        t.assigned()
        t.a.revision = int(time.time())+10
        t.a.grants = {'elsewhere':'newer'}
        with patch('app.access1.atomic', side_effect=OSError('simulated temporary disk error')):
            t.c._sync_round()
        assert t.c.not_ready() == 'door_pool_outdated'
        assert not t.c._report_security_once()  # second identical refusal, disk available
        print('Conflict persisted after retry', bool(t.saved()))
        t.profiles.update('front', min_face_px=40, role='entry', observation_source='direct_rtsp',
                          direct_rtsp_url='rtsp://192.168.1.9/ch1')
        old = dict(t.a.grants)
        later = t.later(t.restarted())
        print('post restart', later, old == t.a.grants)
        assert t.saved() and not later and t.a.grants == old


def test_interrupted_source_selection_requires_the_same_activation():
    with scenario(release.StreamTests) as t:
        t.offer(None)
        t.c.door_use('front', True)
        before = t.profiles.door_grants()['front']
        def change_while_waiting(camera):
            with patch.object(t.frigate, 'default_stream', return_value=None):
                t.c.door_use(camera, False)
                t.c.door_use(camera, True)
            return 'front_main'
        with patch.object(t.frigate, 'default_stream', side_effect=change_while_waiting):
            t.profiles.confirm_door_streams(t.frigate)
        assert t.profiles.door_grants()['front'] != before
        t.offer('other_view', 'front_main', 'other_view')
        t.source.wanted()
        print('After new activation',t.stream())
        assert t.stream() != 'front_main'


def test_absent_approved_stream_does_not_use_alternate_on_restart():
    with scenario(release.StreamTests) as t:
        t.assigned()
        t.offer('other_view', 'other_view')
        t.restarted()
        t.source.wanted()
        assert t.stream() is None
        t.offer('other_view', 'front_main','other_view')
        assert t.stream() == 'front_main'
