import configparser
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from ansible.plugins.filter.core import FilterModule
from ansible.plugins.test.core import TestModule
from jinja2 import Environment, StrictUndefined
import yaml


ANSIBLE_DIR = Path(__file__).resolve().parents[1]
ROLES_DIR = ANSIBLE_DIR / "roles"
APP_ROLES = ("rclone-onedrive", "immich", "papra", "netbird", "netbird-client",
             "bifrost", "open-webui", "caddy", "jellyfin")


def load_yaml(path):
    return yaml.safe_load(path.read_text())


def defaults(role):
    values = load_yaml(ROLES_DIR / role / "defaults/main.yml")
    environment = Environment(undefined=StrictUndefined)
    for key, value in values.items():
        if isinstance(value, str) and "{{" in value:
            values[key] = environment.from_string(value).render(values)
    return values


def render(role, template, **overrides):
    environment = Environment(
        undefined=StrictUndefined, keep_trailing_newline=True,
        trim_blocks=True, lstrip_blocks=True,
    )
    environment.filters.update(FilterModule().filters())
    from ansible.plugins.filter.urlsplit import FilterModule as URLFilters
    environment.filters.update(URLFilters().filters())
    # Plain Jinja tests use StrictUndefined, not Ansible's UndefinedMarker.
    from jinja2.filters import do_default
    environment.filters['default'] = do_default
    values = defaults(role)
    values.update(overrides)
    source = (ROLES_DIR / role / "templates" / template).read_text()
    return environment.from_string(source).render(values)


def unit(text):
    parsed = configparser.ConfigParser(strict=False, interpolation=None)
    parsed.read_string(text)
    return parsed


