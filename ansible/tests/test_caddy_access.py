"""Public/internal separation, persistent CA, and firewall contract."""
import unittest

from test_app_roles import ROLES_DIR, defaults, load_yaml, render


class CaddyAccessTests(unittest.TestCase):
    def test_primary_landing_page_is_served_on_both_listeners(self):
        text = render('caddy', 'Caddyfile.j2')
        public, internal = text.split('# Separate sockets', 1)
        primary_internal, other_sites = internal.split('http://home.example.com', 1)
        landing = ('handle / {\n'
                   '        root * /usr/share/webapps/empty_page\n'
                   '        file_server\n'
                   '    }')
        self.assertEqual(public.count(landing), 1)
        self.assertEqual(primary_internal.count(landing), 1)
        self.assertNotIn('/usr/share/webapps/empty_page', other_sites)
        self.assertIn('root * /usr/share/webapps/home_page', other_sites)
        self.assertNotIn('<html', text)

    def test_public_main_domain_has_landing_and_vault_and_blocks_admin(self):
        text = render('caddy', 'Caddyfile.j2')
        public, internal = text.split('# Separate sockets', 1)
        self.assertIn('handle /vault/*', public)
        self.assertIn('handle /vault/admin* {\n        respond 403', public)
        self.assertIn('dir https://acme-v02.api.letsencrypt.org/directory', public)
        self.assertIn('respond 404', public)
        for upstream in ('8080', '2283', '1221', '8096', '8086', '9090', '13378'):
            self.assertNotIn(f'127.0.0.1:{upstream}', public)
        self.assertNotIn('tls internal', public)
        self.assertIn('auto_https disable_redirects', public)
        self.assertIn('https://home.example.com {', internal)
        self.assertIn('http://home.example.com {', internal)
        self.assertIn('bind 100.64.0.10 fd00::10', internal)
        self.assertIn('uri strip_prefix /note', internal)
        self.assertIn('keepalive off', internal)
        self.assertIn('https://example.com {', internal)
        self.assertEqual(internal.count('tls internal'), 5)
        self.assertIn('skip_install_trust', public)
        self.assertIn('https://:443 {\n    bind 192.0.2.10\n    respond 404', public)
        self.assertIn('http://:80 {\n    bind 192.0.2.10\n    respond 404', public)
        self.assertNotIn('8443', text)

    def test_jellyfin_artwork_block_is_read_only_and_scoped_to_its_host(self):
        text = render('caddy', 'Caddyfile.j2')
        media = text.split('https://media.example.com {', 1)[1].split(
            'import /etc/caddy/sites/internal/', 1)[0]
        self.assertIn('method GET HEAD', media)
        self.assertIn('(?i)(/images(/|$)|^/branding/splashscreen$)', media)
        self.assertIn('respond "" 204', media)
        self.assertIn('reverse_proxy 127.0.0.1:8096', media)
        self.assertNotIn('jellyfinArtwork', text.split('https://media.example.com {', 1)[0])
        self.assertNotIn('jellyfinArtwork', render('caddy', 'Caddyfile.j2',
                                                  caddy_jellyfin_disable_artwork=False))
        custom = render('caddy', 'Caddyfile.j2', caddy_jellyfin_upstream='127.0.0.1:9009',
                        caddy_internal_sites=[{'domain': 'music.example.net',
                                               'upstream': '127.0.0.1:9009'}])
        self.assertIn('jellyfinArtwork', custom)

    def test_shared_hostname_serves_vault_on_both_listeners_and_note_only_internally(self):
        text = render('caddy', 'Caddyfile.j2')
        public, internal = text.split('# Separate sockets', 1)
        primary_internal = internal.split('http://home.example.com', 1)[0]
        self.assertIn('https://example.com {\n    bind 100.64.0.10 fd00::10', primary_internal)
        self.assertIn('cert_issuer acme', public)
        self.assertNotIn('tls internal', primary_internal)
        self.assertIn('handle /vault/* {\n        import vaultwarden_backend', primary_internal)
        self.assertIn('handle /vault/* {\n        import vaultwarden_backend', public)
        self.assertIn('handle /note/*', primary_internal)
        self.assertIn('uri strip_prefix /note', primary_internal)
        self.assertIn('reverse_proxy 127.0.0.1:8080', primary_internal)
        self.assertNotIn('handle /note/*', public)
        self.assertIn('handle /vault/admin* {\n        respond 403', public)
        self.assertNotIn('handle /vault/admin*', primary_internal)
        self.assertEqual(text.count('reverse_proxy 127.0.0.1:8000 {'), 2)

    def test_unconfigured_example_hostname_is_not_deployable(self):
        from ansible.plugins.test.core import TestModule
        from jinja2 import Environment
        env = Environment()
        env.tests.update(TestModule().tests())
        env.filters['intersect'] = lambda a, b: list(set(a) & set(b))
        tasks = load_yaml(ROLES_DIR / 'caddy/tasks/main.yml')
        conditions = tasks[0]['ansible.builtin.assert']['that']
        values = defaults('caddy')
        self.assertFalse(all(env.compile_expression(c)(values) for c in conditions))
        values['caddy_public_domain'] = 'public.example.net'
        self.assertTrue(all(env.compile_expression(c)(values) for c in conditions))
        values['caddy_internal_bind_addresses'] = values['caddy_public_bind_addresses']
        self.assertFalse(all(env.compile_expression(c)(values) for c in conditions))

    def test_activation_role_edits_leave_managed_config_idempotent(self):
        import re
        from jinja2 import Environment
        text = render('caddy', 'Caddyfile.j2')
        env = Environment()
        for role in ('vaultwarden', 'trilium-next-server'):
            tasks = load_yaml(ROLES_DIR / role / 'tasks/main.yml')
            for task in tasks:
                change = task.get('ansible.builtin.replace')
                if not change or change.get('path') != '{{ ' + role.replace('-', '_') + '_caddyfile }}':
                    continue
                pattern = env.from_string(change['regexp']).render(defaults(role))
                replacement = env.from_string(change['replace']).render(defaults(role))
                self.assertEqual(re.sub(pattern, replacement, text), text)

    def test_firewall_custom_addresses_and_interface_precede_accepts(self):
        text = render('networking-hardening', 'nftables.conf.j2',
                      caddy_internal_bind_addresses=['100.64.1.2', 'fd01::2'],
                      caddy_netbird_interface='nb0')
        input_chain = text.split('chain output', 1)[0]
        for family, address in [('ip', '100.64.1.2'), ('ip6', 'fd01::2')]:
            for protocol, ports in [('tcp', '{ 80, 443 }'), ('udp', '443')]:
                deny = f'iifname != "nb0" {family} daddr {address} {protocol} dport {ports} drop'
                self.assertIn(deny, input_chain)
                self.assertLess(input_chain.index(deny), input_chain.index('ct state'))
                self.assertLess(input_chain.index(deny), input_chain.index('include '))
        # Self-connections to the local overlay IP arrive on lo, not nb0.
        local_accept = input_chain.index('iifname "lo" accept')
        self.assertLess(local_accept, input_chain.index('ansible-caddy-internal-tcp'))
        self.assertLess(local_accept, input_chain.index('ct state'))
        self.assertNotIn('8443', text)

    def test_fragments_are_staged_before_main_validation(self):
        tasks = load_yaml(ROLES_DIR / 'caddy/tasks/main.yml')
        config_index = next(i for i, t in enumerate(tasks) if 'ansible.builtin.template' in t)
        staged = [(i, t['ansible.builtin.import_role']) for i, t in enumerate(tasks)
                  if 'ansible.builtin.import_role' in t]
        self.assertEqual({r['name'] for _, r in staged}, {'netbird', 'open-webui'})
        self.assertTrue(all(i < config_index and r['tasks_from'] == 'caddy' for i, r in staged))

    def test_nonlocal_binding_prevents_overlay_bootstrap_dependency(self):
        tasks = load_yaml(ROLES_DIR / 'networking-hardening/tasks/main.yml')
        config = next(t['ansible.builtin.copy'] for t in tasks
                      if t.get('ansible.builtin.copy', {}).get('dest', '').endswith('60-caddy-bind.conf'))
        self.assertIn('net.ipv4.ip_nonlocal_bind = 1', config['content'])
        self.assertIn('net.ipv6.ip_nonlocal_bind = 1', config['content'])

    def test_ca_is_preserved_backed_up_and_only_public_certificate_exported(self):
        values = defaults('caddy')
        self.assertIn('/var/lib/caddy', values['caddy_backup_paths'])
        self.assertIn('/etc/caddy', values['caddy_backup_paths'])
        self.assertEqual(values['caddy_internal_ca_root'],
                         '/var/lib/caddy/pki/authorities/local/root.crt')
        tasks = load_yaml(ROLES_DIR / 'caddy/tasks/main.yml')
        copies = [t['ansible.builtin.copy'] for t in tasks if 'ansible.builtin.copy' in t]
        export = next(c for c in copies if c.get('remote_src'))
        self.assertEqual(export['dest'], '/etc/caddy/internal-root.crt')
        self.assertNotIn('root.key', str(copies))
        config = next(t['ansible.builtin.template'] for t in tasks
                      if 'ansible.builtin.template' in t)
        self.assertTrue(config['backup'])
        self.assertIn('caddy validate', config['validate'])
        self.assertIn('Verify the live firewall', str(tasks))


if __name__ == '__main__':
    unittest.main()
