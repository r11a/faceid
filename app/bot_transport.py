"""Official Telegram/WhatsApp adapters with fixed origins and bounded media reads."""
import re
import time
import threading
from urllib.parse import quote, urlsplit

import requests

from .bot_config import sender_id


MAX_IMAGE_BYTES = 10 * 1024 * 1024


def normalize_telegram(update):
    if not isinstance(update, dict) or type(update.get('update_id')) is not int:
        return None
    message = update.get('message') or {}
    chat, author = message.get('chat') or {}, message.get('from') or {}
    if chat.get('type') != 'private' or chat.get('id') != author.get('id') or author.get('is_bot'):
        return None
    try:
        sender = sender_id(author['id'], 'telegram')
        stamp = float(message['date'])
    except (ValueError, KeyError, TypeError):
        return None
    photos = message.get('photo') or []
    photo = photos[-1] if photos and isinstance(photos[-1], dict) else {}
    document = message.get('document') or {}
    media = photo.get('file_id') or (document.get('file_id') if document.get('mime_type') in ('image/jpeg', 'image/png') else None)
    return {'provider': 'telegram', 'id': str(update['update_id']), 'sender': sender, 'chat': sender,
            'timestamp': stamp, 'text': str(message.get('text') or message.get('caption') or '')[:2000],
            'media_id': str(media)[:512] if media else None}


def normalize_whatsapp(payload, phone_number_id):
    if not isinstance(payload, dict) or payload.get('object') != 'whatsapp_business_account':
        return []
    result = []
    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            value = change.get('value') or {}
            if change.get('field') != 'messages' or (value.get('metadata') or {}).get('phone_number_id') != phone_number_id:
                continue
            for message in value.get('messages') or []:
                # Group webhooks identify the participant in `from` too; never
                # merge that conversation with the registrar's private session.
                if not isinstance(message, dict) or 'group_id' in message or message.get('recipient_type') == 'group':
                    continue
                if message.get('type') not in ('text', 'image'):
                    continue
                try:
                    sender = sender_id(message.get('from_user_id') or message['from'], 'whatsapp')
                    stamp = float(message['timestamp'])
                except (ValueError, KeyError, TypeError):
                    continue
                mid = message.get('id')
                if not isinstance(mid, str) or not 1 <= len(mid) <= 256:
                    continue
                image = message.get('image') or {}
                result.append({'provider': 'whatsapp', 'id': mid, 'sender': sender, 'chat': sender,
                               'phone_sender': str(message.get('from') or '')[:20], 'timestamp': stamp,
                               'text': str((message.get('text') or {}).get('body') or image.get('caption') or '')[:2000],
                               'media_id': str(image.get('id'))[:128] if image.get('id') else None})
    return result


class ProviderFailure(ValueError):
    """A fixed diagnostic, never an exception containing tokens or message bodies."""


