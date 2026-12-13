#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run atomic fixups on an emulated Cortex-A53 (requires unicorn >= 2.1).

Run this script from any directory. Optional --elf arguments exercise every
patched instruction and its actual trampoline in the supplied original ELF.
"""

import argparse
from pathlib import Path
import random
import struct
import sys

from unicorn import Uc, UC_ARCH_ARM64, UC_HOOK_CODE, UC_MODE_ARM
import unicorn.arm64_const as ac

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radio_armv8 import atomic_stub, branch, decode_atomic, lse_to_llsc

RNG = random.Random(8890)
REGS = [getattr(ac, 'UC_ARM64_REG_X' + str(i)) for i in range(31)]
CODE, STACK, MEMORY = 0x10000000, 0x20000000, 0x30000000


def check(word, matched, retry=False, pc=CODE, stub_pc=CODE + 0x100,
          code=None, stub=None):
    operation, size, source, base, target = decode_atomic(word)
    bits = 8 << size
    mask = (1 << bits) - 1
    cpu = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
    cpu.ctl_set_cpu_model(ac.UC_CPU_ARM64_A53)
    if stub is None:
        stub = atomic_stub(word, stub_pc, pc + 4)
    if code is None:
        code = struct.pack('<I', branch(pc, stub_pc))
    start = min(pc, stub_pc) & ~4095
    end = (max(pc + 4, stub_pc + len(stub)) + 4095) & ~4095
    cpu.mem_map(start, end - start)
    cpu.mem_map(STACK, 0x10000)
    cpu.mem_map(MEMORY, 0x10000)
    before = [RNG.getrandbits(64) for _ in REGS]
    sp = STACK + 0x8000
    if base != 31:
        before[base] = MEMORY + 0x100
    address = sp if base == 31 else before[base]
    expected = 0 if source == 31 else before[source] & mask
    value = expected if operation == 'cas' and matched else RNG.getrandbits(bits)
    if operation == 'cas' and not matched and value == expected:
        value ^= 1
    cpu.mem_write(address, value.to_bytes(bits // 8, 'little'))
    for register, content in zip(REGS, before):
        cpu.reg_write(register, content)
    cpu.reg_write(ac.UC_ARM64_REG_SP, sp)
    flags = RNG.getrandbits(4) << 28
    cpu.reg_write(ac.UC_ARM64_REG_NZCV, flags)
    cpu.mem_write(pc, code)
    cpu.mem_write(stub_pc, stub)
    failed = []
    if retry:
        def fail_first_store(emulator, address, length, user):
            instruction = struct.unpack('<I', emulator.mem_read(address, 4))[0]
            if not failed and instruction & 0x3fe0fc00 == 0x0800fc00:
                # A failed STLXR returns nonzero without modifying memory.
                status = (instruction >> 16) & 31
                emulator.reg_write(REGS[status], 1)
                emulator.reg_write(ac.UC_ARM64_REG_PC, address + 4)
                failed.append(True)
        cpu.hook_add(UC_HOOK_CODE, fail_first_store)
    cpu.emu_start(pc, pc + 4, count=150)
    assert cpu.reg_read(ac.UC_ARM64_REG_PC) == pc + 4
    result = target if operation == 'add' else source
    registers = list(before)
    if result != 31:
        registers[result] = value
    assert [cpu.reg_read(r) for r in REGS] == registers, (hex(word), 'registers')
    if operation == 'add':
        new = (value + expected) & mask
    elif value == expected:
        new = 0 if target == 31 else before[target] & mask
    else:
        new = value
    assert int.from_bytes(cpu.mem_read(address, bits // 8), 'little') == new
    assert cpu.reg_read(ac.UC_ARM64_REG_SP) == sp
    assert cpu.reg_read(ac.UC_ARM64_REG_NZCV) == flags
    if retry and (operation == 'add' or value == expected):
        assert failed


def check_elf(path):
    original = path.read_bytes()
    patched, count = lse_to_llsc(original)
    assert count > 0, 'supply an ELF before LSE fixups'
    assert lse_to_llsc(patched) == (patched, 0), 'fixups must be idempotent'
    phoff, shoff = struct.unpack_from('<QQ', patched, 32)
    phsize, phnum, shsize, shnum = struct.unpack_from('<HHHH', patched, 54)
    sections = [struct.unpack_from('<IIQQQQIIQQ', patched, shoff + i * shsize)
                for i in range(shnum)]
    segments = [struct.unpack_from('<IIQQQQQQ', patched, phoff + i * phsize)
                for i in range(phnum)]
    found = 0
    for section in sections:
        if section[1] != 1 or not section[2] & 4:
            continue
        # Only inspect sections present in the original file.
        if section[4] + section[5] > len(original):
            continue
        for offset in range(section[4], section[4] + section[5], 4):
            word = struct.unpack_from('<I', original, offset)[0]
            if not decode_atomic(word):
                continue
            pc = section[3] + offset - section[4]
            instruction = struct.unpack_from('<I', patched, offset)[0]
            assert instruction & 0xfc000000 == 0x14000000
            delta = (instruction & 0x3ffffff) << 2
            if delta & (1 << 27):
                delta -= 1 << 28
            destination = pc + delta
            segment = next(p for p in segments if p[0] == 1 and p[1] & 1
                           and p[3] <= destination < p[3] + p[5])
            stub_offset = segment[2] + destination - segment[3]
            length = len(atomic_stub(word, destination, pc + 4))
            assert stub_offset + length <= segment[2] + segment[5]
            for matched in (False, True):
                check(word, matched, retry=True, pc=CODE + pc,
                      stub_pc=CODE + destination,
                      code=patched[offset:offset + 4],
                      stub=patched[stub_offset:stub_offset + length])
            found += 1
    assert found == count
    print(f'{path.name}: {found} actual ELF branches/trampolines passed')
    return 2 * found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--elf', type=Path, action='append', default=[])
    args = parser.parse_args()
    count = 0
    # Cover widths, memory orderings, input/output/base aliases, SP and W/XZR.
    for operation in ('add', 'cas'):
        for size in range(4):
            for source in (0, 8, 16, 17, 30, 31):
                for target in (0, 8, 16, 17, 30, 31):
                    for base in (0, 8, 16, 17, 30, 31):
                        for ordering in range(4):
                            if operation == 'add':
                                word = ((size << 30) | 0x38200000 |
                                        ((ordering & 1) << 23) |
                                        ((ordering >> 1) << 22))
                            else:
                                word = ((size << 30) | 0x08a07c00 |
                                        ((ordering & 1) << 22) |
                                        ((ordering >> 1) << 15))
                            word |= (source << 16) | (base << 5) | target
                            matches = (False, True) if operation == 'cas' else (False,)
                            for matched in matches:
                                check(word, matched, retry=True)
                                count += 1
    for path in args.elf:
        count += check_elf(path)
    print(f'PASS: {count} Cortex-A53 executions; registers, NZCV, SP, memory and retry')


if __name__ == '__main__':
    main()