class AppRolesTests(unittest.TestCase):
    def test_inventory_loads_private_addresses_and_role_settings(self):
        private = {
            "hub_ip": "100.64.0.10", "oracle_1_ip": "100.64.0.11",
            "oracle_2_ip": "100.64.0.12", "ssh_user": "example",
            "garage_domain": "garage.example.com",
            "rclone_garage_domain": "rclone.example.com",
            "grafana_metrics_id": "metrics-tenant",
            "grafana_metrics_url": "https://metrics.example.com",
            "grafana_logs_id": "logs-tenant",
            "grafana_logs_url": "https://logs.example.com",
            "wireguard_mobile_path": "/home/example/wg_mobile",
            "adguard_remote_uis": [
                {"hostname": "dns.example.com", "upstream": "100.64.0.11:3001"},
            ],
            "restic_backup_jobs": {"garage": {"apps": ["system"]}},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private_file = root / "host.yml"
            private_file.write_text(yaml.safe_dump({"private_deployment": private}))
            playbook = root / "play.yml"
            playbook.write_text(yaml.safe_dump([{
                "hosts": "all", "connection": "local", "gather_facts": False,
                "tasks": [
                    {"ansible.builtin.include_vars": {
                        "file": str(ROLES_DIR / "grafana-alloy/defaults/main.yml"),
                        "name": "alloy_defaults"}},
                    {"ansible.builtin.include_vars": {
                        "file": str(ROLES_DIR / "oracle-edge/defaults/main.yml"),
                        "name": "oracle_defaults"}},
                    {"ansible.builtin.include_vars": {
                        "file": str(ROLES_DIR / "rclone-garage/defaults/main.yml"),
                        "name": "rclone_defaults"}},
                    {"ansible.builtin.include_vars": {
                        "file": str(ROLES_DIR / "host-maintenance/defaults/main.yml"),
                        "name": "maintenance_defaults"}},
                    {"ansible.builtin.include_vars": {
                        "file": str(ROLES_DIR / "restic/defaults/main.yml"),
                        "name": "restic_defaults"}},
                    {"ansible.builtin.assert": {"that": [
                        "garage_domain == private_deployment.garage_domain",
                        "alloy_defaults.grafana_alloy_metrics_id == private_deployment.grafana_metrics_id",
                        "alloy_defaults.grafana_alloy_logs_url == private_deployment.grafana_logs_url",
                        "oracle_defaults.oracle_edge_grafana_logs_id == private_deployment.grafana_logs_id",
                        "oracle_defaults.oracle_edge_console_user == private_deployment.ssh_user",
                        "rclone_defaults.rclone_garage_bind_address == private_deployment.hub_ip",
                        "rclone_defaults.rclone_garage_domain == private_deployment.rclone_garage_domain",
                        "maintenance_defaults.host_maintenance_caddy_adguard_remote_uis == private_deployment.adguard_remote_uis",
                        "restic_defaults.restic_backup_apps.wireguard.paths[1] == private_deployment.wireguard_mobile_path",
                        "ansible_host == private_deployment.hub_ip if inventory_hostname == 'vm-hub' else "
                        "ansible_host == private_deployment.oracle_1_ip if inventory_hostname == 'oracle-1' else "
                        "ansible_host == private_deployment.oracle_2_ip",
                    ]}},
                ],
            }]))
            subprocess.run(
                ["ansible-playbook", "-i", str(ANSIBLE_DIR / "inventory/nodes.yml"),
                 str(playbook), "-e", "ansible_become=false"],
                check=True, capture_output=True, text=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                     "AZURE_ARCHLINUX_HOST_VARS": str(private_file)},
            )

    def test_garage_secret_repairs_permissions_and_restarts(self):
        tasks = load_yaml(ROLES_DIR / "garage/tasks/main.yml")
        task = next(task for task in tasks if task["name"] == "Install Garage RPC secret")
        self.assertEqual(task["ansible.builtin.copy"]["owner"], "garage")
        self.assertEqual(task["ansible.builtin.copy"]["group"], "garage")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            secret = root / "rpc-secret"
            secret.write_text("a" * 64 + "\n")
            secret.chmod(0o640)
            task["ansible.builtin.copy"]["owner"] = str(os.getuid())
            task["ansible.builtin.copy"]["group"] = str(os.getgid())
            play = [{
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "vars": {"garage_rpc_secret": "a" * 64, "garage_secret_file": str(secret)},
                "tasks": [task],
                "handlers": [{"name": "Restart Garage", "ansible.builtin.debug": {"msg": "restart"}}],
            }]
            playbook = root / "play.yml"
            playbook.write_text(yaml.safe_dump(play))
            command = ["ansible-playbook", "-i", "localhost,", str(playbook)]
            first = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
            self.assertEqual(secret.read_text(), "a" * 64 + "\n")
            self.assertIn("RUNNING HANDLER [Restart Garage]", first.stdout)
            second = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertNotIn("RUNNING HANDLER [Restart Garage]", second.stdout)

    def test_garage_configuration_keeps_rpc_and_s3_private(self):
        environment = Environment(undefined=StrictUndefined)
        environment.filters.update(FilterModule().filters())
        source = (ROLES_DIR / "garage/templates/garage.toml.j2").read_text()
        config = tomllib.loads(environment.from_string(source).render(
            garage_data_dir="/var/lib/garage",
            garage_block_ram_buffer_max="32MiB",
            garage_secret_file="/etc/garage/rpc-secret",
            garage_node_address="100.64.0.11",
            garage_rpc_port=3901,
            garage_bootstrap_peers=["abcd@100.64.0.12:3901"],
            garage_s3_port=3900,
            garage_s3_region="garage",
            garage_domain="garage.example.com",
        ))
        self.assertEqual(config["replication_factor"], 1)
        self.assertEqual(config["rpc_bind_addr"], "100.64.0.11:3901")
        self.assertEqual(config["bootstrap_peers"], ["abcd@100.64.0.12:3901"])
        self.assertEqual(config["s3_api"]["api_bind_addr"], "127.0.0.1:3900")
        self.assertTrue(config["s3_api"]["public_endpoint_path_style"])
        self.assertNotIn("admin", config)
        self.assertNotIn("s3_web", config)

    def test_garage_layout_initialization_and_conflict_safety(self):
        spec = importlib.util.spec_from_file_location(
            "garage_layout", ROLES_DIR / "garage/files/reconcile-layout.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        roles = [
            {"id": "a", "zone": "hub", "capacity": None, "tags": []},
            {"id": "b", "zone": "oci", "capacity": 60000000000, "tags": []},
            {"id": "c", "zone": "oci", "capacity": 60000000000, "tags": []},
        ]
        state = {"version": 0, "roles": [], "stagedRoleChanges": [], "stagedParameters": None}
        calls = []

        def fake_api(cli, operation, payload=None):
            calls.append(operation)
            if operation == "GetClusterStatus":
                return {"nodes": [{"id": role["id"], "isUp": True} for role in roles]}
            if operation == "GetClusterLayout":
                return state
            if operation == "UpdateClusterLayout":
                state["stagedRoleChanges"] = payload["roles"]
                return state
            if operation == "ApplyClusterLayout":
                self.assertEqual(payload, {"version": 1})
                state.update(version=1, roles=state["stagedRoleChanges"], stagedRoleChanges=[])
                return {"layout": state}
            self.fail(operation)

        with mock.patch.object(module, "api", side_effect=fake_api):
            self.assertTrue(module.reconcile(["garage"], roles, 0))
            self.assertFalse(module.reconcile(["garage"], roles, 0))
            self.assertEqual(calls.count("ApplyClusterLayout"), 1)
            state["stagedRoleChanges"] = [{"id": "b", "remove": True}]
            with self.assertRaises(RuntimeError):
                module.reconcile(["garage"], roles, 0)
            self.assertEqual(calls.count("ApplyClusterLayout"), 1)
            state.update(version=0, roles=[], stagedRoleChanges=list(roles))
            self.assertTrue(module.reconcile(["garage"], roles, 0))
            self.assertEqual(calls.count("UpdateClusterLayout"), 1)

    def test_garage_bootstrap_discovers_all_inventory_nodes(self):
        ids = ["a" * 64, "b" * 64, "c" * 64]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hosts = {
                name: {"ansible_connection": "local",
                       "garage_node_id": {"stdout": node_id + "@127.0.0.1:3901"}}
                for name, node_id in zip(["one", "two", "three"], ids)
            }
            inventory = {"all": {"children": {"garage_nodes": {"hosts": hosts}}}}
            (root / "inventory.yml").write_text(yaml.safe_dump(inventory))
            tasks = load_yaml(ROLES_DIR / "garage/tasks/bootstrap.yml")
            tasks[1] = {"ansible.builtin.debug": {"var": "garage_bootstrap_peers"}}
            tasks[2] = {"ansible.builtin.debug": {"msg": "restart"}}
            tasks[3] = {"ansible.builtin.debug": {"msg": "wait"}}
            status = {"nodes": [{"id": node_id, "isUp": True} for node_id in ids]}
            script = "print(" + repr(json.dumps(status)) + ")"
            play = [{
                "hosts": "garage_nodes", "gather_facts": False,
                "vars": {"garage_cli": [sys.executable, "-c", script]},
                "tasks": tasks,
            }]
            (root / "play.yml").write_text(yaml.safe_dump(play, sort_keys=False))
            result = subprocess.run(
                ["ansible-playbook", "-i", str(root / "inventory.yml"), str(root / "play.yml")],
                capture_output=True, text=True, check=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
            self.assertEqual(result.stdout.count("Wait for every Garage node to discover the full mesh"), 1)

    def test_garage_caddy_validation_failure_restores_site(self):
        tasks = load_yaml(ROLES_DIR / "garage/tasks/layout.yml")
        stat_task = next(task for task in tasks if task["name"] == "Inspect the existing Garage Caddy site")
        block_task = next(task for task in tasks if task["name"] == "Stage and validate the Garage Caddy site")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            caddy = root / "caddy"
            caddy.write_text("#!/bin/sh\ncase \"$*\" in *Caddyfile) exit 1 ;; *) exit 0 ;; esac\n")
            caddy.chmod(0o755)
            site = root / "garage.caddy"
            template = ROLES_DIR / "garage/templates/garage.caddy.j2"
            serialized = yaml.safe_dump([stat_task, block_task], sort_keys=False)
            serialized = serialized.replace("/etc/caddy/sites/internal/garage.caddy", str(site))
            serialized = serialized.replace("/etc/caddy/Caddyfile", str(root / "Caddyfile"))
            serialized = serialized.replace("/usr/bin/caddy", str(caddy))
            serialized = serialized.replace("src: garage.caddy.j2", "src: " + str(template))
            play = [{
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "vars": {"garage_domain": "garage.test", "garage_caddy_bind_address": "127.0.0.1",
                         "garage_s3_port": 3900},
                "handlers": [{"name": "Reload Caddy for Garage", "ansible.builtin.debug": {"msg": "reload"}}],
                "tasks": yaml.safe_load(serialized),
            }]
            (root / "play.yml").write_text(yaml.safe_dump(play, sort_keys=False))
            for existing in (False, True):
                if existing:
                    site.write_text("original site\n")
                    site.chmod(0o640)
                result = subprocess.run(
                    ["ansible-playbook", "-i", "localhost,", str(root / "play.yml")],
                    capture_output=True, text=True,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                )
                self.assertNotEqual(result.returncode, 0)
                if existing:
                    self.assertEqual(site.read_text(), "original site\n")
                    self.assertEqual(site.stat().st_mode & 0o777, 0o640)
                else:
                    self.assertFalse(site.exists())

    def test_inventory_role_routing(self):
        main_roles = [
            "host-maintenance", "networking-hardening", "restic", "caddy",
            "vaultwarden", "grafana-alloy", "trilium-next-server", "netbird",
            "netbird-client", "bifrost", "open-webui",
        ]
        optional_roles = [
            "snapper", "jellyfin", "pacman-auto-update", "yay-bin",
            "rclone-onedrive", "immich", "papra", "adguardhome",
        ]
        edges = ["oracle-1", "oracle-2"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("local.yml", "oracle-edges.yml", "tinyproxy-server.yml", "garage.yml",
                         "rclone-garage.yml", "restic-garage.yml", "backups.yml"):
                plays = load_yaml(ANSIBLE_DIR / name)
                for play in plays:
                    play["gather_facts"] = False
                    play.pop("pre_tasks", None)
                    for handler in play.get("handlers", []):
                        handler.pop("ansible.builtin.systemd", None)
                        handler.pop("ansible.builtin.command", None)
                        handler["ansible.builtin.debug"] = {"msg": "HANDLER " + handler["name"]}
                (root / name).write_text(yaml.safe_dump(plays, sort_keys=False))
            (root / "site.yml").write_text((ANSIBLE_DIR / "site.yml").read_text())

            for role in main_roles + optional_roles + ["oracle-edge", "tinyproxy-server", "garage", "rclone-garage"]:
                tasks = root / "roles" / role / "tasks"
                tasks.mkdir(parents=True)
                marker = [{
                    "ansible.builtin.debug": {"msg": f"ROUTING {{{{ inventory_hostname }}}} {role}"},
                    "tags": ["alloy"] if role == "oracle-edge" else [],
                }]
                if role == "host-maintenance":
                    marker[0]["changed_when"] = True
                    marker[0]["notify"] = ["Reload systemd daemon", "Reload nftables"]
                (tasks / "main.yml").write_text(yaml.safe_dump(marker))
                handlers = tasks.parent / "handlers"
                handlers.mkdir()
                (handlers / "main.yml").write_text(yaml.safe_dump([
                    {"name": name, "ansible.builtin.debug": {"msg": "SHADOWED " + name}}
                    for name in ("Reload systemd daemon", "Reload nftables")
                ]))
                if role == "adguardhome":
                    (tasks / "oracle.yml").write_text(yaml.safe_dump(marker))
                if role == "garage":
                    for phase in ("bootstrap", "layout"):
                        phase_task = [{"ansible.builtin.debug": {
                            "msg": f"ROUTING {{{{ inventory_hostname }}}} garage-{phase}"}}]
                        (tasks / (phase + ".yml")).write_text(yaml.safe_dump(phase_task))

            inventory = load_yaml(ANSIBLE_DIR / "inventory/nodes.yml")
            hosts = inventory["all"]["children"]["oracle_edges"]["hosts"]
            self.assertEqual(hosts[edges[0]]["oracle_edge_update_on_calendar"], "*-*-* 01:00:00")
            self.assertEqual(hosts[edges[1]]["oracle_edge_update_on_calendar"], "*-*-* 02:30:00")
            for edge in edges:
                self.assertEqual(hosts[edge]["adguardhome_netbird_ip"], "{{ ansible_host }}")
            inventory_file = root / "nodes.yml"
            private_file = root / "host.yml"
            private_file.write_text(yaml.safe_dump({"private_deployment": {
                "hub_ip": "100.64.0.10",
                "oracle_1_ip": "100.64.0.11",
                "oracle_2_ip": "100.64.0.12",
                "ssh_user": "example",
                "garage_domain": "garage.example.com",
                "restic_backup_jobs": {},
            }}))

            def run(playbook, tags=None):
                command = [
                    "ansible-playbook", "-i", str(inventory_file), str(root / playbook),
                    "-e", "ansible_connection=local", "-e", "ansible_become=false",
                ]
                if tags:
                    command.extend(["--tags", tags])
                result = subprocess.run(
                    command, check=True, capture_output=True, text=True,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                         "AZURE_ARCHLINUX_HOST_VARS": str(private_file)},
                )
                return result.stdout

            inventory_file.write_text(yaml.safe_dump(inventory, sort_keys=False))
            output = run("site.yml")
            self.assertIn("HANDLER Reload systemd daemon", output)
            self.assertIn("HANDLER Reload nftables", output)
            self.assertNotIn("SHADOWED", output)
            actual = re.findall(r'"msg": "ROUTING ([^ ]+) ([^"]+)"', output)
            self.assertEqual({node for node, _ in actual}, {"vm-hub", *edges})
            for host in ["vm-hub", *edges]:
                roles = [role for node, role in actual if node == host]
                vm_hub_roles = (main_roles[:6] + ["jellyfin", main_roles[6],
                                                  "rclone-onedrive", "immich", "papra"] +
                                main_roles[7:])
                self.assertEqual(roles, vm_hub_roles + ["garage", "garage-bootstrap", "garage-layout", "rclone-garage", "restic"]
                                 if host == "vm-hub" else
                                 ["oracle-edge", "adguardhome", "garage", "garage-bootstrap"])
            self.assertCountEqual(
                re.findall(r'"msg": "ROUTING ([^ ]+) ([^"]+)"', run("site.yml", "alloy")),
                [(edge, "oracle-edge") for edge in edges],
            )
            self.assertEqual(
                re.findall(r'"msg": "ROUTING ([^ ]+) ([^"]+)"', run("backups.yml", "backup")),
                [("vm-hub", "restic")],
            )
            self.assertEqual(
                re.findall(r'"msg": "ROUTING ([^ ]+) ([^"]+)"', run("site.yml", "apps")),
                [("vm-hub", role) for role in
                 ["vaultwarden", "jellyfin", "rclone-onedrive", "immich", "papra",
                  "netbird", "netbird-client", "bifrost", "open-webui"]],
            )
            garage_routing = re.findall(r'"msg": "ROUTING ([^ ]+) ([^"]+)"', run("site.yml", "garage"))
            for host in ["vm-hub", *edges]:
                roles = [role for node, role in garage_routing if node == host]
                self.assertEqual(roles, ["garage", "garage-bootstrap", "garage-layout"]
                                 if host == "vm-hub" else ["garage", "garage-bootstrap"])

            inventory["all"]["children"]["role_caddy"] = {}
            inventory["all"]["children"]["role_adguardhome_oracle"] = {}
            inventory["all"]["children"]["role_jellyfin"] = {
                "children": {"main_app_servers": {}},
            }
            inventory_file.write_text(yaml.safe_dump(inventory, sort_keys=False))
            actual = re.findall(r'"msg": "ROUTING ([^ ]+) ([^"]+)"', run("site.yml"))
            self.assertNotIn(("vm-hub", "caddy"), actual)
            self.assertIn(("vm-hub", "jellyfin"), actual)
            for edge in edges:
                self.assertIn((edge, "oracle-edge"), actual)
                self.assertNotIn((edge, "adguardhome"), actual)

            inventory_file.write_text("[ungrouped]\nlegacy ansible_connection=local\n")
            self.assertEqual(
                [role for _, role in re.findall(
                    r'"msg": "ROUTING ([^ ]+) ([^"]+)"', run("local.yml"))],
                main_roles,
            )
            inventory_file.write_text("[oracle_edges]\nlegacy ansible_connection=local\n")
            self.assertEqual(
                [role for _, role in re.findall(
                    r'"msg": "ROUTING ([^ ]+) ([^"]+)"', run("oracle-edges.yml"))],
                ["oracle-edge", "adguardhome"],
            )

    def test_yaml_and_handler_references(self):
        load_yaml(ANSIBLE_DIR / "local.yml")
        for role in APP_ROLES:
            with self.subTest(role=role):
                tasks = load_yaml(ROLES_DIR / role / "tasks/main.yml")
                for task in list(tasks):
                    if "ansible.builtin.include_tasks" in task:
                        tasks.extend(load_yaml(ROLES_DIR / role / "tasks" /
                                               task["ansible.builtin.include_tasks"]))
                    tasks.extend(task.get("block", []))
                    tasks.extend(task.get("always", []))
                handlers = load_yaml(ROLES_DIR / role / "handlers/main.yml")
                handler_names = {handler["name"] for handler in handlers}
                for handler in handlers:
                    listeners = handler.get('listen', [])
                    handler_names.update([listeners] if isinstance(listeners, str) else listeners)
                for task in tasks:
                    notifications = task.get("notify", [])
                    if isinstance(notifications, str):
                        notifications = [notifications]
                    self.assertTrue(set(notifications) <= handler_names)
                    module = task.get("ansible.builtin.template")
                    if module:
                        overrides = {}
                        if role == "rclone-onedrive":
                            overrides["item"] = defaults(role)["rclone_onedrive_mounts"][0]
                        if role == "open-webui":
                            overrides["open_webui_version"] = "0.11.4"
                        render(role, module["src"], **overrides)

    def test_immich_compose_preserves_storage_and_images(self):
        compose = yaml.safe_load(render("immich", "docker-compose.yml.j2"))
        services = compose["services"]
        self.assertEqual(len(services), 4)
        self.assertEqual(services["immich-server"]["volumes"], [
            "${UPLOAD_LOCATION}:/data", "/var/lib/immich-thumbs:/data/thumbs",
        ])
        self.assertEqual(services["database"]["volumes"], [
            "${DB_DATA_LOCATION}:/var/lib/postgresql/data",
        ])
        self.assertIn("@sha256:", services["database"]["image"])
        self.assertIn("@sha256:", services["redis"]["image"])
        self.assertEqual(compose["networks"]["default"], {
            "name": "immich_default", "external": True,
        })
        self.assertEqual(services["immich-server"]["ports"], ["127.0.0.1:2283:2283"])
        self.assertEqual(services["immich-server"]["mem_limit"], "640M")
        self.assertEqual(services["immich-machine-learning"]["mem_limit"], "384M")
        self.assertEqual(services["database"]["mem_limit"], "256M")
        self.assertEqual(services["redis"]["mem_limit"], "96M")

    def test_live_app_inventory_and_immich_backup_sources_match_vm(self):
        inventory = yaml.safe_load((ANSIBLE_DIR / "inventory/nodes.yml").read_text())
        children = inventory["all"]["children"]
        host = children["main_app_servers"]["hosts"]["vm-hub"]
        self.assertEqual(host["immich_host_proxy_url"], "http://127.0.0.1:8888")
        self.assertIs(host["jellyfin_disable_artwork"], False)
        for role in ("role_immich", "role_jellyfin"):
            self.assertEqual(children[role]["children"], {"main_app_servers": {}})

        tasks = load_yaml(ROLES_DIR / "immich/tasks/main.yml")
        env_template = next(task["ansible.builtin.template"] for task in tasks
                            if task.get("ansible.builtin.template", {}).get("src") == "immich.env.j2")
        compose_template = next(task["ansible.builtin.template"] for task in tasks
                                if task.get("ansible.builtin.template", {}).get("src") == "docker-compose.yml.j2")
        self.assertEqual(env_template["mode"], "0640")
        self.assertEqual(compose_template["mode"], "0644")
        registration = next(task for task in tasks if task.get("ansible.builtin.lineinfile"))
        self.assertEqual(registration["loop"], [
            "{{ immich_compose_dir }}", "{{ immich_thumbs_location }}",
        ])

    def test_immich_service_requires_mounted_media(self):
        service = unit(render("immich", "immich-compose.service.j2"))
        self.assertEqual(service["Unit"]["Requires"], "rclone-media.service")
        self.assertEqual(service["Unit"]["BindsTo"], "rclone-media.service")
        self.assertEqual(service["Unit"]["PartOf"], "rclone-media.service")
        self.assertEqual(
            service["Unit"]["RequiresMountsFor"],
            "/mnt/media /var/lib/immich-thumbs",
        )
        self.assertEqual(service["Service"]["ExecStartPre"],
                         "/usr/bin/test -f /var/lib/immich-thumbs/.immich")
        self.assertIn("ExecStartPre=/usr/bin/mountpoint -q /mnt/media\n",
                      render("immich", "immich-compose.service.j2"))
        self.assertIn("sleep 10", render("immich", "immich-compose.service.j2"))
        self.assertEqual(service["Service"]["Type"], "oneshot")
        self.assertEqual(service["Service"]["ExecStop"], "/usr/bin/podman compose down")
        immich_tasks = load_yaml(ROLES_DIR / "immich/tasks/main.yml")
        immich_wants = next(t["ansible.builtin.copy"] for t in immich_tasks
                            if t.get("name") == "Pull Immich up when its backing rclone mount starts or recovers")
        self.assertEqual(immich_wants["dest"], "/etc/systemd/system/{{ immich_media_service }}.d/50-immich.conf")
        self.assertIn("Wants=immich-compose.service\n", immich_wants["content"])

    def test_immich_local_thumbnails_are_guarded_and_backed_up(self):
        tasks = load_yaml(ROLES_DIR / 'immich/tasks/main.yml')
        prepare = next(i for i, t in enumerate(tasks)
                       if t.get('ansible.builtin.include_tasks') == 'local-thumbs.yml')
        compose = next(i for i, t in enumerate(tasks)
                       if t.get('ansible.builtin.template', {}).get('src') == 'docker-compose.yml.j2')
        self.assertLess(prepare, compose)
        local = load_yaml(ROLES_DIR / 'immich/tasks/local-thumbs.yml')
        guard = next(t for t in local if t['name'] == 'Require explicit migration of existing thumbnails')
        env = Environment(undefined=StrictUndefined)
        condition = env.compile_expression(guard['ansible.builtin.assert']['that'][0])
        for restored, remote, expected in [(False, True, False), (True, True, True),
                                            (False, False, True)]:
            self.assertEqual(bool(condition(
                immich_local_thumbs_marker={'stat': {'exists': restored}},
                immich_remote_thumbs_marker={'stat': {'exists': remote}})), expected)
        marker = next(t['ansible.builtin.copy'] for t in local if 'ansible.builtin.copy' in t)
        self.assertIs(marker['force'], False)
        registration = next(t for t in tasks if t.get('ansible.builtin.lineinfile'))
        self.assertIn('{{ immich_thumbs_location }}', registration['loop'])
        text = render('immich', 'docker-compose.yml.j2', immich_thumbs_location='/srv/photos/thumbs')
        self.assertIn('/srv/photos/thumbs:/data/thumbs', text)
        self.assertNotIn('/mnt/arch-var', text)

    def test_immich_environment_escaping(self):
        text = render("immich", "immich.env.j2", immich_db_password="a$b#c'd\\e")
        self.assertIn("DB_PASSWORD='a$b#c\\'d\\\\e'\n", text)
        self.assertIn('IMMICH_VERSION="v3"\n', text)
        self.assertIn('HTTP_PROXY="http://proxy:8888"\n', text)

    def test_papra_quadlet_keeps_secrets_out_of_unit(self):
        text = render("papra", "papra.container.j2",
                      papra_auth_secret="test-auth", papra_document_encryption_keys="test-key")
        self.assertNotIn("test-auth", text)
        self.assertNotIn("test-key", text)
        self.assertIn("EnvironmentFile=/etc/papra/papra.env\n", text)
        self.assertIn("PublishPort=127.0.0.1:1222:1221\n", text)
        self.assertIn("StopWhenUnneeded=yes\n", text)
        self.assertIn("Requires=rclone-onedrive.service\n", text)
        self.assertIn("Volume=/mnt/onedrive/Papra_Docs:/papra-docs:U\n", text)
        self.assertIn("Volume=/var/lib/papra-db:/papra-db:U\n", text)
        self.assertIn("DOCUMENT_STORAGE_ENCRYPTION_IS_ENABLED=true", text)
        self.assertIn("DOCUMENTS_OCR_LANGUAGES[0]=eng", text)
        self.assertNotIn("DOCUMENTS_OCR_LANGUAGES[1]", text)
        self.assertNotIn("[Install]", text)
        self.assertEqual(defaults("papra")["papra_ocr_languages"], ["eng"])
        service = unit(text)
        self.assertEqual(service["Unit"]["StopWhenUnneeded"], "yes")
        self.assertEqual(service["Service"]["ExecStartPre"], "/usr/bin/mountpoint -q /mnt/onedrive")
        self.assertEqual(service["Service"]["SuccessExitStatus"], "143 SIGTERM")
        self.assertEqual(service["Service"]["Restart"], "on-failure")

        socket = unit(render("papra", "papra-proxy.socket.j2"))
        proxy_text = render("papra", "papra-proxy.service.j2")
        proxy = unit(proxy_text)
        self.assertEqual(socket["Socket"]["ListenStream"], "127.0.0.1:1221")
        self.assertEqual(socket["Install"]["WantedBy"], "sockets.target")
        self.assertEqual(proxy["Unit"]["Requires"], "papra.service papra-proxy.socket")
        self.assertEqual(proxy["Unit"]["After"], "papra.service papra-proxy.socket")
        self.assertIn("--exit-idle-time=10min 127.0.0.1:1222", proxy["Service"]["ExecStart"])
        self.assertIn("http://127.0.0.1:1222/api/health", proxy["Service"]["ExecStartPre"])
        self.assertIn("--noproxy 127.0.0.1", proxy["Service"]["ExecStartPre"])
        self.assertNotIn("[Install]", proxy_text)

        papra_tasks = load_yaml(ROLES_DIR / "papra/tasks/main.yml")
        cleanup = next(t for t in papra_tasks
                       if t.get("name") == "Remove direct Papra boot activation drop-in and symlink")
        self.assertEqual(cleanup["ansible.builtin.file"]["state"], "absent")
        self.assertIn("/etc/systemd/system/{{ papra_onedrive_service }}.d/50-papra.conf", cleanup["loop"])
        socket_enable = next(t["ansible.builtin.systemd"] for t in papra_tasks
                             if t.get("name") == "Enable and start the Papra activation socket only")
        self.assertEqual(socket_enable["name"], "{{ papra_proxy_name }}.socket")
        self.assertTrue(socket_enable["enabled"])
        papra_handlers = load_yaml(ROLES_DIR / "papra/handlers/main.yml")
        self.assertFalse(any(h.get("ansible.builtin.systemd", {}).get("state") == "restarted"
                             for h in papra_handlers))

    def test_papra_inventory_preserves_migrated_document_storage(self):
        host = load_yaml(ANSIBLE_DIR / "inventory/nodes.yml")["all"]["children"]["main_app_servers"]["hosts"]["vm-hub"]
        text = render("papra", "papra.container.j2", **host,
                      ansible_facts={"getent_group": {"rclone-media": ["x", "953", ""]}})
        self.assertIn("GroupAdd=953\n", text)
        self.assertIn("Volume=/mnt/media/Documents:/papra-docs\n", text)
        self.assertIn("PartOf=rclone-media.service\n", text)
        self.assertIn("Requires=rclone-media.service\n", text)
        self.assertIn("ExecStartPre=/usr/bin/mountpoint -q /mnt/media\n", text)
        self.assertIn("DOCUMENT_STORAGE_ENCRYPTION_IS_ENABLED=false\n", text)
        self.assertIn("EnvironmentFile=/etc/papra/papra.env\n", text)
        self.assertIn("Environment=HTTPS_PROXY=http://host.containers.internal:8888\n", text)
        self.assertIn("Environment=NODE_USE_ENV_PROXY=1\n", text)
        self.assertIn("DOCUMENTS_OCR_LANGUAGES[2]=spa\n", text)

    def test_rclone_units_wait_for_mount_readiness(self):
        for mount in defaults("rclone-onedrive")["rclone_onedrive_mounts"]:
            with self.subTest(mount=mount["name"]):
                text = render("rclone-onedrive", "rclone-mount.service.j2", item=mount)
                service = unit(text)
                self.assertEqual(service["Service"]["Type"], "notify")
                self.assertIn(f"rclone mount {mount['remote']} {mount['path']}", text)
                self.assertIn("--allow-other", text)
                self.assertIn("--allow-non-empty", text)
                self.assertIn("--vfs-cache-mode=" + ("writes" if mount["name"] == "media" else "full"), text)
                self.assertIn("--vfs-cache-min-free-space=512M", text)
                self.assertIn("--vfs-cache-poll-interval=10s", text)
                self.assertEqual(text.count("--vfs-read-ahead="), 1)
                self.assertIn("--config=/var/lib/rclone/.config/rclone/rclone.conf", text)
                self.assertEqual(service["Unit"]["RequiresMountsFor"],
                                 "/mnt/arch-var/rclone-cache-onedrive")
                self.assertIn("netbird@client.service", service["Unit"]["Wants"])
                self.assertIn("netbird@client.service", service["Unit"]["After"])
                self.assertIn("getent ahosts proxy", text)
                self.assertIn("sleep " + ("8" if mount["name"] == "media" else "5"), text)
                if mount["name"] == "media":
                    self.assertEqual(service["Service"]["MemoryMax"], "640M")
        jellyfin_dropin = unit((ROLES_DIR / "jellyfin/files/10-hardening-local.conf").read_text())
        self.assertEqual(jellyfin_dropin["Service"]["TimeoutStartSec"], "60")
        self.assertIn("sleep 3", jellyfin_dropin["Service"]["ExecStartPre"])

    def test_existing_oauth_tokens_are_never_overwritten(self):
        tasks = load_yaml(ROLES_DIR / "rclone-onedrive/tasks/main.yml")
        copies = [task for task in tasks if "ansible.builtin.copy" in task]
        self.assertEqual(len(copies), 1)
        self.assertIs(copies[0]["ansible.builtin.copy"]["force"], False)
        self.assertIs(copies[0]["no_log"], True)
        self.assertIs(copies[0]["diff"], False)

    def test_credentials_are_required_only_for_missing_configs(self):
        cases = (
            ("rclone-onedrive", "rclone_onedrive_config_stat",
             {"rclone_onedrive_config_content": "[onedrive_media]\ntype = onedrive\n"}),
            ("immich", "immich_env_stat", {"immich_db_password": "test-password"}),
            ("papra", "papra_env_stat",
             {"papra_auth_secret": "test-auth", "papra_document_encryption_keys": "test-key"}),
        )
        environment = Environment(undefined=StrictUndefined)
        environment.filters.update(FilterModule().filters())
        for role, stat_variable, secrets in cases:
            tasks = load_yaml(ROLES_DIR / role / "tasks/main.yml")
            conditions = next(task["ansible.builtin.assert"]["that"] for task in tasks
                              if task.get("name") == "Require restored or supplied Papra secrets"
                              or role != "papra" and "ansible.builtin.assert" in task)

            def accepted(exists, overrides):
                values = {**defaults(role), stat_variable: {"stat": {"exists": exists}}, **overrides}
                return all(environment.compile_expression(condition)(values)
                           for condition in conditions)

            with self.subTest(role=role):
                self.assertFalse(accepted(False, {}))
                self.assertTrue(accepted(True, {}))
                self.assertTrue(accepted(False, secrets))
                if role == "papra":
                    self.assertFalse(accepted(False, {"papra_auth_secret": "test-auth"}))
                    self.assertTrue(accepted(False, {
                        "papra_auth_secret": "test-auth",
                        "papra_document_encryption_enabled": False,
                    }))

    def test_proxy_firewall_rule_is_in_input_chain(self):
        text = render("networking-hardening", "nftables.conf.j2")
        input_chain, rest = text.split("chain output", 1)
        rule = 'iifname "podman1" ip saddr 10.89.0.0/24 tcp dport 8888 accept'
        self.assertIn(rule, input_chain)
        self.assertNotIn(rule, rest)

    def test_pacman_dirmngr_honors_proxy_before_package_installation(self):
        tasks = load_yaml(ROLES_DIR / "networking-hardening/tasks/main.yml")
        directory = next(
            i for i, task in enumerate(tasks)
            if task.get('ansible.builtin.file', {}).get('path') == '/etc/pacman.d/gnupg'
        )
        config = next(
            i for i, task in enumerate(tasks)
            if task.get('ansible.builtin.lineinfile', {}).get('path')
            == '/etc/pacman.d/gnupg/dirmngr.conf'
        )
        install = next(
            i for i, task in enumerate(tasks)
            if 'community.general.pacman' in task
        )
        self.assertLess(directory, config)
        self.assertLess(config, install)
        module = tasks[config]['ansible.builtin.lineinfile']
        self.assertEqual(module['line'], 'honor-http-proxy')
        self.assertTrue(module['create'])

    def test_tinyproxy_allows_netbird_but_blocks_other_interfaces_first(self):
        config = render('networking-hardening', 'tinyproxy.conf.j2')
        for client in ('127.0.0.1', '::1', '10.88.0.0/16', '10.89.0.0/24', '100.64.0.0/10'):
            self.assertIn(f'Allow {client}\n', config)
        self.assertIn('ConnectPort 443\n', config)
        self.assertIn('FilterDefaultDeny Yes', config)
        firewall = render('networking-hardening', 'nftables.conf.j2')
        self.assertIn('meta skuid "tinyproxy" tcp dport 443 accept', firewall)
        self.assertNotIn('meta skuid "tinyproxy" tcp dport { 80, 443 }', firewall)
        guard = 'iifname != { "lo", "podman1", "wt0" } tcp dport 8888 drop'
        self.assertIn(guard, firewall)
        self.assertLess(firewall.index(guard), firewall.index('ct state'))
        self.assertLess(firewall.index(guard), firewall.index('include '))
        self.assertIn('iifname "wt0" ip saddr 100.64.0.0/10 tcp dport 8888 accept', firewall)
        podman_rule = 'iifname "podman0" ip saddr 10.88.0.0/16 ip daddr 10.88.0.1 tcp dport 8888 accept'
        self.assertLess(firewall.index(podman_rule), firewall.index(guard))
        tasks = load_yaml(ROLES_DIR / "networking-hardening/tasks/main.yml")
        allowed = next(t for t in tasks if t["name"] == "Ensure static allowed domains block exists in tinyproxy filterlist")
        self.assertIn("cdn.jsdelivr.net", allowed["ansible.builtin.blockinfile"]["block"])
        self.assertIn("proxy", allowed["tags"])
        stat_task = next(t for t in tasks if t["name"] == "Check whether tinyproxy filterlist exists")
        self.assertEqual(stat_task["register"], "tinyproxy_filterlist_stat")
        touch = next(t for t in tasks if t["name"] == "Create tinyproxy filterlist when missing")
        self.assertEqual(touch["when"], "not tinyproxy_filterlist_stat.stat.exists")
        self.assertEqual(touch["ansible.builtin.file"]["state"], "touch")

    def test_tinyproxy_supports_custom_interfaces_clients_and_port(self):
        values = dict(tinyproxy_netbird_interfaces=['nb0', 'nb1'],
                      tinyproxy_netbird_allowed_clients=['100.64.1.2/32', 'fd01::/64'],
                      tinyproxy_port=8890)
        config = render('networking-hardening', 'tinyproxy.conf.j2', **values)
        self.assertIn('Port 8890\n', config)
        self.assertIn('Allow 100.64.1.2/32\n', config)
        self.assertIn('Allow fd01::/64\n', config)
        self.assertNotIn('Allow 100.64.0.0/10\n', config)
        firewall = render('networking-hardening', 'nftables.conf.j2', **values)
        self.assertIn('iifname != { "lo", "podman1", "nb0", "nb1" } tcp dport 8890 drop', firewall)
        self.assertIn('iifname "nb1" ip6 saddr fd01::/64 tcp dport 8890 accept', firewall)

    def test_proxy_endpoint_is_dns_named_and_overlay_routable(self):
        values = defaults("networking-hardening")
        self.assertEqual(values["networking_hardening_proxy_url"], "http://proxy:8888")
        firewall = render("networking-hardening", "nftables.conf.j2")
        self.assertIn(
            'oifname "wt0" ip daddr 100.64.0.0/10 tcp dport 8888 accept',
            firewall,
        )
        self.assertIn(
            "http_proxy={{ networking_hardening_proxy_url }}",
            (ROLES_DIR / "networking-hardening/tasks/main.yml").read_text(),
        )

    def test_oracle_tinyproxy_role_uses_epel_and_overlay_listener(self):
        role = ROLES_DIR / "tinyproxy-server"
        values = load_yaml(role / "defaults/main.yml")
        self.assertEqual(values["tinyproxy_server_redhat_repo"], "ol9_developer_EPEL")
        tasks = load_yaml(role / "tasks/main.yml")
        package = next(task for task in tasks
                       if task["name"] == "Install packaged Tinyproxy from Oracle Linux EPEL")
        self.assertEqual(
            package["when"],
            "ansible_facts['os_family'] == 'RedHat'",
        )
        self.assertEqual(
            package["ansible.builtin.dnf"]["enablerepo"],
            "{{ tinyproxy_server_redhat_repo }}",
        )
        environment = Environment(undefined=StrictUndefined)
        config = environment.from_string(
            (role / "templates/tinyproxy.conf.j2").read_text()
        ).render(
            tinyproxy_server_port=8888,
            tinyproxy_server_listen_address="100.64.0.11",
            tinyproxy_server_log_level="Notice",
            tinyproxy_server_allowed_clients=["100.64.0.0/10"],
        )
        self.assertIn("Listen 100.64.0.11\n", config)
        self.assertNotIn("Listen 0.0.0.0", config)

    def test_alloy_node_exporter_can_read_host_proc(self):
        hardening = (
            ROLES_DIR / "grafana-alloy/files/10-hardening-local.conf"
        ).read_text()
        self.assertNotIn("ProcSubset=pid", hardening)
        self.assertNotIn("ProtectProc=invisible", hardening)
        self.assertIn("CPUQuota=75%", hardening)
        self.assertIn("MemoryMax=192M", hardening)
        self.assertIn("GOMEMLIMIT=96MiB", hardening)
        reporting = (
            ROLES_DIR / "grafana-alloy/files/20-disable-reporting.conf"
        ).read_text()
        self.assertIn("--server.http.enable-pprof=false", reporting)
        self.assertIn("--cluster.enabled=false", reporting)
        self.assertIn("--disable-reporting", reporting)

    def test_alloy_uses_bounded_linux_integration_collection(self):
        config = render("grafana-alloy", "config.alloy.j2")
        self.assertIn('replacement  = "integrations/node_exporter"', config)
        self.assertIn("discovery.relabel.node.output", config)
        self.assertIn('scrape_interval = "60s"', config)
        self.assertIn('set_collectors = [', config)
        self.assertIn('"meminfo"', config)
        self.assertNotIn('"processes"', config)
        self.assertIn('max_shards           = 2', config)
        self.assertIn('capacity             = 5000', config)
        self.assertIn('max_samples_per_send = 500', config)
        self.assertIn('remote_timeout = "60s"', config)
        self.assertIn('sample_age_limit     = "1h"', config)
        self.assertIn('regex         = "debug"', config)
        self.assertIn('action        = "drop"', config)
        self.assertIn('target_label = "instance"', config)
        self.assertIn("replacement  = constants.hostname", config)
        journal_relabel = config.split('loki.relabel "journal" {', 1)[1].split(
            'loki.source.journal "journal" {', 1
        )[0]
        self.assertIn('target_label = "job"\n    replacement  = "integrations/node_exporter"',
                      journal_relabel)
        self.assertIn('max_age       = "30m"', config)
        self.assertEqual(config.count('min_version = "TLS13"'), 2)
        metrics_only = render(
            "grafana-alloy", "config.alloy.j2",
            grafana_alloy_logs_enabled=False,
        )
        self.assertEqual(metrics_only.count('min_version = "TLS13"'), 1)
        self.assertNotIn('loki.source.journal "journal"', metrics_only)
        self.assertNotIn('loki.write "grafana_cloud"', metrics_only)

    def test_oracle_edge_alloy_and_update_schedule_are_staggered(self):
        role = ROLES_DIR / "oracle-edge"
        values = load_yaml(role / "defaults/main.yml")
        self.assertEqual(values["oracle_edge_grafana_package"], "alloy")
        self.assertTrue(values["oracle_edge_alloy_logs_enabled"])
        self.assertEqual(values["oracle_edge_alloy_scrape_interval"], "120s")
        self.assertIn("--server.http.listen-addr=127.0.0.1:12345",
                      values["oracle_edge_alloy_custom_args"])
        self.assertIn("--server.http.enable-pprof=false",
                      values["oracle_edge_alloy_custom_args"])
        self.assertIn("--cluster.enabled=false",
                      values["oracle_edge_alloy_custom_args"])
        self.assertEqual(values["oracle_edge_update_randomized_delay"], "30min")
        config = render(
            "grafana-alloy",
            "config.alloy.j2",
            grafana_alloy_metrics_id="metrics",
            grafana_alloy_metrics_url="https://metrics.example.net/push",
            grafana_alloy_logs_id="logs",
            grafana_alloy_logs_url="https://logs.example.net/push",
            grafana_alloy_proxy_url="",
        )
        self.assertNotIn("proxy_url", config)
        timer = (role / "templates/oracle-edge-update.timer.j2").read_text()
        self.assertIn("RandomizedDelaySec={{ oracle_edge_update_randomized_delay }}", timer)
        script = (role / "templates/oracle-edge-update.sh.j2").read_text()
        self.assertIn("dnf --refresh --assumeyes upgrade", script)
        self.assertIn("needs-restarting --reboothint", script)

    def test_adguard_oracle_uses_official_container_and_private_dns_only(self):
        values = defaults("adguardhome")
        self.assertEqual(
            values["adguardhome_container_image"],
            "docker.io/adguard/adguardhome:v0.107.80",
        )
        container = unit(render(
            "adguardhome",
            "adguardhome.container.j2",
            adguardhome_uid="995",
            adguardhome_gid="995",
        ))
        self.assertEqual(container["Container"]["Network"], "host")
        self.assertEqual(container["Container"]["User"], "995:995")
        self.assertNotIn("PublishPort", container["Container"])
        self.assertEqual(container["Service"]["MemoryMax"], "384M")
        tasks = load_yaml(ROLES_DIR / "adguardhome/tasks/oracle.yml")
        names = [task["name"] for task in tasks]
        self.assertIn("Verify Oracle AdGuard DNS through NetBird address", names)
        self.assertNotIn("Register AdGuard DNS with NetBird", names)
        managed = render("adguardhome", "managed.yml.j2")
        self.assertIn('address: "127.0.0.1:3001"', managed)
        remote_managed = render(
            "adguardhome",
            "managed.yml.j2",
            adguardhome_http_bind_host="100.64.0.11",
        )
        self.assertIn('address: "100.64.0.11:3001"', remote_managed)
        caddy = render("adguardhome", "adguardhome.caddy.j2",
                       adguardhome_ui_credentials={
                           "username": "admin", "hash": "hash",
                       },
                       adguardhome_remote_uis=[
                           {"hostname": "dns1.example.com", "upstream": "100.64.0.11:3001"},
                           {"hostname": "dns2.example.com", "upstream": "100.64.0.12:3001"},
                       ],
                       caddy_internal_bind_addresses=["100.64.0.10"])
        self.assertIn("https://dns1.example.com", caddy)
        self.assertIn("reverse_proxy 100.64.0.11:3001", caddy)
        self.assertIn("https://dns2.example.com", caddy)

    def test_oracle_console_auth_is_local_only_and_uses_oath(self):
        values = load_yaml(ROLES_DIR / "oracle-edge/defaults/main.yml")
        self.assertFalse(values["oracle_edge_console_2fa_enabled"])
        tasks = load_yaml(ROLES_DIR / "oracle-edge/tasks/main.yml")
        package = next(task for task in tasks
                       if task["name"] == "Install local OATH PAM support from Oracle EPEL")
        self.assertEqual(package["ansible.builtin.dnf"]["name"], "pam_oath")
        pam_tasks = [task for task in tasks if "pam_oath" in str(task)]
        self.assertTrue(any("pam.d/sudo" in str(task) for task in pam_tasks))
        self.assertTrue(any("pam.d/login" in str(task) for task in pam_tasks))
        ssh_policy = next(task["ansible.builtin.copy"]["content"] for task in tasks
                          if task["name"] == "Keep console recovery account SSH key-only")
        self.assertIn("PasswordAuthentication no", ssh_policy)
        self.assertIn("KbdInteractiveAuthentication no", ssh_policy)
        self.assertNotIn("DenyUsers", ssh_policy)
        remove_user = next(task for task in tasks
                           if task["name"] == "Remove legacy OCI cloud user")
        self.assertEqual(remove_user["ansible.builtin.user"]["state"], "absent")

    def test_oracle_edge_rescans_storage_and_requires_hybrid_pq_ssh(self):
        values = load_yaml(ROLES_DIR / "oracle-edge/defaults/main.yml")
        self.assertEqual(
            values["oracle_edge_ssh_kex_algorithms"],
            [
                "mlkem768x25519-sha256",
                "sntrup761x25519-sha512@openssh.com",
            ],
        )
        self.assertEqual(
            values["oracle_edge_ssh_host_key_algorithms"],
            ["ssh-ed25519", "ssh-ed25519-cert-v01@openssh.com"],
        )
        tasks = load_yaml(ROLES_DIR / "oracle-edge/tasks/main.yml")
        rescan = next(task for task in tasks
                      if task["name"] == "Rescan the OCI boot volume")
        self.assertIn("/device/rescan", rescan["ansible.builtin.shell"])
        self.assertIn("dd iflag=direct", rescan["ansible.builtin.shell"])
        ssh_task = next(task for task in tasks
                        if task["name"] ==
                        "Enforce post-quantum key exchange and Ed25519-only SSH server policy")
        ssh_content = ssh_task["ansible.builtin.copy"]["content"]
        self.assertIn("KexAlgorithms", ssh_content)
        self.assertIn("HostKey /etc/ssh/ssh_host_ed25519_key", ssh_content)
        self.assertIn("HostKeyAlgorithms", ssh_content)
        self.assertIn("PubkeyAcceptedAlgorithms", ssh_content)
        self.assertIn("PasswordAuthentication no", ssh_content)
        client_task = next(task for task in tasks
                           if task["name"] ==
                           "Enforce post-quantum key exchange and Ed25519-only SSH client policy")
        self.assertEqual(client_task["ansible.builtin.copy"]["dest"],
                         "/etc/ssh/ssh_config.d/10-ssh-hardening.conf")
        masked = next(task for task in tasks
                      if task["name"] == "Mask legacy RSA and ECDSA SSH host key generators")
        self.assertEqual(masked["loop"],
                         ["sshd-keygen@rsa.service", "sshd-keygen@ecdsa.service"])

    def test_oracle_edge_reclaims_optional_oled_diagnostics(self):
        values = load_yaml(ROLES_DIR / "oracle-edge/defaults/main.yml")
        self.assertTrue(values["oracle_edge_reclaim_oled"])
        self.assertEqual(values["oracle_edge_oled_mount"], "/var/oled")
        self.assertIn("kexec-tools", values["oracle_edge_diagnostic_packages"])
        tasks = load_yaml(ROLES_DIR / "oracle-edge/tasks/main.yml")
        remove_mount = next(task for task in tasks
                            if task["name"] == "Remove OLED filesystem and fstab entry")
        self.assertEqual(remove_mount["ansible.posix.mount"]["state"], "absent")
        remove_lv = next(task for task in tasks
                         if task["name"] == "Remove OLED logical volume")
        self.assertIn("/usr/sbin/lvremove", remove_lv["ansible.builtin.command"]["argv"])

    def test_oracle_edge_removes_unused_resident_workloads_and_disk_swap(self):
        values = load_yaml(ROLES_DIR / "oracle-edge/defaults/main.yml")
        self.assertIn("oracle-cloud-agent", values["oracle_edge_unused_packages"])
        self.assertIn("ksplice", values["oracle_edge_unused_packages"])
        self.assertIn("iscsi-initiator-utils", values["oracle_edge_unused_packages"])
        self.assertEqual(values["oracle_edge_disk_swapfiles"], [
            {"path": "/.swapfile", "size": "945M", "priority": -2},
            {"path": "/swapfile", "size": "2G", "priority": -3},
        ])
        self.assertEqual(values["oracle_edge_zram_size"], "ram")
        self.assertEqual(values["oracle_edge_vm_swappiness"], 20)
        dropin = (ROLES_DIR / "oracle-edge/templates/netbird-memory.conf.j2").read_text()
        self.assertIn("GOMEMLIMIT=96MiB", dropin)
        self.assertIn("MemoryMax=192M", dropin)
        self.assertIn("oracle_edge_alloy_go_memory_limit",
                      (ROLES_DIR / "oracle-edge/templates/alloy-dropin.conf.j2").read_text())


class NetBirdRoleTests(unittest.TestCase):
    def test_server_config_uses_embedded_idp_and_loopback_backend(self):
        key = base64.b64encode(bytes(range(32))).decode()
        text = render(
            "netbird", "config.yaml.j2", netbird_relay_auth_secret='quoted"secret',
            netbird_store_encryption_key=key, netbird_session_cookie_encryption_key=key,
        )
        config = yaml.safe_load(text)["server"]
        self.assertEqual(config["authSecret"], 'quoted"secret')
        self.assertEqual(config["listenAddress"], "127.0.0.1:8085")
        self.assertEqual(config["healthcheckAddress"], "127.0.0.1:9001")
        self.assertEqual(config["exposedAddress"], "https://netbird.example.com:443")
        self.assertEqual(config["auth"]["issuer"], "https://netbird.example.com/oauth2")
        self.assertEqual(config["auth"]["dashboardRedirectURIs"], [
            "https://netbird.example.com/nb-auth",
            "https://netbird.example.com/nb-silent-auth",
        ])
        self.assertEqual(config["auth"]["cliRedirectURIs"], ["http://localhost:53000/"])
        self.assertEqual(config["store"], {"engine": "sqlite", "encryptionKey": key})
        self.assertEqual(config["auth"]["sessionCookieEncryptionKey"], key)
        self.assertEqual(config["reverseProxy"]["trustedHTTPProxies"], ["127.0.0.1/32"])
        self.assertEqual(config["stunPorts"], [3478])

    def test_dashboard_environment_is_shell_compatible_and_public_only(self):
        lines = render("netbird", "dashboard.env.j2").splitlines()
        values = dict(shlex.split(line)[0].split("=", 1) for line in lines)
        self.assertEqual(values["NETBIRD_MGMT_API_ENDPOINT"], "https://netbird.example.com")
        self.assertEqual(values["AUTH_AUTHORITY"], "https://netbird.example.com/oauth2")
        self.assertEqual(values["AUTH_CLIENT_ID"], "netbird-dashboard")
        self.assertEqual(values["AUTH_AUDIENCE"], "netbird-dashboard")
        self.assertEqual(values["AUTH_SUPPORTED_SCOPES"], "openid profile email groups")
        self.assertEqual(values["AUTH_CLIENT_SECRET"], "")
        self.assertEqual(values["OUTPUT_DIR"], "/var/lib/netbird-dashboard")

    def test_caddy_routes_cover_grpc_websockets_api_auth_and_static_pages(self):
        text = render("netbird", "netbird.Caddyfile.j2")
        for path in (
            "/signalexchange.SignalExchange/*", "/management.ManagementService/*",
            "/management.ProxyService/*", "/relay*", "/ws-proxy/*", "/api/*", "/oauth2/*",
        ):
            self.assertIn(path, text)
        self.assertIn("reverse_proxy h2c://127.0.0.1:8085", text)
        self.assertIn("reverse_proxy 127.0.0.1:8085", text)
        self.assertIn("root * /var/lib/netbird-dashboard", text)
        self.assertIn("try_files {path} {path}.html {path}/ /index.html", text)
        self.assertNotIn("handle_path", text)

    def test_native_service_uses_unprivileged_user_and_proxy(self):
        text = render("netbird", "netbird-server.conf.j2")
        self.assertIn("User=netbird\n", text)
        self.assertIn("Group=netbird\n", text)
        self.assertIn("UMask=0077\n", text)
        self.assertIn("ExecStart=/usr/bin/netbird-server --config /etc/netbird-server/config.yaml", text)
        self.assertIn('Environment="HTTPS_PROXY=http://proxy:8888"', text)

    def test_netbird_secrets_and_hostname_validation(self):
        tasks = load_yaml(ROLES_DIR / "netbird/tasks/main.yml")
        environment = Environment(undefined=StrictUndefined)
        environment.tests.update(TestModule().tests())
        environment.filters.update(FilterModule().filters())
        validation = tasks[0]["ansible.builtin.assert"]["that"]
        secret_tasks = load_yaml(ROLES_DIR / "netbird/tasks/secrets.yml")
        readiness = next(task["ansible.builtin.set_fact"]["netbird_secrets_ready"]
                         for task in secret_tasks
                         if "netbird_secrets_ready" in task.get("ansible.builtin.set_fact", {}))
        readiness = environment.compile_expression(readiness.strip()[2:-2].strip())
        secrets = next(task["ansible.builtin.assert"]["that"] for task in tasks
                       if task["name"] == "Require persistent NetBird secrets or explicit staging")
        values = defaults("netbird")
        # Deployment requires an explicit hostname, never the repository example.
        self.assertFalse(all(environment.compile_expression(c)(values) for c in validation))
        values['netbird_domain'] = 'netbird.example.net'
        values["netbird_secrets_ready"] = readiness(values)
        self.assertTrue(all(environment.compile_expression(c)(values) for c in validation))
        self.assertFalse(all(environment.compile_expression(c)(values) for c in secrets))
        staged = {**values, "netbird_allow_unconfigured": True}
        self.assertTrue(all(environment.compile_expression(c)(staged) for c in secrets))
        partial = {**staged, "netbird_relay_auth_secret": "partial"}
        self.assertFalse(all(environment.compile_expression(c)(partial) for c in secrets))
        key = base64.b64encode(bytes(range(32))).decode()
        values.update(netbird_relay_auth_secret=key, netbird_store_encryption_key=key,
                      netbird_session_cookie_encryption_key=key)
        values["netbird_secrets_ready"] = readiness(values)
        self.assertTrue(all(environment.compile_expression(c)(values) for c in secrets))
        for overrides in (
            {"netbird_domain": "https://invalid.example"},
            {"netbird_domain": "bad.example\ninjected"},
            {"netbird_listen_address": "0.0.0.0:8085"},
            {"netbird_listen_address": "127.0.0.1:99999"},
            {"netbird_dashboard_dir": "/var/lib"},
            {"netbird_dashboard_dir": "/var/lib/netbird-dashboard/../../etc"},
        ):
            with self.subTest(overrides=overrides):
                self.assertFalse(all(environment.compile_expression(c)({**values, **overrides})
                                     for c in validation))

    def test_stun_firewall_access_is_opt_in(self):
        default = render("networking-hardening", "nftables.conf.j2")
        enabled = render("networking-hardening", "nftables.conf.j2",
                         networking_hardening_extra_udp_ports=[3478])
        rule = "udp dport 3478 accept"
        self.assertNotIn(rule, default)
        self.assertIn(rule, enabled.split("chain output", 1)[0])
        self.assertEqual(enabled.count(rule), 1)

    def test_firewall_does_not_allow_the_legacy_wireguard_tunnel(self):
        firewall = render("networking-hardening", "nftables.conf.j2")
        self.assertNotIn("51820", firewall)
        self.assertNotIn("wg0", firewall)
        self.assertIn('include "/etc/nftables.d/*-input.nft"', firewall)
        self.assertIn('include "/etc/nftables.d/*-output.nft"', firewall)

    def test_service_checks_are_skipped_only_when_package_is_missing(self):
        tasks = load_yaml(ROLES_DIR / "netbird/tasks/main.yml")
        handlers = load_yaml(ROLES_DIR / "netbird/handlers/main.yml")
        service_tasks = [
            task for task in tasks + handlers
            if task.get("ansible.builtin.systemd", {}).get("name") == "netbird-server.service"
        ]
        self.assertEqual(len(service_tasks), 2)
        environment = Environment(undefined=StrictUndefined)
        for task in service_tasks:
            condition = environment.compile_expression(task["when"])
            for check_mode, rc, expected in ((True, 1, False), (True, 0, True),
                                            (False, 1, True), (False, 0, True)):
                with self.subTest(task=task["name"], check_mode=check_mode, rc=rc):
                    self.assertEqual(condition(
                        ansible_check_mode=check_mode,
                        netbird_secrets_ready=True,
                        netbird_package_query={"results": [{"item": "netbird-server", "rc": rc}]},
                    ), expected)

    def test_unconfigured_staging_never_starts_backend(self):
        tasks = load_yaml(ROLES_DIR / "netbird/tasks/main.yml")
        handlers = load_yaml(ROLES_DIR / "netbird/handlers/main.yml")
        handler = next(task for task in handlers if task["name"] == "Restart NetBird server")
        environment = Environment(undefined=StrictUndefined)
        self.assertFalse(environment.compile_expression(handler["when"])(
            netbird_secrets_ready=False, ansible_check_mode=False,
        ))
        service = next(task["ansible.builtin.systemd"] for task in tasks
                       if task.get("ansible.builtin.systemd", {}).get("name") ==
                       "netbird-server.service")
        environment.filters.update(FilterModule().filters())
        self.assertEqual(environment.from_string(service["state"]).render(
            netbird_secrets_ready=False), "stopped")
        seed = next(task["ansible.builtin.template"] for task in tasks
                    if task.get("ansible.builtin.template", {}).get("src") == "secrets.yml.j2")
        self.assertFalse(seed["force"])
        self.assertEqual(seed["mode"], "0600")

    def test_stun_rule_is_persistent_and_before_input_drop(self):
        firewall = render("networking-hardening", "nftables.conf.j2")
        include = 'include "/etc/nftables.d/*-input.nft"'
        self.assertIn(include, firewall.split("chain output", 1)[0])
        self.assertLess(firewall.index(include), firewall.index('log prefix "nft-drop-in: " drop'))
        self.assertEqual(render("netbird", "stun-input.nft.j2").strip(),
                         'udp dport 3478 counter accept comment "ansible-netbird-stun"')
        tasks = load_yaml(ROLES_DIR / "netbird/tasks/firewall.yml")
        self.assertFalse(any("ansible.builtin.systemd" in task for task in tasks))
        command = tasks[-1]["ansible.builtin.command"]["argv"]
        self.assertEqual(command[:6], ["/usr/bin/nft", "insert", "rule", "inet", "filter", "input"])
        self.assertIn("position", command)
        self.assertNotIn("flush", command)

    def test_live_stun_rule_detection_is_idempotent_and_handles_port_changes(self):
        tasks = load_yaml(ROLES_DIR / "netbird/tasks/firewall.yml")
        detection = next(task["ansible.builtin.set_fact"] for task in tasks
                         if "ansible.builtin.set_fact" in task)
        environment = Environment(undefined=StrictUndefined)
        environment.filters.update(FilterModule().filters())
        live = (
            '\t\tudp dport 3478 counter packets 12 bytes 345 accept '
            'comment "ansible-netbird-stun" # handle 42\n'
            '\t\tlog prefix "nft-drop-in: " drop # handle 18\n'
        )
        values = {"netbird_live_input": {"stdout": live}}
        rules_expression = detection["netbird_live_stun_rules"].strip()[2:-2].strip()
        drop_expression = detection["netbird_live_drop_handles"].strip()[2:-2].strip()
        rules = environment.compile_expression(rules_expression)(values)
        self.assertEqual(rules, [("3478", "42")])
        self.assertEqual(environment.compile_expression(drop_expression)(values), ["18"])
        should_insert = environment.compile_expression(tasks[-1]["when"])
        self.assertFalse(should_insert(netbird_stun_port=3478, netbird_live_stun_rules=rules))
        self.assertTrue(should_insert(netbird_stun_port=53478, netbird_live_stun_rules=rules))

    def test_aur_builds_restore_the_original_update_timer_state(self):
        tasks = load_yaml(ROLES_DIR / "netbird/tasks/main.yml")
        build = next(task for task in tasks if "block" in task)
        self.assertIn("always", build)
        restore = build["always"][0]
        self.assertEqual(restore["ansible.builtin.systemd"], {
            "name": "pacman-auto-update.timer", "state": "started",
        })
        environment = Environment(undefined=StrictUndefined)
        self.assertTrue(environment.compile_expression(restore["when"])(
            netbird_update_timer={"stdout": "active"}))
        self.assertFalse(environment.compile_expression(restore["when"])(
            netbird_update_timer={"stdout": "inactive"}))
        pause = next(task for task in build["block"] if "ansible.builtin.systemd" in task)
        self.assertEqual(pause["ansible.builtin.systemd"]["state"], "stopped")
        install = next(task for task in build["block"]
                       if task["name"] == "Install NetBird server and dashboard from AUR using yay")
        self.assertEqual(install["become_user"], "{{ netbird_aur_builder_user }}")
        self.assertEqual(install["ansible.builtin.command"]["argv"],
                         "{{ ['/usr/bin/yay', '-S', '--noconfirm', '--needed'] + netbird_packages }}")

    def test_raw_encryption_keys_are_encoded_without_changing_key_material(self):
        tasks = load_yaml(ROLES_DIR / "netbird/tasks/secrets.yml")
        normalization = next(task for task in tasks
                             if task["name"] ==
                             "Encode raw 32-byte encryption keys for the server configuration")
        environment = Environment(undefined=StrictUndefined)
        environment.filters.update(FilterModule().filters())
        raw = "test-key-with-special-characters"
        self.assertEqual(len(raw), 32)
        expected = base64.b64encode(raw.encode()).decode()
        for name, expression in normalization["ansible.builtin.set_fact"].items():
            with self.subTest(key=name):
                result = environment.from_string(expression).render({name: raw})
                self.assertEqual(result, expected)
                self.assertEqual(base64.b64decode(result), raw.encode())
                self.assertEqual(environment.from_string(expression).render({name: expected}),
                                 expected)
        self.assertTrue(normalization["no_log"])

    def test_initial_geolocation_database_download_is_allowed(self):
        self.assertIn("pkgs.netbird.io", defaults("netbird")["netbird_proxy_domains"])


class NetBirdClientRoleTests(unittest.TestCase):
    def test_daemon_never_inherits_http_proxy_settings(self):
        text = render("netbird-client", "client.conf.j2")
        self.assertIn("EnvironmentFile=\n", text)
        self.assertEqual(unit(text)["Service"]["UnsetEnvironment"].split(),
                         ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                          "http_proxy", "https_proxy", "all_proxy"])
        self.assertNotIn('Environment="HTTP_PROXY=', text)
        self.assertNotIn('Environment="HTTPS_PROXY=', text)
        self.assertEqual(defaults("netbird-client")["netbird_client_proxy_domains"],
                         ["aur.archlinux.org", "github.com", "*.githubusercontent.com"])

    def test_polkit_rule_directory_matches_live_group_permissions(self):
        tasks = load_yaml(ROLES_DIR / "netbird-client/tasks/main.yml")
        task = next(t for t in tasks if t["name"] == "Ensure polkit rule directory exists")
        self.assertEqual(task["ansible.builtin.file"]["group"], "polkitd")
        self.assertEqual(task["ansible.builtin.file"]["mode"], "0750")

    def test_restart_reconnects_before_verifying_async_result(self):
        handlers = load_yaml(ROLES_DIR / "netbird-client/handlers/main.yml")
        restart = next(t for t in handlers if t["name"] == "Restart NetBird client")
        self.assertEqual(restart["poll"], 0)
        self.assertGreater(restart["async"], 0)
        listeners = [t for t in handlers if t.get("listen") == "Restart NetBird client"]
        self.assertIn("ansible.builtin.wait_for_connection", listeners[0])
        self.assertIn("ansible.builtin.async_status", listeners[1])
        self.assertEqual(listeners[1]["until"], "netbird_client_restart_result.finished")

    def test_client_uses_aur_binary_package_as_unprivileged_builder(self):
        values = defaults("netbird-client")
        self.assertEqual(values["netbird_client_package_name"], "netbird-bin")
        self.assertEqual(values["netbird_client_service_name"], "netbird@client.service")
        tasks = load_yaml(ROLES_DIR / "netbird-client/tasks/main.yml")
        install = next(task for task in tasks
                       if task["name"] == "Install NetBird client binary from AUR using yay")
        self.assertEqual(install["ansible.builtin.command"]["argv"], [
            "/usr/bin/yay", "-S", "--noconfirm", "--needed", "{{ netbird_client_package_name }}",
        ])
        self.assertEqual(install["become_user"], "{{ netbird_client_aur_builder_user }}")
        self.assertEqual(install["when"], "netbird_client_package_query.rc == 1")

    def test_client_does_not_share_server_directories(self):
        text = render("netbird-client", "client.conf.j2")
        service = unit(text)["Service"]
        for key in ("CacheDirectory", "ConfigurationDirectory", "LogsDirectory",
                    "RuntimeDirectory", "StateDirectory"):
            self.assertIn(f"{key}=\n{key}=netbird-client\n", text)
            self.assertEqual(service[key], "netbird-client")
        self.assertIn('Environment="NB_STATE_DIR=/var/lib/netbird-client"', text)
        self.assertIn("--config /etc/netbird-client/config.json", text)
        self.assertIn("--log-file /var/log/netbird-client/client.log", text)
        self.assertIn("--daemon-addr unix:///var/run/netbird-client/netbird.sock", text)
        self.assertIn("User=netbird-client", text)
        self.assertIn("AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW CAP_NET_BIND_SERVICE", text)
        self.assertIn("UMask=0077", text)

    def test_client_preserves_enrollment_and_never_runs_up(self):
        tasks = load_yaml(ROLES_DIR / "netbird-client/tasks/main.yml")
        for task in tasks:
            command = task.get("ansible.builtin.command", {}).get("argv", [])
            self.assertNotIn("up", command)
            self.assertNotIn("down", command)
            self.assertNotIn("--setup-key", command)
            template = task.get("ansible.builtin.template", {})
            self.assertFalse(template.get("dest", "").endswith("config.json"))
        self.assertNotIn(" up ", render("netbird-client", "client.conf.j2"))


