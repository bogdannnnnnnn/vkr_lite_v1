#!/usr/bin/env python3
"""Build the E106 JSONL radio bridge against an existing, patched sx1302 HAL.

This only compiles code. It does not reset, open or transmit through hardware.
Run vkr_link from HAL libloragw so its fixed reset_lgw.sh path is available.
The launcher must own the SPI lock and always execute reset_lgw.sh stop.
"""
import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('hal_root', type=Path)
    parser.add_argument('--source', type=Path, default=Path(__file__).with_name('vkr_link.c'))
    args = parser.parse_args()
    root = args.hal_root.resolve()
    directory = root / 'libloragw'
    source = args.source.resolve()
    library = directory / 'libloragw.a'
    tiny = root / 'libtools/libtinymt32.a'
    for required in (source, library, tiny, directory / 'inc/config.h'):
        if not required.is_file():
            parser.error(f'Missing prerequisite: {required}; build the patched HAL first')
    hal_source = directory / 'src/loragw_hal.c'
    if not hal_source.is_file() or 'EBYTE_E106_NO_I2C_AUX' not in hal_source.read_text():
        parser.error('The HAL source does not contain the required E106 no-I2C adaptation')
    destination = directory / 'vkr_link'
    fd, temporary_name = tempfile.mkstemp(prefix='.vkr_link-', dir=directory)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        subprocess.run([
            'gcc', '-O2', '-Wall', '-Wextra', '-Werror', '-std=c99',
            '-I' + str(directory / 'inc'), '-I' + str(directory),
            '-I' + str(root / 'libtools/inc'),
            '-L' + str(directory), '-L' + str(root / 'libtools'),
            str(source), '-o', str(temporary),
            '-lloragw', '-ltinymt32', '-lrt', '-lm',
        ], check=True)
        temporary.chmod(0o755)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    print(json.dumps({
        'built': str(destination),
        'source': str(source),
        'source_sha256': sha256(source),
        'binary_sha256': sha256(destination),
        'hal_library_sha256': sha256(library),
        'hal_source_sha256': sha256(hal_source),
        'hardware_accessed': False,
    }))


if __name__ == '__main__':
    main()
