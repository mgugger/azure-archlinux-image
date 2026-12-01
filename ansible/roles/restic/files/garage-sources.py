#!/usr/bin/env python3
"""Filter explicitly listed sources using literal Garage exclusion paths."""
import argparse
import glob
import os
from pathlib import Path


def sources(path, exclude_file):
    excluded = [
        os.path.realpath(item)
        for line in Path(exclude_file).read_text().splitlines()
        if (item := line.strip()).startswith("/") and not glob.has_magic(item) and "$" not in item
    ]
    result = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pattern = os.path.expandvars(line)
        matches = glob.glob(pattern, include_hidden=True) if glob.has_magic(pattern) else [pattern]
        if not matches:
            matches = [pattern]
        for item in matches:
            resolved = os.path.realpath(item)
            if not any(os.path.commonpath((resolved, mount)) == mount for mount in excluded):
                result.append(item)
    if not result:
        raise ValueError("No backup sources remain after applying Garage exclusions")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source_list")
    parser.add_argument("output")
    parser.add_argument("exclude_file")
    args = parser.parse_args()
    Path(args.output).write_text("\n".join(sources(args.source_list, args.exclude_file)) + "\n")


if __name__ == "__main__":
    main()