class NetBirdHardeningTests(unittest.TestCase):
    def test_host_proxy_bypasses_netbird_addresses_and_dns(self):
        bypass = defaults("networking-hardening")["networking_hardening_no_proxy"]
        self.assertEqual(bypass.split(","),
                         ["localhost", "127.0.0.1", "::1", "100.64.0.0/10",
                          ".netbird.selfhosted"])
        tasks = load_yaml(ROLES_DIR / "networking-hardening/tasks/main.yml")
        environment = next(t for t in tasks if t["name"] ==
                           "Set system-wide proxy environment variables")
        for item in environment["loop"]:
            if item["key"].lower() == "no_proxy":
                self.assertEqual(item["value"], "{{ networking_hardening_no_proxy }}")
        per_unit = next(t for t in tasks if t["name"] ==
                        "Deploy per-unit systemd proxy environment file")
        content = per_unit["ansible.builtin.copy"]["content"]
        for key in ("no_proxy", "NO_PROXY"):
            self.assertIn(f"{key}={{{{ networking_hardening_no_proxy }}}}\n", content)
        self.assertEqual(per_unit["notify"], "Restart running proxy consumers")

    def test_overlay_output_is_interface_scoped_and_has_live_migration(self):
        text = render("netbird-client", "netbird-client-output.nft.j2",
                      netbird_client_interface="nb0")
        rule = ('oifname "nb0" counter accept comment '
                '"ansible-netbird-client-overlay-output"')
        self.assertIn(rule, text)
        tasks = load_yaml(ROLES_DIR / "netbird-client/tasks/firewall.yml")
        task = next(t for t in tasks if t["name"] ==
                    "Allow direct NetBird overlay traffic in the live output chain")
        self.assertIn("{{ netbird_client_interface }}",
                      task["ansible.builtin.command"]["argv"])
        condition = Environment().compile_expression(task["when"])
        self.assertFalse(condition(netbird_client_live_output=rule))
        self.assertTrue(condition(netbird_client_live_output=""))

    def test_reload_preserves_dynamic_tables_and_includes_service_chains(self):
        text = render("networking-hardening", "nftables.conf.j2")
        self.assertNotIn("flush ruleset", text)
        self.assertIn("destroy table inet filter", text)
        for chain in ("input", "output", "forward"):
            self.assertIn(f'include "/etc/nftables.d/*-{chain}.nft"', text)
        self.assertIn("udp dport 443 accept", text)
        handlers = load_yaml(ROLES_DIR / "networking-hardening/handlers/main.yml")
        reload = next(t for t in handlers if t["name"] == "Reload nftables")
        self.assertEqual(reload["ansible.builtin.command"]["argv"],
                         ["/usr/bin/nft", "--file", "/etc/nftables.conf"])

    def test_udp_exceptions_are_uid_scoped_or_fixed_kernel_port(self):
        text = render("netbird-client", "netbird-client-output.nft.j2")
        rules = [line for line in text.splitlines()
                 if line.startswith('oifname "eth0"')]
        self.assertEqual(len(rules), 3)
        for rule in rules:
            self.assertIn('oifname "eth0" meta skuid ', rule)
            if "meta skuid 0 " in rule:
                self.assertIn("udp sport 51821", rule)
            else:
                self.assertIn('meta skuid "netbird-client"', rule)
                self.assertTrue("tcp dport 443" in rule or "meta l4proto udp" in rule)
        changed = render("netbird-client", "netbird-client-output.nft.j2",
                         netbird_client_wireguard_port=51999)
        self.assertIn("udp sport 51999", changed)
        self.assertNotIn("51821", changed)
        forward = render("netbird-client", "netbird-client-forward.nft.j2")
        self.assertIn("ct status dnat", forward)
        self.assertIn("ct state established,related", forward)

    def test_caddy_owns_global_options_and_netbird_owns_only_public_fragment(self):
        text = render('caddy', 'Caddyfile.j2')
        self.assertIn('read_body_idle 24h', text)
        self.assertIn('write_idle 24h', text)
        self.assertNotIn('remote_ip', text)
        tasks = load_yaml(ROLES_DIR / 'netbird/tasks/caddy.yml')
        blocks = [t['ansible.builtin.blockinfile'] for t in tasks
                  if 'ANSIBLE NETBIRD SITE' in t.get('ansible.builtin.blockinfile', {}).get('marker', '')]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]['path'], '{{ netbird_caddy_site_file }}')
        self.assertTrue(blocks[0]['create'])

    def test_socket_persistence_and_dns_authorization_are_service_scoped(self):
        tasks = load_yaml(ROLES_DIR / "netbird-client/tasks/main.yml")
        tmpfiles = next(t["ansible.builtin.copy"] for t in tasks
                        if t.get("ansible.builtin.copy", {}).get("dest") ==
                        "/etc/tmpfiles.d/netbird-client.conf")
        self.assertIn("/run/netbird.sock", tmpfiles["content"])
        self.assertIn("/run/netbird-client/netbird.sock", tmpfiles["content"])
        text = render("netbird-client", "50-netbird-client-resolved.rules.j2")
        self.assertIn('subject.user === "netbird-client"', text)
        self.assertIn("org.freedesktop.resolve1.set-dns-servers", text)
        self.assertNotIn("org.freedesktop.systemd1", text)
        self.assertNotIn("sudo", text)

    def test_live_userspace_rule_condition_is_boolean_and_idempotent(self):
        tasks = load_yaml(ROLES_DIR / "netbird-client/tasks/firewall.yml")
        task = next(t for t in tasks if t["name"] ==
                    "Allow userspace UDP only for the dedicated NetBird client UID")
        condition = Environment().compile_expression(task["when"])
        self.assertIs(condition(netbird_client_limited_userspace_udp_handles=[],
                                netbird_client_live_output='comment "ansible-netbird-client-userspace"'), False)
        self.assertIs(condition(netbird_client_limited_userspace_udp_handles=[],
                                netbird_client_live_output=""), True)
        self.assertIs(condition(netbird_client_limited_userspace_udp_handles=["73"],
                                netbird_client_live_output='comment "ansible-netbird-client-userspace"'), True)


