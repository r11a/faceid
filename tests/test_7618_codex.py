"""Follow-up checks against the local release. No network, no real Access1 or cameras."""
import json
import time
from unittest.mock import Mock, patch
import pytest
import test_7617 as fixes
from test_7617_codex import scenario
from app import setup_wizard
from app.camera_profiles import DOOR_KEY
from app.frigate_api import FrigateAPI
from app.native_source import NativeSource


@pytest.mark.parametrize('field', ['activation_id', 'pairing', 'source'])
def test_incomplete_grant_stops_sync_without_retiring_assignment(field):
    with scenario(fixes.suite.Exchange) as t:
        t.assigned()
        original = dict(t.a.assigned)
        data = json.loads(t.profiles.path.read_text())
        data['front'][DOOR_KEY][field] = ''
        t.profiles.path.write_text(json.dumps(data))
        before = len(t.a.pools)
        ok = t.c._report_security_once()
        print(field, 'sync ok', ok, 'new publications', len(t.a.pools) - before, 'assignments left', len(t.a.assigned))
        assert t.a.assigned == original
        assert not ok and len(t.a.pools) == before and t.c.not_ready()


@pytest.mark.parametrize('choice', ['auto', 'selected'])
def test_changed_frigate_selection_needs_confirmation(choice):
    with scenario(fixes.suite.Exchange) as t:
        t.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream',
                          trust_local_video_network=True, liveness_mode='required')
        t.profiles.set_wakeup('front', event_source='native')
        if choice == 'selected':
            setup_wizard.apply_setup(t.root,t.profiles,{'streams':{'front':'front_main'}})
        t.assigned()
        source = FrigateAPI('https://frigate.invalid')
        source.restream_overrides = t.profiles.restream_map()
        t.processor.frigate = source
        real_selection = NativeSource(Mock(),t.processor,pool=Mock())
        def selected(alias):
            source._stream_config_until = 0
            reply = Mock(status_code=200)
            reply.json.return_value = {'cameras': {'front': {'live': {'streams': {'Primary':alias}}}},
                                       'go2rtc': {'streams': {alias:[]}}}
            with patch.object(source,'request',return_value=reply):
                entry = real_selection.wanted().get('front')
                return entry[0].rsplit('/',1)[-1] if entry else None
        initial = selected('front_main')
        assert initial == 'front_main'
        previous = t.c.assignment('front')
        assert t.c.door_camera('front')
        current = selected('replacement_view')
        t.c._report_security_once()
        print(choice, initial, 'to', current, 'same permission', t.c.assignment('front') == previous, 'eligible', t.c.door_camera('front'))
        assert current is None or current == initial or not t.c.door_camera('front')


@pytest.mark.parametrize('restart', [False, True])
def test_conflict_survives_restart_without_admin_approval(restart):
    with scenario(fixes.OutdatedPoolTests) as t:
        t.outdated(10)
        t.profiles.update('front',min_face_px=40,role='entry',observation_source='direct_rtsp',
                          direct_rtsp_url='rtsp://192.168.1.9/ch1')
        current = dict(t.a.grants)
        with patch('app.access1.time.time',return_value=time.time()+3600):
            peer = t.restarted() if restart else t.c
            ok = peer._report_security_once()
        print('restart',restart,'sync ok',ok, 'server list preserved', t.a.grants==current)
        assert current == t.a.grants and not ok