class ProviderClient:
    def __init__(self, session=None):
        self.injected_session, self._local = session, threading.local()

    def _session(self):
        if self.injected_session is not None:
            return self.injected_session
        if not getattr(self._local, 'session', None):
            self._local.session = requests.Session()
            self._local.session.trust_env = False
        return self._local.session

    def _request(self, method, url, *, limit=1024 * 1024, timeout=(5, 15), **kwargs):
        deadline = time.monotonic() + 25
        kwargs['headers'] = {'Accept-Encoding': 'identity', **kwargs.get('headers', {})}
        try:
            with self._session().request(method, url, timeout=timeout, stream=True, allow_redirects=False, **kwargs) as response:
                if response.status_code != 200:
                    raise ProviderFailure('provider_http_error')
                if response.headers.get('content-encoding', 'identity').lower() not in ('', 'identity'):
                    raise ProviderFailure('unsupported_provider_encoding')
                chunks, size = [], 0
                # read1 returns available socket data; iter_content(n) may wait to
                # fill n bytes forever from a slow trickle despite a per-read timeout.
                while True:
                    if time.monotonic() >= deadline:
                        raise ProviderFailure('provider_deadline_exceeded')
                    block = response.raw.read1(65536, decode_content=False)
                    if time.monotonic() >= deadline:
                        raise ProviderFailure('provider_deadline_exceeded')
                    if not block:
                        break
                    size += len(block)
                    if size > limit:
                        raise ProviderFailure('provider_response_too_large')
                    chunks.append(block)
                return b''.join(chunks), response.headers.get('content-type', '').split(';')[0]
        except ProviderFailure:
            raise
        except Exception:
            raise ProviderFailure('provider_unavailable') from None

    def _json(self, method, url, **kwargs):
        import json
        raw, _ = self._request(method, url, **kwargs)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or body.get('error') or body.get('ok') is False:
                raise ValueError
            return body
        except (ValueError, TypeError):
            raise ProviderFailure('invalid_provider_response') from None

    @staticmethod
    def _telegram(options, method):
        return 'https://api.telegram.org/bot' + options['bot_token'] + '/' + method

    @staticmethod
    def _graph(options, suffix):
        return 'https://graph.facebook.com/' + options['api_version'] + '/' + quote(suffix, safe='/')

    def updates(self, options, offset):
        body = self._json('POST', self._telegram(options, 'getUpdates'),
                          json={'offset': offset, 'timeout': 15, 'limit': 30, 'allowed_updates': ['message']}, timeout=(5, 20))
        if not isinstance(body.get('result'), list):
            raise ProviderFailure('invalid_provider_response')
        return body['result']

    def send(self, provider, options, recipient, text):
        if provider == 'telegram':
            self._json('POST', self._telegram(options, 'sendMessage'),
                       json={'chat_id': recipient, 'text': text[:4000], 'protect_content': True})
        else:
            body = {'messaging_product': 'whatsapp', 'recipient_type': 'individual', 'type': 'text',
                    'text': {'body': text[:4000], 'preview_url': False},
                    ('recipient' if '.' in recipient else 'to'): recipient}
            self._json('POST', self._graph(options, options['phone_number_id'] + '/messages'),
                       headers={'Authorization': 'Bearer ' + options['access_token']}, json=body)

    def download(self, provider, options, media_id):
        if provider == 'telegram':
            body = self._json('POST', self._telegram(options, 'getFile'), json={'file_id': media_id})
            meta = body.get('result') or {}
            path = meta.get('file_path') or ''
            if not re.fullmatch(r'[A-Za-z0-9_/-]+\.(?:jpg|jpeg|png)', path, re.I) or '..' in path:
                raise ProviderFailure('unsupported_image')
            if int(meta.get('file_size') or 0) > MAX_IMAGE_BYTES:
                raise ProviderFailure('image_too_large')
            raw, mime = self._request('GET', 'https://api.telegram.org/file/bot' + options['bot_token'] + '/' + path, limit=MAX_IMAGE_BYTES)
        else:
            if not re.fullmatch(r'[0-9]{1,128}', media_id):
                raise ProviderFailure('unsupported_image')
            headers = {'Authorization': 'Bearer ' + options['access_token']}
            meta = self._json('GET', self._graph(options, media_id), headers=headers)
            url = meta.get('url') or ''
            parsed = urlsplit(url)
            host = (parsed.hostname or '').lower()
            if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443)
                    or not (host == 'lookaside.fbsbx.com' or host.endswith('.fbcdn.net'))):
                raise ProviderFailure('invalid_media_origin')
            if int(meta.get('file_size') or 0) > MAX_IMAGE_BYTES or meta.get('mime_type') not in ('image/jpeg', 'image/png'):
                raise ProviderFailure('unsupported_image')
            raw, mime = self._request('GET', url, headers=headers, limit=MAX_IMAGE_BYTES)
        if mime not in ('image/jpeg', 'image/png', 'application/octet-stream'):
            raise ProviderFailure('unsupported_image')
        return raw
