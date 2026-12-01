import importlib.util
import unittest

from test_app_roles import ROLES_DIR, load_yaml, render


def helper(name):
    path = ROLES_DIR / 'adguardhome/files' / (name + '.py')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AdGuardTests(unittest.TestCase):
    def test_encrypted_literal_ip_upstreams_without_plaintext_bootstrap(self):
        import yaml
        config = yaml.safe_load(render('adguardhome', 'managed.yml.j2'))
        self.assertEqual(config['dns']['upstream_dns'],
                         ['https://9.9.9.9/dns-query', 'https://149.112.112.112/dns-query'])
        for name in ['bootstrap_dns', 'fallback_dns', 'local_ptr_upstreams']:
            self.assertEqual(config['dns'][name], [])
        self.assertFalse(config['dns']['use_private_ptr_resolvers'])
        self.assertEqual(config['http_proxy'], 'http://proxy:8888')
        self.assertEqual(config['http']['address'], '127.0.0.1:3001')
        self.assertNotIn('0.0.0.0', config['dns']['bind_hosts'])
        self.assertEqual(config['filtering']['filters_update_interval'], 24)

    def test_firewall_is_uid_and_destination_scoped(self):
        policy = render('adguardhome', 'adguardhome-output.nft.j2')
        self.assertIn('meta skuid "adguardhome" ip daddr { 9.9.9.9, 149.112.112.112 } tcp dport 443', policy)
        self.assertNotIn('dport 53', policy)
        self.assertNotIn('dport 853', policy)
        ingress = render('adguardhome', 'adguardhome-input.nft.j2')
        self.assertIn('iifname "wt0"', ingress)
        self.assertIn('5354', ingress)
        self.assertIn('drop comment "ansible-adguardhome-private"', ingress)

    def test_packaged_service_no_https_proxy_environment(self):
        service = render('adguardhome', 'service.conf.j2')
        self.assertIn('UnsetEnvironment=HTTP_PROXY HTTPS_PROXY', service)
        for key in ('HTTP_PROXY=', 'HTTPS_PROXY=', 'http_proxy=', 'https_proxy='):
            self.assertNotIn('Environment=' + key,
                             service.replace('UnsetEnvironment=', ''))
        self.assertIn('--no-check-update', service)
        tasks = load_yaml(ROLES_DIR / 'adguardhome/tasks/main.yml')
        install = next(t['community.general.pacman'] for t in tasks if 'community.general.pacman' in t)
        self.assertIn('adguardhome', install['name'])
        self.assertNotIn('get_url', str(tasks))
        self.assertLess(next(i for i,t in enumerate(tasks) if t['name'].startswith('Verify AdGuard resolves')),
                        next(i for i,t in enumerate(tasks) if 'ansible.builtin.include_tasks' in t))

    def test_caddy_ui_is_private_and_password_protected(self):
        site = render('adguardhome', 'adguardhome.caddy.j2',
                      adguardhome_ui_credentials={'username': 'admin', 'hash': '$2a$test'},
                      adguardhome_remote_uis=[
                          {'hostname': 'dns1.example.com', 'upstream': '100.64.0.11:3001'},
                          {'hostname': 'dns2.example.com', 'upstream': '100.64.0.12:3001'},
                      ],
                      caddy_internal_bind_addresses=['100.64.0.10', 'fd00::10'])
        self.assertEqual(site.count('bind 100.64.0.10 fd00::10'), 6)
        self.assertEqual(site.count('tls internal\n'), 3)
        self.assertNotIn('key_type ed25519', site)
        self.assertIn('basic_auth {', site)
        self.assertIn('reverse_proxy 127.0.0.1:3001', site)
        self.assertNotIn('0.0.0.0', site)

    def test_merge_preserves_unmanaged_keys_and_is_idempotent(self):
        merge = helper('merge-config').merge
        current = {'users': [{'name': 'admin', 'password': 'hash'}],
                   'dns': {'port': 53, 'cache_size': 100}, 'schema_version': 34}
        desired = {'dns': {'port': 5354}, 'http_proxy': 'http://proxy:8888'}
        merged = merge(current, desired)
        self.assertEqual(merged['users'], current['users'])
        self.assertEqual(merged['dns']['cache_size'], 100)
        self.assertEqual(merge(merged, desired), merged)
        self.assertEqual(current['dns']['port'], 53)

    def test_dns_rewrites_are_not_managed(self):
        import yaml
        desired = yaml.safe_load(render('adguardhome', 'managed.yml.j2'))
        self.assertNotIn('rewrites', desired['filtering'])
        self.assertNotIn('rewrites_enabled', desired['filtering'])
        current = {'filtering': {'rewrites_enabled': True,
                                 'rewrites': [{'domain': 'existing.test', 'answer': '192.0.2.1'}]}}
        merged = helper('merge-config').merge(current, desired)
        self.assertEqual(merged['filtering']['rewrites'], current['filtering']['rewrites'])
        self.assertEqual(merged['filtering']['rewrites_enabled'], current['filtering']['rewrites_enabled'])

    def test_netbird_migration_is_scoped_and_idempotent(self):
        reconcile = helper('netbird-dns').reconcile
        groups = [{'name': 'Users', 'id': 'users'}]
        old = {'name': 'Quad9 DNS', 'id': 'old', 'enabled': False}
        current, desired, same = reconcile(groups, [old], ['Users'], 'AdGuard Home',
                                            'Quad9 DNS', '100.64.0.10', 5354)
        self.assertEqual(current['id'], 'old')
        self.assertFalse(same)
        self.assertEqual(desired['groups'], ['users'])
        self.assertTrue(desired['enabled'])
        self.assertEqual(desired['nameservers'][0]['port'], 5354)
        self.assertTrue(reconcile(groups, [dict(desired, id='old')], ['Users'], 'AdGuard Home',
                                  'Quad9 DNS', '100.64.0.10', 5354)[2])
        with self.assertRaises(ValueError):
            reconcile(groups, [dict(desired, name='Other', id='other')], ['Users'],
                      'AdGuard Home', '', '100.64.0.10', 5354)


if __name__ == '__main__':
    unittest.main()
