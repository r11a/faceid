import hashlib
import hmac
import json
import threading
import time
import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import cv2
import numpy as np
import pytest
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.bot_config import BotConfig
from app.bot_transport import ProviderClient, ProviderFailure, normalize_telegram, normalize_whatsapp
from app.bot_enrollment import BotEnrollment
from app.bot_api import register
from app.gallery import Gallery
from app.guest_access import GuestAccess


def configured(tmp_path):
    config = BotConfig(tmp_path)
    config.update({'telegram': {'enabled': True, 'bot_token': '123456:secret_token', 'allowed_senders': ['7']},
                   'whatsapp': {'enabled': True, 'access_token': 'token', 'phone_number_id': '123',
                                'app_secret': 'secret', 'verify_token': 'verify', 'allowed_senders': ['972501234567']}})
    return config


def test_config_masks_credentials_retains_blanks_and_refuses_unreadable_store(tmp_path):
    config = configured(tmp_path)
    public = config.public()
    assert public['telegram']['bot_token_configured']
    assert 'secret_token' not in json.dumps(public)
    config.update({'telegram': {'bot_token': ''}})
    assert config.read()['telegram']['bot_token'] == '123456:secret_token'
    config.update({'telegram': {'enabled': False}, 'clear_secrets': ['telegram.bot_token']})
    assert not config.public()['telegram']['bot_token_configured']
    config.path.write_text('broken')
    with pytest.raises(OSError):
        config.update({'telegram': {'enabled': False}})
    assert config.path.read_text() == 'broken'


@pytest.mark.parametrize('bad', [
    {'telegram': {'enabled': 'false'}}, {'telegram': {'allowed_senders': '7'}},
    {'telegram': {'bot_token': ['secret']}}, {'telegram': {'unrecognized_secret': 'never expose'}},
    {'whatsapp': {'enabled': True}}, {'unknown_provider': {'secret': 'never expose'}},
])
def test_corrupt_persisted_bot_config_fails_closed_and_does_not_expose_or_overwrite(tmp_path, bad):
    config = BotConfig(tmp_path)
    config.path.write_text(json.dumps(bad))
    original = config.path.read_bytes()
    with pytest.raises(OSError): config.read()
    with pytest.raises(OSError): config.public()
    with pytest.raises(OSError): config.update({'telegram': {'enabled': False}})
    assert config.path.read_bytes() == original


def test_provider_messages_are_scoped_private_fresh_and_identifier_based():
    update = {'update_id': 4, 'message': {'message_id': 9, 'date': 1000, 'from': {'id': 7}, 'chat': {'id': 7, 'type': 'private'}, 'text': '/start'}}
    message = normalize_telegram(update)
    assert message['id'] == '4' and message['sender'] == '7'
    update['message']['chat']['type'] = 'group'
    assert normalize_telegram(update) is None
    update['message']['chat']['type'] = 'private'
    update['message']['chat']['id'] = 99
    assert normalize_telegram(update) is None
    payload = {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '123'}, 'messages': [{'id': 'wamid.1', 'from_user_id': 'US.123', 'timestamp': '1000', 'type': 'text', 'text': {'body': 'guest'}}]}}]}]}
    assert normalize_whatsapp(payload, '123')[0]['sender'] == 'US.123'
    assert normalize_whatsapp(payload, '999') == []


@pytest.fixture
def service(tmp_path):
    config = configured(tmp_path)
    embedding = np.zeros(512, np.float32); embedding[0] = 1
    face = SimpleNamespace(bbox=np.array([30, 30, 150, 150]), det_score=.99, normed_embedding=embedding,
                           kps=np.array([[65, 70], [115, 70], [90, 94], [70, 120], [110, 120]]))
    image = np.random.default_rng(2).integers(0, 255, (180, 180, 3), dtype=np.uint8)
    image_bytes = cv2.imencode('.jpg', image)[1].tobytes()
    processor = SimpleNamespace(cameras={'Gate'}, min_face_quality=.1, guest_access=GuestAccess(tmp_path), access1=None)
    transport = SimpleNamespace(download=lambda *args: image_bytes, send=lambda *args: None)
    app = BotEnrollment(tmp_path, Gallery(tmp_path), SimpleNamespace(faces=lambda image: [face]), processor,
                        config=config, transport=transport, clock=lambda: 1000.)
    app.test_image = image_bytes
    return app


