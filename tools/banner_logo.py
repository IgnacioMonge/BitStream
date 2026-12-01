#!/usr/bin/env python3
"""Pack the approved BridgeZX-style pixel wordmark into its ULA header.

assets/banner_logo.txt is the editable artwork: one '#' or '.' per pixel.
No system font, rasterizer or image library is needed. Use --check to verify
that the checked-in header matches the artwork.
"""
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'assets/banner_logo.txt'
OUTPUT = ROOT / 'src/banner_logo.h'
WIDTH, HEIGHT, CYAN_X = 179, 14, 144


def bitmap():
    rows = SOURCE.read_text(encoding='ascii').splitlines()
    if len(rows) != HEIGHT or any(len(row) != WIDTH or set(row) - set('#.') for row in rows):
        raise ValueError(f'{SOURCE}: expected {HEIGHT} rows of {WIDTH} #/. pixels')
    stride = (WIDTH + 7) // 8
    return b''.join(bytes(int(row.ljust(stride * 8, '.')[i:i + 8].replace('#', '1').replace('.', '0'), 2)
                         for i in range(0, stride * 8, 8)) for row in rows)


def compress(data):
    """Minimum-byte parse: literal 1..127, match 3..130 / distance 1..255."""
    size = len(data)
    cost, choice = [0] * (size + 1), [None] * size
    for pos in range(size - 1, -1, -1):
        cost[pos], count = min((1 + n + cost[pos + n], n)
                               for n in range(1, min(127, size - pos) + 1))
        choice[pos] = (count, 0)
        for distance in range(1, min(255, pos) + 1):
            count = 0
            while count < min(130, size - pos) and data[pos + count] == data[pos + count - distance]:
                count += 1
            for n in range(3, count + 1):
                if 2 + cost[pos + n] < cost[pos]:
                    cost[pos], choice[pos] = 2 + cost[pos + n], (n, distance)
    result, pos = bytearray(), 0
    while pos < size:
        count, distance = choice[pos]
        if distance:
            result.extend((0x80 | (count - 3), distance))
        else:
            result.append(count)
            result.extend(data[pos:pos + count])
        pos += count
    result.append(0)
    return bytes(result)


def decompress(data):
    result, pos = bytearray(), 0
    while data[pos]:
        token = data[pos]
        pos += 1
        if token & 0x80:
            distance = data[pos]
            pos += 1
            for _ in range((token & 127) + 3):
                result.append(result[-distance])
        else:
            result.extend(data[pos:pos + token])
            pos += token
    assert pos == len(data) - 1, 'bytes after terminator'
    return bytes(result)


def render():
    raw = bitmap()
    packed = compress(raw)
    assert decompress(packed) == raw
    stride = (WIDTH + 7) // 8
    header = ('/* Generated from assets/banner_logo.txt; BridgeZX-style bitstreamzx. */\n'
              '#define BANNER_LOGO_Y 1\n'
              f'#define BANNER_LOGO_ROWS {HEIGHT}\n'
              f'#define BANNER_LOGO_BYTES {stride}\n'
              f'#define BANNER_LOGO_ZX_COL {CYAN_X // 8}\n'
              f'#define BANNER_LOGO_ZX_CELLS {stride - CYAN_X // 8}\n'
              '/* LZ: 0=end, 1..127=literal count, 128..255=match length-3 + distance. */\n'
              'static const uint8_t banner_logo[] = {\n')
    header += ''.join('    ' + ', '.join(f'0x{b:02X}' for b in packed[i:i + 16]) + ',\n'
                      for i in range(0, len(packed), 16))
    return header + '};\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    header = render()
    if args.check:
        if OUTPUT.read_text() != header:
            raise SystemExit('Stale banner_logo.h: run tools/banner_logo.py')
    else:
        OUTPUT.write_text(header)
    print(f'BridgeZX-style bitstreamzx: {WIDTH}x{HEIGHT} pixels; cyan starts at {CYAN_X}')


if __name__ == '__main__':
    main()
