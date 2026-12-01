// ============================================================================
// net_esp.c - Classic transport: ESP8266 AT firmware over UART (CIPMUX=1)
// ============================================================================
// Link 0 = FTP control, link 1 = PASV data.
//
// The ESP interleaves three things on one byte stream:
//   "+IPD,<link>,<len>:<len payload bytes>"   socket payload
//   "OK", "ERROR", "SEND OK", "n,CONNECT", "n,CLOSED", ...   AT lines
//   "> "                                         CIPSEND prompt
// dm_process() demultiplexes it: link-0 payload is assembled into reply lines
// (rx_line), link-1 payload is left in the ring for net_data_read() to copy
// out in blocks, and AT lines become event flags. Before this layer each
// command parsed "+IPD" framing on its own with strstr() over the whole line,
// which matched reply codes inside the length field, lost replies that were
// not the first line of an IPD frame, and let the CIPSEND prompt wait swallow
// socket payload.
// ============================================================================

static const char S_CRLF[]      = "\r\n";
static const char S_AT_CIPMUX[] = "AT+CIPMUX=1\r\n";
// Another ESP program can leave the module in transparent mode (CIPMODE=1,
// which also blocks CIPMUX=1) or in passive receive mode (CIPRECVMODE=1:
// "+IPD,<id>,<len>" arrives without the data, which then waits for
// AT+CIPRECVDATA). BridgeZX on the Next uses passive mode. Both settings are
// volatile, so they are forced back on every bring-up; firmware without
// CIPRECVMODE answers ERROR, which is harmless here.
static const char S_AT_MODES[]  = "AT+CIPMODE=0\r\n";
static const char S_AT_RECV[]   = "AT+CIPRECVMODE=0\r\n";
static const char S_ATE0[]      = "ATE0\r\n";
static const char S_AT[]        = "AT\r\n";
static const char S_ERROR[]     = "ERROR";

// ============================================================================
// RAW UART HELPERS (used only before a TCP link exists)
// ============================================================================

static void rb_flush(void)
{
    uint16_t max = 500;
    while (ay_uart_ready() && max > 0) {
        ay_uart_read();
        max--;
    }
    rb_head = rb_tail = 0;
}

static void uart_flush_rx(void)
{
    uint8_t max_wait = 255;
    uint8_t max_bytes = 255;

    while (max_bytes > 0) {
        if (ay_uart_ready()) {
            ay_uart_read();
            max_bytes--;
            max_wait = 100;
        } else {
            if (max_wait == 0) break;
            max_wait--;
        }
    }
}

static void uart_flush_hard(void)
{
    wait_frames(2);
    uart_flush_rx();
    HALT();
    uart_flush_rx();
}

static void esp_send_at(const char *cmd) __z88dk_fastcall
{
    uart_send_string(cmd);
    uart_send_string(S_CRLF);
}

static uint8_t try_read_line(void)
{
    uart_drain_to_buffer();
    return try_read_line_nodrain();
}

// Raw line wait used by the AT bring-up sequence
static uint8_t wait_for_string(const char *expected, uint16_t max_frames)
{
    uint16_t frames = 0;

    rx_pos = 0;
    rx_overflow = 0;

    while (frames < max_frames) {
        HALT();
        if (key_break_down()) return 0;

        if (try_read_line()) {
            if (strstr(rx_line, "FAIL") != NULL) return 0;
            if (rx_line[0] == 'E' && rx_line[1] == 'R' && rx_line[2] == 'R') return 0;
            if (strstr(rx_line, expected) != NULL) return 1;
        }
        frames++;
    }
    return 0;
}

// ============================================================================
// ESP BRING-UP
// ============================================================================

