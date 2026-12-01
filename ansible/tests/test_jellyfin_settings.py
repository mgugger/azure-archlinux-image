"""Supported Jellyfin configuration changes: preservation, dry-run and idempotence."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

import yaml

from test_app_roles import ROLES_DIR, load_yaml

SCRIPT = ROLES_DIR / 'jellyfin/files/configure-settings.py'
spec = importlib.util.spec_from_file_location('jellyfin_settings', SCRIPT)
settings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settings)


class JellyfinSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.system = self.root / 'system.xml'
        self.library = self.root / 'options.xml'
        self.system.write_text('''<ServerConfiguration>
  <ServerName>preserve-me</ServerName>
  <LibraryScanFanoutConcurrency>0</LibraryScanFanoutConcurrency>
  <LibraryMetadataRefreshConcurrency>0</LibraryMetadataRefreshConcurrency>
</ServerConfiguration>''')
        self.library.write_text('''<LibraryOptions>
  <EnablePhotos>true</EnablePhotos>
  <PathInfos><MediaPathInfo><Path>/mnt/media/Music</Path></MediaPathInfo></PathInfos>
  <EnableRealtimeMonitor>false</EnableRealtimeMonitor>
  <TypeOptions><TypeOptions><Type>MusicAlbum</Type>
    <MetadataFetchers><string>MusicBrainz</string></MetadataFetchers>
    <ImageFetchers><string>TheAudioDB</string></ImageFetchers>
    <ImageFetcherOrder><string>TheAudioDB</string></ImageFetcherOrder>
    <ImageOptions><ImageOption><Type>FutureImage</Type><Limit>3</Limit></ImageOption></ImageOptions>
  </TypeOptions></TypeOptions>
</LibraryOptions>''')

    def command(self, *args):
        return [sys.executable, str(SCRIPT), '--system-config', str(self.system),
                '--library-options', str(self.library), '--disable-artwork',
                '--backup-dir', str(self.root / 'backups'), *args]

    def test_dry_run_is_read_only(self):
        before = {p: p.read_bytes() for p in (self.system, self.library)}
        report = json.loads(subprocess.check_output(self.command('--check'), text=True))
        self.assertTrue(report['changed'])
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertFalse((self.root / 'backups').exists())

    def test_apply_preserves_other_settings_and_is_idempotent(self):
        before = self.library.read_bytes()
        self.library.chmod(0o640)
        report = json.loads(subprocess.check_output(self.command(), text=True))
        self.assertTrue(report['changed'])
        self.assertEqual(self.library.stat().st_mode & 0o777, 0o640)
        root = ET.parse(self.library).getroot()
        self.assertEqual(root.findtext('EnablePhotos'), 'false')
        self.assertEqual(root.findtext('./PathInfos/MediaPathInfo/Path'), '/mnt/media/Music')
        self.assertEqual(root.findtext('EnableRealtimeMonitor'), 'false')
        self.assertEqual(root.findtext('./TypeOptions/TypeOptions/MetadataFetchers/string'), 'MusicBrainz')
        self.assertEqual(root.findall('.//ImageFetchers/string'), [])
        self.assertEqual(root.findall('.//ImageFetcherOrder/string'), [])
        images = root.findall('.//ImageOption')
        self.assertEqual({n.findtext('Type') for n in images},
                         set(settings.IMAGE_TYPES) | {'FutureImage'})
        self.assertTrue(all(n.findtext('Limit') == '0' for n in images))
        self.assertEqual(ET.parse(self.system).findtext('ServerName'), 'preserve-me')
        self.assertEqual(ET.parse(self.system).findtext('LibraryScanFanoutConcurrency'), '1')
        self.assertEqual(next((self.root / 'backups').glob('*/*options.xml')).read_bytes(), before)
        saved = self.library.read_bytes()
        report = json.loads(subprocess.check_output(self.command(), text=True))
        self.assertFalse(report['changed'])
        self.assertEqual(self.library.read_bytes(), saved)

    def test_opt_out_does_not_change_image_settings(self):
        changes, _ = settings.plan_changes(self.system, [self.library], False, 1, 1)
        self.assertNotIn(self.library, changes)
        self.assertIn(self.system, changes)

    def test_missing_library_is_not_created(self):
        absent = self.root / 'missing-options.xml'
        _, skipped = settings.plan_changes(self.system, [absent], True, 1, 1)
        self.assertEqual(skipped, [str(absent)])
        self.assertFalse(absent.exists())

    def test_invalid_xml_does_not_partially_update_system_config(self):
        before = self.system.read_bytes()
        self.library.write_text('<broken')
        result = subprocess.run(self.command(), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.system.read_bytes(), before)
        self.assertFalse((self.root / 'backups').exists())

    def test_role_ignores_terminal_control_output_after_json_report(self):
        from ansible.plugins.filter.core import FilterModule
        from jinja2 import Environment
        env = Environment()
        env.filters.update(FilterModule().filters())
        probe = load_yaml(ROLES_DIR / 'jellyfin/tasks/settings.yml')[0]['block'][0]
        changed = env.compile_expression(probe['changed_when'])
        output = {'stdout_lines': ['{"changed": false, "files": []}',
                                   '\x1b]3008;end=terminal-marker\x1b\\']}
        self.assertFalse(changed(jellyfin_settings_check=output))
        output['stdout_lines'][0] = '{"changed": true, "files": ["system.xml"]}'
        self.assertTrue(changed(jellyfin_settings_check=output))

    def test_role_stops_server_only_for_changed_settings_and_always_restarts(self):
        outer = load_yaml(ROLES_DIR / 'jellyfin/tasks/settings.yml')[0]['block']
        self.assertFalse(outer[0]['check_mode'])
        apply = outer[1]
        self.assertIn('not ansible_check_mode', apply['when'])
        self.assertEqual(apply['block'][0]['ansible.builtin.systemd']['state'], 'stopped')
        self.assertEqual(apply['always'][0]['ansible.builtin.systemd']['state'], 'started')

    def test_media_filesystem_probe_runs_in_check_mode(self):
        tasks = load_yaml(ROLES_DIR / 'jellyfin/tasks/main.yml')
        probe = next(task for task in tasks if task['name'] == 'Detect media path filesystem type')
        self.assertFalse(probe['check_mode'])

    def test_restic_removes_opted_out_app_sources_and_preserves_other_paths(self):
        source_list = self.root / 'root.files'
        source_list.write_text('/etc/jellyfin\n/var/lib/jellyfin/data\n'
                               '/var/backups/jellyfin-settings\n/etc/jellyfin-other\n/var/lib/papra-db\n'
                               '/var/lib/open-webui\n/etc/open-webui/secret.env\n'
                               '/srv/custom.open-webui/subdir\n/srv/customXopen-webui\n/etc/caddy/Caddyfile\n')
        exclude_list = self.root / 'root.exclude'
        exclude_list.write_text('.snapshots/*\n')
        tasks = load_yaml(ROLES_DIR / 'restic/tasks/main.yml')
        selected = [task for task in tasks if task['name'] in (
            'Remove Jellyfin paths from the Restic source list',
            'Exclude Jellyfin data under broader Restic sources',
            'Remove Open WebUI paths from the Restic source list',
            'Exclude Open WebUI data under broader Restic sources',
        )]
        self.assertEqual(len(selected), 4)
        playbook = self.root / 'restic.yml'
        playbook.write_text(yaml.safe_dump([{
            'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
            'vars': {'restic_config_dir': str(self.root), 'restic_instance_name': 'root',
                     'restic_application_backups': False,
                     'open_webui_data_dir': '/srv/custom.open-webui/'},
            'tasks': selected,
        }]))
        command = ['ansible-playbook', '-i', 'localhost,', str(playbook)]
        subprocess.run(command, capture_output=True, text=True, check=True)
        self.assertEqual(source_list.read_text(), '/etc/jellyfin-other\n/var/lib/papra-db\n'
                         '/srv/customXopen-webui\n/etc/caddy/Caddyfile\n')
        self.assertEqual(exclude_list.read_text().splitlines(), [
            '.snapshots/*', '/etc/jellyfin', '/var/lib/jellyfin',
            '/var/backups/jellyfin-settings', '/var/lib/open-webui',
            '/srv/custom.open-webui', '/etc/open-webui',
        ])
        second = subprocess.run(command, capture_output=True, text=True, check=True)
        self.assertIn('changed=0', second.stdout)


if __name__ == '__main__':
    unittest.main()
