#!/usr/bin/env python3
"""Linked-TAP regressions and deterministic measurements for format_size / st_copy_n / CRT.

No ROM or physical device is emulated. CRT runs from __Start to a mocked _main;
the incoming BASIC state is SP, IY=$5C3A, IM1, and enabled interrupts. The real
frame-clock initializer and ISR run, but the ISR is explicitly called: external
interrupt delivery, contention, firmware and full application boot are untested.
Format and copy batches use identical harness overhead for every snapshot;
copy fixtures differ only in the argument-cleanup instructions required by ABI. Reported T-states include this fixed harness overhead.
"""
import argparse
from pathlib import Path

from test_transfer_cpu import CPU, ROOT, VARIANTS, word, cstr

TABLE, OUTPUT, SLOT, BATCH = 0x4800, 0x5100, 12, 128
STATE = 0x5010


def expected_size(value):
    if value >= 1048576:
        return f'{value >> 20}.{(((value & 0xFFFFF) >> 17) * 10) >> 3}MB'.encode()
    if value >= 1024:
        return f'{value >> 10}KB'.encode()
    return f'{value}B'.encode()


def format_batch(cpu, values):
    # sccz80 caller-cleaned: push long high, long low, then the buffer pointer.
    body = f'''    ld hl, {TABLE}
    ld ({STATE}), hl
    ld hl, {OUTPUT + 1}
    ld ({STATE + 2}), hl
    ld a, {len(values)}
    ld ({STATE + 4}), a
format_loop:
    ld hl, ({STATE})
    ld e, (hl)
    inc hl
    ld d, (hl)
    inc hl
    push de
    ld e, (hl)
    inc hl
    ld d, (hl)
    inc hl
    push de
    ld ({STATE}), hl
    ld hl, ({STATE + 2})
    push hl
    call _format_size
    pop bc
    pop bc
    pop bc
    ld hl, ({STATE + 2})
    ld de, {SLOT}
    add hl, de
    ld ({STATE + 2}), hl
    ld a, ({STATE + 4})
    dec a
    ld ({STATE + 4}), a
    jp nz, format_loop
'''
    def setup(mem):
        encoded = b''.join((v >> 16).to_bytes(2, 'little') +
                           (v & 65535).to_bytes(2, 'little') for v in values)
        mem[TABLE:TABLE + len(encoded)] = encoded
        mem[OUTPUT:OUTPUT + len(values) * SLOT] = b'\xA5' * (len(values) * SLOT)
    after = cpu.run(body, setup=setup)
    for index, value in enumerate(values):
        at = OUTPUT + index * SLOT
        expected = expected_size(value) + b'\0'
        assert after[at] == 0xA5, f'{value}: leading output guard'
        assert after[at + 1:at + 1 + len(expected)] == expected, \
            f'{value}: expected {expected!r}, got {bytes(after[at + 1:at + SLOT])!r}'
        assert after[at + 1 + len(expected):at + SLOT] == \
            b'\xA5' * (SLOT - 1 - len(expected)), f'{value}: trailing output guard'
    return cpu.cycles


def test_format(cpu):
    # Exhaust every integer which can reach a decimal conversion in each unit.
    values = set(range(1024))
    values.update(v << 10 for v in range(1, 1024))
    values.update(v << 20 for v in range(1, 4096))
    for boundary in (1024, 1048576, 0x100000000):
        values.update(v for v in (boundary - 1, boundary, boundary + 1)
                      if 0 <= v <= 0xFFFFFFFF)
    # Preserve the existing eighth-MB approximation, including its jump points.
    for whole in (1, 9, 10, 99, 100, 999, 1000, 4095):
        for eighth in range(9):
            boundary = (whole << 20) + (eighth << 17)
            values.update(v for v in (boundary - 1, boundary, boundary + 1)
                          if 1048576 <= v <= 0xFFFFFFFF)
    values = sorted(values)
    for start in range(0, len(values), BATCH):
        format_batch(cpu, values[start:start + BATCH])
    fixture = (0, 1, 9, 10, 99, 100, 1023, 1024, 1025, 10239, 10240,
               1048575, 1048576, 1179647, 1179648, 0xFFFFFFFF) * 8
    cycles = format_batch(cpu, fixture)
    print(f'PASS {cpu.variant}: format {len(values)} values; '
          f'128-call fixture={cycles} T (fixed harness included)')


