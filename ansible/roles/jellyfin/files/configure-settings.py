#!/usr/bin/env python3
"""Update supported Jellyfin XML settings without replacing unrelated settings.

--check is read-only. Callers must stop Jellyfin before applying changes, because
Jellyfin keeps these settings in memory and can otherwise overwrite the files.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import xml.etree.ElementTree as ET

IMAGE_TYPES = (
    'Primary', 'Art', 'Backdrop', 'Banner', 'Logo', 'Thumb', 'Disc',
    'Box', 'Screenshot', 'Menu', 'Chapter', 'BoxRear', 'Profile',
)


def set_value(parent, name, value):
    node = parent.find(name)
    if node is None:
        node = ET.SubElement(parent, name)
    node.text = str(value)


def disable_images(root):
    set_value(root, 'EnablePhotos', 'false')
    for options in root.findall('./TypeOptions/TypeOptions'):
        for name in ('ImageFetchers', 'ImageFetcherOrder'):
            node = options.find(name)
            if node is None:
                node = ET.SubElement(options, name)
            node.clear()
        images = options.find('ImageOptions')
        if images is None:
            images = ET.SubElement(options, 'ImageOptions')
        # Preserve unknown/future image types and disable those too.
        for image in images.findall('ImageOption'):
            set_value(image, 'Limit', 0)
        existing = {image.findtext('Type') for image in images.findall('ImageOption')}
        for name in IMAGE_TYPES:
            if name not in existing:
                image = ET.SubElement(images, 'ImageOption')
                set_value(image, 'Type', name)
                set_value(image, 'Limit', 0)
                set_value(image, 'MinWidth', 0)


def normalized(element):
    """Compare XML values, not indentation or namespace declaration formatting."""
    return (element.tag, tuple(sorted(element.attrib.items())),
            (element.text or '').strip(), tuple(normalized(c) for c in element))


def plan_changes(system_path, library_paths, disable_artwork, scan, refresh):
    changes = {}
    skipped = []
    for path, is_library in [(Path(system_path), False)] + [(Path(p), True) for p in library_paths]:
        if not path.exists():
            skipped.append(str(path))
            continue
        # Do not follow symlinks when replacing configuration files atomically.
        if path.is_symlink():
            raise ValueError(f'Refusing to replace symlink: {path}')
        root = ET.fromstring(path.read_bytes())
        expected = 'LibraryOptions' if is_library else 'ServerConfiguration'
        if root.tag != expected:
            raise ValueError(f'Unexpected XML root in {path}: {root.tag}')
        before = normalized(root)
        if is_library:
            if disable_artwork:
                disable_images(root)
        else:
            set_value(root, 'LibraryScanFanoutConcurrency', scan)
            set_value(root, 'LibraryMetadataRefreshConcurrency', refresh)
        if normalized(root) != before:
            ET.indent(root, space='  ')
            changes[path] = ET.tostring(root, encoding='utf-8', xml_declaration=True) + b'\n'
    return changes, skipped


def atomic_write(path, data):
    original = path.stat()
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), original.st_mode & 0o7777)
            if os.geteuid() == 0:
                os.fchown(out.fileno(), original.st_uid, original.st_gid)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--system-config', required=True)
    parser.add_argument('--library-options', action='append', default=[])
    parser.add_argument('--disable-artwork', action='store_true')
    parser.add_argument('--scan-concurrency', type=int, default=1)
    parser.add_argument('--metadata-concurrency', type=int, default=1)
    parser.add_argument('--backup-dir', default='/var/backups/jellyfin-settings')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if args.scan_concurrency < 1 or args.metadata_concurrency < 1:
        parser.error('Concurrency limits must be positive')
    changes, skipped = plan_changes(args.system_config, args.library_options,
                                    args.disable_artwork, args.scan_concurrency,
                                    args.metadata_concurrency)
    backups = {}
    if changes and not args.check:
        parent = Path(args.backup_dir)
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
        directory = parent / stamp
        directory.mkdir(mode=0o700)
        for index, path in enumerate(changes):
            backup = directory / f'{index}-{path.name}'
            shutil.copy2(path, backup)
            backups[path] = backup
        try:
            for path, data in changes.items():
                atomic_write(path, data)
        except Exception:
            for path, backup in backups.items():
                atomic_write(path, backup.read_bytes())
            raise
    print(json.dumps({'changed': bool(changes), 'files': [str(p) for p in changes],
                      'skipped_missing': skipped}))


if __name__ == '__main__':
    main()
