#!/usr/bin/env python3
"""Check the real linked banner pixels, ULA colours and write boundaries."""
import argparse
import hashlib
import re
from pathlib import Path

from test_transfer_cpu import CPU, ROOT, VARIANTS, RESULT
from banner_logo import bitmap, compress, decompress

APPROVED_LOGO_SHA = '50b221e46674738b0842fbd477fbe4f28aea63bbf13b521f81d55edc4e1e0507'


def screen_addr(row, scan):
    return 0x4000 + ((row & 24) << 8) + ((row & 7) << 5) + (scan << 8)


def test_source():
    header = (ROOT / 'src/banner_logo.h').read_text()
    defines = {name: int(value) for name, value in re.findall(r'^#define (BANNER_\w+) (\d+)$', header, re.M)}
    packed = bytes(int(x, 16) for x in re.findall(r'0x([0-9A-F]{2})', header))
    data = decompress(packed)
    y0, rows, width, zx_col, zx_cells = (defines['BANNER_LOGO_' + key] for key in ('Y', 'ROWS', 'BYTES', 'ZX_COL', 'ZX_CELLS'))
    assert len(data) == rows * width and width <= 27 and y0 + rows <= 15
    assert 'BridgeZX-style bitstreamzx.' in header
    assert hashlib.sha256(data).hexdigest() == APPROVED_LOGO_SHA, 'not the approved BridgeZX-style bitmap'
    assert data == bitmap() and packed == compress(data), 'header is not reproducible from artwork'
    assert len(packed) == 180, 'approved logo packed size changed'
    assert (y0, rows, zx_col) == (1, 14, 18), 'logo geometry or cyan boundary changed'
    for raw in (bytes(range(256)), b'A' * 400, b'ABC' * 170, bytes(range(255)) * 2):
        assert decompress(compress(raw)) == raw
    print('PASS source: approved 322-byte bitmap, reproducible 180-byte LZ, literal/match limits and overlap')
    return data, (y0, rows, width, zx_col, zx_cells)


def test_banner(cpu, data, geometry):
    y0, rows, width, zx_col, zx_cells = geometry
    def setup(mem):
        mem[0x4000:0x5B00] = b'\x96' * 0x1B00
        at = cpu.sym['_file_buffer']
        mem[at:at+512] = b'\xD5' * 512
    after = cpu.run('    call _draw_banner\n', setup=setup)
    for y in range(16):
        at = screen_addr(y // 8, y % 8)
        expected = data[(y-y0)*width:(y-y0+1)*width] if y0 <= y < y0+rows else b''
        expected += bytes(27-len(expected))
        assert after[at:at+27] == expected, f'{cpu.variant}: logo scanline {y}'
    for row, badge in enumerate((bytes((0x40,0x42,0x56,0x74,0x61)), bytes((0x42,0x56,0x74,0x61,0x48)))):
        expected = bytearray([0x47] * 27)
        expected[zx_col:zx_col+zx_cells] = bytes([0x45]) * zx_cells
        at = 0x5800 + row*32
        assert after[at:at+32] == expected + badge, f'{cpu.variant}: white/cyan/rainbow attributes'
    assert after[screen_addr(2,0):screen_addr(2,0)+32] == b'\xFF'*32
    assert after[0x5840:0x5860] == b'\x07'*32
    at = cpu.sym['_file_buffer']
    assert after[at:at+len(data)] == data
    assert after[at+len(data):at+512] == b'\xD5' * (512-len(data)), 'decoder scratch guard'
    harness = {RESULT+2,RESULT+3,RESULT+4}
    for row in range(2,24):
        for scan in range(8):
            if row==2 and scan==0: continue
            at=screen_addr(row,scan)
            for offset in range(32):
                address=at+offset
                if address not in harness: assert after[address]==0x96, f'banner overwrote {address:04X}'
        if row>2: assert after[0x5800+row*32:0x5820+row*32] == b'\x96'*32
    print(f'PASS {cpu.variant}: approved BridgeZX-style bitstreamzx, cyan zx, black gap, separator, body guards; {cpu.cycles} T')
    cleared = cpu.run('    call _cmd_cls\n', setup=setup)
    for row in range(2):
        for scan in range(8):
            at = screen_addr(row, scan)
            assert cleared[at:at+32] == after[at:at+32], '!CLS changed banner pixels'
    assert cleared[0x5800:0x5840] == after[0x5800:0x5840], '!CLS changed banner attributes'
    print(f'PASS {cpu.variant}: !CLS reconstructs banner after scratch overwrite')


def test_unpack(cpu):
    for raw in (bytes(range(256)), b'A' * 400, b'ABC' * 170, bytes(range(255)) * 2):
        packed = compress(raw)
        def setup(mem):
            mem[0x4800:0x4800+len(packed)] = packed
            at = cpu.sym['_file_buffer']
            mem[at:at+512] = b'\xD5'*512
        after = cpu.run('''    ld ix, 0xB16B
    ld iy, 0x5C3A
    ld hl, 0x4800
    call _banner_unpack
    ld (0x5008), ix
    ld (0x500A), iy
''', setup=setup)
        at = cpu.sym['_file_buffer']
        assert after[at:at+len(raw)] == raw, 'linked LZ decoder mismatch'
        assert after[at+len(raw):at+512] == b'\xD5'*(512-len(raw)), 'linked decoder scratch guard'
        assert after[0x5008:0x500C] == b'\x6B\xB1\x3A\x5C', 'linked decoder IX/IY ABI'
    print(f'PASS {cpu.variant}: linked LZ literal/match limits, overlap, distance255, scratch guards and IX/IY')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir',type=Path,default=ROOT/'build')
    parser.add_argument('--variant',choices=VARIANTS,action='append')
    parser.add_argument('--source-only', action='store_true')
    args=parser.parse_args()
    data, geometry = test_source()
    if args.source_only:
        return
    for variant in args.variant or VARIANTS:
        cpu = CPU(variant,args.build_dir)
        test_unpack(cpu)
        test_banner(cpu, data, geometry)
    print('ALL BANNER CPU TESTS PASSED (physical display untested)')


if __name__=='__main__': main()
