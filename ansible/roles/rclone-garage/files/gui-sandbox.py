#!/usr/bin/env python3
"""Restrict the rclone GUI to its configured mountpoints using Landlock."""
import argparse
import ctypes
import os
import platform
import sys


EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
READ_FILE = 1 << 2
READ_DIR = 1 << 3
REMOVE_DIR = 1 << 4
REMOVE_FILE = 1 << 5
MAKE_DIR = 1 << 7
MAKE_REG = 1 << 8
MAKE_SYM = 1 << 12
REFER = 1 << 13
TRUNCATE = 1 << 14
READ = READ_FILE | READ_DIR
WRITE = WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_DIR | MAKE_REG | MAKE_SYM | REFER | TRUNCATE


class PathBeneath(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def call(libc, number, *args):
    result = libc.syscall(number, *args)
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def restrict(read_dirs, write_dirs, read_files, exec_files):
    if platform.machine() not in ("x86_64", "aarch64"):
        raise RuntimeError("Unsupported architecture for Landlock")
    libc = ctypes.CDLL(None, use_errno=True)
    abi = call(libc, 444, None, 0, 1)
    if abi < 3:
        raise RuntimeError("Landlock ABI 3 or newer is required")
    handled = ctypes.c_uint64((1 << 15) - 1)
    ruleset = call(libc, 444, ctypes.byref(handled), ctypes.sizeof(handled), 0)
    try:
        rules = ([(path, READ) for path in read_dirs]
                 + [(path, READ | WRITE) for path in write_dirs]
                 + [(path, READ_FILE) for path in read_files]
                 + [(path, READ_FILE | EXECUTE) for path in exec_files])
        for path, permissions in rules:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathBeneath(permissions, fd)
                call(libc, 445, ruleset, 1, ctypes.byref(rule), 0)
            finally:
                os.close(fd)
        if libc.prctl(38, 1, 0, 0, 0) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        call(libc, 446, ruleset, 0)
    finally:
        os.close(ruleset)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--read-dir", action="append", default=[])
    parser.add_argument("--write-dir", action="append", default=[])
    parser.add_argument("--read-file", action="append", default=[])
    parser.add_argument("--exec-file", action="append", default=[])
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command or args.command[0] != "--" or len(args.command) < 2:
        parser.error("Expected -- followed by a command")
    restrict(args.read_dir, args.write_dir, args.read_file, args.exec_file)
    os.execv(args.command[1], args.command[1:])


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        print(f"Rclone GUI sandbox failed: {error}", file=sys.stderr)
        sys.exit(1)
