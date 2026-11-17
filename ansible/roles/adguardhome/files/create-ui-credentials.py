#!/usr/bin/python
"""Seed root-only Caddy UI credentials, never printing the password or hash."""
import json
import os
from pathlib import Path
import secrets
import subprocess

path = Path('/etc/adguardhome/ui-credentials.json')
if path.exists():
    print('unchanged')
else:
    password = secrets.token_urlsafe(24)
    result = subprocess.run(['/usr/bin/caddy', 'hash-password', '--algorithm', 'bcrypt'],
                            input=password + '\n', text=True, capture_output=True, check=True)
    password_hash = result.stdout.strip()
    if not password_hash.startswith('$2'):
        raise SystemExit('Unexpected password hash output')
    with open(path, 'x', opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        json.dump(dict(username='admin', password=password, hash=password_hash), stream)
        stream.write('\n')
    print('changed')