def message(service, text='', media=None, sender='7', key=None):
    service.test_counter = getattr(service, 'test_counter', 0) + 1
    msg = {'provider': 'telegram', 'id': key or str(service.test_counter), 'sender': sender,
           'chat': sender, 'timestamp': service.clock(), 'text': text, 'media_id': media}
    return service.handle(msg)


def fill(service, kind='person'):
    assert 'סוג' in message(service, '/start')
    message(service, kind)
    message(service, 'Alice')
    message(service, '+972501234567')
    message(service, 'alice@example.test')
    message(service, 'Company')
    message(service, '-')
    if kind == 'guest':
        message(service, '-')
        message(service, '24')
        message(service, '2')
    message(service, 'Gate')
    message(service, 'ללא')
    message(service, 'ללא')
    assert 'תמונה' in message(service, '', media='photo1')
    return message(service, 'המשך')


def test_full_person_form_confirms_once_and_uses_real_gallery(service):
    assert message(service, '/start', sender='8') is None
    summary = fill(service)
    assert 'Alice' in summary and 'אישור' in summary
    assert service.gallery.persons() == {}
    answer = message(service, 'אישור', key='confirm')
    assert 'נשמר' in answer
    people = service.gallery.persons()
    assert len(people) == 1 and next(iter(people.values()))['count'] == 1
    assert message(service, 'אישור', key='confirm') == answer
    assert len(service.gallery.persons()) == 1
    record = service.registrations()[0]
    assert record['kind'] == 'person' and record['identity_id'] in people
    assert record['permissions']['access1']['state'] == 'not_requested'
    assert not list(service.work.glob('*/photo-*.jpg'))


def test_guest_form_uses_existing_expiry_camera_and_second_factor_policy(service):
    fill(service, 'guest')
    message(service, 'אישור')
    guest = service.processor.guest_access.list()[0]
    assert guest['name'] == 'Alice' and guest['max_entries'] == 2
    assert guest['allowed_cameras'] == ['Gate'] and guest['valid_until'] == 87400
    decision = service.processor.guest_access.evaluate(guest['id'], camera='Gate', score=.99,
                                                      runner_up_score=.1, liveness_confirmed=True, second_factor=False)
    assert not decision['authorized'] and 'second_factor_required' in decision['reasons']
    assert not service.gallery.persons()


def test_replay_expiry_cancel_and_ambiguous_photo_never_enroll(service):
    fill(service)
    assert 'בוטל' in message(service, '/cancel')
    assert not service.gallery.persons() and not list(service.work.glob('*/photo-*.jpg'))
    msg = {'provider': 'telegram', 'id': 'old', 'sender': '7', 'chat': '7', 'timestamp': 1., 'text': '/start'}
    assert service.handle(msg) is None
    fill(service)
    service.clock = lambda: 4000.
    assert 'פג' in message(service, 'אישור')
    assert not service.gallery.persons()


def test_multiple_faces_and_malformed_image_are_rejected_before_any_gallery_write(service):
    message(service, '/start'); message(service, 'person'); message(service, 'Alice')
    for answer in ['-', '-', '-', '-', 'Gate', 'ללא', 'ללא']:
        message(service, answer)
    face = service.engine.faces(None)[0]
    service.engine.faces = lambda image: [face, face]
    assert 'אדם אחד' in message(service, '', media='photo')
    service.transport.download = lambda *args: b'not an image'
    assert 'תמונה תקינה' in message(service, '', media='invalid')
    assert not service.gallery.persons()


