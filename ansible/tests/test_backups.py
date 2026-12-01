"""Application routing, consistent database copies, and fail-closed preparation."""
from contextlib import closing
import copy
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock
import uuid

import yaml

from test_app_roles import ANSIBLE_DIR, ROLES_DIR, load_yaml


SPEC = importlib.util.spec_from_file_location("prepare_apps", ROLES_DIR / "restic/files/prepare-apps.py")
prepare_apps = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prepare_apps)


class ApplicationBackupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.apps_dir = self.root / "apps"
        self.apps_dir.mkdir()
        self.staging = self.root / "staging"
        self.runtime = self.root / "runtime"
        self.extra_exclude = self.root / "job.exclude"
        self.extra_exclude.write_text("*.cache\n")

    def config(self, settings, paths):
        (self.apps_dir / "app.files").write_text("# Application sources\n" + "\n".join(paths) + "\n")
        (self.apps_dir / "app.exclude").write_text("*.log\n")
        return {
            "apps_dir": str(self.apps_dir),
            "apps": {"app": settings, "reference": {"paths": ["/missing/disabled"]}},
            "jobs": {"garage": {"apps": ["app"], "exclude_file": str(self.extra_exclude)}},
        }

    def prepare(self, config):
        prepare_apps.prepare(config, "garage", self.staging, self.runtime, os.getgid())

    def test_sqlite_wal_is_backed_up_and_raw_database_is_excluded(self):
        database = self.root / "live.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE documents (name TEXT)")
            connection.execute("INSERT INTO documents VALUES ('critical document')")
            connection.commit()
            config = self.config(
                {"required": [str(database)], "sqlite": [str(database)]},
                [str(self.root / "live.*"), "${RESTIC_BACKUP_STAGING}/app"],
            )
            self.prepare(config)
            snapshot = self.staging / "app" / str(database).lstrip("/")
            with closing(sqlite3.connect(snapshot)) as restored:
                self.assertEqual(restored.execute("SELECT name FROM documents").fetchone(),
                                 ("critical document",))
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o640)
            exclusions = (self.runtime / "exclude").read_text().splitlines()
            for suffix in ("", "-wal", "-shm", "-journal"):
                self.assertIn(str(database) + suffix, exclusions)
            self.assertIn("*.cache", exclusions)
            self.assertIn("*.log", exclusions)
            self.assertIn(str(snapshot), (self.runtime / "app.files").read_text())
            self.assertNotIn(str(database), (self.runtime / "app.files").read_text().splitlines())

    def test_missing_critical_sources_mounts_and_empty_documents_fail(self):
        missing = str(self.root / "missing")
        config = self.config({"required": [missing]}, [missing])
        with self.assertRaises(FileNotFoundError):
            self.prepare(config)
        config["apps"]["app"] = {"mounts": [str(self.root)]}
        with mock.patch.object(prepare_apps.os.path, "ismount", return_value=False):
            with self.assertRaisesRegex(ValueError, "required mount"):
                self.prepare(config)
        empty = self.root / "empty-documents"
        empty.mkdir()
        config["apps"]["app"] = {"nonempty": [str(empty)]}
        with self.assertRaisesRegex(ValueError, "document directory is empty"):
            self.prepare(config)
        self.assertFalse((self.runtime / "exclude").exists())

    def test_failed_sqlite_copy_cannot_replace_previous_good_dump(self):
        corrupt = self.root / "corrupt.sqlite"
        corrupt.write_bytes(b"not a database")
        target = self.root / "previous.sqlite"
        target.write_bytes(b"previous-good-copy")
        with self.assertRaises(sqlite3.DatabaseError):
            prepare_apps.sqlite_backup(corrupt, target, os.getgid())
        self.assertEqual(target.read_bytes(), b"previous-good-copy")
        self.assertEqual(sorted(path.name for path in self.root.glob("*.sqlite")),
                         ["corrupt.sqlite", "previous.sqlite"])

    def test_sqlite_discovery_covers_nested_stores_and_rejects_unknown_database_formats(self):
        stores = self.root / "stores"
        (stores / "nested").mkdir(parents=True)
        databases = [stores / "store.db", stores / "nested/events.sqlite"]
        for database in databases:
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("CREATE TABLE test (value TEXT)")
        self.assertCountEqual(prepare_apps.discover_sqlite(stores), databases)
        (stores / "unsupported.db").write_bytes(b"another database format")
        with self.assertRaisesRegex(ValueError, "Unrecognized database"):
            prepare_apps.discover_sqlite(stores)

    def test_failed_postgres_dump_stops_preparation_without_reusing_old_dump(self):
        live = self.root / "postgres"
        live.mkdir()
        config = self.config(
            {"postgres": {"container": "test-db", "data_destination": "/pgdata"}},
            ["${RESTIC_BACKUP_STAGING}/app"],
        )
        mounted = subprocess.CompletedProcess([], 0, json.dumps([
            {"Source": str(live), "Destination": "/pgdata"},
        ]))
        with mock.patch.object(prepare_apps.subprocess, "run", side_effect=[
            mounted, subprocess.CalledProcessError(1, ["pg_dump"]),
        ]):
            with self.assertRaises(subprocess.CalledProcessError):
                self.prepare(config)
        self.assertFalse((self.runtime / "exclude").exists())
        self.assertFalse((self.staging / "app/database.dump").exists())

    def test_ansible_generates_manifests_routing_and_units_idempotently(self):
        values = load_yaml(ROLES_DIR / "restic/defaults/main.yml")
        host = load_yaml(ANSIBLE_DIR / "inventory/nodes.yml")["all"]["children"]["main_app_servers"]["hosts"]["vm-hub"]
        values.update(host)
        values.update({
            "restic_config_dir": str(self.root / "config"),
            "restic_backup_staging_dir": str(self.staging),
            "restic_user": str(os.getuid()), "restic_group": str(os.getgid()),
            "private_deployment": {
                "hub_ip": "100.64.0.10",
                "ssh_user": "example",
                "restic_backup_jobs": {
                    "garage": {"apps": ["system", "papra-documents", "immich"], "keep": {"daily": 7}},
                    "onedrive": {"apps": ["system", "papra-documents", "immich"], "keep": {"daily": 30, "yearly": 3}},
                },
            },
        })
        tasks = copy.deepcopy(load_yaml(ROLES_DIR / "restic/tasks/apps.yml"))
        for task in tasks:
            for module in ("ansible.builtin.file", "ansible.builtin.template", "ansible.builtin.copy"):
                if module not in task:
                    continue
                args = task[module]
                if args.get("owner") == "root":
                    args["owner"] = str(os.getuid())
                if args.get("group") == "root":
                    args["group"] = str(os.getgid())
                for key in ("path", "dest"):
                    if key in args:
                        args[key] = args[key].replace("/etc/systemd/system", str(self.root / "units"))
                        args[key] = args[key].replace("/usr/local/lib", str(self.root / "bin"))
                if "src" in args:
                    kind = "templates" if module == "ansible.builtin.template" else "files"
                    args["src"] = str(ROLES_DIR / "restic" / kind / args["src"])
        (self.root / "bin").mkdir()
        playbook = self.root / "play.yml"
        playbook.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "vars": values, "tasks": tasks,
            "handlers": [{"name": "Reload systemd daemon", "ansible.builtin.debug": {"msg": "reload"}}],
        }]))
        command = ["ansible-playbook", "-i", "localhost,", str(playbook)]
        first = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        config_dir = self.root / "config"
        config = json.loads((config_dir / "app-jobs.json").read_text())
        for job in ("garage", "onedrive"):
            self.assertIn("papra-documents", config["jobs"][job]["apps"])
            self.assertNotIn("bifrost", config["jobs"][job]["apps"])
            self.assertNotIn("open-webui", config["jobs"][job]["apps"])
        self.assertIn("reference only", (config_dir / "apps/bifrost.files").read_text())
        self.assertIn("reference only", (config_dir / "apps/open-webui.files").read_text())
        self.assertIn("/var/lib/papra-db/papra.sqlite", config["apps"]["papra"]["sqlite"])
        documents = config["apps"]["papra-documents"]
        self.assertEqual(documents["required"], ["/mnt/media/Documents"])
        self.assertEqual(documents["mounts"], ["/mnt/media"])
        self.assertEqual(documents["nonempty"], ["/mnt/media/Documents"])
        manifest = (config_dir / "apps/papra-documents.files").read_text()
        self.assertIn("/mnt/media/Documents", manifest)
        self.assertNotIn("/mnt/onedrive/Papra_Docs", manifest)
        for name in ("restic@root", "restic-no-proxy@root", "restic-garage"):
            unit = (self.root / "units" / (name + ".service.d/30-app-backup.conf")).read_text()
            self.assertIn("Requires=rclone-media.service\n", unit)
            self.assertIn("After=rclone-media.service\n", unit)
            self.assertIn("RequiresMountsFor=/mnt/media\n", unit)
            self.assertIn("Requires=immich-compose.service\n", unit)
            self.assertIn("After=immich-compose.service\n", unit)
            self.assertNotIn("rclone-onedrive.service", unit)
            self.assertIn("/papra-documents.files", unit)
            self.assertNotIn("/bifrost.files", unit)
            self.assertNotIn("/root.files", unit)
            self.assertNotIn("/root.exclude", unit)
            self.assertIn("ExecStartPre=+/usr/bin/python3", unit)
        no_immich = copy.deepcopy(values)
        no_immich["restic_backup_jobs"] = no_immich["private_deployment"]["restic_backup_jobs"]
        no_immich["restic_backup_jobs"]["garage"]["apps"].remove("immich")
        from jinja2 import Environment, StrictUndefined
        environment = Environment(undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True)
        template = (ROLES_DIR / "restic/templates/app-backup.conf.j2").read_text()
        rendered = environment.from_string(template).render(
            no_immich, item={"job": "garage"})
        self.assertNotIn("immich-compose.service", rendered)
        retention = (self.root / "units/restic-forget-and-prune@root.service.d/30-app-retention.conf").read_text()
        self.assertIn("--keep-daily 30", retention)
        self.assertIn("--keep-yearly 3", retention)
        second = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("changed=0", second.stdout)

    @unittest.skipUnless(os.environ.get("BACKUP_INTEGRATION_POSTGRES"), "Set BACKUP_INTEGRATION_POSTGRES=1 for Podman restore test")
    def test_postgres_dump_restores_with_real_postgres(self):
        name = "copilot-backup-test-" + uuid.uuid4().hex[:12]
        volume = name + "-data"

        def run(*args, **kwargs):
            return subprocess.run(list(args), capture_output=True, text=True, check=True, **kwargs)

        run("podman", "volume", "create", volume)
        self.addCleanup(subprocess.run, ["podman", "volume", "rm", volume], capture_output=True)
        run("podman", "run", "-d", "--pull=never", "--name", name,
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_USER=backup_test",
            "-e", "POSTGRES_DB=app", "-v", volume + ":/var/lib/postgresql/data",
            "docker.io/library/postgres:16-alpine")
        self.addCleanup(subprocess.run, ["podman", "rm", "-f", name], capture_output=True)
        import time
        for _ in range(60):
            result = subprocess.run(["podman", "exec", name, "pg_isready", "-U", "backup_test"],
                                    capture_output=True)
            if result.returncode == 0:
                break
            time.sleep(0.5)
        else:
            self.fail("PostgreSQL test server did not become ready")
        run("podman", "exec", name, "psql", "-U", "backup_test", "-d", "app", "-c",
            "CREATE TABLE critical_data (value text); INSERT INTO critical_data VALUES ('restore me');")
        target = self.root / "database.dump"
        data_dirs = prepare_apps.postgres_backup(
            {"container": name, "data_destination": "/var/lib/postgresql/data"}, target, os.getgid())
        self.assertEqual(len(data_dirs), 1)
        run("podman", "exec", name, "createdb", "-U", "backup_test", "restored")
        with target.open("rb") as stream:
            subprocess.run(["podman", "exec", "-i", name, "pg_restore", "-U", "backup_test",
                            "-d", "restored", "--exit-on-error"],
                           stdin=stream, capture_output=True, check=True)
        restored = run("podman", "exec", name, "psql", "-U", "backup_test", "-d", "restored",
                       "-Atc", "SELECT value FROM critical_data").stdout.strip()
        self.assertEqual(restored, "restore me")


if __name__ == "__main__":
    unittest.main()
