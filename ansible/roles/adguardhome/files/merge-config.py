#!/usr/bin/env python3
"""Reconcile only managed AdGuard keys, while the service is stopped."""
import argparse
import copy
import os
from pathlib import Path
import pwd
import tempfile
import yaml


def merge(current, desired):
    result = copy.deepcopy(current)
    for key, value in desired.items():
        if isinstance(value, dict):
            result[key] = merge(result.get(key, {}), value)
        else:
            result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    parser.add_argument('desired', type=Path)
    parser.add_argument('config', type=Path)
    args = parser.parse_args()
    current = yaml.safe_load(args.config.read_text()) if args.config.exists() else {}
    # Match the packaged 0.107.79 schema for a new, preconfigured installation.
    seed = {'schema_version': 34, 'users': []} if not current else current
    result = merge(seed, yaml.safe_load(args.desired.read_text()))
    if result == current:
        return
    if args.check:
        raise SystemExit(2)
    account = pwd.getpwnam('adguardhome')
    with tempfile.NamedTemporaryFile(mode='w', dir=args.config.parent, delete=False) as stream:
        temporary = stream.name
        yaml.safe_dump(result, stream, sort_keys=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.chown(temporary, account.pw_uid, account.pw_gid)
    os.chmod(temporary, 0o600)
    os.replace(temporary, args.config)


if __name__ == '__main__':
    main()
