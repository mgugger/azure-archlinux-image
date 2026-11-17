#!/usr/bin/python
"""Reconcile a primary NetBird nameserver group using the supported admin API."""
import argparse
import json
from pathlib import Path
import urllib.error
import urllib.request


def reconcile(groups, nameservers, group_names, name, replace_name, ip, port):
    ids = []
    for group_name in group_names:
        matches = [g['id'] for g in groups if g['name'] == group_name]
        if len(matches) != 1:
            raise ValueError(f'Expected exactly one NetBird distribution group: {group_name}')
        ids.extend(matches)
    matches = [n for n in nameservers if n['name'] == name]
    if not matches and replace_name:
        matches = [n for n in nameservers if n['name'] == replace_name]
    if len(matches) > 1:
        raise ValueError('Ambiguous nameserver group; refusing to change DNS')
    current = matches[0] if matches else None
    for other in nameservers:
        if (other != current and other.get('enabled') and other.get('primary')
                and set(ids).intersection(other['groups'])):
            raise ValueError(f'Conflicting enabled primary nameserver: {other["name"]}')
    desired = dict(name=name, description='AdGuard Home with encrypted Quad9 upstreams',
                   nameservers=[dict(ip=ip, ns_type='udp', port=port)], enabled=True,
                   groups=sorted(set(ids)), primary=True, domains=[], search_domains_enabled=False)
    same = current is not None and all(
        sorted(current.get(k, [])) == v if k == 'groups' else current.get(k) == v
        for k, v in desired.items())
    return current, desired, same


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--api', required=True)
    p.add_argument('--token-file', required=True, type=Path)
    p.add_argument('--ip', required=True)
    p.add_argument('--port', required=True, type=int)
    p.add_argument('--name', required=True)
    p.add_argument('--replace-name', default='')
    p.add_argument('--groups', nargs='+', required=True)
    p.add_argument('--check', action='store_true')
    args = p.parse_args()
    token = args.token_file.read_text().strip()
    if not token:
        p.error('The NetBird admin API token file is empty')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def api(path, method='GET', body=None):
        req = urllib.request.Request(args.api.rstrip('/') + path,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Authorization': 'Token ' + token,
                                              'Content-Type': 'application/json'}, method=method)
        with opener.open(req, timeout=20) as response:
            return json.load(response)

    try:
        current, desired, same = reconcile(api('/groups'), api('/dns/nameservers'),
                                          args.groups, args.name, args.replace_name,
                                          args.ip, args.port)
        if same:
            print('unchanged')
        elif args.check:
            print('would change')
        else:
            api('/dns/nameservers' + ('/' + current['id'] if current else ''),
                'PUT' if current else 'POST', desired)
            print('changed')
    except urllib.error.HTTPError as error:
        # Never print Authorization headers, request dumps, or API bodies.
        raise SystemExit(f'NetBird API returned HTTP {error.code}') from None
    except (ValueError, OSError) as error:
        raise SystemExit(str(error)) from None


if __name__ == '__main__':
    main()