def test_restart_preserves_pending_form_and_confirmation_is_idempotent(service):
    fill(service)
    restarted = BotEnrollment(service.root, service.gallery, service.engine, service.processor,
                              config=service.config, transport=service.transport, clock=service.clock)
    assert 'נשמר' in message(restarted, 'אישור', key='new-confirm')
    again = BotEnrollment(service.root, service.gallery, service.engine, service.processor,
                         config=service.config, transport=service.transport, clock=service.clock)
    assert 'נשמר' in message(again, 'אישור', key='new-confirm')
    assert len(service.gallery.persons()) == 1


def test_different_people_cannot_be_combined_into_one_person(service):
    fill(service)
    message(service, 'עריכה')
    face = service.engine.faces(None)[0]
    other = np.zeros(512, np.float32); other[1] = 1
    service.engine.faces = lambda image: [SimpleNamespace(**{**vars(face), 'normed_embedding': other})]
    assert 'אותו אדם' in message(service, '', media='different')
    message(service, 'המשך'); message(service, 'אישור')
    assert next(iter(service.gallery.persons().values()))['count'] == 1


def test_revoked_provider_configuration_rejects_queued_work_and_abandons_old_form(service):
    fill(service)
    queued = {'provider': 'telegram', 'id': 'queued-confirm', 'sender': '7', 'chat': '7', 'timestamp': 1000., 'text': 'אישור'}
    assert service.enqueue(queued)
    service.config.update({'telegram': {'bot_token': '999:new_token'}})
    assert service.handle(queued) is None
    assert not service.gallery.persons()
    assert 'סוג' in message(service, 'אישור')
    assert not list(service.work.glob('*/photo-*.jpg'))


def test_admin_disable_purges_drafts_and_same_credentials_cannot_replay_old_confirmation(service):
    fill(service)
    incoming = {'provider': 'telegram', 'id': 'queued-confirm', 'sender': '7', 'chat': '7', 'timestamp': 1000., 'text': 'אישור'}
    assert service.enqueue(incoming)
    service.configure({'telegram': {'enabled': False}})
    assert not list(service.work.glob('*/photo-*.jpg'))
    service.configure({'telegram': {'enabled': True}})
    assert service.handle(incoming) is None
    assert not service.gallery.persons()
    with service.connection() as con:
        assert con.execute('SELECT count(*) FROM sessions').fetchone()[0] == 0
        assert con.execute("SELECT state FROM inbox WHERE id='queued-confirm'").fetchone()[0] == 'ignored'


def test_startup_reconciles_disabled_drafts_and_expired_photos(service):
    fill(service)
    service.config.update({'telegram': {'enabled': False}})
    BotEnrollment(service.root, service.gallery, service.engine, service.processor, config=service.config, clock=service.clock)
    assert not list(service.work.glob('*/photo-*.jpg'))
    service.config.update({'telegram': {'enabled': True}})
    fill(service)
    BotEnrollment(service.root, service.gallery, service.engine, service.processor, config=service.config, clock=lambda: 4000.)
    assert not list(service.work.glob('*/photo-*.jpg'))


def test_crash_after_atomic_identity_promotion_recovers_without_duplicate_faces(service, monkeypatch):
    fill(service)
    original = service._permissions
    def crash_once(*args):
        service._permissions = original
        raise OSError('simulated interruption after promotion')
    monkeypatch.setattr(service, '_permissions', crash_once)
    with pytest.raises(OSError): message(service, 'אישור', key='crash-confirm')
    assert len(service.gallery.persons()) == 1 and not service.registrations()
    restarted = BotEnrollment(service.root, service.gallery, service.engine, service.processor,
                              config=service.config, transport=service.transport, clock=service.clock)
    assert 'נשמר' in message(restarted, 'אישור', key='crash-confirm')
    assert len(restarted.registrations()) == 1
    assert next(iter(restarted.gallery.persons().values()))['count'] == 1


