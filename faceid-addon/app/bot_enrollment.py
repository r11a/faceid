"""Durable, private registrar conversations. Identity writes occur only on confirmation."""
import json
import hashlib
import logging
import math
import re
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

from .bot_config import BotConfig
from .bot_transport import ProviderClient, normalize_telegram
from .enrollment import registration_photo
from .gallery import Gallery, _atomic_write_json, _same_name
from .guest_access import GuestAccess

log = logging.getLogger('faceid.bots')
SESSION_SECONDS = 1800
FIELDS = ['kind', 'name', 'phone', 'email', 'company', 'notes', 'valid_from', 'duration', 'max_entries', 'cameras', 'permission_request', 'ui_user_id', 'ui_role', 'photos', 'confirm']


class BotEnrollment:
    def __init__(self, data_dir, gallery, engine, processor, *, config=None, transport=None, clock=time.time):
        self.root, self.gallery, self.engine, self.processor = Path(data_dir), gallery, engine, processor
        self.config, self.transport, self.clock = config or BotConfig(data_dir), transport or ProviderClient(), clock
        self.work = self.root / 'bot-enrollment'
        self.work.mkdir(parents=True, exist_ok=True); self.work.chmod(0o700)
        self.db = self.work / 'conversations.sqlite3'
        self.lock, self._stop, self._thread = threading.RLock(), threading.Event(), None
        self._lifecycle, self._poll_thread = threading.Lock(), None
        self._status = {provider: {'state': 'disabled', 'detail': ''} for provider in ('telegram', 'whatsapp')}
        with self.connection() as con:
            con.executescript('''CREATE TABLE IF NOT EXISTS sessions (owner TEXT PRIMARY KEY, id TEXT NOT NULL, expires REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS inbox (provider TEXT NOT NULL, account TEXT NOT NULL, id TEXT NOT NULL, received REAL NOT NULL, message TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', reply TEXT, attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(provider,account,id));
                CREATE TABLE IF NOT EXISTS registrations (id TEXT PRIMARY KEY, created REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runtime (key TEXT PRIMARY KEY, value TEXT NOT NULL);''')
        self.db.chmod(0o600)
        with self.lock, self.connection() as con:
            self._cleanup(con)
            try:
                options = self.config.read()
            except OSError:
                options = None
            if options is not None:
                self._reconcile(con, options)

    @contextmanager
    def connection(self):
        con = sqlite3.connect(self.db, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def cameras(self):
        names = set(getattr(self.processor, 'cameras', ()) or ())
        profiles = getattr(self.processor, 'camera_profiles', None)
        if profiles:
            names.update(profiles.all())
        frigate = getattr(self.processor, 'frigate', None)
        if frigate:
            names.update(frigate.cameras())
        enabled = getattr(self.processor, 'camera_enabled', lambda _: True)
        return sorted(name for name in names if isinstance(name, str) and enabled(name))

    def configure(self, body):
        with self.lock:
            previous = self.config.read()
            self.config.update(body)
            current = self.config.read()
            with self.connection() as con:
                changed = {provider for provider in current if self.account(previous[provider]) != self.account(current[provider])}
                self._reconcile(con, current, changed)

    def _reconcile(self, con, options, changed=()):
        # A settings revocation differs from process shutdown: it discards old authority.
        for row in con.execute('SELECT owner,id,data FROM sessions').fetchall():
            provider = row['owner'].split(':', 1)[0]
            active = options.get(provider, {})
            if (provider in changed or not active.get('enabled')
                    or json.loads(row['data']).get('_account') != self.account(active)):
                self._delete_work(row['id'])
                con.execute('DELETE FROM sessions WHERE owner=?', (row['owner'],))
        for provider, active in options.items():
            if provider in changed or not active['enabled']:
                con.execute("UPDATE inbox SET state='ignored',message='{}',reply=NULL WHERE provider=? AND state IN ('queued','processed')", (provider,))
            else:
                con.execute("UPDATE inbox SET state='ignored',message='{}',reply=NULL WHERE provider=? AND account<>? AND state IN ('queued','processed')", (provider, self.account(active)))

    def _cleanup(self, con):
        for row in con.execute('SELECT id FROM sessions WHERE expires<?', (self.clock(),)).fetchall():
            self._delete_work(row['id'])
        con.execute('DELETE FROM sessions WHERE expires<?', (self.clock(),))
        active = {row['id'] for row in con.execute('SELECT id FROM sessions')}
        for path in self.work.iterdir():
            if re.fullmatch(r'[a-f0-9]{32}', path.name) and path.name not in active:
                self._delete_work(path.name)
        con.execute('DELETE FROM inbox WHERE received<?', (self.clock() - 8 * 86400,))
        con.execute('DELETE FROM runtime WHERE rowid NOT IN (SELECT rowid FROM runtime ORDER BY rowid DESC LIMIT 32)')
        self._last_cleanup = time.monotonic()

    def status(self):
        config = self.config.public()
        states = {}
        for provider, options in config.items():
            state = self._status[provider].copy()
            if not options['enabled']:
                state = {'state': 'disabled', 'detail': ''}
            elif state['state'] == 'disabled':
                state = {'state': 'starting' if provider == 'telegram' else 'waiting_webhook', 'detail': ''}
            states[provider] = state
        return {'config': config, 'status': states, 'webhook_path': '/api/bots/whatsapp/webhook'}

    def registrations(self):
        with self.connection() as con:
            return [json.loads(row['data']) for row in con.execute('SELECT data FROM registrations ORDER BY created DESC LIMIT 100')]

    def authorized(self, message):
        provider = message.get('provider')
        if provider not in ('telegram', 'whatsapp'):
            return False
        options = self.config.read()[provider]
        sender = message.get('sender')
        if provider == 'whatsapp' and sender not in options['allowed_senders'] and message.get('phone_sender') in options['allowed_senders']:
            # Both identifiers came from the signed provider payload. Keep one stable conversation key.
            sender = message['phone_sender']; message['sender'] = sender; message['chat'] = sender
        stamp = message.get('timestamp')
        return (options['enabled'] and sender in options['allowed_senders'] and message.get('chat') == sender
                and message.get('_account', self.account(options)) == self.account(options)
                and type(stamp) in (int, float) and math.isfinite(stamp) and -30 <= self.clock() - stamp <= 600
                and isinstance(message.get('id'), str) and 1 <= len(message['id']) <= 256)

    @staticmethod
    def account(options):
        return hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()

    def enqueue(self, message):
        if not self.authorized(message):
            return False
        with self.lock, self.connection() as con:
            if not self.authorized(message):
                return False
            message.setdefault('_account', self.account(self.config.read()[message['provider']]))
            key = (message['provider'], message['_account'], message['id'])
            con.execute('DELETE FROM inbox WHERE received<?', (self.clock() - 8 * 86400,))
            if con.execute('SELECT 1 FROM inbox WHERE provider=? AND account=? AND id=?', key).fetchone():
                return True
            if con.execute("SELECT count(*) FROM inbox WHERE state='queued'").fetchone()[0] >= 100:
                raise RuntimeError('Registration queue is full')
            if con.execute('SELECT count(*) FROM inbox').fetchone()[0] >= 10000:
                raise RuntimeError('Registration message limit reached')
            con.execute('INSERT INTO inbox(provider,account,id,received,message) VALUES(?,?,?,?,?)',
                        (*key, self.clock(), json.dumps(message)))
            self._status[message['provider']] = {'state': 'receiving', 'detail': '', 'last_received_at': self.clock()}
            return True

    def pending_count(self):
        with self.connection() as con:
            return con.execute("SELECT count(*) FROM inbox WHERE state='queued'").fetchone()[0]

    def handle(self, message):
        if not self.enqueue(message):
            return None
        with self.lock, self.connection() as con:
            if not self.authorized(message):
                return None
            key = (message['provider'], message['_account'], message['id'])
            existing = con.execute('SELECT state,reply FROM inbox WHERE provider=? AND account=? AND id=?', key).fetchone()
            if existing['state'] != 'queued':
                return existing['reply']
            reply = self._advance(con, message)
            con.execute("UPDATE inbox SET state='processed',reply=? WHERE provider=? AND account=? AND id=?", (reply, *key))
            return reply

    def _delete_work(self, identifier):
        if re.fullmatch(r'[a-f0-9]{32}', identifier):
            path = (self.work / identifier).resolve()
            if path.parent == self.work.resolve() and path.is_dir():
                shutil.rmtree(path)

    def _advance(self, con, message):
        owner = message['provider'] + ':' + message['sender']
        text = str(message.get('text') or '').strip()[:2000]
        row = con.execute('SELECT * FROM sessions WHERE owner=?', (owner,)).fetchone()
        if row and json.loads(row['data']).get('_account') != message['_account']:
            self._delete_work(row['id']); con.execute('DELETE FROM sessions WHERE owner=?', (owner,)); row = None
        if row and row['expires'] < self.clock():
            self._delete_work(row['id']); con.execute('DELETE FROM sessions WHERE owner=?', (owner,)); row = None
            if text not in ('/start', 'התחל') and not message.get('media_id'):
                return 'תוקף הרישום פג והתמונות נמחקו. שלח /start לרישום חדש.'
        if text in ('/cancel', 'ביטול'):
            if row:
                self._delete_work(row['id']); con.execute('DELETE FROM sessions WHERE owner=?', (owner,))
            return 'הרישום בוטל והתמונות הזמניות נמחקו.'
        if row:
            data = json.loads(row['data'])
        else:
            if con.execute('SELECT count(*) FROM sessions').fetchone()[0] >= 100:
                return 'יש יותר מדי רישומים פעילים. נסה שוב מאוחר יותר.'
            data = {'id': uuid.uuid4().hex, 'step': 'kind', 'photos': [], 'created_at': self.clock(), 'provider': message['provider'], '_account': message['_account']}
        if text in ('/start', 'התחל') and not message.get('media_id'):
            reply = self._prompt(data)
        elif message.get('media_id'):
            reply = self._photo(data, message)
        elif text in ('/back', 'חזרה', 'עריכה'):
            fields = self._fields(data)
            data['step'] = fields[max(0, fields.index(data['step']) - 1)]
            reply = self._prompt(data)
        else:
            try:
                reply = self._answer(data, text)
            except ValueError as error:
                reply = str(error) + '\n' + self._prompt(data)
        if data.get('completed'):
            con.execute('INSERT OR REPLACE INTO registrations VALUES(?,?,?)', (data['id'], data['created_at'], json.dumps(data['completed'], ensure_ascii=False)))
            con.execute('DELETE FROM sessions WHERE owner=?', (owner,))
            self._delete_work(data['id'])
        else:
            con.execute('INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)',
                        (owner, data['id'], self.clock() + SESSION_SECONDS, json.dumps(data, ensure_ascii=False)))
        return reply

    @staticmethod
    def _fields(data):
        return [field for field in FIELDS if (data.get('kind') == 'guest' or field not in ('valid_from', 'duration', 'max_entries'))
                and (field != 'ui_role' or data.get('ui_user_id'))]

    def _prompt(self, data):
        if data['step'] == 'cameras':
            return 'בחר מצלמות מהרשימה, מופרדות בפסיק: ' + ', '.join(self.cameras()) + '. למשתמש קבוע אפשר לשלוח ללא.'
        if data['step'] == 'ui_user_id':
            access = getattr(self.processor, 'access_control', None)
            try:
                choices = data.get('ui_choices')
                if choices is None and access is not None:
                    choices = [dict(row) for row in sorted(access.accounts.get().values(), key=lambda row: (row['name'].casefold(), row['id']))[:50]]
                    for row in choices:
                        duplicates = [other for other in choices if other['name'].casefold() == row['name'].casefold()]
                        width = 8
                        while width < 32 and len({other['id'][-width:] for other in duplicates}) != len(duplicates):
                            width += 4
                        row['label'] = row['name'] + (' · ' + row['id'][-width:] if len(duplicates) > 1 else '')
                    data['ui_choices'] = choices
            except Exception:
                choices = None
            if choices:
                return 'לאיזה חשבון קיים לתת הרשאה בממשק FaceID? שלח מספר מהרשימה או ללא:\n' + '\n'.join(
                    f"{index + 1}. {row.get('label', row['name'])}" for index, row in enumerate(choices))
            return 'רשימת חשבונות Home Assistant אינה זמינה כרגע. שלח נסה שוב, או ללא להמשך ללא הרשאת ממשק. מנהל יכול להזין מזהה חשבון קיים אם הוא ידוע.'
        fields = {
            'kind': 'בחר סוג רישום: משתמש קבוע (person) או אורח (guest). לביטול שלח /cancel.',
            'name': 'מה השם המלא של האדם?', 'phone': 'מספר טלפון ליצירת קשר, או - לדילוג.',
            'email': 'כתובת דואר אלקטרוני, או - לדילוג.', 'company': 'חברה או ארגון, או - לדילוג.',
            'notes': 'הערה לרישום, או - לדילוג.',
            'valid_from': 'תחילת תוקף: - לעכשיו, או תאריך ISO עם אזור זמן, למשל 2026-12-10T09:00+02:00.',
            'duration': 'לכמה שעות האורח תקף? מספר בין 1 ל־2160.',
            'max_entries': 'מספר כניסות מרבי לאורח: 1–1000. בדיקת חיות ואישור נוסף נשארים חובה.',
            'permission_request': 'אילו הרשאות כניסה לבקש ב־Access1? כתוב תיאור או ללא. זו בקשה למנהל ולא הענקת הרשאה אוטומטית.',
            'ui_user_id': 'להרשאות בממשק FaceID: שלח מזהה משתמש HA קיים (32 תווים), או ללא. תמונת פנים אינה יוצרת חשבון כניסה למערכת.',
            'ui_role': 'איזו הרשאה בממשק? 1. צפייה  2. מפעיל  3. מנהל (למנהל Home Assistant בלבד).',
            'photos': f"שלח תמונה ברורה של אדם אחד ({len(data['photos'])} התקבלו). " + ('לאורח תמונה אחת. ' if data.get('kind') == 'guest' else 'אפשר עד 5 תמונות. ') + 'כשתסיים שלח המשך.',
        }
        if data['step'] != 'confirm':
            return fields[data['step']]
        lines = [f"סיכום רישום {'אורח' if data['kind']=='guest' else 'משתמש'}: {data['name']}",
                 f"טלפון: {data.get('phone') or '—'}", f"דוא״ל: {data.get('email') or '—'}",
                 f"חברה: {data.get('company') or '—'}", f"הערה: {data.get('notes') or '—'}",
                 'מצלמות: ' + (', '.join(data['cameras']) or 'ללא בקשה'), f"תמונות פנים: {len(data['photos'])}"]
        if data['kind'] == 'guest':
            lines += [f"תוקף: {datetime.fromtimestamp(data['valid_from'], timezone.utc).isoformat()} למשך {data['duration']} שעות",
                      f"כניסות: {data['max_entries']}; חיות ואישור נוסף נדרשים"]
        lines += ['בקשת הרשאות Access1: ' + (data.get('permission_request') or 'ללא'),
                  'תפקיד FaceID: ' + ({'viewer': 'צפייה', 'operator': 'מפעיל', 'admin': 'מנהל'}.get(data.get('ui_role'), 'ללא')) + (' · ' + data.get('ui_user_name', data['ui_user_id']) if data.get('ui_user_id') else ''),
                  'הרישום אינו יוצר חשבון HA. הרשאות הממשק מחייבות חשבון קיים ואכיפת תפקידים פעילה; הרשאת דלת נקבעת ב־Access1.',
                  'שלח אישור לשמירה, עריכה לתיקון, או /cancel לביטול.']
        return '\n'.join(lines)

    def _answer(self, data, text):
        field = data['step']
        if field == 'kind':
            value = {'person': 'person', 'משתמש': 'person', 'משתמש קבוע': 'person', '1': 'person',
                     'guest': 'guest', 'אורח': 'guest', '2': 'guest'}.get(text.lower())
            if not value:
                raise ValueError('בחר משתמש קבוע או אורח')
            if value == 'guest' and len(data['photos']) > 1:
                raise ValueError('כבר התקבלו כמה תמונות. לאורח התחל רישום חדש עם תמונה אחת')
        elif field == 'name':
            if not 1 <= len(text) <= 100 or any(ord(char) < 32 for char in text):
                raise ValueError('השם צריך להכיל 1–100 תווים')
            value = text
        elif field in ('phone', 'email', 'company', 'notes'):
            value = '' if text in ('-', 'דלג') else text
            limit = 500 if field == 'notes' else 150
            if len(value) > limit:
                raise ValueError('הערך ארוך מדי')
            if field == 'phone' and value and not re.fullmatch(r'\+?[0-9 ()-]{5,25}', value):
                raise ValueError('מספר טלפון אינו תקין')
            if field == 'email' and value and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
                raise ValueError('כתובת הדואר אינה תקינה')
        elif field == 'valid_from':
            try:
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    raise ValueError
                value = parsed.timestamp()
            except ValueError:
                if text != '-':
                    raise ValueError('הזן תאריך עם אזור זמן או - לעכשיו') from None
                value = self.clock()
            if not self.clock() - 60 <= value <= self.clock() + 90 * 86400:
                raise ValueError('תחילת התוקף חייבת להיות עכשיו או ב־90 הימים הקרובים')
        elif field in ('duration', 'max_entries'):
            try:
                value = int(text)
            except ValueError:
                raise ValueError('נדרש מספר שלם') from None
            if not 1 <= value <= (2160 if field == 'duration' else 1000):
                raise ValueError('המספר מחוץ לטווח')
        elif field == 'cameras':
            value = [] if text in ('-', 'ללא') else sorted({name.strip() for name in text.split(',') if name.strip()})
            if (data['kind'] == 'guest' and not value) or set(value) - set(self.cameras()):
                raise ValueError('בחר מצלמות קיימות במפורש; אורח חייב להיות מוגבל למצלמה אחת לפחות')
        elif field == 'permission_request':
            value = '' if text in ('-', 'ללא') else text
            if len(value) > 500:
                raise ValueError('תיאור ההרשאות ארוך מדי')
        elif field == 'ui_user_id':
            if text == 'נסה שוב':
                data.pop('ui_choices', None)
                return self._prompt(data)
            value = '' if text in ('-', 'ללא') else text
            choices = data.get('ui_choices') or []
            selected = None
            if value and not re.fullmatch(r'[a-f0-9]{32}', value):
                if value.isdigit() and 1 <= int(value) <= len(choices):
                    selected = choices[int(value) - 1]
                else:
                    matches = [row for row in choices if row['name'].casefold() == value.casefold()]
                    if len(matches) == 1:
                        selected = matches[0]
                if selected is None:
                    raise ValueError('בחר מספר מהרשימה או ללא; שם כפול מחייב בחירה לפי מספר')
                value = selected['id']
            if value and selected is None:
                selected = next((row for row in choices if row['id'] == value), None)
            data['ui_user_name'] = selected.get('label', selected['name']) if selected else value
            if not value:
                data.pop('ui_role', None)
        elif field == 'ui_role':
            value = {'צפייה': 'viewer', 'מפעיל': 'operator', 'מנהל': 'admin', '1': 'viewer', '2': 'operator', '3': 'admin'}.get(text, text)
            if value not in ('viewer', 'operator', 'admin'):
                raise ValueError('בחר viewer, operator או admin')
        elif field == 'photos':
            if text not in ('המשך', 'continue') or not data['photos']:
                raise ValueError('שלח תמונה אחת לפחות ואז המשך')
            data['step'] = 'confirm'
            return self._prompt(data)
        elif field == 'confirm':
            if text not in ('אישור', 'confirm'):
                return self._prompt(data)
            data['completed'] = self._commit(data)
            outcomes = data['completed']['permissions']
            return 'הרישום נשמר בהצלחה.\n' + '\n'.join(
                f"{label}: " + {'applied': 'ההרשאה הוחלה', 'pending': 'ממתין להפעלה או טיפול מנהל', 'failed': 'ההרשאה לא הוחלה; נדרש טיפול מנהל', 'not_requested': 'לא התבקשה הרשאה'}.get(result['state'], 'נדרש טיפול מנהל')
                for label, result in (('ממשק FaceID', outcomes['ui']), ('כניסה דרך Access1', outcomes['access1'])))
        else:
            raise ValueError('שלב רישום אינו תקין')
        data[field] = value
        fields = self._fields(data)
        data['step'] = fields[fields.index(field) + 1]
        return self._prompt(data)

    def _photo(self, data, message):
        if len(data['photos']) >= (1 if data.get('kind') == 'guest' else 5):
            return 'הגעת למספר התמונות המרבי. ' + self._prompt(data)
        try:
            raw = self.transport.download(message['provider'], self.config.read()[message['provider']], message['media_id'])
            crop, embedding, quality = registration_photo(raw, self.engine, min_quality=max(.4, getattr(self.processor, 'min_face_quality', .35)))
            folder = self.work / data['id']; folder.mkdir(exist_ok=True); folder.chmod(0o700)
            threshold = max(.5, float(getattr(self.processor, 'match_thr', .5)))
            if any(float(np.load(folder / (photo['file'] + '.npy'), allow_pickle=False) @ embedding) < threshold for photo in data['photos']):
                raise ValueError('התמונות אינן נראות כמו אותו אדם; שלח תמונה ברורה נוספת של האדם שכבר נרשם')
            key = 'photo-' + str(len(data['photos']) + 1)
            if not cv2.imwrite(str(folder / (key + '.jpg')), crop):
                raise ValueError('שמירת התמונה לא הושלמה')
            np.save(folder / (key + '.npy'), embedding)
            data['photos'].append({'file': key, 'quality': quality})
            return 'התמונה התקבלה. ' + self._prompt(data)
        except ValueError as error:
            return str(error) + '\n' + self._prompt(data)
        except Exception:
            return 'התמונה לא נשמרה. נסה שוב עם תמונה ברורה.\n' + self._prompt(data)

    def _commit(self, data):
        if set(data['cameras']) - set(self.cameras()):
            raise ValueError('רשימת המצלמות השתנתה. חזור ובחר הרשאות מחדש')
        folder = self.work / data['id']
        record = {key: data.get(key) for key in ('id', 'provider', 'kind', 'name', 'phone', 'email', 'company', 'notes', 'created_at')}
        record['permissions'] = {
            'access1': {'description': data['permission_request'], 'cameras': data['cameras'], 'state': 'pending' if data['permission_request'] else 'not_requested'},
            'ui': {'user_id': data.get('ui_user_id', ''), 'role': data.get('ui_role', ''), 'state': 'pending' if data.get('ui_user_id') else 'not_requested'}}
        if data['kind'] == 'guest' and data.get('ui_user_id'):
            record['permissions']['ui'].update(valid_from=data['valid_from'], valid_until=data['valid_from'] + data['duration'] * 3600)
        record['state'] = 'permissions_pending' if data['permission_request'] or data.get('ui_user_id') else 'completed'
        record['identity_id'] = 'bot-' + data['id'] if data['kind'] == 'person' else data['id'][:12]
        target_root = self.gallery.persons_dir if data['kind'] == 'person' else self.processor.guest_access.root
        target = target_root / record['identity_id']
        lock = self.gallery.assignment_lock if data['kind'] == 'person' else self.processor.guest_access._lock
        with lock:
            # Promotion is atomic; a replay after a crash reuses only this exact registration.
            if data['kind'] == 'person':
                self.gallery.refuse_if_outdated()
            if target.exists():
                saved = json.loads((target / 'registration.json').read_text(encoding='utf-8'))
                if saved.get('id') != data['id']:
                    raise ValueError('קיים רישום אחר במזהה הזה')
                if data['kind'] == 'person':
                    self.gallery.reload()
                return self._permissions(saved, target)
            if data['kind'] == 'person' and any(_same_name(p['name'], data['name']) for p in self.gallery.persons().values()):
                raise ValueError('אדם בשם הזה כבר קיים. הבוט אינו משנה זהות קיימת; השתמש במסך אנשים')
            staged = folder / 'staged'
            if staged.exists() and staged.resolve().parent == folder.resolve():
                shutil.rmtree(staged)
            staged.mkdir(exist_ok=True)
            if data['kind'] == 'person':
                gallery = Gallery(staged)
                slug = gallery.create_person(data['name'])
                for photo in data['photos']:
                    crop = cv2.imread(str(folder / (photo['file'] + '.jpg')))
                    if crop is None:
                        raise ValueError('התמונה הזמנית חסרה; יש להתחיל רישום חדש')
                    gallery.add_face(slug, crop, np.load(folder / (photo['file'] + '.npy'), allow_pickle=False),
                                     source={'camera': 'upload', 'provider': data['provider'], 'registration_id': data['id']})
                source = gallery.persons_dir / slug
            else:
                if data['valid_from'] + data['duration'] * 3600 <= self.clock():
                    raise ValueError('תוקף האורח כבר הסתיים')
                photo = data['photos'][0]
                guests = GuestAccess(staged)
                guest = guests.create(name=data['name'], valid_from=data['valid_from'], valid_until=data['valid_from'] + data['duration'] * 3600,
                                      max_entries=data['max_entries'], allowed_cameras=data['cameras'],
                                      crop=cv2.imread(str(folder / (photo['file'] + '.jpg'))),
                                      embedding=np.load(folder / (photo['file'] + '.npy'), allow_pickle=False))
                source = guests.root / guest['id']
                meta = guests._meta(guest['id']); meta['id'] = record['identity_id']
                guests._atomic_json(source / 'meta.json', meta)
            _atomic_write_json(source / 'registration.json', record, indent=2)
            source.rename(target)
            if data['kind'] == 'person':
                self.gallery.reload()
        return self._permissions(record, target)

    def _permissions(self, record, target):
        requested = {key: {field: value for field, value in values.items() if field not in ('state', 'reason')}
                     if values['state'] != 'not_requested' else {} for key, values in record['permissions'].items()}
        service = getattr(self.processor, 'registration_permissions', None)
        if service:
            try:
                outcomes = service.apply(record['id'], record['kind'], record['identity_id'], requested)
                for key in ('ui', 'access1'):
                    if outcomes.get(key, {}).get('state') in ('applied', 'pending', 'failed', 'not_requested'):
                        record['permissions'][key].update(outcomes[key])
            except Exception:
                for key, request in requested.items():
                    if request and record['permissions'][key]['state'] != 'applied':
                        record['permissions'][key].update(state='pending', reason='permission_service_unavailable')
        states = {item['state'] for item in record['permissions'].values()}
        record['state'] = 'needs_review' if 'failed' in states else 'permissions_pending' if 'pending' in states else 'completed'
        _atomic_write_json(target / 'registration.json', record, indent=2)
        return record

    def retry_permissions(self, registration_id):
        if not re.fullmatch(r'[a-f0-9]{32}', registration_id):
            raise KeyError('Unknown registration')
        with self.lock, self.connection() as con:
            row = con.execute('SELECT data FROM registrations WHERE id=?', (registration_id,)).fetchone()
            if not row:
                raise KeyError('Unknown registration')
            record = json.loads(row['data'])
            target = (self.gallery.persons_dir if record['kind'] == 'person' else self.processor.guest_access.root) / record['identity_id']
            if not target.is_dir():
                raise KeyError('Registered identity is no longer available')
            record = self._permissions(record, target)
            con.execute('UPDATE registrations SET data=? WHERE id=?', (json.dumps(record, ensure_ascii=False), registration_id))
            return record

    def start(self):
        with self._lifecycle:
            if self._thread and self._thread.is_alive() and not self._stop.is_set():
                return
            stop = self._stop = threading.Event()
            self._thread = threading.Thread(target=self._worker, args=(stop,), name='faceid-registration-bots', daemon=True)
            self._poll_thread = threading.Thread(target=self._poll, args=(stop,), name='faceid-telegram-poll', daemon=True)
            self._thread.start(); self._poll_thread.start()

    def stop(self):
        with self._lifecycle:
            self._stop.set()
            threads = (self._thread, self._poll_thread)
        for thread in threads:
            if thread:
                thread.join(timeout=.5)

    def _worker(self, stop):
        while not stop.is_set():
            try:
                options = self.config.read()
                with self.lock, self.connection() as con:
                    if time.monotonic() - self._last_cleanup >= 60:
                        self._cleanup(con)
                    pending = con.execute("SELECT * FROM inbox WHERE state IN ('queued','processed') AND attempts<3 ORDER BY received LIMIT 20").fetchall()
                for row in pending:
                    message = json.loads(row['message'])
                    key = (row['provider'], row['account'], row['id'])
                    if stop.is_set():
                        break
                    if not self.authorized(message):
                        with self.connection() as con:
                            con.execute("UPDATE inbox SET state='ignored',message='{}' WHERE provider=? AND account=? AND id=?", key)
                        continue
                    try:
                        reply = self.handle(message)
                    except Exception:
                        with self.connection() as con:
                            attempts = row['attempts'] + 1
                            if attempts >= 3:
                                con.execute("UPDATE inbox SET state='processed',attempts=0,reply=? WHERE provider=? AND account=? AND id=?",
                                            ('לא ניתן לאמת את השלמת הפעולה. בדוק את רשימת הרישומים במערכת לפני ניסיון נוסף.', *key))
                            else:
                                con.execute('UPDATE inbox SET attempts=? WHERE provider=? AND account=? AND id=?', (attempts, *key))
                        self._status[row['provider']] = {'state': 'error', 'detail': 'registration_processing_failed'}
                        continue
                    try:
                        if stop.is_set():
                            break
                        if reply:
                            with self.lock:
                                if stop.is_set():
                                    break
                                if self.authorized(message):
                                    self.transport.send(row['provider'], self.config.read()[row['provider']], message['chat'], reply)
                        with self.connection() as con:
                            con.execute("UPDATE inbox SET state='sent',message='{}' WHERE provider=? AND account=? AND id=?", key)
                        self._status[row['provider']] = {**self._status[row['provider']], 'state': 'receiving', 'detail': ''}
                    except Exception:
                        with self.connection() as con:
                            con.execute('UPDATE inbox SET attempts=attempts+1 WHERE provider=? AND account=? AND id=?', key)
                        self._status[row['provider']] = {'state': 'error', 'detail': 'reply_delivery_failed'}
                stop.wait(.25)
            except Exception:
                log.warning('Registration bot background work unavailable')
                stop.wait(5)

    def _poll(self, stop):
        while not stop.is_set():
            try:
                options = self.config.read()['telegram']
                if not options['enabled']:
                    stop.wait(1); continue
                account = self.account(options)
                offset_key = 'telegram_offset:' + account
                with self.connection() as con:
                    offset = con.execute('SELECT value FROM runtime WHERE key=?', (offset_key,)).fetchone()
                updates = self.transport.updates(options, int(offset['value']) if offset else 0)
                if stop.is_set() or self.account(self.config.read()['telegram']) != account:
                    continue
                for update in updates:
                    if stop.is_set():
                        break
                    message = normalize_telegram(update)
                    if message:
                        message['_account'] = account; self.enqueue(message)
                    if isinstance(update, dict) and type(update.get('update_id')) is int:
                        with self.connection() as con:
                            con.execute('INSERT OR REPLACE INTO runtime VALUES(?,?)', (offset_key, str(update['update_id'] + 1)))
                if self._status['telegram'].get('detail') not in ('reply_delivery_failed', 'registration_processing_failed'):
                    self._status['telegram'] = {**self._status['telegram'], 'state': 'polling', 'detail': ''}
                stop.wait(.05)
            except Exception:
                self._status['telegram'] = {'state': 'error', 'detail': 'provider_unavailable'}
                stop.wait(5)
