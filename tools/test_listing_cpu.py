#!/usr/bin/env python3
"""Run listing/keepalive regressions on fresh linked TAP/map files (mocked hardware)."""
import argparse
from pathlib import Path
from test_transfer_cpu import CPU, RESULT, call_stack, cstr, word

SENDS, LOST = 0x5010, 0x5011
MOCKS = f"""mock_ret:
    ret
mock_zero:
    ld hl, 0
    ret
mock_send:
    ld a, ({SENDS})
    inc a
    ld ({SENDS}), a
    ld hl, 1
    ret
mock_lost:
    ld a, ({LOST})
    inc a
    ld ({LOST}), a
    ret
"""
PATCHES = {'_net_ctrl_discard': 'mock_ret', '_net_ctrl_send': 'mock_send',
           '_connection_lost': 'mock_lost'}


def put_word(mem, addr, value):
    mem[addr:addr+2] = value.to_bytes(2, 'little')


def test_main(cpu, key):
    # UI work may span many frames, with or without keyboard activity.
    body = f"""    ld ({RESULT + 6}), sp
    call _main
main_done:
"""
    mocks = MOCKS + f"""mock_boot:
    ld a, 3
    ld (_connection_state), a
    ret
mock_tick:
    ld hl, (0x5C78)
    ld de, 50
    add hl, de
    ld (0x5C78), hl
    ld de, 1550
    or a
    sbc hl, de
    ret c
    ld sp, ({RESULT + 6})
    jp main_done
mock_key:
    ld hl, {key}
    ret
mock_reply:
    ld hl, 200
    ret
"""
    patches = dict(PATCHES, _net_boot='mock_boot', _check_connection_alive='mock_tick',
                   _ftp_wait_reply='mock_reply', _read_key='mock_key')
    for name in ('_init_screen', '_print_intro_banner', '_fs_init', '_main_print',
                 '_main_newline', '_redraw_input_from', '_ui_flush_dirty',
                 '_check_caps_toggle', '_input_add_char', '_draw_cursor_underline',
                 '_frame_clock_init', '_next_platform_init'):
        if name in cpu.sym:
            patches[name] = 'mock_ret'
    patches.update(_key_shift_held='mock_zero', _input_ss_poll='mock_zero')
    def setup(mem):
        at = mem.index(b'\xfb\x76', cpu.sym['_main'], cpu.sym['_main'] + 350)
        mem[at:at+2] = b'\0\0'
    mem = cpu.run(body, mocks, patches, setup)
    assert mem[SENDS] == 1, 'typing must not postpone the 30-second FTP keepalive'
    print(f'PASS {cpu.variant}: keepalive key={key}, elapsed frame clock')


def test_keepalive(cpu):
    cases = [(0, 5000, 0, 200, 0), (1, 5000, 0, 200, 0),
             (2, 1499, 0, 200, 0), (3, 1500, 0, 200, 1),
             (3, 20, 65000, 200, 0), (3, 1100, 65000, 200, 1)]
    cases += [(3, 1500, 0, code, 1) for code in (0, 1, 2, 421, 500)]
    for state, now, last, code, sends in cases:
        def setup(mem):
            mem[cpu.sym['_connection_state']] = state
            put_word(mem, 0x5C78, now)
            put_word(mem, cpu.sym['_ftp_last_command_frame'], last)
        mocks = MOCKS + f'mock_reply:\n    ld hl, {code}\n    ret\n'
        mem = cpu.run('    call _ftp_keepalive\n', mocks,
                      dict(PATCHES, _ftp_wait_reply='mock_reply'), setup)
        assert mem[SENDS] == sends, (state, now, last, code)
        assert mem[LOST] == int(sends and code in (2, 421)), 'only confirmed closure disconnects'
        assert word(mem, cpu.sym['_ftp_last_command_frame']) == (now if sends else last)
    print(f'PASS {cpu.variant}: idle threshold, clock wrap, timeout/cancel and confirmed loss')