static uint8_t probe_esp(void)
{
    uint8_t tries;
    uint16_t timeout;

    for (tries = 0; tries < 3; tries++) {
        rb_head = rb_tail = 0;
        rx_pos = 0;
        uart_flush_hard();

        uart_send_string(S_AT);

        for (timeout = 0; timeout < FRAMES_1S; timeout++) {
            if (try_read_line()) {
                if (strcmp(rx_line, S_OK) == 0) return 1;
                if (strstr(rx_line, S_ERROR) != NULL) return 1;
            }
            wait_frames(1);
        }
    }
    return 0;
}

static uint8_t check_wifi_connection(void)
{
    uint16_t frames = 0;
    int16_t c;
    uint8_t dot_count = 0;
    uint8_t digit_count = 0;
    uint8_t first_digit = 0;
    uint8_t found_ip = 0;
    uint8_t got_ok = 0;

    uart_flush_rx();
    uart_send_string("AT+CIFSR\r\n");

    while (frames < 200 && !found_ip && !got_ok) {
        HALT();

        if (key_break_down()) {
            uart_flush_rx();
            return 2;
        }

        uart_drain_to_buffer();

        while ((c = rb_pop()) != -1) {
            if (c == 'O') {
                int16_t c2 = rb_pop();
                if (c2 == 'K') { got_ok = 1; break; }
                continue;
            }

            if (c >= '1' && c <= '9' && digit_count == 0) {
                uint8_t ip_idx = 0;

                first_digit = c;
                wifi_client_ip[ip_idx++] = (char)c;
                digit_count = 1;
                dot_count = 0;

                while ((c = rb_pop()) != -1) {
                    if (c >= '0' && c <= '9') {
                        if (ip_idx < 15) wifi_client_ip[ip_idx++] = (char)c;
                        digit_count++;
                    } else if (c == '.') {
                        if (ip_idx < 15) wifi_client_ip[ip_idx++] = (char)c;
                        dot_count++;
                        digit_count = 0;
                    } else {
                        break;
                    }
                }

                wifi_client_ip[ip_idx] = 0;

                if (dot_count == 3 && first_digit != '0') {
                    found_ip = 1;
                    break;
                }

                digit_count = 0;
                dot_count = 0;
            }
        }

        frames++;
    }

    uart_flush_rx();
    return found_ip ? 1 : 0;
}

// Each command consumes its own terminal reply before the next one is sent.
// ERROR is distinct from silence: old firmware lacks CIPRECVMODE.
static uint8_t esp_mode_command(const char *cmd, const char *expected) __z88dk_callee
{
    uint16_t start;

    uart_flush_rx();
    rb_head = rb_tail = 0;
    rx_pos = rx_overflow = 0;
    uart_send_string(cmd);
    start = FRAME_CLOCK;
    while ((uint16_t)(FRAME_CLOCK - start) < FRAMES_1S) {
        if (uart_tx_failed || key_break_down()) return 0;
        if (try_read_line()) {
            if (strcmp(rx_line, S_OK) == 0) return expected == NULL;
            if (expected && strcmp(rx_line, expected) == 0) expected = NULL;
            if (strcmp(rx_line, S_ERROR) == 0) return 2;
            if (strcmp(rx_line, "FAIL") == 0) return 0;
        } else HALT();
    }
    return 0;
}

static uint8_t esp_reset_modes(void)
{
    uint8_t result;

#ifdef DIVMMC_UART
    // The one-byte RX latch needs ESP CTS during SD and screen pauses.
    if (esp_mode_command("AT+UART_CUR=115200,8,1,0,2\r\n", NULL) != 1) {
        fail("Cannot enable UART CTS");
        return 0;
    }
#endif
    result = esp_mode_command(S_AT_MODES, NULL);
    if (result == 2) {
        // Older firmware rejects CIPMODE writes while multiplexing is enabled.
        if (esp_mode_command("AT+CIPMODE?\r\n", "+CIPMODE:0") != 1) {
            fail("Cannot verify CIPMODE=0");
            return 0;
        }
    } else if (result != 1) {
        fail("CIPMODE=0 failed");
        return 0;
    }
    if (!esp_mode_command(S_AT_RECV, NULL)) {
        fail("CIPRECVMODE=0 failed");
        return 0;
    }
    return 1;
}

