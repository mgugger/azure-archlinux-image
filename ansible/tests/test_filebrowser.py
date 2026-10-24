"""File Browser package, mount safety, authentication, and private routing."""
import json
import unittest

from test_app_roles import ROLES_DIR, defaults, load_yaml, render, unit


class FileBrowserTests(unittest.TestCase):
    def test_uses_aur_binary_and_shared_unprivileged_builder(self):
        self.assertEqual(defaults('filebrowser')['filebrowser_package_name'], 'filebrowser-bin')
        tasks = load_yaml(ROLES_DIR / 'filebrowser/tasks/main.yml')
        install = next(t for t in tasks if 'ansible.builtin.include_role' in t)
        self.assertEqual(install['ansible.builtin.include_role'],
                         {'name': 'yay-bin', 'tasks_from': 'install-aur'})
        self.assertIn('aur_packages', install['vars'])

    def test_mount_is_required_and_server_is_not_root(self):
        text = render('filebrowser', 'filebrowser.service.j2')
        service = unit(text)
        self.assertEqual(service['Unit']['BindsTo'], 'rclone-onedrive.service rclone-media.service')
        self.assertEqual(service['Unit']['PartOf'], 'rclone-onedrive.service rclone-media.service')
        self.assertEqual(service['Unit']['RequiresMountsFor'], '/mnt/onedrive /mnt/media')
        self.assertEqual(service['Service']['User'], 'filebrowser')
        for mount in ('onedrive', 'media'):
            self.assertIn(f'ExecStartPre=/usr/bin/mountpoint -q /mnt/{mount}\n', text)
            self.assertIn(f'ExecStartPre=/usr/bin/mountpoint -q /srv/filebrowser/{mount}\n', text)
            self.assertIn(f'BindPaths=/mnt/{mount}:/srv/filebrowser/{mount}\n', text)
        self.assertIn('--address 127.0.0.1 --port 8088 --disableExec=true', text)
        self.assertIn('--root /srv/filebrowser', text)
        self.assertIn('ProtectSystem=strict', text)
        self.assertIn('ReadWritePaths=/var/lib/filebrowser\n', text)
        self.assertNotIn('BindPaths=/mnt:', text)
        self.assertNotIn('PrivateUsers=true', text)  # FUSE UID identity must remain intact.
        self.assertEqual(service['Unit']['StopWhenUnneeded'], 'yes')
        self.assertNotIn('WantedBy=multi-user.target', text)

    def test_config_disables_command_runner_and_remote_previews(self):
        config = json.loads(render('filebrowser', 'filebrowser.json.j2'))
        self.assertEqual(config['root'], '/srv/filebrowser')
        self.assertEqual(config['address'], '127.0.0.1')
        self.assertTrue(config['disableExec'])
        self.assertTrue(config['disableThumbnails'])
        self.assertEqual(config['database'], '/var/lib/filebrowser/filebrowser.db')
        self.assertEqual(config['port'], 8088)

    def test_credentials_and_database_are_not_reset(self):
        tasks = load_yaml(ROLES_DIR / 'filebrowser/tasks/main.yml')
        seed = next(t for t in tasks if 'ansible.builtin.copy' in t)
        self.assertFalse(seed['ansible.builtin.copy']['force'])
        self.assertEqual(seed['ansible.builtin.copy']['mode'], '0600')
        self.assertTrue(seed['no_log'])
        self.assertFalse(seed['diff'])
        bootstrap = next(t for t in tasks if t['name'].startswith('Atomically initialize'))
        self.assertTrue(bootstrap['no_log'])
        script = bootstrap['ansible.builtin.command']['argv'][2]
        self.assertIn("'--auth.method=json'", script)
        self.assertIn("'--signup=false'", script)
        self.assertIn('os.replace(temporary, database)', script)
        self.assertIn('creates', bootstrap['ansible.builtin.command'])
        self.assertIn("'hash', user['password']", script)
        self.assertIn("'import', users_file, '--overwrite'", script)
        self.assertIn('secrets.token_urlsafe(32)', script)
        # Never chmod/chown or create the mounted OneDrive tree.
        for task in tasks:
            f = task.get('ansible.builtin.file', {})
            self.assertNotIn(f.get('path'), ('/mnt/onedrive', '/mnt/media', '{{ item.path }}'))
            self.assertFalse(f.get('recurse', False))

    def test_internal_caddy_fragment_keeps_other_sites(self):
        text = render('filebrowser', 'filebrowser.Caddyfile.j2')
        self.assertIn('bind 100.64.0.10 fd00::10', text)
        self.assertIn('tls internal', text)
        self.assertIn('reverse_proxy 127.0.0.1:8087', text)
        self.assertIn('keepalive off', text)
        tasks = load_yaml(ROLES_DIR / 'filebrowser/tasks/main.yml')
        site = next(t['ansible.builtin.blockinfile'] for t in tasks
                    if 'ansible.builtin.blockinfile' in t)
        self.assertEqual(site['path'], '{{ filebrowser_caddy_site_file }}')
        self.assertIn('caddy validate', site['validate'])

    def test_only_explicit_mounts_are_bound_into_the_view(self):
        text = render('filebrowser', 'filebrowser.service.j2', filebrowser_mounts=[
            {'name': 'decrypted', 'path': '/mnt/media', 'service': 'rclone-media.service'}])
        self.assertIn('BindPaths=/mnt/media:/srv/filebrowser/decrypted\n', text)
        self.assertNotIn('/mnt/onedrive', text)
        self.assertIn('BindsTo=rclone-media.service\n', text)
        self.assertIn('ExecStartPre=/usr/bin/mountpoint -q /srv/filebrowser/decrypted\n', text)

    def test_strong_random_bootstrap_is_default_and_override_stays_private(self):
        values = defaults('filebrowser')
        self.assertEqual(values['filebrowser_admin_password'], '')
        self.assertEqual(values['filebrowser_minimum_password_length'], 12)
        tasks = load_yaml(ROLES_DIR / 'filebrowser/tasks/main.yml')
        generation = next(t for t in tasks if t['name'].startswith('Generate bootstrap'))
        self.assertTrue(generation['no_log'])
        self.assertIn('{{ filebrowser_admin_password }}', generation['ansible.builtin.command']['argv'])

    def test_socket_activation_and_ten_minute_idle_stop(self):
        socket = unit(render('filebrowser', 'filebrowser-proxy.socket.j2'))
        self.assertEqual(socket['Socket']['ListenStream'], '127.0.0.1:8087')
        self.assertEqual(socket['Install']['WantedBy'], 'sockets.target')
        proxy = unit(render('filebrowser', 'filebrowser-proxy.service.j2'))
        self.assertEqual(proxy['Unit']['Requires'], 'filebrowser.service filebrowser-proxy.socket')
        self.assertIn('--exit-idle-time=10min 127.0.0.1:8088', proxy['Service']['ExecStart'])
        self.assertIn('http://127.0.0.1:8088/', proxy['Service']['ExecStartPre'])
        self.assertEqual(proxy['Service']['Type'], 'notify')
        tasks = load_yaml(ROLES_DIR / 'filebrowser/tasks/main.yml')
        disabled = next(t['ansible.builtin.systemd'] for t in tasks
                        if t['name'] == 'Disable direct File Browser boot activation')
        self.assertFalse(disabled['enabled'])
        # A routine role run must not wake the backend with a health request.
        self.assertFalse(any('ansible.builtin.uri' in t for t in tasks))


if __name__ == '__main__':
    unittest.main()