def test_pager(cpu):
    line = b'-rw-r--r-- 1 owner group 1 Jan 01 00:00 x.txt'
    for local in ((0, 1) if cpu.variant in ('divTiesus', 'Next') else (0,)):
        mocks = MOCKS + """mock_reply:
    ld hl, 200
    ret
mock_poll:
    ld hl, (0x5C78)
    inc hl
    ld (0x5C78), hl
    ret
mock_key:
    ld hl, 97
    ret
"""
        patches = dict(PATCHES, _ftp_wait_reply='mock_reply', _net_poll='mock_poll',
                       _key_scan='mock_key', _key_break_down='mock_zero')
        for name in ('_main_print', '_main_puts', '_clear_line', '_print_char_line'):
            patches[name] = 'mock_ret'
        def setup(mem):
            at = cpu.sym['_file_buffer'] + 128
            mem[at:at+len(line)] = line
            put_word(mem, cpu.sym['_list_line_pos'], len(line))
            mem[cpu.sym['_list_page_lines']] = 14
            mem[cpu.sym['_list_header_printed']] = 1
            mem[cpu.sym['_list_local']] = local
            mem[cpu.sym['_connection_state']] = 3
            put_word(mem, 0x5C78, 1499)
            put_word(mem, cpu.sym['_xfer_code'], 226)
            start, end = cpu.sym['_list_emit'], cpu.sym['_list_feed']
            at = mem.index(b'\xfb\x76', start, end)
            mem[at:at+2] = b'\0\0'
        body = call_stack('_list_emit', (0, 0, 0, 'empty_pattern'))
        body += '    jp pager_done\nempty_pattern:\n    defb 0\npager_done:\n'
        mem = cpu.run(body, mocks, patches, setup)
        assert mem[SENDS] == local, 'NOOP only when paging a completed local listing'
        assert word(mem, cpu.sym['_xfer_code']) == 226, 'preserve the LIST final reply'
    print(f'PASS {cpu.variant}: pager keepalive follows transfer completion')


def test_listing_summary(cpu):
    if cpu.variant not in ('divTiesus', 'Next'):
        return
    for code, expected in ((0, b'(0 items, incomplete: final reply timeout)'),
                           (426, b'(0 items, incomplete: FTP 426)'),
                           (226, b'(0 items)'), (250, b'(0 items)')):
        mocks = MOCKS + f"""mock_yes:
    ld hl, 1
    ret
mock_open:
    ld hl, 7
    ret
mock_final:
    ld hl, {code}
    ret
mock_print:
    ld de, 0x5300
copy_summary:
    ld a, (hl)
    ld (de), a
    inc hl
    inc de
    or a
    jr nz, copy_summary
    ret
"""
        patches = dict(PATCHES, _ensure_logged_in='mock_yes', _list_spool='mock_yes',
                       _ftp_transfer_end='mock_final', _fs_open_read='mock_open',
                       _fs_read='mock_zero', _fs_close='mock_yes', _fs_remove='mock_ret',
                       _main_print='mock_print', _fail='mock_ret', _print_reply='mock_ret',
                       _ftp_keepalive='mock_ret')
        body = call_stack('_cmd_list_core', (0, 0, 0))
        mem = cpu.run(body, mocks, patches)
        assert cstr(mem, 0x5300) == expected, cstr(mem, 0x5300)
    print(f'PASS {cpu.variant}: final LIST failure survives paging in the summary')


def test_search(cpu):
    header = b'-rw-r--r-- 1 owner group 123 Jan 01 00:00 '
    overlong = b'a' * (383 - len(header) - 4) + b'.tap.extra'
    cases = ((b'a' * 245 + b'-FINAL.TAP', b'final', 0, 0, 1, 0),
             (b'a' * 251 + b'.TAP', b'*.tap', 0, 0, 1, 0),
             (b'prefix-middle-tail.tap', b'p*mi*tail.*AP', 0, 0, 1, 0),
             (b'file.tap', b'file*.tap', 0, 0, 1, 0),
             (b'file.tap', b'f**e.*', 0, 0, 1, 0),
             (b'file.tap', b'*', 0, 0, 1, 0),
             (b'file.tap.extra', b'*.tap', 0, 0, 0, 0),
             (b'file.tap.extra', b'.TAP', 0, 0, 1, 0),
             (b'prefix-file.tap', b'file*', 0, 0, 0, 0),
             (b'caf\xc3\xa9.tap', b'CAFE*', 0, 0, 1, 0),
             (b'file.tap', b'*.tap', 1, 0, 0, 0),
             (b'file.tap', b'*.tap', 0, 124, 0, 0),
             (overlong, b'*.tap', 0, 0, 0, 1))
    for name, pattern, type_mode, min_size, matches, truncated in cases:
        raw = header + name + b'\r\n'
        body = ''
        for offset in range(0, len(raw), 128):
            length = min(128, len(raw) - offset)
            body += f'''    ld hl, {0x5200 + offset}
    ld de, _file_buffer
    ld bc, {length}
    ldir
'''
            body += call_stack('_list_feed', ('_file_buffer', length, type_mode,
                                              0, min_size, 0x5500))
        mocks = MOCKS + '''mock_print:
    ld de, 0x5600
copy_row:
    ld a, (hl)
    ld (de), a
    inc hl
    inc de
    or a
    jr nz, copy_row
    ret
'''
        patches = {'_main_print': 'mock_print', '_print_char_line': 'mock_ret'}
        def setup(mem):
            mem[0x5200:0x5200 + len(raw)] = raw
            mem[0x5500:0x5501 + len(pattern)] = pattern + b'\0'
        mem = cpu.run(body, mocks, patches, setup)
        assert word(mem, cpu.sym['_list_matches']) == matches, (name, pattern)
        assert mem[cpu.sym['_list_truncated']] == truncated
        assert word(mem, cpu.sym['_list_line_pos']) == 0, 'newline resets the assembler across chunks'
        if matches and len(name) > 40:
            assert cstr(mem, 0x5600).endswith(b'a' * 37 + b'..'), 'presentation stays shortened'
    print(f'PASS {cpu.variant}: long SEARCH, case folding, arbitrary stars, filters and overlong rows')