static uint8_t setup_ftp_mode(void)
{
    while (ay_uart_ready()) ay_uart_read();

    uart_send_string(S_ATE0);
    wait_frames(10);
    uart_flush_rx();

    if (!esp_reset_modes()) return 0;

    uart_send_string(S_AT_CIPMUX);
    wait_frames(10);
    uart_flush_rx();
    rb_head = rb_tail = 0;
    return 1;
}

static void status_result(const char *msg, uint8_t attr)
{
    main_puts(" ");
    current_attr = attr;
    main_print(msg);
}

static void dm_reset(void);

static void full_initialization_sequence(void)
{
    uint8_t wifi_result;

    current_attr = ATTR_LOCAL;
    main_print("Full initialization.");

    ay_uart_init();             // also clears the TX fail-stop latch
    if (!setup_ftp_mode()) {
        connection_state = STATE_DISCONNECTED;
        draw_status_bar();
        return;
    }
    uart_send_string("AT+CIPCLOSE=5\r\n");   // links left open by a failed session
    wait_frames(5);
    uart_flush_rx();

    main_puts("Probing ESP.");

    if (!probe_esp()) {
        status_result("ESP not responding!", ATTR_ERROR);
        connection_state = STATE_DISCONNECTED;
        draw_status_bar();
        return;
    }

    status_result(S_OK, ATTR_RESPONSE);

    current_attr = ATTR_LOCAL;
    main_print(S_CHECKING);

    wifi_result = check_wifi_connection();
    if (wifi_result == 1) {
        current_attr = ATTR_RESPONSE;
        main_print("WiFi connected");
        connection_state = STATE_WIFI_OK;
    } else if (wifi_result == 2) {
        current_attr = ATTR_ERROR;
        main_print(S_CANCEL);
        connection_state = STATE_DISCONNECTED;
    } else {
        current_attr = ATTR_ERROR;
        main_print(S_NO_WIFI);
        connection_state = STATE_DISCONNECTED;
    }
    dm_reset();
    draw_status_bar();
}

static void smart_init(void)
{
    uint16_t frames;

    current_attr = ATTR_LOCAL;
    main_puts("Initializing.");

    ay_uart_init();

    wait_frames(10);
    uart_flush_rx();

    uart_send_string("+++");
    wait_frames(55);
    uart_flush_rx();

    uart_send_string(S_ATE0);
    wait_frames(5);
    uart_flush_rx();

    uart_send_string("AT+CIPSERVER=0\r\n");
    wait_frames(5);
    uart_flush_rx();

    uart_send_string("AT+CIPCLOSE=5\r\n");
    wait_frames(5);
    uart_flush_rx();

    if (!esp_reset_modes()) {
        connection_state = STATE_DISCONNECTED;
        draw_status_bar();
        return;
    }

    uart_send_string(S_AT_CIPMUX);
    wait_frames(5);
    uart_flush_rx();

    uart_send_string(S_AT);

    rx_pos = 0;

    for (frames = 0; frames < 150; frames++) {
        HALT();
        if (try_read_line()) {
            if (rx_line[0] == 'O' && rx_line[1] == 'K') {
                status_result(S_OK, ATTR_RESPONSE);
                goto esp_ok;
            }
        }
    }

    status_result(uart_tx_failed ? "No UART" : "FAIL", ATTR_ERROR);
    connection_state = STATE_DISCONNECTED;
    draw_status_bar();
    return;

esp_ok:
    current_attr = ATTR_LOCAL;
    main_puts(S_CHECKING);

    uart_flush_rx();
    uart_send_string("AT+CWJAP?\r\n");

    if (wait_for_string("+CWJAP:", 200)) {
        status_result(S_OK, ATTR_RESPONSE);
        check_wifi_connection();
        connection_state = STATE_WIFI_OK;
    } else {
        status_result(S_NO_WIFI, ATTR_ERROR);
        connection_state = STATE_DISCONNECTED;
    }

    dm_reset();
    draw_status_bar();
}

