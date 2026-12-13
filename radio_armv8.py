# SPDX-License-Identifier: Apache-2.0
"""Replace A55 inline LSE atomics with ARMv8.0 exclusive loops.

Each instruction branches to its own stub in unused executable-segment padding.
The stub preserves NZCV, LR, SP and every register other than the instruction's
result. Acquire/release exclusives provide at least the original ordering.
"""

import struct


def decode_atomic(word):
    if word & 0x3f20fc00 == 0x38200000:
        operation = 'add'
    elif word & 0x3fa07c00 == 0x08a07c00:
        operation = 'cas'
    else:
        return None
    return operation, word >> 30, (word >> 16) & 31, (word >> 5) & 31, word & 31


def branch(source, target):
    delta = target - source
    if delta % 4 or not -(1 << 27) <= delta < (1 << 27):
        raise ValueError('atomic trampoline is outside branch range')
    return 0x14000000 | ((delta >> 2) & 0x3ffffff)


def atomic_stub(word, address, resume):
    operation, size, rs, rn, rt = decode_atomic(word)
    # None of the saved scratch registers may alias an input or output.
    a, b, c, d = [r for r in range(17, -1, -1) if r not in (rs, rn, rt)][:4]
    words = [
        0xa9be0000 | (b << 10) | (31 << 5) | a,  # stp a,b,[sp,#-32]!
        0xa9010000 | (d << 10) | (31 << 5) | c,  # stp c,d,[sp,#16]
    ]
    base = rn
    if rn == 31:
        words.append(0x910083e0 | d)  # add d,sp,#32: original SP
        base = d
    loop = len(words)
    words.append((size << 30) | 0x085ffc00 | (base << 5) | a)  # ldaxr
    width = 0x80000000 if size == 3 else 0
    if operation == 'add':
        words.append(width | 0x0b000000 | (rs << 16) | (a << 5) | b)
        store_value = b
    else:
        words.append(width | 0x4a000000 | (rs << 16) | (a << 5) | b)  # eor
        if size < 2:
            # CASB/H compare only the low byte/halfword of the expected value.
            words.append(0x53000000 | (((8 << size) - 1) << 10) | (b << 5) | b)
        mismatch = len(words)
        words.append(0)  # cbnz b,done
        store_value = rt
    words.append((size << 30) | 0x0800fc00 | (c << 16) | (base << 5) | store_value)
    retry = len(words)
    words.append(0x35000000 | (((loop - retry) & 0x7ffff) << 5) | c)
    if operation == 'cas':
        done = len(words)
        words[mismatch] = width | 0x35000000 | (((done - mismatch) & 0x7ffff) << 5) | b
        words.append(0xd5033f5f)  # clrex on the comparison-failed path too
    result = rt if operation == 'add' else rs
    if result != 31:
        words.append(width | 0x2a0003e0 | (a << 16) | result)  # mov result,old
    words.extend([
        0xa9410000 | (d << 10) | (31 << 5) | c,  # ldp c,d,[sp,#16]
        0xa8c20000 | (b << 10) | (31 << 5) | a,  # ldp a,b,[sp],#32
    ])
    words.append(branch(address + len(words) * 4, resume))
    return struct.pack('<' + 'I' * len(words), *words)


def lse_to_llsc(original):
    data = bytearray(original)
    if data[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', data, 18)[0] != 183:
        raise ValueError('expected a little-endian AArch64 ELF')
    phoff, shoff = struct.unpack_from('<QQ', data, 32)
    phsize, phnum, shsize, shnum, shstrindex = struct.unpack_from('<HHHHH', data, 54)
    if phsize != 56 or shsize != 64 or not shnum or shstrindex >= shnum:
        raise ValueError('unsupported ELF header layout')
    sections = [list(struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shsize)) for i in range(shnum)]
    headers = [struct.unpack_from('<IIQQQQQQ', data, phoff + i * phsize) for i in range(phnum)]
    hits = []
    for section in sections:
        _, kind, flags, vaddr, offset, length, *_ = section
        if kind != 1 or not flags & 4:
            continue
        if offset + length > len(data) or length % 4:
            raise ValueError('invalid executable ELF section')
        for pos in range(offset, offset + length, 4):
            word = struct.unpack_from('<I', data, pos)[0]
            if decode_atomic(word):
                hits.append((pos, vaddr + pos - offset, word))
    if not hits:
        return bytes(data), 0
    segments = [(i, p) for i, p in enumerate(headers) if p[0] == 1 and p[1] & 1 and
                all(p[2] <= pos < p[2] + p[5] for pos, _, _ in hits)]
    if len(segments) != 1:
        raise ValueError('atomics must belong to one executable LOAD segment')
    index, segment = segments[0]
    start = (segment[2] + segment[5] + 3) & ~3
    start_va = segment[3] + start - segment[2]
    payload = bytearray()
    for pos, pc, word in hits:
        stub_va = start_va + len(payload)
        payload.extend(atomic_stub(word, stub_va, pc + 4))
        struct.pack_into('<I', data, pos, branch(pc, stub_va))
    limit = min((p[2] for p in headers if p[0] == 1 and p[2] > start), default=len(data))
    # Never overwrite another section or extend over a live mapping.
    limit = min([limit] + [s[4] for s in sections if s[1] != 8 and s[5] and s[4] >= start])
    end = start + len(payload)
    if end > limit or any(data[start:end]) or segment[5] != segment[6]:
        raise ValueError('insufficient unused executable-segment padding')
    data[start:end] = payload
    struct.pack_into('<QQ', data, phoff + index * phsize + 32,
                     end - segment[2], end - segment[2])
    # Describe the added code for disassemblers without moving any loaded data.
    names = sections[shstrindex]
    strings = data[names[4]:names[4] + names[5]]
    name_index = len(strings)
    strings += b'.text.armv8_atomics\x00'
    names[4], names[5] = len(data), len(strings)
    data.extend(strings)
    data.extend(b'\x00' * (-len(data) % 8))
    struct.pack_into('<Q', data, 40, len(data))
    sections.append([name_index, 1, 6, start_va, start, len(payload), 0, 0, 4, 0])
    struct.pack_into('<H', data, 60, len(sections))
    for section in sections:
        data.extend(struct.pack('<IIQQQQIIQQ', *section))
    return bytes(data), len(hits)
