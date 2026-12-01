#!/usr/bin/env python3
"""Initialize a Garage layout without overwriting existing or staged changes."""
import argparse
import fcntl
import json
import subprocess
import sys
import time


def api(cli, operation, payload=None):
    command = cli + ["json-api", operation]
    if payload is not None:
        command.append(json.dumps(payload, separators=(",", ":")))
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def normalize(roles):
    return sorted(
        (role["id"], role["zone"], role.get("capacity"), tuple(sorted(role["tags"])))
        for role in roles
    )


def reconcile(cli, desired, timeout):
    expected_ids = {role["id"] for role in desired}
    if len(expected_ids) != len(desired):
        raise ValueError("Garage node IDs must be unique")

    deadline = time.monotonic() + timeout
    while True:
        status = api(cli, "GetClusterStatus")
        connected = {node["id"] for node in status["nodes"] if node["isUp"]}
        if expected_ids <= connected:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Not all Garage nodes are connected; check NetBird TCP 3901 policy")
        time.sleep(2)

    layout = api(cli, "GetClusterLayout")
    expected = normalize(desired)
    staged = layout["stagedRoleChanges"]
    if layout.get("stagedParameters") is not None:
        raise RuntimeError("Garage has staged layout parameters; resolve them manually")
    if layout["version"] != 0:
        if staged or normalize(layout["roles"]) != expected:
            raise RuntimeError("Existing Garage layout differs or has staged changes; review it manually")
        return False
    if layout["roles"]:
        raise RuntimeError("Uninitialized Garage layout unexpectedly contains roles")
    if staged:
        try:
            matches = normalize(staged) == expected
        except KeyError:
            matches = False
        if not matches:
            raise RuntimeError("Garage has different staged role changes; review them manually")
    else:
        layout = api(cli, "UpdateClusterLayout", {"roles": desired})
        if normalize(layout["stagedRoleChanges"]) != expected:
            raise RuntimeError("Garage staged unexpected layout changes")
    result = api(cli, "ApplyClusterLayout", {"version": 1})
    if normalize(result["layout"]["roles"]) != expected:
        raise RuntimeError("Applied Garage layout does not match the requested nodes")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--layout", required=True)
    parser.add_argument("--lock", default="/run/lock/garage-layout.lock")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--binary", default="/usr/bin/garage")
    args = parser.parse_args()
    with open(args.layout, encoding="utf-8") as stream:
        desired = json.load(stream)
    with open(args.lock, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        changed = reconcile([args.binary, "-c", args.config], desired, args.timeout)
    print(json.dumps({"changed": changed}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Garage layout reconciliation failed: {error}", file=sys.stderr)
        sys.exit(1)