// ============================================================================
// IPD DEMULTIPLEXER
// ============================================================================

#define DM_LINE 0   // between frames: AT lines and "+IPD" headers
#define DM_CTRL 1   // inside a link-0 frame
#define DM_DATA 2   // inside a link-1 frame

#define EV_OK      0x01
#define EV_ERROR   0x02
#define EV_PROMPT  0x04
#define EV_SENT    0x08
#define EV_CONN0   0x10
#define EV_CONN1   0x20
#define EV_CLOSED0 0x40
#define EV_CLOSED1 0x80

static uint8_t  dm_state;
static uint16_t dm_left;        // payload bytes left in the current frame
static uint8_t  dm_hpos;
static char     dm_hdr[24];     // out-of-frame line (truncated, enough to classify)
static uint8_t  dm_discard;     // drop link-1 payload (after net_data_close)
static uint8_t  ev_flags;
static uint8_t  ctrl_ready;     // rx_line holds a complete, unread reply line
static uint8_t  send_pending;   // CIPSEND issued, "SEND OK" not seen yet
// AT command line. Never tx_buffer: callers keep FTP commands and UI text
// there across transport calls (e.g. "RETR x" survives PASV + CIPSTART).
static char     at_buffer[80];  // CIPSTART with a 47-char host (parse_command arg1)

static void dm_reset(void)
{
    dm_state = DM_LINE;
    dm_left = 0;
    dm_hpos = 0;
    dm_discard = 0;
    ev_flags = 0;
    ctrl_ready = 0;
    send_pending = 0;
    rx_pos = 0;
    rx_overflow = 0;
}

// Out-of-frame line complete: turn AT responses into events
static void dm_classify(void)
{
    char *h = dm_hdr;

    if ((h[0] == '0' || h[0] == '1') && h[1] == ',') {
        uint8_t s = (uint8_t)(h[0] - '0');
        if (h[2] == 'C' && h[3] == 'L') {                 // n,CLOSED
            ev_flags |= s ? EV_CLOSED1 : EV_CLOSED0;
            return;
        }
        if (h[2] == 'C' && h[3] == 'O') {                 // n,CONNECT[ FAIL]
            if (h[9] == ' ') ev_flags |= EV_ERROR;
            else ev_flags |= s ? EV_CONN1 : EV_CONN0;
            return;
        }
    }
    if (h[0] == 'O' && h[1] == 'K' && h[2] == 0) { ev_flags |= EV_OK; return; }
    if (h[0] == 'S' && h[1] == 'E' && h[5] == 'O') { ev_flags |= EV_SENT; return; }   // SEND OK
    if (strstr(h, S_ERROR) || strstr(h, "FAIL") ||
        (h[0] == 'l' && h[1] == 'i' && h[2] == 'n')) {    // "link is not valid"
        ev_flags |= EV_ERROR;
    }
}

// One link-0 payload byte into the reply-line assembler
static void dm_ctrl_byte(uint8_t c) __z88dk_fastcall
{
    if (c == '\r') return;
    if (c == '\n') {
        if (rx_pos) {                       // overlong lines arrive truncated
            rx_line[rx_pos] = 0;
            ctrl_ready = 1;
        }
        rx_pos = 0;
        rx_overflow = 0;
        return;
    }
    // AT-event waits may replace unread lines; normal polling stops at each
    // complete control line until net_ctrl_line() consumes it.
    if (rx_pos == 0) ctrl_ready = 0;
    if (rx_pos < sizeof(rx_line) - 1) rx_line[rx_pos++] = (char)c;
    else rx_overflow = 1;
}