def copy_batch(cpu, source, limits, abi):
    source_at, table, slot = 0x4800, 0x4A00, 258
    assert len(limits) <= 8, 'copy outputs must end before the harness at $5B00'
    cleanup = '    pop bc\n' * 3 if abi == 'caller' else ''
    body = f'''    ld ix, 0xB16B
    ld iy, 0x5C3A
    ld hl, {table}
    ld ({STATE}), hl
    ld a, {len(limits)}
    ld ({STATE + 2}), a
copy_loop:
    ld hl, ({STATE})
    ld e, (hl)
    inc hl
    ld d, (hl)
    inc hl
    push de
    ld de, {source_at}
    push de
    ld e, (hl)
    inc hl
    ld d, 0
    push de
    ld ({STATE}), hl
    call _st_copy_n
{cleanup}    push ix
    pop hl
    ld de, 0xB16B
    or a
    sbc hl, de
    jp nz, copy_bad_abi
    push iy
    pop hl
    ld de, 0x5C3A
    or a
    sbc hl, de
    jp nz, copy_bad_abi
    ld hl, 0
    add hl, sp
    ld de, {cpu.sp}
    or a
    sbc hl, de
    jp nz, copy_bad_abi
    ld a, ({STATE + 2})
    dec a
    ld ({STATE + 2}), a
    jp nz, copy_loop
    jp copy_done
copy_bad_abi:
    ld a, 1
    ld ({STATE + 3}), a
copy_done:
'''

    def setup(mem):
        mem[source_at - 1:source_at + len(source) + 2] = b'\xD7' + source + b'\0\xD7'
        encoded = b''.join((OUTPUT + index * slot + 1).to_bytes(2, 'little') +
                           bytes((limit,)) for index, limit in enumerate(limits))
        mem[table:table + len(encoded)] = encoded
        mem[OUTPUT:OUTPUT + len(limits) * slot] = b'\xA5' * (len(limits) * slot)
        mem[STATE + 3] = 0

    after = cpu.run(body, setup=setup)
    assert after[STATE + 3] == 0, 'st_copy_n must preserve IX/IY and balance SP per call'
    assert after[source_at - 1:source_at + len(source) + 2] == \
        b'\xD7' + source + b'\0\xD7', 'copy source/guards changed'
    for index, limit in enumerate(limits):
        at = OUTPUT + index * slot
        expected = source[:limit - 1] + b'\0' if limit else b''
        assert after[at] == 0xA5, f'copy max={limit}: leading output guard'
        assert after[at + 1:at + 1 + len(expected)] == expected, \
            f'copy max={limit}, source length={len(source)}: output/NUL'
        assert after[at + 1 + len(expected):at + slot] == \
            b'\xA5' * (slot - 1 - len(expected)), f'copy max={limit}: trailing output guard'
    return cpu.cycles


def test_copy(cpu, abi):
    if abi == 'callee':
        for name in ('_rb_read_block', 'rbr_min', 'rbr_zero'):
            assert (name in cpu.sym) == (cpu.variant != 'Spectranext'), \
                f'{cpu.variant}: unexpected ring-reader symbol availability: {name}'
    limits = (0, 1, 2, 3, 4, 12, 13, 48, 127, 255)
    sources = (b'', b'abc', bytes(65 + i % 26 for i in range(300)))
    cycles = 0
    for source in sources:
        for start in range(0, len(limits), 8):
            cycles += copy_batch(cpu, source, limits[start:start + 8], abi)
    print(f'PASS {cpu.variant}: st_copy_n {len(sources) * len(limits)} cases; '
          f'empty/short/long sources, output/NUL/guards, IX/IY/SP; '
          f'30-call fixture={cycles} T ({abi}-cleaned; fixed harness included)')


def snapshot(prefix, offset):
    return f'''    ld ({STATE + offset}), sp
    ld ({STATE + offset + 2}), iy
    ld a, i
    ld ({STATE + offset + 4}), a
    push af
    pop hl
    ld ({STATE + offset + 5}), hl
'''


