#!/usr/bin/env python3
"""Prepare consistent application databases and concrete Restic source lists."""
import argparse
from contextlib import closing
import glob
import json
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import sys
import tempfile
import time


def atomic_write(path, data, gid):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o640)
            os.fchown(stream.fileno(), -1, gid)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def sqlite_backup(source, target, gid, timeout=120):
    deadline = time.monotonic() + timeout

    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError(f"SQLite backup timed out: {source}")

    fd, name = tempfile.mkstemp(dir=target.parent, suffix=".sqlite")
    temporary = Path(name)
    os.close(fd)
    try:
        with closing(sqlite3.connect(Path(source).as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(temporary)) as snapshot:
                original.backup(snapshot, pages=256, progress=progress, sleep=0.1)
                if snapshot.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError(f"SQLite backup validation failed: {source}")
        temporary.chmod(0o640)
        os.chown(temporary, -1, gid)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def postgres_backup(settings, target, gid):
    container = settings["container"]
    result = subprocess.run(
        ["/usr/bin/podman", "inspect", "--format", "{{json .Mounts}}", container],
        capture_output=True, text=True, check=True, timeout=30,
    )
    mounts = json.loads(result.stdout)
    data_dirs = [mount["Source"] for mount in mounts
                 if mount["Destination"] == settings["data_destination"]]
    if len(data_dirs) != 1 or not Path(data_dirs[0]).is_dir():
        raise ValueError(f"Cannot identify the PostgreSQL data directory for {container}")
    fd, name = tempfile.mkstemp(dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            subprocess.run(
                ["/usr/bin/podman", "exec", container, "sh", "-c",
                 'exec pg_dump --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" '
                 '--format=custom --no-owner --no-acl'],
                stdout=stream, stderr=subprocess.PIPE, check=True, timeout=600,
            )
        with temporary.open("rb") as stream:
            if stream.read(5) != b"PGDMP":
                raise ValueError(f"PostgreSQL dump is empty or invalid: {container}")
        temporary.chmod(0o640)
        os.chown(temporary, -1, gid)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return data_dirs


def private_directory(path, gid):
    if path.is_symlink():
        raise ValueError(f"Refusing a symlink staging directory: {path}")
    path.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chmod(path, 0o750)
    os.chown(path, -1, gid)


def literal_pattern(path):
    return "".join("\\" + char if char in "\\*?[]" else char for char in str(path))


def discover_sqlite(root):
    result = []

    def fail(error):
        raise error

    for directory, _, filenames in os.walk(root, onerror=fail):
        for name in sorted(filenames):
            path = Path(directory) / name
            if path.is_symlink() or name.endswith(("-wal", "-shm", "-journal")):
                continue
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                header = stream.read(16)
            if header == b"SQLite format 3\x00":
                result.append(path)
            elif path.suffix in (".db", ".sqlite", ".sqlite3"):
                raise ValueError(f"Unrecognized database; configure its backup explicitly: {path}")
    if not result:
        raise ValueError(f"No SQLite databases found in {root}")
    return result


def prepare(config, job, staging, runtime, gid):
    apps_dir = Path(config["apps_dir"])
    selected = config["jobs"][job]["apps"]
    private_directory(staging, gid)
    private_directory(runtime, gid)
    exclusions = []
    unsafe_files = set()
    unsafe_directories = []
    source_lists = {}
    for app in selected:
        settings = config["apps"][app]
        for mount in settings.get("mounts", []):
            if not os.path.ismount(mount):
                raise ValueError(f"{app}: required mount is unavailable: {mount}")
        for name in settings.get("required", []):
            if not Path(name).exists():
                raise FileNotFoundError(f"{app}: required backup source is missing: {name}")
        for name in settings.get("nonempty", []):
            if not any(Path(name).iterdir()):
                raise ValueError(f"{app}: critical document directory is empty: {name}")

    for app in selected:
        settings = config["apps"][app]
        app_staging = staging / app
        private_directory(app_staging, gid)
        prepared = []
        databases = [Path(name) for name in settings.get("sqlite", [])]
        for root in settings.get("sqlite_roots", []):
            databases.extend(discover_sqlite(root))
        for source in sorted(set(databases)):
            target = app_staging / str(source).lstrip("/")
            private_directory(target.parent, gid)
            sqlite_backup(source, target, gid)
            prepared.append(str(target))
            exclusions.extend(literal_pattern(str(source) + suffix)
                              for suffix in ("", "-wal", "-shm", "-journal"))
            unsafe_files.update(str(source) + suffix for suffix in ("", "-wal", "-shm", "-journal"))
        if settings.get("postgres"):
            target = app_staging / "database.dump"
            data_dirs = postgres_backup(settings["postgres"], target, gid)
            prepared.append(str(target))
            exclusions.extend(literal_pattern(path) for path in data_dirs)
            unsafe_directories.extend(Path(path) for path in data_dirs)
        exclusions.extend((apps_dir / f"{app}.exclude").read_text().splitlines())
        paths = []
        for line in (apps_dir / f"{app}.files").read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            pattern = line.replace("${RESTIC_BACKUP_STAGING}", str(staging))
            matches = prepared if pattern == str(app_staging) else glob.glob(pattern, include_hidden=True)
            if not matches:
                print(f"{app}: optional source absent: {pattern}", flush=True)
            paths.extend(matches)
        source_lists[app] = paths
        print(f"{app}: prepared {len(databases)} SQLite backup(s)", flush=True)
    for app, paths in source_lists.items():
        safe_paths = sorted({path for path in paths if path not in unsafe_files
                             and not any(Path(path).is_relative_to(root) for root in unsafe_directories)})
        if not safe_paths:
            raise ValueError(f"{app}: no backup sources found")
        atomic_write(runtime / f"{app}.files", "\n".join(safe_paths) + "\n", gid)
    exclusions.extend(Path(config["jobs"][job]["exclude_file"]).read_text().splitlines())
    atomic_write(runtime / "exclude", "\n".join(exclusions) + "\n", gid)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config")
    parser.add_argument("job")
    parser.add_argument("staging", type=Path)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("user")
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    prepare(config, args.job, args.staging, args.runtime, pwd.getpwnam(args.user).pw_gid)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"Backup preparation failed: {error}", file=sys.stderr)
        sys.exit(1)
