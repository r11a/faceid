"""Private, explicitly enabled registration-bot settings. Never expose credentials."""
import copy
import json
import re
import threading
from pathlib import Path

from .gallery import _atomic_write_json


DEFAULTS = {
    'telegram': {'enabled': False, 'bot_token': '', 'allowed_senders': []},
    'whatsapp': {'enabled': False, 'access_token': '', 'phone_number_id': '', 'app_secret': '',
                 'verify_token': '', 'allowed_senders': [], 'api_version': 'v27.0'},
}
SECRETS = {'telegram': ('bot_token',), 'whatsapp': ('access_token', 'app_secret', 'verify_token')}


def sender_id(value, provider):
    value = str(value).strip()
    if provider == 'whatsapp':
        value = value.removeprefix('+')
        if re.fullmatch(r'[A-Z]{2}\.[A-Za-z0-9]{1,96}', value):
            return value
    if not re.fullmatch(r'[1-9][0-9]{0,19}', value):
        raise ValueError('Invalid sender identifier')
    return value


class BotConfig:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'bot-enrollment.json'
        self.lock = threading.RLock()

    def read(self):
        with self.lock:
            try:
                value = json.loads(self.path.read_text(encoding='utf-8'))
                if (not isinstance(value, dict) or set(value) - set(DEFAULTS)
                        or any(not isinstance(value.get(p, {}), dict) or set(value.get(p, {})) - set(DEFAULTS[p]) for p in DEFAULTS)):
                    raise ValueError('Invalid bot configuration')
            except FileNotFoundError:
                value = {}
            except (OSError, ValueError, UnicodeError):
                raise OSError('Bot configuration is unreadable; existing data was retained') from None
            merged = {p: {**copy.deepcopy(default), **value.get(p, {})} for p, default in DEFAULTS.items()}
            try:
                self._validate(merged)
            except (ValueError, TypeError):
                raise OSError('Bot configuration is unreadable; existing data was retained') from None
            return merged

    @staticmethod
    def _validate(value):
        for provider, options in value.items():
            if type(options['enabled']) is not bool or not isinstance(options['allowed_senders'], list) or len(options['allowed_senders']) > 100:
                raise ValueError('Invalid provider settings')
            if any(not isinstance(item, str) or sender_id(item, provider) != item for item in options['allowed_senders']):
                raise ValueError('Invalid registrar identifiers')
            for key, item in options.items():
                if key not in ('enabled', 'allowed_senders') and (not isinstance(item, str) or len(item) > 4096 or any(ord(char) < 32 for char in item)):
                    raise ValueError('Invalid provider setting')
            required = [*SECRETS[provider], 'allowed_senders'] + (['phone_number_id'] if provider == 'whatsapp' else [])
            if options['enabled'] and any(not options[key] for key in required):
                raise ValueError('Enabled providers require credentials and authorized senders')
        telegram, whatsapp = value['telegram'], value['whatsapp']
        if telegram['bot_token'] and not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', telegram['bot_token']):
            raise ValueError('Invalid Telegram bot token')
        if whatsapp['phone_number_id'] and not re.fullmatch(r'[0-9]{1,30}', whatsapp['phone_number_id']):
            raise ValueError('Invalid WhatsApp phone number identifier')
        if not re.fullmatch(r'v[0-9]{1,3}\.0', whatsapp['api_version']):
            raise ValueError('Invalid WhatsApp API version')

    def public(self):
        values = self.read()
        for provider, secrets in SECRETS.items():
            for key in secrets:
                values[provider][key + '_configured'] = bool(values[provider].pop(key, ''))
        return values

    def update(self, body):
        if not isinstance(body, dict) or set(body) - {*DEFAULTS, 'clear_secrets'}:
            raise ValueError('Unknown bot settings')
        with self.lock:
            value = self.read()
            clear = body.get('clear_secrets', [])
            valid_secrets = {p + '.' + key for p, keys in SECRETS.items() for key in keys}
            if not isinstance(clear, list) or any(key not in valid_secrets for key in clear):
                raise ValueError('Invalid secret selection')
            for provider in DEFAULTS:
                update = body.get(provider, {})
                if not isinstance(update, dict) or set(update) - set(DEFAULTS[provider]):
                    raise ValueError('Unknown provider settings')
                for key, item in update.items():
                    if key in SECRETS[provider]:
                        if not isinstance(item, str) or len(item) > 4096 or '\n' in item or '\r' in item:
                            raise ValueError('Invalid provider credential')
                        if item.strip():
                            value[provider][key] = item.strip()
                    elif key == 'allowed_senders':
                        if not isinstance(item, list) or len(item) > 100:
                            raise ValueError('Up to 100 registrar identifiers are allowed')
                        value[provider][key] = sorted({sender_id(i, provider) for i in item})
                    elif key == 'enabled':
                        if type(item) is not bool:
                            raise ValueError('Enabled must be a boolean')
                        value[provider][key] = item
                    else:
                        if not isinstance(item, str):
                            raise ValueError('Invalid provider setting')
                        value[provider][key] = item.strip()
                for key in SECRETS[provider]:
                    if provider + '.' + key in clear:
                        value[provider][key] = ''
            self._validate(value)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(self.path, value, indent=2)
            self.path.chmod(0o600)
            return self.public()