def test_crt(cpu):
    sym = cpu.sym
    assert sym['__crt_model'] == 0, 'test expects the flat RAM CRT model'
    assert sym['__crt_enable_commandline'] == 0, 'unexpected main arguments'
    assert sym['__crt_interrupt_mode'] == 0xFFFFFFFF, 'expected inherited IM1'
    assert sym['__crt_org_vector_table'] == 0, 'unexpected CRT vector table'
    assert sym['__crt_enable_eidi'] == 1, 'expected CRT DI at main entry'
    assert sym['__crt_initialize_bss'] == 1, 'BSS initialization disabled'
    start, end = sym['__BSS_head'], sym['__BSS_UNINITIALIZED_head']
    assert start < end < cpu.sp - 528, 'BSS must not overlap guarded stack'
    data_start, data_end = sym['__data_compiler_head'], sym['__data_compiler_tail']
    initial_data = cpu.memory[data_start:data_end]
    for name, expected in (('_last_conn_state', 255), ('_force_status_redraw', 1)):
        assert cpu.memory[sym[name]] == expected, f'bad initialized fixture: {name}'
    incoming_sp = cpu.sp - 32
    body = f'''    ld sp, {incoming_sp}
    ld iy, 0x5C3A
    ld a, 0x55
    ld i, a
    im 1
    ei
    jp __Start
startup_done:
    di
    ld sp, {cpu.sp}
'''
    mocks = 'mock_main:\n' + snapshot('main', 0)
    has_clock = cpu.variant != 'Spectranext'
    if has_clock:
        # Read IFF2 using LD A,I immediately after the actual initializer.
        mocks += '    call _frame_clock_init\n' + snapshot('clock', 8)
        mocks += f'''    ld hl, (0xFCFF)
    ld (invoke_isr + 1), hl
    ld hl, 0xBEEF
invoke_isr:
    call 0
    ld ({STATE + 16}), hl
    ld ({STATE + 18}), iy
'''
    mocks += '    jp startup_done\n'

    def setup(mem):
        mem[start:end] = b'\xA5' * (end - start)
        mem[0xFCFE:0xFD02] = b'\xD7' * 4
        mem[0x5C78:0x5C7B] = bytes((255, 255, 0xA3))

    after = cpu.run(body, mocks, {'_main': 'mock_main'}, setup)
    assert word(after, STATE) == cpu.sp - 2, 'CRT main entry SP'
    assert word(after, STATE + 2) == 0x5C3A, 'CRT must preserve BASIC IY'
    assert after[STATE + 4] == 0x55, 'CRT must preserve inherited I'
    assert not after[STATE + 5] & 4, 'CRT main entry interrupts must be disabled'
    assert word(after, sym['__sp_or_ret']) == incoming_sp - 4, 'saved BASIC SP'
    for section in ('compiler', 'user'):
        lo, hi = sym[f'__bss_{section}_head'], sym[f'__bss_{section}_tail']
        assert after[lo:hi] == bytes(hi - lo), f'application BSS {section} not zero'
    assert after[data_start:data_end] == initial_data, 'initialized application data changed'
    if has_clock:
        assert word(after, STATE + 8) == cpu.sp - 2, 'frame init stack'
        assert word(after, STATE + 10) == 0x5C3A, 'frame init IY'
        assert after[STATE + 12] == 0xFC, 'frame init I register'
        assert after[STATE + 13] & 4, 'frame init must enable interrupts'
        assert word(after, 0xFCFF) == sym['frame_clock_isr'], 'IM2 vector'
        assert after[0xFCFE] == after[0xFD01] == 0xD7, 'vector guards'
        assert word(after, STATE + 16) == 0xBEEF, 'ISR must preserve HL'
        assert word(after, STATE + 18) == 0x5C3A, 'ISR must preserve IY'
        assert after[0x5C78:0x5C7B] == bytes((0, 0, 0xA3)), '16-bit FRAMES wrap'
        # CPU cannot read IM: assert the executed initializer contains IM 2.
        clock = sym['_frame_clock_init']
        isr = sym['frame_clock_isr']
        assert b'\xED\x5E' in cpu.memory[clock:isr], 'frame init IM 2 instruction'
    else:
        assert after[0xFCFE:0xFD02] == b'\xD7' * 4, 'Spectranext leaves IM2 vectors alone'
        assert after[0x5C78:0x5C7B] == bytes((255, 255, 0xA3)), 'CRT FRAMES unchanged'
    print(f'PASS {cpu.variant}: linked CRT to mocked main, poisoned BSS, data, '
          f'SP/IY/IFF2' + (', real frame init + called ISR' if has_clock else ', inherited ROM IM1') +
          f'; fixture={cpu.cycles} T (fixed harness included)')