def test_listing_read_error(cpu):
    if cpu.variant not in ('divTiesus', 'Next'):
        return
    first = b'-rw-r--r-- 1 owner group 1 Jan 01 00:00 first.txt\n'
    tail = b'-rw-r--r-- 1 owner group 1 Jan 01 00:00 partial.txt'
    raw = first + tail
    for read_end, matches in ((0, 2), (65535, 1)):
        mocks = MOCKS + f'''mock_yes:
    ld hl, 1
    ret
mock_open:
    ld hl, 7
    ret
mock_final:
    ld hl, 226
    ret
mock_read:
    ld a, (0x5012)
    inc a
    ld (0x5012), a
    cp 1
    jr nz, read_end
    ld hl, 4
    add hl, sp
    ld e, (hl)
    inc hl
    ld d, (hl)
    ld hl, 0x5400
    ld bc, {len(raw)}
    ldir
    ld hl, {len(raw)}
    ret
read_end:
    ld hl, {read_end}
    ret
mock_fail:
    ld a, (0x5013)
    inc a
    ld (0x5013), a
    ret
mock_remove:
    ld a, (0x5014)
    inc a
    ld (0x5014), a
    ret
mock_print:
    ld de, 0x5300
copy_summary:
    ld a, (hl)
    ld (de), a
    inc hl
    inc de
    or a
    jr nz, copy_summary
    ret
'''
        patches = dict(PATCHES, _ensure_logged_in='mock_yes', _list_spool='mock_yes',
                       _ftp_transfer_end='mock_final', _fs_open_read='mock_open',
                       _fs_read='mock_read', _fs_close='mock_yes', _fs_remove='mock_remove',
                       _main_print='mock_print', _fail='mock_fail', _print_reply='mock_ret',
                       _print_char_line='mock_ret', _ftp_keepalive='mock_ret')
        def setup(mem):
            mem[0x5400:0x5400 + len(raw)] = raw
        mem = cpu.run(call_stack('_cmd_list_core', (0, 0, 0)), mocks, patches, setup)
        assert word(mem, cpu.sym['_list_matches']) == matches, 'do not emit an unfinished row after read failure'
        expected = b'(1 items, incomplete)' if read_end else b'(2 items)'
        assert cstr(mem, 0x5300) == expected, cstr(mem, 0x5300)
        assert mem[0x5012:0x5015] == bytes((2, bool(read_end), 1)), 'report once and remove the owned temporary'
    print(f'PASS {cpu.variant}: spool read error is incomplete; final partial row only at EOF')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--variant', default='divTiesus', choices=('divTiesus', 'Next', 'AY', 'Spectranext'))
    p.add_argument('--build-dir', type=Path)
    args = p.parse_args()
    cpu = CPU(args.variant, args.build_dir)
    test_main(cpu, 0)
    test_main(cpu, 97)
    test_keepalive(cpu)
    test_pager(cpu)
    test_listing_summary(cpu)
    test_search(cpu)
    test_listing_read_error(cpu)


if __name__ == '__main__':
    main()
