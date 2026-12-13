#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Radio blobs from TheMuppets/proprietary_vendor_samsung_a55x, public initial import.
# Run separately from extract-files.sh to refresh only the transplanted radio stack.

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import urllib.request

from radio_armv8 import lse_to_llsc

REVISION = '46d430305458f07c0ac3e7a37ede410f0cb10f8b'
BASE_URL = f'https://raw.githubusercontent.com/TheMuppets/proprietary_vendor_samsung_a55x/{REVISION}/proprietary/vendor/lib64/'
BLOBS = {
    'libVendorSemDataProps.so': '68dae919cb8e4a36246fe6c3548fe7faf398bfcb',
    'libVendorSemTelephonyProps.so': '7909b36a4887f710b5c9f51a44f2348393056cf8',
    'libsec-ril-impl.so': '4eaff63f9415bfab250360ff520c6af50f8a348e',
    'libsemnativecarrierfeature.so': 'd78c2d7950e8bb5e156df40c71d5e974d2d09c45',
    'vendor.samsung.hardware.radio-V1-ndk.so': '05642682fee7b774b674bee8d5389e42919e2691',
    'vendor.samsung.hardware.radio.channel-V1-ndk.so': '0c8caafffe1de898809ff33e5c3ef84a9149588d',
}


def ldapr_to_ldar(data):
    """ARMv8.0 does not implement RCpc. Replace only executable ELF instructions."""
    data = bytearray(data)
    if data[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', data, 18)[0] != 183:
        raise ValueError('expected a little-endian AArch64 ELF')
    shoff = struct.unpack_from('<Q', data, 40)[0]
    shentsize, shnum = struct.unpack_from('<HH', data, 58)
    replacements = {
        0xf8bfc000: 0xc8dffc00,  # LDAPR Xt -> LDAR Xt
        0xb8bfc000: 0x88dffc00,  # LDAPR Wt -> LDAR Wt
        0x78bfc000: 0x48dffc00,  # LDAPRH -> LDARH
        0x38bfc000: 0x08dffc00,  # LDAPRB -> LDARB
    }
    count = 0
    for index in range(shnum):
        section = shoff + index * shentsize
        flags = struct.unpack_from('<Q', data, section + 8)[0]
        if not flags & 4:  # SHF_EXECINSTR
            continue
        offset, size = struct.unpack_from('<QQ', data, section + 24)
        for address in range(offset, offset + size, 4):
            instruction = struct.unpack_from('<I', data, address)[0]
            replacement = replacements.get(instruction & 0xfffffc00)
            if replacement is not None:
                struct.pack_into('<I', data, address, replacement | (instruction & 0x3ff))
                count += 1
    return bytes(data), count


def fixup(path, patchelf):
    data = path.read_bytes()
    if path.name == 'libsec-ril-impl.so' and hashlib.sha1(data).hexdigest() == BLOBS[path.name]:
        # The A55 import disables three UICC slot queries for its own HAL.
        # Our source-built service handles them and needs the original branches.
        for patched, original in (
            ('1f00086b1f2003d5', '1f00086bab010054'),
            ('bf02086b1f2003d5', 'bf02086bab010054'),
            ('1f00086b08000014', '1f00086b0c010054'),
        ):
            patched, original = bytes.fromhex(patched), bytes.fromhex(original)
            if data.count(patched) != 1:
                raise ValueError(f'unexpected UICC patch in {path}')
            data = data.replace(patched, original)
    data, count = ldapr_to_ldar(data)
    path.write_bytes(data)
    if path.name == 'libsec-ril-impl.so':
        needed = subprocess.check_output([patchelf, '--print-needed', str(path)], text=True).splitlines()
        if 'libril_sem.so' in needed:
            subprocess.run([patchelf, '--replace-needed', 'libril_sem.so', 'libril-samsung.so', str(path)], check=True)
        soname = subprocess.check_output([patchelf, '--print-soname', str(path)], text=True).strip()
        if soname != path.name:
            subprocess.run([patchelf, '--set-soname', path.name, str(path)], check=True)
    data, atomics = lse_to_llsc(path.read_bytes())
    path.write_bytes(data)
    print(f'{path.name}: {count} LDAPR and {atomics} LSE instructions replaced; sha1 {hashlib.sha1(data).hexdigest()}')


def main():
    parser = argparse.ArgumentParser(description='Extract and fix the A55 radio blobs only')
    root = Path(__file__).resolve().parents[3]
    parser.add_argument('--vendor-dir', type=Path, default=root / 'vendor/samsung/universal8890-common/proprietary/vendor')
    parser.add_argument('--source', type=Path, help='directory containing the pinned lib64 input files; otherwise download the public import')
    parser.add_argument('--fixup-only', action='store_true', help='fix already extracted blobs without downloading')
    parser.add_argument('--patchelf', default=os.environ.get('PATCHELF') or shutil.which('patchelf'))
    args = parser.parse_args()
    if not args.patchelf:
        parser.error('patchelf is required; pass --patchelf or set PATCHELF')
    destination = args.vendor_dir / 'lib64'
    destination.mkdir(parents=True, exist_ok=True)
    for name, digest in BLOBS.items():
        path = destination / name
        if not args.fixup_only:
            if args.source:
                data = (args.source / name).read_bytes()
            else:
                with urllib.request.urlopen(BASE_URL + name, timeout=60) as response:
                    data = response.read()
            if hashlib.sha1(data).hexdigest() != digest:
                raise ValueError(f'{name}: input does not match the pinned public import')
            path.write_bytes(data)
            path.chmod(0o644)
        fixup(path, args.patchelf)


if __name__ == '__main__':
    main()