class AiAppRoleTests(unittest.TestCase):
    def test_bifrost_quadlet_is_pinned_and_loopback_only(self):
        values = defaults("bifrost")
        self.assertEqual(values["bifrost_image"], "docker.io/maximhq/bifrost:v2.5.1")
        text = render("bifrost", "bifrost.container.j2")
        container = unit(text)["Container"]
        self.assertEqual(container["Network"], "host")
        self.assertEqual(container["User"], "1000:0")
        self.assertEqual(container["Volume"], "/var/lib/bifrost:/app/data:U")
        self.assertIn("Environment=APP_HOST=127.0.0.1\n", text)
        self.assertIn("Environment=APP_PORT=8086\n", text)
        self.assertIn("Environment=HTTPS_PROXY=http://proxy:8888\n", text)
        self.assertEqual(unit(text)["Install"]["WantedBy"], "multi-user.target")
        self.assertNotIn("PublishPort", text)
        self.assertEqual(container["EnvironmentFile"], "/etc/bifrost/secret.env")
        self.assertNotIn("BIFROST_SETUP_TOKEN=", text)

    def test_bifrost_setup_token_is_private_persistent_and_verified(self):
        tasks = load_yaml(ROLES_DIR / "bifrost/tasks/main.yml")
        generate = next(task for task in tasks
                        if task["name"] == "Generate Bifrost setup token on the server")
        self.assertTrue(generate["no_log"])
        self.assertIn("secrets.token_hex(32)", generate["ansible.builtin.command"]["argv"][-1])
        self.assertEqual(generate["when"],
                         "not bifrost_secret_stat.stat.exists and not ansible_check_mode")
        seed = next(task for task in tasks if "ansible.builtin.copy" in task)
        self.assertFalse(seed["ansible.builtin.copy"]["force"])
        self.assertEqual(seed["ansible.builtin.copy"]["mode"], "0600")
        self.assertEqual(seed["ansible.builtin.copy"]["owner"], "root")
        self.assertTrue(seed["no_log"])
        self.assertFalse(seed["diff"])
        self.assertEqual(seed["notify"], "Restart Bifrost")
        verification = next(task for task in tasks
                            if task["name"] ==
                            "Verify Bifrost dashboard setup is available or already completed")
        self.assertIn("setup_token_configured", verification["failed_when"])
        self.assertIn("is_auth_enabled", verification["failed_when"])
        backup = next(task for task in tasks if "ansible.builtin.lineinfile" in task)
        self.assertIn("/etc/bifrost", backup["loop"])

    def test_open_webui_overrides_launcher_port_and_ollama_dependency(self):
        text = render("open-webui", "service.conf.j2")
        service = unit(text)
        self.assertEqual(service["Unit"]["Requires"], "")
        self.assertNotIn("ollama.service", text)
        self.assertEqual(
            service["Service"]["ExecStart"],
            "/var/lib/open-webui/uv-tools/open-webui/bin/open-webui "
            "serve --host 127.0.0.1 --port 3002",
        )
        self.assertEqual(service["Service"]["EnvironmentFile"], "/etc/open-webui/secret.env")
        self.assertIn("ExecStart=\nExecStart=", text)
        self.assertEqual(service["Unit"]["StopWhenUnneeded"], "yes")
        self.assertEqual(service["Service"]["MemoryMax"], "1536M")
        self.assertEqual(service["Service"]["CPUQuota"], "150%")

    def test_open_webui_activation_preserves_caddy_listener_and_idle_shutdown(self):
        socket = unit(render("open-webui", "open-webui-proxy.socket.j2"))
        proxy = unit(render("open-webui", "open-webui-proxy.service.j2"))
        self.assertEqual(socket["Socket"]["ListenStream"], "127.0.0.1:3000")
        self.assertIn("open-webui.service", proxy["Unit"]["Requires"])
        self.assertIn("--exit-idle-time=5min", proxy["Service"]["ExecStart"])
        self.assertIn("127.0.0.1:3002", proxy["Service"]["ExecStart"])
        caddy = render("open-webui", "open-webui.Caddyfile.j2")
        self.assertIn("reverse_proxy 127.0.0.1:3000", caddy)
        self.assertIn("keepalive off", caddy)
        timer = unit(render("open-webui", "open-webui-cache-prune.timer.j2"))
        self.assertEqual(timer["Timer"]["OnCalendar"], "weekly")

    def test_open_webui_seeds_bifrost_and_disables_public_signup(self):
        text = render("open-webui", "environment.j2")
        self.assertIn("OPENAI_API_BASE_URL=http://127.0.0.1:8086/openai/v1\n", text)
        self.assertIn("WEBUI_AUTH=true\n", text)
        self.assertIn("ENABLE_SIGNUP=false\n", text)
        self.assertIn("ENABLE_OLLAMA_API=false\n", text)
        self.assertIn("WEBUI_ADMIN_EMAIL=admin@chat.example.com\n", text)
        self.assertIn('WEBUI_URL=https://chat.example.com\n', text)
        self.assertIn('CORS_ALLOW_ORIGIN=https://chat.example.com\n', text)
        self.assertIn("NO_PROXY=localhost,127.0.0.1,::1,100.64.0.0/10,.netbird.selfhosted\n", text)
        self.assertIn("SSL_CERT_FILE=/etc/ssl/cert.pem\n", text)
        self.assertIn("REQUESTS_CA_BUNDLE=/etc/ssl/cert.pem\n", text)
        self.assertIn("UV_TORCH_BACKEND=cpu\n", text)
        self.assertNotIn("UV_INDEX=", text)
        self.assertNotIn("WEBUI_ADMIN_PASSWORD=", text)
        self.assertNotIn("WEBUI_SECRET_KEY=", text)
        changed = render("open-webui", "environment.j2",
                         open_webui_bifrost_url="http://127.0.0.1:9000/openai/v1")
        self.assertIn("OPENAI_API_BASE_URL=http://127.0.0.1:9000/openai/v1\n", changed)

    def test_open_webui_state_and_cache_modes_match_live_directories(self):
        tasks = load_yaml(ROLES_DIR / "open-webui/tasks/main.yml")
        task = next(t for t in tasks
                    if t["name"] == "Ensure private Open WebUI state and cache exist")
        modes = {item["path"]: item["mode"] for item in task["loop"]}
        self.assertEqual(modes["{{ open_webui_data_dir }}"], "0750")
        self.assertEqual(modes["{{ open_webui_cache_dir }}"], "0750")
        self.assertEqual(modes["{{ open_webui_tool_dir }}"], "0700")
        self.assertEqual(modes["{{ open_webui_tool_bin_dir }}"], "0700")

    def test_open_webui_remote_gateway_bypasses_proxy_and_uses_trusted_ca(self):
        text = render('open-webui', 'environment.j2',
                      open_webui_bifrost_url='https://aigw.internal.example.net/openai/v1',
                      open_webui_no_proxy='localhost,127.0.0.1,.internal.example.net')
        for key in ('NO_PROXY', 'no_proxy'):
            self.assertIn(f'{key}=localhost,127.0.0.1,.internal.example.net,aigw.internal.example.net\n', text)
        self.assertNotIn('SSL_VERIFY=false', text)
        tasks = load_yaml(ROLES_DIR / 'open-webui/tasks/configure.yml')
        ca = tasks[0]['ansible.builtin.copy']
        self.assertTrue(ca['remote_src'])
        self.assertTrue(ca['dest'].endswith('/anchors/open-webui-gateway.crt'))
        self.assertIn('Update Open WebUI gateway CA trust', tasks[0]['notify'])

    def test_open_webui_accepts_https_remote_gateway_but_not_cleartext_remote(self):
        env = Environment()
        env.filters.update(FilterModule().filters())
        from ansible.plugins.filter.urlsplit import FilterModule as URLFilters
        env.filters.update(URLFilters().filters())
        env.tests.update(TestModule().tests())
        conditions = load_yaml(ROLES_DIR / 'open-webui/tasks/main.yml')[0]['ansible.builtin.assert']['that']
        values = defaults('open-webui')
        values['open_webui_domain'] = 'chat.internal.example.net'
        for url, valid in [('http://127.0.0.1:8086/openai/v1', True),
                           ('https://aigw.internal.example.net/openai/v1', True),
                           ('http://aigw.internal.example.net/openai/v1', False),
                           ('https://user:pass@aigw.internal.example.net/openai/v1', False)]:
            values['open_webui_bifrost_url'] = url
            self.assertEqual(all(env.compile_expression(c)(values) for c in conditions), valid)

    def test_caddy_streaming_route_is_validated_and_preserves_other_sites(self):
        text = render("open-webui", "open-webui.Caddyfile.j2")
        self.assertIn("https://chat.example.com {", text)
        self.assertIn("reverse_proxy 127.0.0.1:3000", text)
        self.assertIn("flush_interval -1", text)
        self.assertNotIn("handle_path", text)
        tasks = load_yaml(ROLES_DIR / "open-webui/tasks/caddy.yml")
        block = next(task["ansible.builtin.blockinfile"] for task in tasks
                     if "ansible.builtin.blockinfile" in task)
        self.assertIn("caddy validate", block["validate"])
        self.assertEqual(block["marker"], "# {mark} ANSIBLE OPEN WEBUI")
        self.assertEqual(block['path'], '{{ open_webui_caddy_site_file }}')
        self.assertNotIn('acme.zerossl.com', defaults('open-webui')['open_webui_proxy_domains'])
        self.assertIn("getbifrost.ai", defaults("bifrost")["bifrost_proxy_domains"])
        provider_hosts = defaults('bifrost')['bifrost_proxy_domains']
        self.assertFalse(any(host.endswith('.services.ai.azure.com') for host in provider_hosts))

    def test_chat_caddy_uses_internal_tls_and_interface_guard(self):
        text = render('open-webui', 'open-webui.Caddyfile.j2')
        self.assertIn('bind 100.64.0.10 fd00::10', text)
        self.assertNotIn('8443', text)
        self.assertIn('tls internal', text)
        self.assertNotIn('remote_ip', text)
        firewall = render('networking-hardening', 'nftables.conf.j2')
        for protocol, ports in [('tcp', '{ 80, 443 }'), ('udp', '443')]:
            rule = f'iifname != "wt0" ip daddr 100.64.0.10 {protocol} dport {ports} drop'
            self.assertIn(rule, firewall)
            self.assertLess(firewall.index(rule), firewall.index('ct state'))
        self.assertNotIn('X-Forwarded-For', text)

    def test_secrets_are_generated_on_target_and_never_replaced(self):
        tasks = load_yaml(ROLES_DIR / "open-webui/tasks/main.yml")
        seed = next(task for task in tasks if "ansible.builtin.copy" in task)
        self.assertFalse(seed["ansible.builtin.copy"]["force"])
        self.assertEqual(seed["ansible.builtin.copy"]["mode"], "0600")
        self.assertTrue(seed["no_log"])
        self.assertFalse(seed["diff"])
        generation = next(task for task in tasks
                          if task["name"] == "Generate persistent Open WebUI bootstrap credentials")
        self.assertTrue(generation["no_log"])
        self.assertIn("not open_webui_secret_stat.stat.exists", generation["when"])

    def test_shared_aur_installer_restores_update_timer_on_failure(self):
        tasks = load_yaml(ROLES_DIR / "yay-bin/tasks/install-aur.yml")
        build = next(task for task in tasks if "block" in task)
        install = next(task for task in build["block"] if "become_user" in task)
        self.assertEqual(install["become_user"], "{{ yay_bin_aur_builder_user }}")
        self.assertEqual(build["when"], "aur_package_query.rc == 1")
        self.assertEqual(build["always"][0]["ansible.builtin.systemd"]["state"], "started")
        self.assertIn("aur_update_timer.stdout", build["always"][0]["when"])
        for role in ("open-webui",):
            tasks = load_yaml(ROLES_DIR / role / "tasks/main.yml")
            includes = [task["ansible.builtin.include_role"] for task in tasks
                        if "ansible.builtin.include_role" in task]
            self.assertEqual(includes, [{"name": "yay-bin", "tasks_from": "install-aur"}])