// One out-of-frame byte
static void dm_line_byte(uint8_t c) __z88dk_fastcall
{
    if (c == '\r') return;
    if (c == '\n') {
        dm_hdr[dm_hpos] = 0;
        if (dm_hpos) dm_classify();
        dm_hpos = 0;
        return;
    }
    if (dm_hpos == 0) {
        if (c == ' ') return;
        if (c == '>') { ev_flags |= EV_PROMPT; return; }
    }
    if (c == ':' && dm_hpos >= 7 && dm_hdr[0] == '+' && dm_hdr[1] == 'I' &&
        dm_hdr[3] == 'D' && dm_hdr[4] == ',') {
        char *p = dm_hdr + 7;               // "+IPD,n," -> length
        dm_hdr[dm_hpos] = 0;
        dm_left = parse_decimal(&p);
        dm_hpos = 0;
        if (dm_left) dm_state = (dm_hdr[5] == '1') ? DM_DATA : DM_CTRL;
        return;
    }
    if (dm_hpos < sizeof(dm_hdr) - 1) dm_hdr[dm_hpos++] = (char)c;
}

#ifdef BITSTREAM_DEBUG_RX
// Diagnostic build (EXTRA_CFLAGS=-DBITSTREAM_DEBUG_RX): the last 256 bytes the
// demultiplexer consumed since OPEN, dumped when the banner times out.
#ifdef BITSTREAM_NEXT
extern uint8_t  uart_dbg_status;
extern uint16_t uart_dbg_bytes;
#endif
static uint8_t  dbg_rx[256];
static uint8_t  dbg_pos;
static uint16_t dbg_total;
#define DBG_RX(c) do { dbg_rx[dbg_pos++] = (uint8_t)(c); dbg_total++; } while (0)

static void net_debug_dump(void)
{
    static char row[65];
    uint16_t n = dbg_total < 256 ? dbg_total : 256;
    uint8_t i = (uint8_t)(dbg_pos - (uint8_t)n);
    uint8_t col = 0;
    char *p = tx_buffer;

    p = str_append(p, "RX ");
    p = u16_to_dec(p, dbg_total);
    p = str_append(p, " ev=");
    p = u16_to_dec(p, ev_flags);
    p = str_append(p, " st=");
    p = u16_to_dec(p, dm_state);
    p = str_append(p, " left=");
    p = u16_to_dec(p, dm_left);
    p = str_append(p, " rdy=");
    p = u16_to_dec(p, ctrl_ready);
    p = str_append(p, " rb=");
    p = u16_to_dec(p, rb_head);
    p = char_append(p, '/');
    p = u16_to_dec(p, rb_tail);
#ifdef BITSTREAM_NEXT
    p = str_append(p, " us=");
    p = u16_to_dec(p, uart_dbg_status);
    p = str_append(p, " n=");
    u16_to_dec(p, uart_dbg_bytes);
#endif
    current_attr = ATTR_LOCAL;
    main_print(tx_buffer);
    while (n--) {
        uint8_t c = dbg_rx[i++];
        if (c == '\r') c = '<';
        else if (c == '\n') c = '/';
        else if (c < 32 || c > 126) c = '.';
        row[col++] = (char)c;
        if (col == 64 || !n) {
            row[col] = 0;
            main_print(row);
            col = 0;
        }
    }
}
#else
#define DBG_RX(c)
#endif

// Ring empty: on a hardware UART pull more if the line is still busy.
// Returns 0 when there is nothing left to parse.
static uint8_t dm_refill(void)
{
#ifdef HW_UART
    if (ay_uart_ready()) {
        uart_drain_to_buffer();
        return 1;
    }
#endif
    return 0;
}

