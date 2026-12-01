import configparser
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

from test_app_roles import ROLES_DIR, defaults, load_yaml, render, unit


def helper():
    path = ROLES_DIR / "rclone-garage/files/provision.py"
    spec = importlib.util.spec_from_file_location("rclone_garage_provision", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GarageRcloneTests(unittest.TestCase):
    def test_restic_garage_job_uses_direct_s3_and_local_source_filter(self):
        environment = render("restic", "garage.env.j2",
                             restic_garage_key={"key_id": "test-key", "secret": "test-secret"})
        self.assertIn("RESTIC_REPOSITORY=s3:http://127.0.0.1:3900/rclone-garage-backup/restic", environment)
        self.assertIn("RESTIC_PASSWORD_FILE=/etc/restic/garage-password", environment)
        self.assertIn("AWS_ACCESS_KEY_ID=test-key", environment)
        service = unit(render("restic", "restic-garage.service.j2"))
        self.assertIn("restic-garage-sources /etc/restic/root.files", service["Service"]["ExecStartPre"])
        self.assertIn("/etc/restic/garage.exclude", service["Service"]["ExecStartPre"])
        self.assertIn("--files-from-verbatim /run/restic-garage/sources", service["Service"]["ExecStart"])
        self.assertIn("--exclude-file /etc/restic/garage.exclude", service["Service"]["ExecStart"])
        self.assertNotIn("/etc/restic/root.exclude", service["Service"]["ExecStart"])
        self.assertNotIn("/mnt/garage-backup", service["Service"]["ExecStart"])
        self.assertEqual(service["Service"]["EnvironmentFile"], "/etc/restic/garage.env")

    def test_existing_repository_requires_its_password(self):
        tasks = load_yaml(ROLES_DIR / "restic/tasks/garage.yml")
        selected = [task for task in tasks if task["name"] in (
            "Determine whether the repository config object exists",
            "Refuse to replace a missing password for an existing repository",
        )]
        with tempfile.TemporaryDirectory() as directory:
            playbook = Path(directory) / "guard.yml"
            for rc, stdout, password_exists, success in (
                (0, '{"IsDir": true}', False, True),
                (3, "", False, True),
                (0, '{"IsDir": false}', False, False),
                (0, '{"IsDir": false}', True, True),
            ):
                with self.subTest(rc=rc, stdout=stdout, password_exists=password_exists):
                    playbook.write_text(yaml.safe_dump([{
                        "hosts": "localhost", "connection": "local", "gather_facts": False,
                        "vars": {
                            "restic_garage_repository_stat": {"rc": rc, "stdout": stdout},
                            "restic_garage_password_stat": {"stat": {"exists": password_exists}},
                        },
                        "tasks": selected,
                    }]))
                    result = subprocess.run(
                        ["ansible-playbook", "-i", "localhost,", str(playbook)],
                        text=True, capture_output=True,
                    )
                    self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)

    def test_existing_garage_exclusions_are_preserved(self):
        tasks = load_yaml(ROLES_DIR / "restic/tasks/garage.yml")
        selected = [task for task in tasks if task["name"] in (
            "Seed the Garage exclusion list",
            "Preserve shared application exclusions in the Garage backup",
        )]
        self.assertEqual(len(selected), 2)
        selected[0]["ansible.builtin.template"]["src"] = str(
            ROLES_DIR / "restic/templates/garage.exclude.j2")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exclude_file = root / "garage.exclude"
            exclude_file.write_text("/custom/excluded\n")
            playbook = root / "guard.yml"
            playbook.write_text(yaml.safe_dump([{
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "vars": {
                    "restic_config_dir": str(root), "restic_user": str(os.getuid()),
                    "restic_group": str(os.getgid()),
                    "restic_application_backups": False,
                },
                "tasks": selected,
            }]))
            command = ["ansible-playbook", "-i", "localhost,", str(playbook)]
            subprocess.run(command, capture_output=True, text=True, check=True)
            lines = exclude_file.read_text().splitlines()
            self.assertIn("/custom/excluded", lines)
            self.assertIn("/etc/open-webui", lines)
            self.assertIn("/var/lib/jellyfin", lines)
            self.assertNotIn("/mnt/onedrive", lines)
            second = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertIn("changed=0", second.stdout)

    def test_garage_sources_exclude_explicit_cloud_paths_and_globs(self):
        path = ROLES_DIR / "restic/files/garage-sources.py"
        spec = importlib.util.spec_from_file_location("garage_sources", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "local"
            cloud = root / "cloud"
            local.mkdir()
            cloud.mkdir()
            (local / "app.db").touch()
            (local / ".hidden.db").touch()
            (cloud / "document.pdf").touch()
            (root / "cloud-link").symlink_to(cloud, target_is_directory=True)
            source_list = root / "sources"
            exclusions = root / "exclusions"
            exclusions.write_text(f"{cloud}\n{cloud}/**\n")
            source_list.write_text(f"# comment\n{local}\n{cloud}/document.pdf\n"
                                   f"{root}/cloud-link/document.pdf\n{local}/*.db\n")
            self.assertCountEqual(module.sources(source_list, exclusions),
                                  [str(local), str(local / "app.db"), str(local / ".hidden.db")])
            source_list.write_text(f"{cloud}\n{cloud}/document.pdf\n")
            with self.assertRaisesRegex(ValueError, "No backup sources"):
                module.sources(source_list, exclusions)
            exclusions.write_text("")
            self.assertEqual(module.sources(source_list, exclusions),
                             [str(cloud), str(cloud / "document.pdf")])

    def test_provision_is_idempotent_and_limits_keys(self):
        module = helper()
        mounts = defaults("rclone-garage")["rclone_garage_mounts"]
        buckets = {}
        keys = {}

        def api(cli, operation, payload=None):
            if operation == "ListBuckets":
                return list(buckets.values())
            if operation == "ListKeys":
                return [{"id": key["accessKeyId"], "name": key["name"]} for key in keys.values()]
            if operation == "CreateBucket":
                bucket_id = str(len(buckets) + 1)
                bucket = {"id": bucket_id, "globalAliases": [payload["globalAlias"]],
                          "websiteAccess": False}
                buckets[bucket_id] = bucket
                return bucket
            if operation == "GetBucketInfo":
                return buckets[payload["id"]]
            if operation == "CreateKey":
                key_id = "key" + str(len(keys) + 1)
                key = {"accessKeyId": key_id, "secretAccessKey": "secret-" + key_id,
                       "name": payload["name"], "expired": False, "permissions": {}, "buckets": []}
                keys[key_id] = key
                return key
            if operation == "GetKeyInfo":
                return keys[payload["id"]]
            if operation == "AllowBucketKey":
                keys[payload["accessKeyId"]]["buckets"].append(
                    {"id": payload["bucketId"], "permissions": payload["permissions"]})
                return {}
            raise AssertionError(operation)

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(module, "api", side_effect=api), \
                    mock.patch.object(module, "obscure", side_effect=["crypt-secret", "crypt-salt"]):
                self.assertTrue(module.reconcile(["garage"], "rclone", directory, mounts))
                self.assertFalse(module.reconcile(["garage"], "rclone", directory, mounts))
                config = configparser.ConfigParser(interpolation=None)
                config.read(Path(directory) / "rclone.conf")
                self.assertEqual(config["garage"]["type"], "crypt")
                self.assertEqual(config["garage"]["remote"], "garage-s3:rclone-garage")
                self.assertEqual(config["garage-backup"]["type"], "alias")
                self.assertEqual(config["garage-backup"]["remote"], "garage-backup-s3:rclone-garage-backup")
                self.assertEqual(os.stat(Path(directory) / "state.json").st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(Path(directory) / "rclone.conf").st_mode & 0o777, 0o600)
                keys["key1"]["buckets"].append({"id": "other", "permissions": {"read": True}})
                with self.assertRaisesRegex(ValueError, "another bucket"):
                    module.reconcile(["garage"], "rclone", directory, mounts)

    def test_refuses_to_adopt_existing_bucket_without_state(self):
        module = helper()
        mounts = defaults("rclone-garage")["rclone_garage_mounts"]

        def api(cli, operation, payload=None):
            if operation == "ListBuckets":
                return [{"globalAliases": ["rclone-garage"]}]
            if operation == "ListKeys":
                return []
            raise AssertionError(operation)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(module, "api", side_effect=api):
            with self.assertRaisesRegex(ValueError, "existing Garage bucket"):
                module.reconcile(["garage"], "rclone", directory, mounts)
            self.assertFalse((Path(directory) / "state.json").exists())

    def test_gui_is_private_and_uses_existing_mounts(self):
        config = configparser.ConfigParser()
        config.read_string(render("rclone-garage", "gui.conf.j2"))
        self.assertEqual(config.sections(), ["onedrive", "onedrive-backup", "media", "garage", "garage-backup"])
        self.assertEqual(config["onedrive"]["remote"], "/mnt/onedrive")
        self.assertEqual(config["onedrive-backup"]["remote"], "/mnt/onedrive/Restic")
        service = unit(render("rclone-garage", "gui.service.j2"))
        self.assertEqual(service["Service"]["User"], "rclone-gui")
        self.assertIn("127.0.0.1:5580", service["Service"]["ExecStart"])
        self.assertIn("127.0.0.1:5581", service["Service"]["ExecStart"])
        self.assertIn("/mnt/media", service["Service"]["ReadWritePaths"])
        self.assertIn("/mnt/onedrive", service["Service"]["ReadWritePaths"])
        self.assertIn("--write-dir /mnt/media", service["Service"]["ExecStart"])
        self.assertIn("--write-dir /mnt/onedrive", service["Service"]["ExecStart"])
        self.assertIn("rclone-media.service", service["Unit"]["BindsTo"])
        self.assertIn("rclone-onedrive.service", service["Unit"]["BindsTo"])
        self.assertIn("rclone-garage-backup.service", service["Unit"]["BindsTo"])
        self.assertNotIn("/mnt/garage-backup", service["Service"]["ReadWritePaths"])
        self.assertIn("/mnt/garage-backup", service["Service"]["ReadOnlyPaths"])
        self.assertIn("/mnt/onedrive/Restic", service["Service"]["ReadOnlyPaths"])
        self.assertIn("--read-dir /mnt/onedrive/Restic", service["Service"]["ExecStart"])
        self.assertIn("--read-dir /mnt/garage-backup", service["Service"]["ExecStart"])
        self.assertNotIn("--write-dir /mnt/garage-backup", service["Service"]["ExecStart"])
        self.assertIn("rclone-gui-sandbox", service["Service"]["ExecStart"])
        self.assertEqual(service["Service"]["SupplementaryGroups"], "rclone-media")
        for item, gid, expected_wants in (
            ("onedrive", 954, "Wants=rclone-gui.service\n"),
            ("media", 953, "Wants=rclone-gui.service jellyfin.service\n"),
        ):
            dropin = render("rclone-garage", "existing-mount.conf.j2",
                            item=item, rclone_garage_gui_uid=955,
                            rclone_garage_gui_gid=954,
                            rclone_garage_media_services=["jellyfin.service"],
                            ansible_facts={"getent_group": {"rclone-media": ["x", "953", ""]}})
            self.assertIn(expected_wants, dropin)
            self.assertIn("Environment=RCLONE_UID=955", dropin)
            self.assertIn(f"Environment=RCLONE_GID={gid}", dropin)
            self.assertIn("Environment=RCLONE_UMASK=007", dropin)
            self.assertIn("Environment=RCLONE_DEFAULT_PERMISSIONS=true", dropin)
        mount = render("rclone-garage", "mount.service.j2",
                       item=defaults("rclone-garage")["rclone_garage_mounts"][0],
                       rclone_garage_gui_uid=955, rclone_garage_gui_gid=954)
        self.assertIn("Wants=rclone-gui.service\n", mount)
        self.assertIn("--default-permissions", mount)
        self.assertIn("--uid=955", mount)
        self.assertIn("--file-perms=0660", mount)
        self.assertIn("--dir-perms=0770", mount)
        self.assertNotIn("--read-only", mount)
        backup_mount = render("rclone-garage", "mount.service.j2",
                              item=defaults("rclone-garage")["rclone_garage_mounts"][1],
                              rclone_garage_gui_uid=955, rclone_garage_gui_gid=954)
        self.assertIn("--read-only", backup_mount)
        caddy = render("rclone-garage", "gui.caddy.j2",
                       rclone_garage_bind_address="100.64.0.10")
        self.assertIn("bind 100.64.0.10", caddy)
        self.assertIn("tls internal", caddy)
        self.assertIn("reverse_proxy 127.0.0.1:5581", caddy)


if __name__ == "__main__":
    unittest.main()