class HostMaintenanceTests(unittest.TestCase):
    def test_audit_filter_removes_only_missing_paths(self):
        script = ROLES_DIR / "host-maintenance/files/filter-audit-rules.py"
        with tempfile.TemporaryDirectory() as directory:
            existing = Path(directory) / "existing"
            existing.touch()
            rules = Path(directory) / "audit.rules"
            rules.write_text(
                f"-w {existing} -p wa -k existing\n"
                f"-w {directory}/missing -k missing\n"
                "-a always,exit -F dir=/missing -S open -k missing\n"
            )
            result = subprocess.run(
                [sys.executable, script, rules],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout.strip(), "2")
            self.assertEqual(rules.read_text(), f"-w {existing} -p wa -k existing\n")

    def test_host_maintenance_repairs_updates_and_retention(self):
        values = load_yaml(ROLES_DIR / "host-maintenance/defaults/main.yml")
        self.assertEqual(values["host_maintenance_journal_max_use"], "1G")
        self.assertEqual(values["host_maintenance_journal_max_retention"], "7day")
        tasks = load_yaml(ROLES_DIR / "host-maintenance/tasks/main.yml")
        audio = next(task for task in tasks
                     if task.get("community.general.pacman", {}).get("name") ==
                     "audiobookshelf")
        self.assertEqual(audio["community.general.pacman"]["state"], "absent")
        orphan = next(task["ansible.builtin.replace"] for task in tasks
                      if task["name"] == "Pass orphan package names as distinct Pacman arguments")
        self.assertIn("mapfile -t orphans", orphan["replace"])
        self.assertIn('"${orphans[@]}"', orphan["replace"])
        cleanup = next(task for task in tasks
                       if task.get("name") == "Keep the Pacman cache empty after automatic updates")
        self.assertIn("-type f -delete", cleanup["block"][1]["ansible.builtin.copy"]["content"])

    def test_image_and_vm_hub_strict_crypto_contracts(self):
        repo_root = ANSIBLE_DIR.parent
        build_script = (repo_root / "build.sh").read_text()
        self.assertNotIn("genrsa", build_script)
        self.assertNotIn(" 2048", build_script)
        self.assertIn("ec_paramgen_curve:P-256", build_script)

        first_boot_ssh = (repo_root / "first-boot/provision.d/25-hardening-config.sh").read_text()
        self.assertIn("HostKey /etc/ssh/ssh_host_ed25519_key", first_boot_ssh)
        self.assertNotIn("ecdsa-sha2-nistp256", first_boot_ssh)
        self.assertNotIn("aes128-gcm@openssh.com", first_boot_ssh)

        net_tasks = load_yaml(ROLES_DIR / "networking-hardening/tasks/main.yml")
        ssh_server = next(t["ansible.builtin.copy"]["content"] for t in net_tasks
                          if t["name"] == "Enforce post-quantum key exchange and Ed25519-only SSH server policy")
        self.assertIn("HostKey /etc/ssh/ssh_host_ed25519_key", ssh_server)
        self.assertIn("HostKeyAlgorithms ssh-ed25519,ssh-ed25519-cert-v01@openssh.com", ssh_server)
        self.assertNotIn("ecdsa", ssh_server)
        mirror_fact = next(t["ansible.builtin.set_fact"]["arch_mirror_hostnames"] for t in net_tasks
                           if t["name"] == "Build filtered mirror hostname list")
        self.assertIn("selectattr('protocol',       'equalto', 'https')", mirror_fact)
        self.assertNotIn("'http'", mirror_fact)
        kmod_hook = next(t for t in net_tasks
                         if t["name"] == "Preserve running kernel modules across Pacman kernel upgrades")
        self.assertEqual(kmod_hook["community.general.pacman"]["name"], "kernel-modules-hook")

        for role in ("immich", "papra"):
            role_tasks = load_yaml(ROLES_DIR / role / "tasks/main.yml")
            preload = next(t["ansible.builtin.copy"] for t in role_tasks
                           if t["name"] == "Preload Podman bridge kernel modules at boot")
            self.assertEqual(preload["dest"], "/etc/modules-load.d/podman.conf")
            self.assertIn("bridge\n", preload["content"])


if __name__ == "__main__":
    unittest.main()