def test_disable_and_reenable_during_poll_keeps_new_worker_and_no_stale_poll_admission(service):
    entered, release, fresh = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def updates(options, offset):
        calls.append(1)
        if len(calls) == 1:
            entered.set(); release.wait(5)
            return [{'update_id': 999, 'message': {'from': {'id': 7}, 'chat': {'id': 7, 'type': 'private'}, 'date': 1000, 'text': '/start'}}]
        fresh.set(); time.sleep(.02); return []
    service.transport.updates = updates
    service.start(); assert entered.wait(2)
    service.stop()
    service.start()
    try:
        assert fresh.wait(2)
        release.set(); time.sleep(.08)
        with service.connection() as con:
            assert not con.execute("SELECT 1 FROM inbox WHERE id='999'").fetchone()
        assert service._thread.is_alive()
    finally:
        release.set(); service.stop()


def test_worker_keeps_unsent_reply_after_stop_during_processing_and_recovers(service):
    original = service.handle
    stop = threading.Event()
    incoming = {'provider': 'telegram', 'id': 'pause', 'sender': '7', 'chat': '7', 'timestamp': 1000., 'text': '/start'}
    service.enqueue(incoming)
    def interrupted(message):
        result = original(message); stop.set(); return result
    service.handle = interrupted
    sent = []
    service.transport.send = lambda *args: sent.append(args)
    service._worker(stop)
    with service.connection() as con:
        assert con.execute("SELECT state FROM inbox WHERE id='pause'").fetchone()[0] == 'processed'
    assert sent == []
    service.handle = original
    next_stop = threading.Event()
    service.transport.send = lambda *args: (sent.append(args), next_stop.set())
    service._worker(next_stop)
    assert len(sent) == 1


def test_poison_message_does_not_starve_other_registrars(service):
    incoming = {'provider': 'telegram', 'id': 'bad', 'sender': '7', 'chat': '7', 'timestamp': 1000., 'text': '/start'}
    service.enqueue(incoming); service.enqueue({**incoming, 'id': 'good'})
    original = service.handle
    stop = threading.Event()
    def process(message):
        if message['id'] == 'bad': raise OSError('broken private data')
        return original(message)
    service.handle = process
    sent = []
    service.transport.send = lambda *args: (sent.append(args), stop.set())
    service._worker(stop)
    assert len(sent) == 1
    with service.connection() as con:
        assert con.execute("SELECT attempts FROM inbox WHERE id='bad'").fetchone()[0] == 1


def test_whatsapp_webhook_verifies_raw_signature_before_processing_and_admin_is_required(service):
    app = FastAPI()
    register(app, {}, service.engine, service.gallery, service.processor, service.root, service=service)
    client = TestClient(app)
    assert client.get('/api/bots').status_code == 403
    url = '/api/bots/whatsapp/webhook'
    assert client.get(url, params={'hub.mode': 'subscribe', 'hub.verify_token': 'verify', 'hub.challenge': '123'}).text == '123'
    assert client.get(url, params={'hub.mode': 'subscribe', 'hub.verify_token': 'wrong', 'hub.challenge': '123'}).status_code == 403
    payload = {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '123'}, 'messages': [{'id': 'wa1', 'from': '972501234567', 'timestamp': '1000', 'type': 'text', 'text': {'body': '/start'}}]}}]}]}
    raw = json.dumps(payload).encode()
    assert client.post(url, content=raw).status_code == 403
    assert client.post(url, content=raw, headers={b'X-Hub-Signature-256': b'sha256=\xff'}).status_code == 403
    signature = 'sha256=' + hmac.new(b'secret', raw, hashlib.sha256).hexdigest()
    response = client.post(url, content=raw, headers={'X-Hub-Signature-256': signature})
    assert response.status_code == 200
    assert service.pending_count() == 1
    assert client.post(url, content=raw, headers={'X-Hub-Signature-256': signature}).status_code == 200
    assert service.pending_count() == 1


