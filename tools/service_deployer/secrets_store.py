"""Encrypted deployment credentials; master key supplied outside SQLite."""
import json
import re
from cryptography.fernet import Fernet, InvalidToken


class DeploymentSecrets:
    def __init__(self, store, key):
        self.store, self.key, self.cipher = store, key, Fernet(key)
        with store._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS deployment_secret (label TEXT PRIMARY KEY, sealed BLOB NOT NULL)')

    def _decode(self,label,row):
        try:
            document=json.loads(self.cipher.decrypt(bytes(row['sealed'])))
            if document['label']!=label or not isinstance(document['values'],dict):
                raise ValueError('Invalid association')
            return document['values']
        except (InvalidToken,ValueError,TypeError,KeyError):
            raise ValueError('部署秘密无法解密，拒绝重新生成或覆盖。') from None

    def get(self,label):
        if not isinstance(label,str) or not re.fullmatch('[A-Za-z0-9:_.-]{1,200}',label):
            raise ValueError('部署秘密标识无效。')
        with self.store._write() as db:
            row=db.execute('SELECT sealed FROM deployment_secret WHERE label=?',(label,)).fetchone()
            return self._decode(label,row) if row else None

    def get_or_create(self, label, factory):
        if not isinstance(label, str) or not re.fullmatch('[A-Za-z0-9:_.-]{1,200}', label):
            raise ValueError('部署秘密标识无效。')
        with self.store._write() as db:
            row = db.execute('SELECT sealed FROM deployment_secret WHERE label=?', (label,)).fetchone()
            if row:
                return self._decode(label,row)
            values = factory()
            if not isinstance(values, dict):
                raise ValueError('部署秘密结构无效。')
            document = json.dumps({'label': label, 'values': values}, sort_keys=True, allow_nan=False).encode()
            if len(document) > 32768:
                raise ValueError('部署秘密内容过大。')
            db.execute('INSERT INTO deployment_secret VALUES(?,?)', (label, self.cipher.encrypt(document)))
            return values