// Drain the UART and consume the ring up to the next link-1 payload byte
// (which stays in the ring for net_data_read).
// A long multi-line reply (ftp.gnu.org: ~1 KB for CWD or PASS) arrives
// faster than one drain per call can take it; parsing it from the ring
// in C also takes time. The UART is therefore drained again every 32 parsed
// bytes and whenever the ring runs dry, so its FIFO never overflows (a lost
// byte desynchronises the +IPD framing for the rest of the session).
static void dm_process(uint8_t stop_at_reply) __z88dk_fastcall
{
    int16_t c;
    uint8_t n = 0;

    uart_drain_to_buffer();
    while (1) {
#ifdef HW_UART
        if (!(++n & 31)) uart_drain_to_buffer();
#endif
        if (uart_tx_failed) {
            ev_flags = EV_ERROR;
            ctrl_ready = 0;
            return;
        }
        if (stop_at_reply && ctrl_ready) return;
        if (dm_state == DM_DATA) {
            if (!dm_discard) return;
            c = rb_pop();
            if (c < 0) {
                if (dm_refill()) continue;
                return;
            }
            DBG_RX(c);
            if (--dm_left == 0) dm_state = DM_LINE;
            continue;
        }
        c = rb_pop();
        if (c < 0) {
            if (dm_refill()) continue;
            return;
        }
        DBG_RX(c);
        if (dm_state == DM_CTRL) {
            dm_ctrl_byte((uint8_t)c);
            if (--dm_left == 0) dm_state = DM_LINE;
        } else {
            dm_line_byte((uint8_t)c);
        }
    }
}

// Wait for an AT event. Returns 1 when one of `mask` arrived, 0 on ERROR,
// timeout, BREAK or transport failure.
static uint8_t esp_wait_ev(uint8_t mask, uint16_t frames)
{
    while (frames--) {
        dm_process(0);
        if (ev_flags & mask) return 1;
        if ((ev_flags & EV_ERROR) || uart_tx_failed) return 0;
        if (key_break_down()) return 0;
        HALT();
    }
    return 0;
}

// CIPSEND prompt: never abandoned on BREAK. Once AT+CIPSEND=n is out, the
// ESP waits for exactly n payload bytes; leaving here early would make the
// next AT command the FTP server's input.
static uint8_t esp_wait_prompt(void)
{
    uint8_t frames = 150;
    while (frames--) {
        dm_process(0);
        if (ev_flags & EV_PROMPT) return 1;
        if ((ev_flags & EV_ERROR) || uart_tx_failed) return 0;
        HALT();
    }
    return 0;
}

// Before a new AT command: let an outstanding CIPSEND finish ("busy s...")
static void esp_settle(void)
{
    if (send_pending) {
        send_pending = 0;
        esp_wait_ev(EV_SENT, 25);
    }
    ev_flags &= (uint8_t)~(EV_OK | EV_ERROR | EV_PROMPT | EV_SENT);
}

static uint8_t esp_tcp_connect(uint8_t sock, const char *host, uint16_t port)
{
    uint8_t ev = sock ? EV_CONN1 : EV_CONN0;

    esp_settle();
    ev_flags &= (uint8_t)~(sock ? (EV_CONN1 | EV_CLOSED1) : (EV_CONN0 | EV_CLOSED0));
    {
        char *p = at_buffer;
        p = str_append(p, "AT+CIPSTART=");
        p = u16_to_dec(p, (uint16_t)sock);
        p = str_append(p, ",\"TCP\",\"");
        p = str_append(p, host);
        p = str_append(p, "\",");
        p = u16_to_dec(p, port);
    }
    esp_send_at(at_buffer);
    if (!esp_wait_ev(ev, 500)) return 0;
    esp_wait_ev(EV_OK, 25);         // let CIPSTART finish: next command gets "busy p..." otherwise
    return 1;
}

static void esp_tcp_close(uint8_t sock) __z88dk_fastcall
{
    esp_settle();
    {
        char *p = at_buffer;
        p = str_append(p, "AT+CIPCLOSE=");
        p = u16_to_dec(p, (uint16_t)sock);
    }
    esp_send_at(at_buffer);
    esp_wait_ev(EV_OK, 100);
    ev_flags |= sock ? EV_CLOSED1 : EV_CLOSED0;
}