def test_whatsapp_queue_wait_does_not_block_other_http_requests(service):
    app = FastAPI()
    register(app, {}, service.engine, service.gallery, service.processor, service.root, service=service)
    @app.get('/health')
    async def health(): return {'ok': True}
    entered, release = threading.Event(), threading.Event()
    def blocked_enqueue(message):
        entered.set(); release.wait(2); return True
    service.enqueue = blocked_enqueue
    raw = json.dumps({'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '123'}, 'messages': [{'id': 'async-wa1', 'from': '972501234567', 'timestamp': '1000', 'type': 'text', 'text': {'body': '/start'}}]}}]}]}).encode()
    signature = 'sha256=' + hmac.new(b'secret', raw, hashlib.sha256).hexdigest()
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            pending = asyncio.create_task(client.post('/api/bots/whatsapp/webhook', content=raw, headers={'X-Hub-Signature-256': signature}))
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                assert not pending.done()
                assert (await asyncio.wait_for(client.get('/health'), timeout=.5)).status_code == 200
            finally:
                release.set()
                assert (await pending).status_code == 200
    asyncio.run(check())


@pytest.mark.parametrize('group_fields', [{'group_id': 'a-real-group'}, {'group_id': ''}, {'group_id': None}, {'recipient_type': 'group'}])
def test_signed_whatsapp_group_cannot_confirm_or_reply_to_private_registration(service, group_fields):
    sender = '972501234567'
    def private(text='', media=None, key=''):
        return service.handle({'provider': 'whatsapp', 'id': key, 'sender': sender, 'chat': sender,
                               'timestamp': 1000., 'text': text, 'media_id': media})
    for index, answer in enumerate(['/start', 'person', 'Alice', '-', '-', '-', '-', 'Gate', 'ללא', 'ללא']):
        private(answer, key=f'private-{index}')
    private(media='photo', key='private-photo')
    assert 'אישור' in private('המשך', key='private-summary')
    with service.connection() as con:
        before = con.execute('SELECT data FROM sessions').fetchone()[0]
        con.execute("UPDATE inbox SET state='sent',message='{}'")
        count = con.execute('SELECT count(*) FROM inbox').fetchone()[0]
    sent = []
    service.transport.send = lambda *args: sent.append(args)
    app = FastAPI()
    register(app, {}, service.engine, service.gallery, service.processor, service.root, service=service)
    raw = json.dumps({'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '123'}, 'messages': [{'id': 'group-confirm', 'from': sender, 'timestamp': '1000',
        'type': 'text', 'text': {'body': 'אישור'}, **group_fields}]}}]}]}).encode()
    signature = 'sha256=' + hmac.new(b'secret', raw, hashlib.sha256).hexdigest()
    assert TestClient(app).post('/api/bots/whatsapp/webhook', content=raw, headers={'X-Hub-Signature-256': signature}).status_code == 200
    with service.connection() as con:
        assert con.execute('SELECT count(*) FROM inbox').fetchone()[0] == count
        assert con.execute('SELECT data FROM sessions').fetchone()[0] == before
    stop = threading.Event()
    timer = threading.Timer(.1, stop.set); timer.start()
    try:
        service._worker(stop)
    finally:
        timer.cancel()
    assert sent == [] and not service.gallery.persons() and not service.registrations()
    assert 'נשמר' in private('אישור', key='private-confirm')
    assert len(service.gallery.persons()) == 1


def test_form_only_fetches_cameras_when_relevant(service):
    calls = []
    service.processor.frigate = SimpleNamespace(cameras=lambda: calls.append(1) or ['Gate'])
    message(service, '/start'); message(service, 'person'); message(service, 'Alice')
    for answer in ['-', '-', '-']:
        message(service, answer)
    assert calls == []
    message(service, '-')
    assert len(calls) == 1


class Reply:
    def __init__(self, body, mime='application/json', status=200):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers, self.status_code = {'content-type': mime}, status
        stream = BytesIO(self.body)
        self.raw = SimpleNamespace(read1=lambda size, **kwargs: stream.read(size))
    def __enter__(self): return self
    def __exit__(self, *args): pass


