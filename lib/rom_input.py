#!/usr/bin/env python3
"""Resolve payload, raw partition images, and single or split super images."""
import argparse
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

from super_extractor import extract as extract_super


def choose(candidates, description):
    if len(candidates) != 1:
        raise ValueError(f'{description}: expected one image, found {len(candidates)}')
    return candidates[0]


def select_raw(entries, part, basename):
    for name in (part + '.img', part + '_a.img', part + '_b.img'):
        candidates = [item for item in entries if basename(item) == name and
                      (item.file_size if isinstance(item, zipfile.ZipInfo) else item.stat().st_size) != 0]
        if candidates:
            return choose(candidates, name)


def select_super(entries, logical_path):
    images = []
    numbered = {}
    for entry in entries:
        path = logical_path(entry)
        if path.name == 'super.img':
            images.append(entry)
            continue
        match = re.fullmatch(r'super\.img\.([0-9]+)', path.name)
        if match:
            number = int(match[1])
            if number in numbered:
                raise ValueError(f'Duplicate split super shard index: {number}')
            numbered[number] = entry
    if images and numbered:
        raise ValueError('Mixed standalone super.img and numbered super shards')
    if numbered:
        if sorted(numbered) != list(range(len(numbered))):
            raise ValueError('Missing split super shard: expected contiguous indices starting at 0')
        shards = [numbered[index] for index in range(len(numbered))]
        if len({logical_path(entry).parent for entry in shards}) != 1:
            raise ValueError('Split super shards must share the same directory')
        return None, shards
    if images:
        return choose(images, 'super.img'), []
    return None, []


def copy_stream(source, target):
    if target.exists():
        raise ValueError(f'Refusing to overwrite {target.name}; choose a fresh input directory')
    temporary = target.with_name(target.name + '.part')
    with temporary.open('xb') as stream:
        shutil.copyfileobj(source, stream, 1 << 20)
    temporary.rename(target)


def prepare(source, output, parts, payload_tool=None, optional=()):
    source, output = Path(source), Path(output)
    if not parts or any(not re.fullmatch(r'[A-Za-z0-9_]+', part) for part in parts):
        raise ValueError('Invalid requested partitions')
    if not set(optional) <= set(parts):
        raise ValueError('Optional partitions must be requested')
    required = set(parts) - set(optional)
    output.mkdir(parents=True, exist_ok=True)
    report = {'source_type': None, 'partitions': {}}
    payload = None
    super_image = None
    if source.is_dir():
        entries = [path for path in source.rglob('*.img*') if path.is_file()]
        for part in parts:
            image = select_raw(entries, part, lambda path: path.name)
            if image:
                with image.open('rb') as stream:
                    copy_stream(stream, output / (part + '.img'))
                report['partitions'][part] = {'source': str(image)}
        report['source_type'] = 'image_directory'
        missing = [part for part in parts if part not in report['partitions']]
        if missing:
            super_image, shards = select_super(entries, lambda path: path)
            if shards:
                report['super_members'] = [str(path) for path in shards]
                report['partitions'].update(extract_super(None, output, missing, optional, shards=shards))
    elif zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as bundle:
            entries = [item for item in bundle.infolist() if not item.is_dir()]
            payloads = [item for item in entries if PurePosixPath(item.filename).name == 'payload.bin']
            if payloads:
                item = choose(payloads, 'payload.bin')
                payload = output / '.input_payload.bin'
                with bundle.open(item) as stream:
                    copy_stream(stream, payload)
                report['source_type'] = 'payload_zip'
            else:
                for part in parts:
                    image = select_raw(entries, part, lambda item: PurePosixPath(item.filename).name)
                    if image:
                        with bundle.open(image) as stream:
                            copy_stream(stream, output / (part + '.img'))
                        report['partitions'][part] = {'zip_member': image.filename}
                report['source_type'] = 'raw_image_zip'
                missing = [part for part in parts if part not in report['partitions']]
                image, shards = None, []
                if missing:
                    image, shards = select_super(entries, lambda item: PurePosixPath(item.filename))
                if image:
                    super_image = output / '.input_super.img'
                    with bundle.open(image) as stream:
                        copy_stream(stream, super_image)
                    report['super_member'] = image.filename
                    report['source_type'] = 'super_zip'
                elif shards:
                    report['source_type'] = 'split_super_zip'
                    report['super_members'] = [item.filename for item in shards]
                    with tempfile.TemporaryDirectory(prefix='.input_split_super_', dir=output) as directory:
                        paths = []
                        for index, item in enumerate(shards):
                            path = Path(directory) / f'super.img.{index}'
                            with bundle.open(item) as stream:
                                copy_stream(stream, path)
                            paths.append(path)
                        report['partitions'].update(extract_super(None, output, missing, optional, shards=paths))
    else:
        with source.open('rb') as stream:
            magic = stream.read(4)
        if magic == b'CrAU':
            payload = source
            report['source_type'] = 'payload'
        else:
            super_image = source
            report['source_type'] = 'super'
    if payload:
        selected = parts
        if optional:
            from payload_extractor import list_partitions
            available = set(list_partitions(payload))
            if required - available:
                raise ValueError('Required partitions not in payload: ' + ', '.join(sorted(required - available)))
            selected = [part for part in parts if part in available]
        command = ([payload_tool, str(payload), '-o', str(output), '-i', ','.join(selected)] if payload_tool else
                   [sys.executable, str(Path(__file__).with_name('payload_extractor.py')), '-o', str(output), '-p', ','.join(selected), str(payload)])
        subprocess.run(command, check=True)
        report['partitions'] = {part: {'payload': True} for part in selected}
    if super_image:
        missing = [part for part in parts if part not in report['partitions']]
        report['partitions'].update(extract_super(super_image, output, missing, optional=optional))
    for part in parts:
        if part in optional and part not in report['partitions']:
            continue
        if not (output / (part + '.img')).is_file() or not (output / (part + '.img')).stat().st_size:
            raise ValueError(f'{part}.img was not produced; check that the ROM contains the requested partition')
    for temporary in (payload, super_image):
        if temporary and temporary.parent == output and temporary.name.startswith('.input_'):
            temporary.unlink()
    (output / 'input_manifest.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('-o', '--output', required=True)
    parser.add_argument('-p', '--parts', required=True)
    parser.add_argument('--payload-tool')
    parser.add_argument('--optional-parts', default='')
    args = parser.parse_args()
    try:
        prepare(args.source, args.output, args.parts.split(','), args.payload_tool,
                [p for p in args.optional_parts.split(',') if p])
    except (ValueError, OSError, zipfile.BadZipFile, subprocess.CalledProcessError) as error:
        parser.exit(1, f'ROM input error: {error}\n')


if __name__ == '__main__':
    main()
