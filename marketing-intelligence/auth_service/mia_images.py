"""Private SafeNestT artwork backgrounds. Paid generation is off unless configured."""
from __future__ import annotations

import base64
import binascii
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Response
import httpx
from pydantic import BaseModel, ConfigDict

ENDPOINT = 'https://api.openai.com/v1/images/generations'
MODEL = 'gpt-image-2-2026-04-21'
MAX_BYTES = 8 * 1024 * 1024
THEMES = {
    'fraud': 'A small abstract shield and a few document shapes, representing safe recordkeeping.',
    'shopping': 'A small abstract parcel and a checkmark, representing safer online shopping.',
    'identity': 'A small abstract lock and layered geometric rings, representing account protection.',
}
PROMPT = ('Square editorial illustration for a digital safety brand. Midnight navy and muted teal, '
          'restrained geometric forms and generous dark negative space, with all visual detail in the right third. '
          'No text, letters, logos, people, screenshots or documents with readable data. ')


class ImageInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    theme: Literal['fraud', 'shopping', 'identity']
    request_id: UUID


def settings(user):
    if os.getenv('MI_IMAGE_OPENAI_ENABLED') != '1':
        return None
    allowed = {value.strip() for value in os.getenv('MI_IMAGE_OPERATOR_IDS', '').split(',')}
    if user['id'] not in allowed:
        return None
    key = Path(os.getenv('MI_IMAGE_OPENAI_KEY_FILE', ''))
    journal = Path(os.getenv('MI_IMAGE_BUDGET_DB', ''))
    try:
        monthly = int(os.getenv('MI_IMAGE_MONTHLY_REQUESTS', '100'))
        private_dir = journal.parent
        private = private_dir.stat()
        credential = key.lstat()
        if (not key.is_absolute() or not journal.is_absolute() or not 1 <= monthly <= 250
                or not stat.S_ISREG(credential.st_mode) or stat.S_IMODE(credential.st_mode) != 0o600
                or credential.st_uid != os.getuid() or private_dir.is_symlink()
                or not stat.S_ISDIR(private.st_mode) or stat.S_IMODE(private.st_mode) != 0o700
                or private.st_uid != os.getuid() or journal.is_symlink()):
            return None
        if journal.exists():
            ledger = journal.lstat()
            if (not stat.S_ISREG(ledger.st_mode) or stat.S_IMODE(ledger.st_mode) != 0o600
                    or ledger.st_uid != os.getuid()):
                return None
    except (OSError, ValueError):
        return None
    return key, journal, monthly


def reserve(journal, monthly, request_id, user_id):
    month = datetime.now(timezone.utc).strftime('%Y-%m')
    fingerprint = sha256(f'{user_id}:{request_id}'.encode()).hexdigest()
    try:
        fd = os.open(journal, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(journal, timeout=4)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS reservations (id TEXT PRIMARY KEY, month TEXT NOT NULL)')
            db.execute('DELETE FROM reservations WHERE month < ?', (month,))
            if db.execute('SELECT 1 FROM reservations WHERE id=?', (fingerprint,)).fetchone():
                raise HTTPException(409, 'This image request was already submitted.')
            if db.execute('SELECT COUNT(*) FROM reservations WHERE month=?', (month,)).fetchone()[0] >= monthly:
                raise HTTPException(429, 'The monthly image allowance has been reached.')
            db.execute('INSERT INTO reservations VALUES (?, ?)', (fingerprint, month))
            db.commit()
    except (sqlite3.Error, OSError):
        raise HTTPException(503, 'Image allowance is unavailable. Use the free template.') from None


def read_key(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as secret:
            access = os.fstat(secret.fileno())
            if (not stat.S_ISREG(access.st_mode) or stat.S_IMODE(access.st_mode) != 0o600
                    or access.st_uid != os.getuid()):
                raise ValueError
            key = secret.read(513).strip()
        if not re.fullmatch(r'sk-[A-Za-z0-9_-]{20,500}', key):
            raise ValueError
        return key
    except (OSError, ValueError):
        raise HTTPException(503, 'AI images are not configured.') from None


def request_background(key, theme):
    try:
        with httpx.Client(timeout=httpx.Timeout(100, connect=8), trust_env=False) as client:
            with client.stream('POST', ENDPOINT, headers={'Authorization': 'Bearer ' + key}, json={
                'model': MODEL, 'prompt': PROMPT + THEMES[theme],
                'size': '1024x1024', 'quality': 'medium', 'n': 1,
                'output_format': 'png',
            }, follow_redirects=False) as upstream:
                if upstream.status_code == 429:
                    raise HTTPException(429, 'AI image generation is rate-limited. Use the free template.')
                if upstream.status_code != 200:
                    raise ValueError
                chunks = bytearray()
                for chunk in upstream.iter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > (4 * MAX_BYTES // 3) + 65536:
                        raise ValueError
                import json
                encoded = json.loads(chunks)['data'][0]['b64_json']
        image = base64.b64decode(encoded, validate=True)
        if (not 33 <= len(image) <= MAX_BYTES or not image.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR')
                or struct.unpack('>II', image[16:24]) != (1024, 1024)):
            raise ValueError
        return image
    except (httpx.HTTPError, TypeError, ValueError, KeyError, IndexError, binascii.Error):
        raise HTTPException(503, 'AI did not return an image. Use the free template.') from None


def register(app, current_user, origin, workspaces):
    def check(workspace, user):
        if not any(item['id'] == str(workspace) for item in workspaces(user)):
            raise HTTPException(404, 'Workspace not available')

    @app.get('/v1/workspaces/{workspace}/image-creation')
    def status(workspace: UUID, user=Depends(current_user)):
        check(workspace, user)
        return {'ai_enabled': settings(user) is not None}

    @app.post('/v1/workspaces/{workspace}/image-creation')
    def generate(workspace: UUID, data: ImageInput, request: Request, user=Depends(current_user)):
        origin(request)
        check(workspace, user)
        config = settings(user)
        if config is None:
            raise HTTPException(503, 'AI images are off. The free template is available.')
        path, journal, monthly = config
        key = read_key(path)
        # Reserve before any external call; do not retry or refund a potentially billed request.
        reserve(journal, monthly, data.request_id, user['id'])
        return Response(request_background(key, data.theme), media_type='image/png',
                        headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
