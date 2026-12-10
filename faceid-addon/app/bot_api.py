"""Administrator bot settings and the one provider-authenticated public webhook."""
import hashlib
import hmac
import json
import re

from fastapi import Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from .access1_admin import require_setup_admin
from .bot_enrollment import BotEnrollment
from .bot_transport import normalize_whatsapp


WEBHOOK_PATH = '/api/bots/whatsapp/webhook'


def register(app, cfg, engine, gallery, processor, data_dir, *, service=None):
    service = service or BotEnrollment(data_dir, gallery, engine, processor)
    processor.registration_bots = service
    admin = [Depends(require_setup_admin)]

    @app.get('/api/bots', dependencies=admin)
    def bot_status():
        try:
            return service.status()
        except OSError:
            raise HTTPException(503, 'Bot configuration is unreadable') from None

    @app.post('/api/bots/config', dependencies=admin)
    def bot_settings(body: dict):
        try:
            service.configure(body)
            if any(value['enabled'] for value in service.config.read().values()):
                service.start()
            else:
                service.stop()
            return service.status()
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        except OSError:
            raise HTTPException(503, 'Bot configuration was not saved; existing data was retained') from None

    @app.get('/api/bots/registrations', dependencies=admin)
    def registrations():
        return {'registrations': service.registrations()}

    @app.post('/api/bots/registrations/{registration_id}/retry-permissions', dependencies=admin)
    def retry_permissions(registration_id: str):
        try:
            return service.retry_permissions(registration_id)
        except KeyError:
            raise HTTPException(404, 'Registered identity is unavailable') from None

    def whatsapp_options():
        try:
            options = service.config.read()['whatsapp']
        except OSError:
            raise HTTPException(503, 'Bot configuration is unreadable') from None
        if not options['enabled']:
            raise HTTPException(403, 'Webhook is disabled')
        return options

    @app.get(WEBHOOK_PATH)
    def webhook_verification(request: Request):
        options = whatsapp_options()
        query = request.query_params
        token, challenge = query.get('hub.verify_token', ''), query.get('hub.challenge', '')
        if (query.get('hub.mode') != 'subscribe' or not options['verify_token']
                or not hmac.compare_digest(token.encode(), options['verify_token'].encode())
                or not 1 <= len(challenge) <= 256):
            raise HTTPException(403, 'Webhook verification failed')
        return Response(challenge, media_type='text/plain')

    @app.post(WEBHOOK_PATH)
    async def webhook(request: Request):
        options = await run_in_threadpool(whatsapp_options)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 1024 * 1024:
                raise HTTPException(413, 'Webhook payload too large')
        signature = request.headers.get('x-hub-signature-256', '')
        expected = 'sha256=' + hmac.new(options['app_secret'].encode(), body, hashlib.sha256).hexdigest()
        if not options['app_secret'] or not re.fullmatch(r'sha256=[0-9a-f]{64}', signature) or not hmac.compare_digest(signature, expected):
            raise HTTPException(403, 'Webhook signature rejected')
        try:
            messages = normalize_whatsapp(json.loads(body), options['phone_number_id'])
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(400, 'Invalid webhook message') from None
        def admit():
            for message in messages:
                message['_account'] = service.account(options)
                service.enqueue(message)
        try:
            await run_in_threadpool(admit)
        except RuntimeError:
            raise HTTPException(503, 'Registration queue is temporarily full') from None
        return {'ok': True}

    def start():
        try:
            if any(value['enabled'] for value in service.config.read().values()):
                service.start()
        except OSError:
            pass  # The authenticated status endpoint reports the unavailable configuration.

    app.add_event_handler('startup', start)
    app.add_event_handler('shutdown', service.stop)