def test_actual_telegram_http_adapter_downloads_and_enrolls_once_with_fake_provider(service):
    calls = []
    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        assert kwargs['allow_redirects'] is False and kwargs['timeout']
        if url.endswith('/getFile'):
            return Reply({'ok': True, 'result': {'file_path': 'photos/face.jpg', 'file_size': len(service.test_image)}})
        if '/file/bot' in url:
            return Reply(service.test_image, 'image/jpeg')
        return Reply({'ok': True, 'result': {}})
    service.transport = ProviderClient(SimpleNamespace(request=request))
    fill(service); message(service, 'אישור')
    assert next(iter(service.gallery.persons().values()))['count'] == 1
    service.transport.send('telegram', service.config.read()['telegram'], '7', 'נשמר')
    assert calls[-1][2]['json']['protect_content'] is True
    assert calls[-1][2]['json']['chat_id'] == '7'


def test_signed_whatsapp_full_form_through_real_adapter_and_worker_enrolls_exactly_once(service):
    sent, stop = [], threading.Event()
    def request(method, url, **kwargs):
        if url.endswith('/19'):
            return Reply({'url': 'https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=19',
                          'file_size': len(service.test_image), 'mime_type': 'image/jpeg'})
        if url.startswith('https://lookaside.fbsbx.com/'):
            return Reply(service.test_image, 'image/jpeg')
        assert url.endswith('/123/messages')
        sent.append(kwargs['json']); stop.set()
        return Reply({'messages': [{'id': str(len(sent))}]})
    service.transport = ProviderClient(SimpleNamespace(request=request))
    app = FastAPI()
    register(app, {}, service.engine, service.gallery, service.processor, service.root, service=service)
    client = TestClient(app)
    last_request = None
    steps = ['/start', 'person', 'Alice', '-', '-', '-', '-', 'Gate', 'ללא', 'ללא', None, 'המשך', 'אישור']
    for index, answer in enumerate(steps):
        item = {'id': f'wa-flow-{index}', 'from': '972501234567', 'timestamp': '1000',
                'type': 'image' if answer is None else 'text'}
        item['image' if answer is None else 'text'] = {'id': '19'} if answer is None else {'body': answer}
        raw = json.dumps({'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
            'metadata': {'phone_number_id': '123'}, 'messages': [item]}}]}]}).encode()
        headers = {'X-Hub-Signature-256': 'sha256=' + hmac.new(b'secret', raw, hashlib.sha256).hexdigest()}
        last_request = {'content': raw, 'headers': headers}
        assert client.post('/api/bots/whatsapp/webhook', **last_request).status_code == 200
        assert not service.gallery.persons()
        stop = threading.Event()
        timeout = threading.Timer(3, stop.set)
        timeout.start()
        try:
            service._worker(stop)
        finally:
            timeout.cancel()
        assert len(sent) == index + 1
    assert 'נשמר' in sent[-1]['text']['body']
    assert sent[-1]['to'] == '972501234567'
    assert next(iter(service.gallery.persons().values()))['count'] == 1
    assert service.registrations()[0]['provider'] == 'whatsapp'
    assert client.post('/api/bots/whatsapp/webhook', **last_request).status_code == 200
    assert service.pending_count() == 0 and len(service.gallery.persons()) == 1


def test_whatsapp_media_origin_size_and_recipient_are_bound_to_provider(service):
    calls = []
    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith('/19'):
            return Reply({'url': 'https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=19', 'file_size': len(service.test_image), 'mime_type': 'image/jpeg'})
        if url.startswith('https://lookaside.fbsbx.com/'):
            return Reply(service.test_image, 'image/jpeg')
        return Reply({'messages': [{'id': 'wa1'}]})
    transport = ProviderClient(SimpleNamespace(request=request))
    options = service.config.read()['whatsapp']
    assert transport.download('whatsapp', options, '19') == service.test_image
    transport.send('whatsapp', options, 'US.123', 'hello')
    assert calls[-1][2]['json']['recipient'] == 'US.123'
    assert 'to' not in calls[-1][2]['json']
    transport.injected_session.request = lambda *a, **k: Reply({'url': 'https://127.0.0.1/private', 'file_size': 2, 'mime_type': 'image/jpeg'})
    with pytest.raises(ProviderFailure, match='invalid_media_origin'):
        transport.download('whatsapp', options, '19')


