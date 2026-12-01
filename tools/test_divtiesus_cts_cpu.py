#!/usr/bin/env python3
"""Linked ESP init and FTP completion against a one-byte, baud-paced UART.

Models the divTIESUS CPLD RX latch/RTS wait state. SD pauses run without UART
reads; ESP CTS either stops the wire or unchecked bytes are lost. No hardware.
"""
import argparse
from collections import deque
from pathlib import Path
import subprocess
import tempfile
import z80
from test_transfer_cpu import CPU, ENTRY, RESULT, tool, word

BUDGET, BYTE_TICKS, FRAME_TICKS, MARKER = 8_000_000, 304, 69888, 0xBEEF
CTS_CMD = b'AT+UART_CUR=115200,8,1,0,2'
MODE_CMD, RECV_CMD = b'AT+CIPMODE=0', b'AT+CIPRECVMODE=0'


class Modem:
    def __init__(self, clock, initial_cts=False, reject_cts=False, replies=None):
        self.clock, self.cts, self.reject_cts = clock, initial_cts, reject_cts
        self.reg, self.waiting, self.next_at = 0, None, 0
        self.queue, self.tx, self.commands = deque(), bytearray(), []
        self.dropped = 0
        self.replies = replies or {}
        self.waits = 0

    def receive(self):
        now = self.clock()
        if self.cts:
            if self.waiting is None and self.queue and now >= self.next_at:
                self.waiting = self.queue.popleft()
        else:
            while self.queue and now >= self.next_at:
                value = self.queue.popleft()
                if self.waiting is None:
                    self.waiting = value
                else:
                    self.dropped += 1
                self.next_at += BYTE_TICKS

    def feed(self, data, delay=0):
        self.receive()
        if not self.queue:
            self.next_at = self.clock() + BYTE_TICKS + delay
        self.queue.extend(data)

    def inp(self, port):
        if port != 0xFD3B:
            return 0xFF
        self.receive()
        if self.reg == 0xC7:
            return 0x80 if self.waiting is not None else 0
        assert self.reg == 0xC6 and self.waiting is not None
        value, self.waiting = self.waiting, None
        if self.cts:
            self.next_at = self.clock() + BYTE_TICKS
        return value

    def out(self, port, value):
        if port == MARKER:
            self.dropped = 0
            payload = b'226 Directory send OK.\r\n'
            self.feed(f'+IPD,0,{len(payload)}:'.encode()+payload)
        elif port == 0xFC3B:
            self.reg = value
        elif port == 0xFD3B:
            assert self.reg == 0xC6
            self.tx.append(value)
            if self.tx.endswith(b'\r\n'):
                cmd = bytes(self.tx).strip()
                self.commands.append(cmd)
                self.tx.clear()
                if cmd == CTS_CMD:
                    self.cts = not self.reject_cts
                    self.feed(b'\r\nERROR\r\n' if self.reject_cts else b'\r\nOK\r\n')
                else:
                    reply, delay = self.replies.get(cmd, (b'\r\nOK\r\n', 0))
                    self.feed(reply, delay)
        else:
            raise AssertionError(f'unexpected port {port:04x}')