def test_history(cpu):
    sym = cpu.sym
    assert not any(name.endswith('_cmd_copy') for name in sym), 'separate 80-byte command snapshot remains'
    draft, command = b'unsent draft', b'open ftp.example'

    def setup(mem):
        mem[sym['_history']:sym['_history']+160] = bytes(160)
        mem[sym['_history']:sym['_history']+4] = b'old\0'
        for name, value in (('_hist_head', 1), ('_hist_count', 1), ('_hist_pos', 255),
                            ('_line_len', len(draft)), ('_cursor_pos', len(draft)),
                            ('_caps_lock_mode', 0), ('_cursor_shift_held', 0)):
            mem[sym[name]] = value
        mem[sym['_line_buffer']:sym['_line_buffer']+len(draft)+1] = draft+b'\0'

    after = cpu.run('''    call _history_nav_up
    ld hl, _line_buffer
    ld de, 0x4800
    ld bc, 80
    ldir
    call _history_nav_down
''', setup=setup)
    assert cstr(after, 0x4800) == b'old'
    assert cstr(after, sym['_line_buffer']) == draft, 'DOWN lost the unsubmitted draft'
    assert after[sym['_hist_pos']] == 255

    # Execute the same shared-buffer copy as ENTER, then real input prompts.
    # Only external keyboard/timing and unrelated command/UI dispatch are mocked.
    for cancel in (False, True):
        mocks = f'''mock_ret:
    ret
mock_zero:
    ld hl, 0
    ret
mock_break:
    ld hl, {int(cancel)}
    ret
mock_key:
    ld hl, (0x5010)
    ld a, (hl)
    inc hl
    ld (0x5010), hl
    ld l, a
    ld h, 0
    ret
mock_parse:
    ld hl, keys
    ld (0x5010), hl
    ld hl, prompt
    push hl
    ld hl, 0x4800
    push hl
    ld hl, 19
    push hl
    ld hl, 0
    push hl
    call _prompt_input_zone
    pop bc
    pop bc
    pop bc
    pop bc
    ld (0x5040), hl
    ld hl, prompt
    push hl
    ld hl, 0x4820
    push hl
    ld hl, 31
    push hl
    ld hl, 1
    push hl
    call _prompt_input_zone
    pop bc
    pop bc
    pop bc
    pop bc
    ld (0x5042), hl
    ret
prompt:
    defb '>', 0
keys:
    defb "bob", 13, "pw", 13
'''
        patches = {name: 'mock_ret' for name in (
            '_main_puts2', '_main_newline', '_set_input_busy',
            '_check_connection_alive', '_wait_poll', '_net_poll', '_ui_flush_dirty')}
        patches.update({name: 'mock_zero' for name in ('_key_scan', '_key_shift_held', '_input_ss_poll')})
        patches.update({'_read_key': 'mock_key', '_key_break_down': 'mock_break', '_parse_command': 'mock_parse'})

        def command_setup(mem):
            setup(mem)
            # Hardware frame delivery is outside this CPU fixture: remove only
            # the prompt's inline EI/HALT wait, leaving its input loop intact.
            lo, hi = sym['_prompt_input_zone'], sym['_print_char_line']
            code = bytes(mem[lo:hi])
            assert code.count(b'\xFB\x76') == 1, 'expected one prompt frame wait'
            mem[lo:hi] = code.replace(b'\xFB\x76', b'\xF3\x00')
            mem[sym['_line_buffer']:sym['_line_buffer']+len(command)+1] = command+b'\0'
            mem[sym['_line_len']] = len(command)
            mem[sym['_hist_pos']] = 0  # ENTER also works on a recalled command.
            mem[0x4800:0x4840] = b'\xD5'*64

        after = cpu.run(f'''    ld hl, _line_buffer
    ld de, _temp_input
    ld bc, {len(command)+1}
    ldir
    ld hl, _temp_input
    call _run_command
''', mocks, patches, command_setup)
        assert cstr(after, sym['_temp_input']) == command, 'prompt destroyed command arguments'
        assert cstr(after, sym['_history']+40) == command, 'command history changed'
        assert after[sym['_hist_pos']] == 255 and after[sym['_line_len']] == 0
        assert cstr(after, sym['_line_buffer']) == b''
        for at, expected in ((0x4800, b'bob'), (0x4820, b'pw')):
            assert cstr(after, at) == (b'' if cancel else expected), 'login prompt result'
        assert (after[0x5040], after[0x5042]) == ((255, 255) if cancel else (3, 2))
    print(f'PASS {cpu.variant}: shared command/draft buffer, UP/DOWN restoration, '
          'recalled ENTER, real user/password prompts and BREAK; keyboard/frame wait/dispatch mocked')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', type=Path, default=ROOT / 'build')
    parser.add_argument('--variant', choices=VARIANTS, action='append')
    parser.add_argument('--only', choices=('format', 'copy', 'crt', 'history', 'all'), default='all')
    parser.add_argument('--copy-abi', choices=('callee', 'caller'), default='callee',
                        help='caller is only for measuring the frozen pre-change build')
    args = parser.parse_args()
    for variant in args.variant or VARIANTS:
        cpu = CPU(variant, args.build_dir)
        if args.only in ('format', 'all'):
            test_format(cpu)
        if args.only in ('copy', 'all'):
            test_copy(cpu, args.copy_abi)
        if args.only in ('crt', 'all'):
            test_crt(cpu)
        if args.only in ('history', 'all'):
            test_history(cpu)
    print('ALL OPTIMIZATION CPU TESTS PASSED (mocked main; no full boot/hardware proof)')


if __name__ == '__main__':
    main()
