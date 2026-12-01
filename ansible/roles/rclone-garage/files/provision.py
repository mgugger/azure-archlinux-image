#!/usr/bin/env python3
"""Provision dedicated Garage buckets and persist rclone crypt credentials."""
import argparse
import configparser
import fcntl
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile


def api(cli, operation, payload=None):
    command = cli + ["json-api", operation]
    data = None
    if payload is not None:
        command.append("-")
        data = json.dumps(payload)
    result = subprocess.run(command, input=data, capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def write_private(path, content):
    path = Path(path)
    if path.exists() and path.read_text() == content:
        os.chmod(path, 0o600)
        return False
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = stream.name
        os.fchmod(stream.fileno(), 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return True


def obscure(binary):
    password = secrets.token_urlsafe(48)
    result = subprocess.run([binary, "obscure", "-"], input=password + "\n",
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


def reconcile(cli, rclone, directory, mounts):
    directory = Path(directory)
    state_path = directory / "state.json"
    config_path = directory / "rclone.conf"
    expected = {mount["name"]: {"bucket": mount["bucket"], "encrypted": mount["encrypted"]}
                for mount in mounts}
    if len(expected) != len(mounts):
        raise ValueError("Duplicate mount names")
    buckets = api(cli, "ListBuckets", {"limit": 1000000})
    keys = api(cli, "ListKeys", {"limit": 1000000})

    def save():
        return write_private(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")

    if state_path.exists():
        state = json.loads(state_path.read_text())
        if {name: {"bucket": entry["bucket"], "encrypted": entry["encrypted"]}
                for name, entry in state.items()} != expected:
            raise ValueError("Stored Garage mount configuration differs; restore or migrate it manually")
    else:
        for mount in mounts:
            if any(mount["bucket"] in bucket["globalAliases"] for bucket in buckets):
                raise ValueError("Refusing to adopt an existing Garage bucket without its saved state")
            if any(key["name"] == "rclone-" + mount["name"] for key in keys):
                raise ValueError("Refusing to adopt an existing Garage key without its saved state")
        state = {
            mount["name"]: {
                **expected[mount["name"]], "bucket_id": None, "key_id": None, "secret": None,
                "password": obscure(rclone) if mount["encrypted"] else None,
                "password2": obscure(rclone) if mount["encrypted"] else None,
            }
            for mount in mounts
        }
        save()

    changed = False
    for mount in mounts:
        name = mount["name"]
        entry = state[name]
        bucket_matches = [bucket for bucket in buckets if entry["bucket"] in bucket["globalAliases"]]
        if entry["bucket_id"] is None:
            if bucket_matches:
                raise ValueError("Untracked Garage bucket exists; resolve the interrupted provisioning manually")
            bucket = api(cli, "CreateBucket", {"globalAlias": entry["bucket"]})
            entry["bucket_id"] = bucket["id"]
            save()
            changed = True
        else:
            if len(bucket_matches) != 1 or bucket_matches[0]["id"] != entry["bucket_id"]:
                raise ValueError("Garage bucket identity changed or is missing")
            bucket = api(cli, "GetBucketInfo", {"id": entry["bucket_id"]})
        if bucket["websiteAccess"]:
            raise ValueError("Garage bucket unexpectedly permits website access")

        key_name = "rclone-" + name
        if entry["key_id"] is None:
            if any(key["name"] == key_name for key in keys):
                raise ValueError("Untracked Garage key exists; resolve the interrupted provisioning manually")
            key = api(cli, "CreateKey", {"name": key_name})
            entry["key_id"] = key["accessKeyId"]
            entry["secret"] = key["secretAccessKey"]
            if not entry["secret"]:
                raise ValueError("Garage did not return the new S3 secret")
            save()
            changed = True
        else:
            key = api(cli, "GetKeyInfo", {"id": entry["key_id"], "showSecretKey": True})
            if (key["name"] != key_name or key["expired"]
                    or key.get("secretAccessKey") != entry["secret"]):
                raise ValueError("Garage key identity, expiration or secret changed")
        if key["permissions"].get("createBucket"):
            raise ValueError("Garage key unexpectedly has bucket creation permission")
        if any(item["id"] != entry["bucket_id"] for item in key["buckets"]):
            raise ValueError("Garage key unexpectedly has access to another bucket")
        permissions = next((item["permissions"] for item in key["buckets"]
                            if item["id"] == entry["bucket_id"]), {})
        if permissions.get("owner"):
            raise ValueError("Garage key unexpectedly has bucket owner permission")
        if not permissions.get("read") or not permissions.get("write"):
            api(cli, "AllowBucketKey", {
                "bucketId": entry["bucket_id"], "accessKeyId": entry["key_id"],
                "permissions": {"read": True, "write": True},
            })
            changed = True

    config = configparser.ConfigParser(interpolation=None)
    for mount in mounts:
        name = mount["name"]
        entry = state[name]
        raw_name = name + "-s3"
        config[raw_name] = {
            "type": "s3", "provider": "Other", "env_auth": "false",
            "access_key_id": entry["key_id"], "secret_access_key": entry["secret"],
            "endpoint": "http://127.0.0.1:3900", "region": "garage",
            "force_path_style": "true", "no_check_bucket": "true",
        }
        if entry["encrypted"]:
            config[name] = {
                "type": "crypt", "remote": raw_name + ":" + entry["bucket"],
                "filename_encryption": "standard", "directory_name_encryption": "true",
                "password": entry["password"], "password2": entry["password2"],
            }
        else:
            config[name] = {"type": "alias", "remote": raw_name + ":" + entry["bucket"]}
    output = io.StringIO()
    config.write(output)
    return write_private(config_path, output.getvalue()) or changed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--mounts", required=True)
    parser.add_argument("--garage-config", default="/etc/garage/garage.toml")
    parser.add_argument("--garage", default="/usr/bin/garage")
    parser.add_argument("--rclone", default="/usr/bin/rclone")
    args = parser.parse_args()
    with open(Path(args.directory) / "provision.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        changed = reconcile([args.garage, "-c", args.garage_config], args.rclone,
                            args.directory, json.loads(args.mounts))
    print(json.dumps({"changed": changed}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print(f"Garage rclone provisioning failed: {error}", file=sys.stderr)
        sys.exit(1)