static uint8_t esp_tcp_send(uint8_t sock, const char *data, uint16_t len)
{
    if (uart_tx_failed) return 0;
    esp_settle();
    {
        char *p = at_buffer;
        p = str_append(p, "AT+CIPSEND=");
        p = u16_to_dec(p, (uint16_t)sock);
        p = char_append(p, ',');
        p = u16_to_dec(p, len);
    }
    esp_send_at(at_buffer);
    if (!esp_wait_prompt()) return 0;

    ay_uart_send_block((void *)data, len);
    send_pending = 1;
    return !uart_tx_failed;
}

// ============================================================================
// SEAM IMPLEMENTATION
// ============================================================================

static void net_boot(void) { smart_init(); }

static void net_reinit(void) { full_initialization_sequence(); }

static void net_poll(void) { dm_process(1); }

static uint8_t net_ctrl_open(const char *host, uint16_t port)
{
#ifdef BITSTREAM_DEBUG_RX
    dbg_total = 0;
#ifdef BITSTREAM_NEXT
    uart_dbg_status = 0;
    uart_dbg_bytes = 0;
#endif
#endif
    uart_flush_rx();
    rb_head = rb_tail = 0;
    dm_reset();
    return esp_tcp_connect(0, host, port);
}

static void net_ctrl_close(void)
{
    esp_tcp_close(0);
    rb_flush();
    dm_reset();
}

static uint8_t net_ctrl_send(const char *data, uint16_t len)
{
    return esp_tcp_send(0, data, len);
}

static char *net_ctrl_line(void)
{
    dm_process(1);
    if (!ctrl_ready) return NULL;
    ctrl_ready = 0;
    return rx_line;
}

static void net_ctrl_discard(void)
{
    while (net_ctrl_line() != NULL) {}
    // The ESP writes a +IPD frame in one go, so a frame still open while the
    // line is idle means bytes were lost: resynchronise on the next header
    // instead of swallowing every later reply as payload.
    if ((dm_state == DM_CTRL || (dm_state == DM_DATA && dm_discard)) &&
        rb_head == rb_tail && !ay_uart_ready()) {
        dm_state = DM_LINE;
        dm_left = 0;
        dm_hpos = 0;
        rx_pos = 0;
    }
}

static uint8_t net_ctrl_lost(void)
{
    return (ev_flags & EV_CLOSED0) || uart_tx_failed;
}

static uint8_t net_data_open(const char *ip, uint16_t port)
{
    dm_discard = 0;
    return esp_tcp_connect(1, ip, port);
}

static void net_data_close(void)
{
    dm_discard = 1;                     // skip whatever link-1 payload is left
    if (!(ev_flags & EV_CLOSED1)) esp_tcp_close(1);
    wait_poll(5);
}

// Only after FTP consumed final 226/250; peer CLOSED needs no reply drain.
#define net_data_finish() do { \
    if (ev_flags & EV_CLOSED1) dm_discard = 1; \
    else net_data_close(); \
} while (0)

// A link-1 frame is partly received: more bytes are due within a byte time
static uint8_t net_data_midframe(void)
{
    return dm_state == DM_DATA && !dm_discard;
}

static int16_t net_data_read(uint8_t *dst, uint16_t max)
{
    uint16_t n;

    dm_process(1);
    if (uart_tx_failed) return 0;  // ftp_xfer_read reports transport loss, even after 226
    if (dm_state != DM_DATA || dm_discard) {
        return (ev_flags & EV_CLOSED1) ? NET_EOF : 0;
    }
    if (max > dm_left) max = dm_left;
    n = rb_read_block(dst, max);
    dm_left -= n;
    if (!dm_left) dm_state = DM_LINE;
    return (int16_t)n;
}