def exercise(cpu, initial_cts=False, reject_cts=False, replies=None, stale=False, cancel=False, tx_failed=False):
    defs = '\n'.join(f'DEFC {k} = {v}' for k,v in cpu.sym.items())
    asm = f"""SECTION code_user
ORG {ENTRY}
{defs}
entry:
    di
    ld sp, {cpu.sp}
    call _esp_reset_modes
    ld ({RESULT+6}), hl
    ld a, 0x80
    ld (_ev_flags), a
    ld bc, {MARKER}
    ld a, 1
    out (c), a
    ld bc, 6000
sd_pause:
    dec bc
    ld a, b
    or c
    jr nz, sd_pause
    call _ftp_transfer_end
    ld ({RESULT}), hl
    ld ({RESULT+2}), sp
    jp 0
"""
    with tempfile.TemporaryDirectory(prefix='bs-cts-') as tmp:
        tmp=Path(tmp)
        (tmp/'h.asm').write_text(asm)
        r=subprocess.run([tool('z88dk-z80asm'), '-b', '-o'+str(tmp/'h.bin'), str(tmp/'h.asm')], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout+r.stderr
        machine=z80.Z80Machine()
        machine.memory[:]=cpu.memory
        code=(tmp/'h_code_user.bin').read_bytes()
        assert ENTRY+len(code) <= 24000
        machine.memory[ENTRY:ENTRY+len(code)]=code
        for name in ('_wait_frames', '_wait_poll'):
            machine.memory[cpu.sym[name]]=0xC9
        for first,last in (('_ftp_wait_reply','_ftp_command'), ('_wait_for_string','_probe_esp')):
            for at in range(cpu.sym[first],cpu.sym[last]-1):
                if bytes(machine.memory[at:at+2]) == b'\xfb\x76':
                    machine.memory[at:at+2]=b'\0\0'
        machine.pc=ENTRY
        machine.set_breakpoint(0)
        waits = set()
        if '_esp_mode_command' in cpu.sym:
            for at in range(cpu.sym['_esp_mode_command'], cpu.sym['_esp_reset_modes']-1):
                if bytes(machine.memory[at:at+2]) == b'\xfb\x76':
                    waits.add(at)
                    machine.set_breakpoint(at)
        machine.ticks_to_stop=BUDGET
        waited_ticks = 0
        modem=Modem(lambda: BUDGET-machine.ticks_to_stop+waited_ticks,
                    initial_cts, reject_cts, replies)
        if stale:
            at = cpu.sym['_ring_buffer']
            machine.memory[at:at+4] = b'OK\r\n'
            machine.memory[cpu.sym['_rb_head']:cpu.sym['_rb_head']+2] = b'\x04\x00'
        if tx_failed:
            machine.memory[cpu.sym['_uart_tx_failed']] = 1
        machine.set_input_callback(lambda port: 0 if cancel and port & 255 == 254 else modem.inp(port))
        machine.set_output_callback(modem.out)
        while machine.pc and machine.ticks_to_stop:
            machine.run()
            if machine.pc in waits:
                machine.pc += 2
                waited_ticks += FRAME_TICKS
                modem.waits += 1
                frame = (word(machine.memory, 0x5C78) + 1) & 65535
                machine.memory[0x5C78:0x5C7A] = frame.to_bytes(2, 'little')
        assert machine.pc == 0, 'linked program did not return'
        mem=bytes(machine.memory)
        assert word(mem,RESULT+2)==cpu.sp, 'stack imbalance'
        return word(mem,RESULT), word(mem,RESULT+6), modem


def test_init_failure(cpu):
    mocks = 'mock_ret:\n    ret\nmock_zero:\n    ld hl, 0\n    ret\n'
    patches = {'_esp_reset_modes': 'mock_zero', '_ay_uart_ready': 'mock_zero'}
    for name in ('_ay_uart_init','_wait_frames','_uart_flush_rx',
                 '_uart_send_string','_main_puts','_main_print','_draw_status_bar'):
        if name in cpu.sym:
            patches[name] = 'mock_ret'
    for name in ('_smart_init','_full_initialization_sequence'):
        def setup(mem):
            mem[cpu.sym['_connection_state']] = 3
        mem=cpu.run(f'    call {name}\n',mocks,patches,setup)
        assert mem[cpu.sym['_connection_state']]==0, f'{name} ignored failed CTS setup'
    print('PASS divTiesus: boot and !INIT stop after rejected CTS setup')


def test_mode_replies(cpu):
    cases = (
        ('fast echo/URC', {MODE_CMD: (MODE_CMD+b'\r\nWIFI GOT IP\r\nOK\r\n', 0)}, 1),
        ('delayed OK', {MODE_CMD: (b'OK\r\n', 8*FRAME_TICKS)}, 1),
        ('legacy receive mode', {RECV_CMD: (b'ERROR\r\n', 0)}, 1),
        ('mode rejected', {MODE_CMD: (b'ERROR\r\n', 0)}, 0),
        ('mode silence', {MODE_CMD: (b'', 0)}, 0),
        ('receive silence', {RECV_CMD: (b'', 0)}, 0),
        ('URC contains OK', {MODE_CMD: (b'NOT OK\r\n', 0)}, 0),
    )
    for label, replies, expected in cases:
        _, configured, modem = exercise(cpu, replies=replies, stale=True)
        assert configured == expected, label
        assert modem.dropped == 0, label
        if label == 'fast echo/URC':
            assert modem.waits < 10, 'available replies must not cost ten fixed frames'
        if label == 'mode rejected' or label == 'mode silence' or label == 'URC contains OK':
            assert RECV_CMD not in modem.commands, label
    # Legacy ESP-AT rejects CIPMODE writes with CIPMUX=1, including writes of 0.
    query = b'AT+CIPMODE?'
    for reply, expected in (
        (b'+CIPMODE:0\r\nOK\r\n', 1),
        (b'+CIPMODE:1\r\nOK\r\n', 0),
        (b'+CIPMODE:0\r\nERROR\r\n', 0),
        (b'+CIPMODE:0\r\n', 0),
        (b'OK\r\n', 0),
        (b'echo +CIPMODE:0\r\nOK\r\n', 0),
    ):
        replies = {MODE_CMD: (b'ERROR\r\n', 0), query: (reply, 0)}
        _, configured, modem = exercise(cpu, replies=replies)
        assert configured == expected, (reply, configured, modem.commands)
        assert modem.commands == [CTS_CMD, MODE_CMD, query] + ([RECV_CMD] if expected else [])
    for options in ({'cancel': True}, {'tx_failed': True}):
        _, configured, _ = exercise(cpu, **options)
        assert configured == 0, options
    print('PASS divTiesus: fast/delayed/legacy AT replies, stale OK, timeout, BREAK and UART failure')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--build-dir',type=Path)
    p.add_argument('--expect-missing-cts',action='store_true')
    args=p.parse_args()
    cpu=CPU('divTiesus',args.build_dir)
    for initially_enabled in (False,True):
        code,configured,modem=exercise(cpu,initially_enabled)
        print('initial CTS=',initially_enabled,'final=',code,'dropped=',modem.dropped,'commands=',modem.commands,flush=True)
        assert code == (0 if args.expect_missing_cts and not initially_enabled else 226)
        if not args.expect_missing_cts:
            assert modem.cts and modem.dropped==0 and configured==1
    if not args.expect_missing_cts:
        code,configured,modem=exercise(cpu,reject_cts=True)
        assert configured==0 and not modem.cts, 'rejected CTS setup must fail init'
        print('PASS divTiesus: CTS setup rejected explicitly')
        test_init_failure(cpu)
        test_mode_replies(cpu)


if __name__ == '__main__':
    main()
