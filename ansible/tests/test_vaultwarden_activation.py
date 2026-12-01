"""Vaultwarden activation, Caddy routing, and subpath readiness tests."""
import importlib.util
from pathlib import Path
import re
import tempfile
import unittest

from jinja2 import Environment, StrictUndefined

from test_app_roles import ROLES_DIR, defaults, load_yaml, render, unit


ROLE = ROLES_DIR / "vaultwarden"


class VaultwardenActivationTests(unittest.TestCase):
    def test_listener_and_proxy(self):
        socket = unit(render("vaultwarden", "vaultwarden-proxy.socket.j2"))
        text = render("vaultwarden", "vaultwarden-proxy.service.j2",
                      vaultwarden_health_path={"stdout": "/vault/alive"})
        proxy = unit(text)
        self.assertEqual(socket["Socket"]["ListenStream"], "127.0.0.1:8000")
        self.assertEqual(socket["Install"]["WantedBy"], "sockets.target")
        self.assertEqual(proxy["Unit"]["Requires"],
                         "vaultwarden.service vaultwarden-proxy.socket")
        self.assertEqual(proxy["Unit"]["After"], proxy["Unit"]["Requires"])
        self.assertIn("--exit-idle-time=10min 127.0.0.1:8001", text)
        self.assertIn("http://127.0.0.1:8001/vault/alive", proxy["Service"]["ExecStartPre"])
        self.assertIn("--noproxy 127.0.0.1", proxy["Service"]["ExecStartPre"])
        self.assertNotIn("[Install]", text)

    def test_lifecycle_and_preservation_of_environment(self):
        tasks = load_yaml(ROLE / "tasks/main.yml")
        copies = [t["ansible.builtin.copy"] for t in tasks if "ansible.builtin.copy" in t]
        lifecycle = next(c["content"] for c in copies
                         if "zz-socket-activation.conf" in c["dest"])
        self.assertIn("StopWhenUnneeded=yes", lifecycle)
        self.assertNotIn("After=network-online.target", lifecycle)
        self.assertNotIn("Wants=network-online.target", lifecycle)
        self.assertIn("EnvironmentFile={{ vaultwarden_activation_env_file }}", lifecycle)
        original_env = next(c for c in copies if c["dest"] == "{{ vaultwarden_env_file }}")
        self.assertFalse(original_env["force"])
        listener_env = next(c["content"] for c in copies
                            if c["dest"] == "{{ vaultwarden_activation_env_file }}")
        self.assertIn("ROCKET_ADDRESS=127.0.0.1", listener_env)
        self.assertIn("ROCKET_PORT={{ vaultwarden_backend_port }}", listener_env)
        disable = next(t["ansible.builtin.systemd"] for t in tasks
                       if t["name"] == "Disable direct Vaultwarden boot activation")
        self.assertFalse(disable["enabled"])
        handlers = load_yaml(ROLE / "handlers/main.yml")
        names = {h["name"] for h in handlers} | {h["listen"] for h in handlers if "listen" in h}
        for task in tasks:
            if "notify" in task:
                self.assertIn(task["notify"], names)
        self.assertFalse(any(h.get("ansible.builtin.systemd", {}).get("state") == "restarted"
                             for h in handlers))

    def test_caddy_keeps_headers_and_other_apps_and_is_idempotent(self):
        tasks = load_yaml(ROLE / "tasks/main.yml")
        changes = [t["ansible.builtin.replace"] for t in tasks if "ansible.builtin.replace" in t]
        env = Environment(undefined=StrictUndefined)
        values = defaults("vaultwarden")
        original = ("route /vault/* {\n"
                    "    reverse_proxy /notifications/hub 127.0.0.1:3012 \n"
                    "    reverse_proxy 127.0.0.1:8000 {\n"
                    "        header_up X-Real-IP {remote_host}\n"
                    "    }\n}\n"
                    "other {\n    reverse_proxy 127.0.0.1:3000\n}\n")

        def apply(text):
            for change in changes:
                self.assertIn("caddy validate", change["validate"])
                text = re.sub(env.from_string(change["regexp"]).render(values),
                              env.from_string(change["replace"]).render(values), text)
            return text

        updated = apply(original)
        self.assertEqual(apply(updated), updated)
        self.assertIn("keepalive off", updated)
        self.assertIn("header_up X-Real-IP {remote_host}", updated)
        self.assertIn("reverse_proxy 127.0.0.1:3000", updated)
        self.assertNotIn("3012", updated)

    def test_readiness_path(self):
        spec = importlib.util.spec_from_file_location("vaultwarden_health", ROLE / "files/health-path.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            environment = Path(directory) / "environment"
            config = Path(directory) / "config.json"
            environment.write_text("ADMIN_TOKEN=never-print-this\n")
            self.assertEqual(module.health_path(environment, config), "/alive")
            environment.write_text('DOMAIN="https://example.org/vault/" # subpath\n')
            self.assertEqual(module.health_path(environment, config), "/vault/alive")
            config.write_text('{"domain": "https://example.org/passwords/"}')
            self.assertEqual(module.health_path(environment, config), "/passwords/alive")
            config.write_text('{"domain": null}')
            self.assertEqual(module.health_path(environment, config), "/vault/alive")


if __name__ == "__main__":
    unittest.main()
