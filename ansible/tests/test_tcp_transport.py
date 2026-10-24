"""TCP loss recovery must not weaken unrelated network/kernel hardening."""
from pathlib import Path
import unittest

from test_app_roles import ANSIBLE_DIR, ROLES_DIR, load_yaml

REPO = ANSIBLE_DIR.parent
EXPECTED = {
    'net.ipv4.tcp_sack': '1',
    'net.ipv4.tcp_dsack': '1',
    'net.ipv4.tcp_timestamps': '1',
    'net.ipv4.tcp_abort_on_overflow': '0',
}


def sysctls(text):
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            values[k.strip()] = v.strip()
    return values


class TcpTransportTests(unittest.TestCase):
    def test_override_contains_only_the_four_transport_settings(self):
        path = ROLES_DIR / 'networking-hardening/files/zz-tcp-transport.conf'
        self.assertEqual(sysctls(path.read_text()), EXPECTED)
        # Numeric filenames would sort BEFORE legacy security_settings.conf.
        self.assertGreater(path.name, 'security_settings.conf')
        self.assertGreater(path.name, 'custom_settings.conf')

    def test_image_defaults_match_and_keep_security_mitigations(self):
        directory = REPO / 'first-boot/root-overlay/etc/sysctl.d'
        security = sysctls((directory / 'security_settings.conf').read_text())
        custom = sysctls((directory / 'custom_settings.conf').read_text())
        values = {**custom, **security}
        for k, v in EXPECTED.items():
            self.assertEqual(values[k], v)
        self.assertNotIn('net.ipv4.tcp_fack', values)
        for k, v in {
            'net.ipv4.tcp_syncookies': '1',
            'net.ipv4.tcp_rfc1337': '1',
            'net.ipv4.conf.all.accept_redirects': '0',
            'net.ipv4.conf.all.accept_source_route': '0',
            'kernel.randomize_va_space': '2',
            'kernel.unprivileged_bpf_disabled': '1',
        }.items():
            self.assertEqual(security[k], v)

    def test_legacy_image_playbooks_do_not_reintroduce_disabled_sack(self):
        texts = [(REPO / p).read_text() for p in [
            'packer_setup_old/playbooks/roles/hardening/tasks/main.yml',
            'packer_setup_old/playbooks/other-optimizations.yml',
        ]]
        values = {**sysctls(texts[1]), **sysctls(texts[0])}
        for k, v in EXPECTED.items():
            self.assertEqual(values[k], v)
        self.assertNotIn('net.ipv4.tcp_fack', values)

    def test_role_loads_only_its_scoped_file_and_repairs_runtime_drift(self):
        role = ROLES_DIR / 'networking-hardening'
        tasks = load_yaml(role / 'tasks/tcp.yml')
        self.assertEqual(tasks[0]['ansible.builtin.copy']['dest'],
                         '/etc/sysctl.d/zz-tcp-transport.conf')
        self.assertTrue(tasks[0]['ansible.builtin.copy']['backup'])
        self.assertFalse(tasks[1]['check_mode'])
        self.assertFalse(tasks[1]['changed_when'])
        self.assertIn('not ansible_check_mode', tasks[2]['when'])
        self.assertIn('not networking_tcp_file.changed', tasks[2]['when'])
        handlers = load_yaml(role / 'handlers/main.yml')
        handler = next(h for h in handlers if h['name'] == tasks[0]['notify'])
        argv = ['/usr/bin/sysctl', '--load', '/etc/sysctl.d/zz-tcp-transport.conf']
        self.assertEqual(handler['ansible.builtin.command']['argv'], argv)
        self.assertEqual(tasks[2]['ansible.builtin.command']['argv'], argv)
        self.assertFalse(any('ansible.builtin.systemd' in t for t in tasks))


if __name__ == '__main__':
    unittest.main()