def test_provider_reader_enforces_body_limit_deadline_and_secret_safe_errors():
    client = ProviderClient(SimpleNamespace(request=lambda *a, **k: Reply(b'oversized', 'image/jpeg')))
    with pytest.raises(ProviderFailure, match='response_too_large'):
        client._request('GET', 'https://api.telegram.org/file/botSECRET/image.jpg', limit=2)
    with patch('app.bot_transport.time.monotonic', side_effect=[1, 2, 28]):
        with pytest.raises(ProviderFailure, match='deadline_exceeded'):
            client._request('GET', 'https://api.telegram.org/file/botSECRET/image.jpg')
    client.injected_session.request = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('SECRET URL'))
    with pytest.raises(ProviderFailure, match='^provider_unavailable$'):
        client._request('GET', 'https://api.telegram.org/file/botSECRET/image.jpg')


def test_role_request_is_not_a_face_grant_and_uses_permission_service(service):
    calls = []
    service.processor.registration_permissions = SimpleNamespace(apply=lambda *args: calls.append(args) or {
        'ui': {'state': 'applied'}, 'access1': {'state': 'pending', 'reason': 'grant_api_unavailable'}})
    message(service, '/start'); message(service, 'person'); message(service, 'Alice')
    for answer in ['-', '-', '-', '-', 'Gate', 'Lobby access', 'a' * 32, 'viewer']:
        message(service, answer)
    message(service, '', media='photo'); message(service, 'המשך')
    assert calls == []
    reply = message(service, 'אישור')
    assert calls[0][3]['ui'] == {'user_id': 'a' * 32, 'role': 'viewer'}
    assert calls[0][3]['access1']['description'] == 'Lobby access'
    record = service.registrations()[0]
    assert record['permissions']['ui']['state'] == 'applied'
    assert record['permissions']['access1']['state'] == 'pending'
    assert record['state'] == 'permissions_pending'
    assert 'ממתין' in reply


def test_chat_uses_a_numbered_frozen_account_choice_and_hebrew_role(service):
    accounts = {'a' * 32: {'id': 'a' * 32, 'name': 'רונן', 'is_admin': False}}
    service.processor.access_control = SimpleNamespace(accounts=SimpleNamespace(get=lambda: accounts))
    message(service, '/start'); message(service, 'person'); message(service, 'Alice')
    for answer in ['-', '-', '-', '-', 'Gate']:
        message(service, answer)
    prompt = message(service, 'ללא')
    assert '1. רונן' in prompt and 'a' * 32 not in prompt
    accounts['b' * 32] = {'id': 'b' * 32, 'name': 'אדם אחר', 'is_admin': False}
    message(service, '1'); message(service, 'צפייה')
    message(service, '', media='photo')
    summary = message(service, 'המשך')
    assert 'צפייה · רונן' in summary
    message(service, 'אישור')
    assert service.registrations()[0]['permissions']['ui']['user_id'] == 'a' * 32


def test_duplicate_ha_account_names_include_distinct_identifier_in_prompt_and_confirmation(service):
    accounts = {key * 32: {'id': key * 32, 'name': 'רונן', 'is_admin': False} for key in ('a', 'b')}
    service.processor.access_control = SimpleNamespace(accounts=SimpleNamespace(get=lambda: accounts))
    for answer in ['/start', 'person', 'Alice', '-', '-', '-', '-', 'Gate']:
        message(service, answer)
    prompt = message(service, 'ללא')
    assert 'רונן · aaaaaaaa' in prompt and 'רונן · bbbbbbbb' in prompt
    assert 'בחר מספר' in message(service, 'רונן')
    message(service, '2'); message(service, 'צפייה'); message(service, '', media='photo')
    assert 'רונן · bbbbbbbb' in message(service, 'המשך')

