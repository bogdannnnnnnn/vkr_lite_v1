/* E106/SX1302 JSONL bridge. The parent owns SPI locking and final board reset.
 * Run from the HAL libloragw directory, which contains reset_lgw.sh.
 * No automatic transmission: stdin accepts only TX <id> <sf> <payload_hex>.
 * HAL diagnostics go to stderr; stdout contains JSON objects only.
 */
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <inttypes.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "loragw_hal.h"

#define INPUT_LIMIT 1024
#define MAX_PAYLOAD 255

static volatile sig_atomic_t stopping;
static FILE *events;
static uint32_t frequency_hz = 868900000U;
static uint32_t bandwidth_hz = 125000U;
static unsigned pa_enabled;

struct pending_tx {
    bool active;
    bool saw_emitting;
    uint8_t last_status;
    uint32_t id;
    uint64_t started_ms;
    uint64_t deadline_ms;
};

static uint64_t monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        stopping = 1;
        return 0;
    }
    return (uint64_t)ts.tv_sec * 1000U + (uint64_t)ts.tv_nsec / 1000000U;
}

static void signal_stop(int signum) {
    (void)signum;
    stopping = 1;
}

static void emit_error(const char *code) {
    fprintf(events, "{\"type\":\"error\",\"error\":\"%s\"}\n", code);
}

static bool parse_uint(const char *text, uint32_t maximum, uint32_t *value) {
    char *end;
    unsigned long parsed;
    if (!text || !*text) return false;
    for (const char *p = text; *p; ++p) {
        if (*p < '0' || *p > '9') return false;
    }
    errno = 0;
    parsed = strtoul(text, &end, 10);
    if (errno || *end || parsed > maximum) return false;
    *value = (uint32_t)parsed;
    return true;
}

static int nibble(char ch) {
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
    if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
    return -1;
}

static void tx_result(const struct pending_tx *tx, bool ok, const char *error) {
    uint64_t elapsed = tx->started_ms ? monotonic_ms() - tx->started_ms : 0;
    fprintf(events,
            "{\"type\":\"tx_done\",\"id\":%" PRIu32 ",\"ok\":%s,"
            "\"saw_emitting\":%s,\"last_status\":%u,\"elapsed_ms\":%" PRIu64,
            tx->id, ok ? "true" : "false", tx->saw_emitting ? "true" : "false",
            tx->last_status, elapsed);
    if (error) fprintf(events, ",\"error\":\"%s\"", error);
    fprintf(events, "}\n");
}

static bool command(char *line, struct pending_tx *pending) {
    char *save = NULL;
    char *verb = strtok_r(line, " \t\r", &save);
    char *id_text = strtok_r(NULL, " \t\r", &save);
    char *sf_text = strtok_r(NULL, " \t\r", &save);
    char *hex = strtok_r(NULL, " \t\r", &save);
    char *extra = strtok_r(NULL, " \t\r", &save);
    uint32_t id, sf;
    struct lgw_pkt_tx_s packet;
    struct pending_tx rejected = {0};
    if (!verb) return true; /* Blank lines are harmless. */
    if (strcmp(verb, "TX") || !parse_uint(id_text, UINT32_MAX, &id)) {
        emit_error("invalid_command");
        return true;
    }
    rejected.id = id;
    if (!parse_uint(sf_text, 10, &sf) || sf < 5 || !hex || extra) {
        tx_result(&rejected, false, "invalid_arguments");
        return true;
    }
    const size_t hex_size = strlen(hex);
    if (!hex_size || hex_size % 2 || hex_size > MAX_PAYLOAD * 2) {
        tx_result(&rejected, false, "invalid_payload_length");
        return true;
    }
    memset(&packet, 0, sizeof packet);
    packet.size = (uint16_t)(hex_size / 2);
    for (size_t i = 0; i < packet.size; ++i) {
        int hi = nibble(hex[2 * i]), lo = nibble(hex[2 * i + 1]);
        if (hi < 0 || lo < 0) {
            tx_result(&rejected, false, "invalid_payload_hex");
            return true;
        }
        packet.payload[i] = (uint8_t)((hi << 4) | lo);
    }
    if (pending->active) {
        tx_result(&rejected, false, "tx_busy");
        return true;
    }
    packet.freq_hz = frequency_hz;
    packet.rf_chain = 0;
    packet.rf_power = 0; /* LUT selector only; connector power is uncalibrated. */
    packet.tx_mode = IMMEDIATE;
    packet.modulation = MOD_LORA;
    packet.bandwidth = bandwidth_hz == 250000U ? BW_250KHZ : BW_125KHZ;
    packet.datarate = sf;
    packet.coderate = CR_LORA_4_5;
    packet.preamble = sf <= 6 ? 12 : 8;
    packet.invert_pol = false;
    packet.no_crc = false;
    packet.no_header = false;
    uint32_t toa_ms = lgw_time_on_air(&packet);
    if (!toa_ms) {
        tx_result(&rejected, false, "invalid_time_on_air");
        return true;
    }
    uint8_t status = TX_STATUS_UNKNOWN;
    if (lgw_status(0, TX_STATUS, &status) != LGW_HAL_SUCCESS) {
        tx_result(&rejected, false, "tx_status_failed");
        return false;
    }
    if (status != TX_FREE) {
        rejected.last_status = status;
        tx_result(&rejected, false, "radio_not_tx_free");
        return false;
    }
    if (lgw_send(&packet) != LGW_HAL_SUCCESS) {
        tx_result(&rejected, false, "lgw_send_failed");
        return false;
    }
    memset(pending, 0, sizeof *pending);
    pending->active = true;
    pending->id = id;
    pending->started_ms = monotonic_ms();
    pending->deadline_ms = pending->started_ms + toa_ms + 3000U;
    fprintf(events,
            "{\"type\":\"tx_started\",\"id\":%" PRIu32 ",\"toa_ms\":%" PRIu32
            ",\"frequency_hz\":%" PRIu32 ",\"sf\":%" PRIu32
             ",\"cr\":1,\"bandwidth_hz\":%" PRIu32 ",\"payload_bytes\":%u}\n",
             id, toa_ms, frequency_hz, sf, bandwidth_hz, packet.size);
    return true;
}

static bool poll_tx(struct pending_tx *pending) {
    if (!pending->active) return true;
    uint8_t status = TX_STATUS_UNKNOWN;
    if (lgw_status(0, TX_STATUS, &status) != LGW_HAL_SUCCESS) {
        tx_result(pending, false, "tx_status_failed");
        pending->active = false;
        return false;
    }
    pending->last_status = status;
    if (status == TX_EMITTING) pending->saw_emitting = true;
    if (status == TX_FREE) {
        /* A missed emitting state is not positive local-transmission proof. */
        tx_result(pending, pending->saw_emitting,
                  pending->saw_emitting ? NULL : "tx_emitting_not_observed");
        pending->active = false;
    } else if (status == TX_OFF || status == TX_STATUS_UNKNOWN ||
               monotonic_ms() >= pending->deadline_ms) {
        tx_result(pending, false, "tx_timeout_or_invalid_state");
        pending->active = false;
        return false;
    }
    return true;
}

static void json_float(float value) {
    if (isfinite(value)) fprintf(events, "%.3f", (double)value);
    else fprintf(events, "null");
}

static bool receive_packets(void) {
    struct lgw_pkt_rx_s packets[16];
    int count = lgw_receive(16, packets);
    if (count < 0 || count > 16) {
        emit_error("lgw_receive_failed");
        return false;
    }
    for (int i = 0; i < count; ++i) {
        const struct lgw_pkt_rx_s *p = &packets[i];
        if (p->size > sizeof p->payload) {
            emit_error("invalid_received_payload_length");
            return false;
        }
        fprintf(events,
                "{\"type\":\"rx\",\"frequency_hz\":%" PRIu32
                ",\"freq_offset_hz\":%" PRId32 ",\"rf_chain\":%u,\"if_chain\":%u,"
                "\"count_us\":%" PRIu32 ",\"received_monotonic_ms\":%" PRIu64
                ",\"status\":%u,\"crc_ok\":%s,\"crc\":%u,"
                "\"modulation\":%u,\"bandwidth_hz\":%u,\"sf\":%" PRIu32
                ",\"cr\":%u,\"rssic_uncalibrated\":",
                p->freq_hz, p->freq_offset, p->rf_chain, p->if_chain, p->count_us,
                monotonic_ms(),
                p->status, p->status == STAT_CRC_OK ? "true" : "false", p->crc,
                p->modulation,
                p->bandwidth == BW_125KHZ ? 125000U :
                    (p->bandwidth == BW_250KHZ ? 250000U :
                     (p->bandwidth == BW_500KHZ ? 500000U : 0U)),
                p->datarate, p->coderate);
        json_float(p->rssic);
        fprintf(events, ",\"rssis_uncalibrated\":");
        json_float(p->rssis);
        fprintf(events, ",\"snr_db\":");
        json_float(p->snr);
        fprintf(events, ",\"payload_bytes\":%u,\"payload_hex\":\"", p->size);
        for (unsigned j = 0; j < p->size; ++j) fprintf(events, "%02x", p->payload[j]);
        fprintf(events, "\"}\n");
    }
    return true;
}

static bool configure(void) {
    struct lgw_conf_board_s board = {0};
    struct lgw_conf_rxrf_s rf = {0};
    struct lgw_conf_rxif_s channel = {0};
    struct lgw_tx_gain_lut_s gain = {0};
    board.com_type = LGW_COM_SPI;
    strcpy(board.com_path, "/dev/spidev0.0");
    board.clksrc = 0;
    board.lorawan_public = true;
    board.full_duplex = false;
    if (lgw_board_setconf(&board) != LGW_HAL_SUCCESS) return false;
    rf.enable = true;
    rf.freq_hz = frequency_hz;
    rf.type = LGW_RADIO_TYPE_SX1250;
    rf.rssi_offset = 0; /* No E106-specific RF calibration has been measured. */
    rf.tx_enable = true;
    rf.single_input_mode = false;
    if (lgw_rxrf_setconf(0, &rf) != LGW_HAL_SUCCESS) return false;
    memset(&rf, 0, sizeof rf);
    if (lgw_rxrf_setconf(1, &rf) != LGW_HAL_SUCCESS) return false;
    for (uint8_t i = 0; i < LGW_IF_CHAIN_NB; ++i) {
        memset(&channel, 0, sizeof channel);
        if ((bandwidth_hz == 125000U && i == 0) ||
            (bandwidth_hz == 250000U && i == 8)) {
            channel.enable = true;
            channel.rf_chain = 0;
            channel.freq_hz = 0;
            channel.bandwidth = bandwidth_hz == 250000U ? BW_250KHZ : BW_125KHZ;
            channel.datarate = bandwidth_hz == 250000U ? DR_LORA_SF5 : DR_LORA_SF7;
        }
        if (lgw_rxif_setconf(i, &channel) != LGW_HAL_SUCCESS) return false;
    }
    gain.size = 1;
    gain.lut[0].rf_power = 0;
    gain.lut[0].pa_gain = (uint8_t)pa_enabled;
    gain.lut[0].pwr_idx = 0;
    gain.lut[0].mix_gain = 5; /* Matches the upstream SX1250 test utility. */
    return lgw_txgain_setconf(0, &gain) == LGW_HAL_SUCCESS;
}

static bool reset_start(void) {
    pid_t child = fork();
    if (child < 0) return false;
    if (child == 0) {
        execl("./reset_lgw.sh", "reset_lgw.sh", "start", (char *)NULL);
        _exit(127);
    }
    int status;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) return false;
    }
    return WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

static void usage(FILE *output) {
    fprintf(output,
             "Usage: vkr_link [--frequency 868900000|869100000] [--bandwidth 125000|250000] "
            "[--duration seconds] [--pwr-idx 0] [--pa 0|1]\n"
            "Run in HAL libloragw directory. Parent must lock SPI and reset on exit.\n"
             "stdin: TX <uint32 id> <sf 5..10> <1..255 byte hex payload>\\n\n"
            "Default duration 0 runs until signal or stdin EOF. No automatic TX.\n"
            "PA defaults to disabled; E106 antenna-path bypass is unverified.\n");
}

int main(int argc, char **argv) {
    uint32_t duration_s = 0;
    const struct option options[] = {
        {"frequency", required_argument, NULL, 'f'},
        {"bandwidth", required_argument, NULL, 'b'},
        {"duration", required_argument, NULL, 'd'},
        {"pwr-idx", required_argument, NULL, 'p'},
        {"pa", required_argument, NULL, 'a'},
        {"help", no_argument, NULL, 'h'},
        {NULL, 0, NULL, 0},
    };
    int opt;
    while ((opt = getopt_long(argc, argv, "", options, NULL)) != -1) {
        uint32_t value;
        if (opt == 'h') { usage(stdout); return 0; }
        if (!parse_uint(optarg, UINT32_MAX, &value)) { usage(stderr); return 2; }
        if (opt == 'f' && (value == 868900000U || value == 869100000U)) {
            frequency_hz = value;
        } else if (opt == 'b' && (value == 125000U || value == 250000U)) {
            bandwidth_hz = value;
        } else if (opt == 'd' && value <= 86400U) {
            duration_s = value;
        } else if (opt == 'p' && value == 0) {
            /* Minimum SX1250 index is the only permitted diagnostic setting. */
        } else if (opt == 'a' && value <= 1) {
            pa_enabled = value;
        } else { usage(stderr); return 2; }
    }
    if (optind != argc || (bandwidth_hz == 250000U && frequency_hz != 868900000U)) {
        usage(stderr); return 2;
    }

    int event_fd = dup(STDOUT_FILENO);
    if (event_fd < 0) return 1;
    /* A stalled controller must not block TX deadlines or signal cleanup. */
    int event_flags = fcntl(event_fd, F_GETFL);
    if (event_flags < 0 || fcntl(event_fd, F_SETFL, event_flags | O_NONBLOCK) < 0 ||
        fcntl(event_fd, F_SETFD, FD_CLOEXEC) < 0) {
        close(event_fd);
        return 1;
    }
    events = fdopen(event_fd, "w");
    if (!events) { close(event_fd); return 1; }
    setvbuf(events, NULL, _IOLBF, 0);
    fflush(stdout);
    if (dup2(STDERR_FILENO, STDOUT_FILENO) < 0) { fclose(events); return 1; }
    setvbuf(stdout, NULL, _IOLBF, 0);
    struct sigaction action;
    memset(&action, 0, sizeof action);
    action.sa_handler = signal_stop;
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    sigaction(SIGHUP, &action, NULL);
    signal(SIGPIPE, SIG_IGN);

    int flags = fcntl(STDIN_FILENO, F_GETFL);
    if (flags < 0 || fcntl(STDIN_FILENO, F_SETFL, flags | O_NONBLOCK) < 0) {
        emit_error("stdin_nonblocking_failed");
        fclose(events);
        return 1;
    }
    if (!configure() || !reset_start()) {
        emit_error("configure_or_reset_failed");
        fclose(events);
        return 1;
    }
    bool start_attempted = false;
    int result = 1;
    struct pending_tx tx = {0};
    if (stopping) goto cleanup;
    start_attempted = true;
    if (lgw_start() != LGW_HAL_SUCCESS) {
        emit_error("lgw_start_failed");
        goto cleanup;
    }
    fprintf(events,
            "{\"type\":\"ready\",\"frequency_hz\":%" PRIu32
             ",\"bandwidth_hz\":%" PRIu32 ",\"cr\":1,"
             "\"sync_word_by_sf\":{\"sf5_6\":\"0x1424\",\"sf7_12\":\"0x3444\"},"
            "\"pa_enabled\":%s,\"pwr_idx\":0,\"rf_power_lut_label\":0,"
            "\"connector_power_calibrated\":false,\"rssi_calibrated\":false,"
            "\"duration_s\":%" PRIu32 "}\n",
             frequency_hz, bandwidth_hz, pa_enabled ? "true" : "false", duration_s);
    const uint64_t started_ms = monotonic_ms();
    char line[INPUT_LIMIT];
    size_t used = 0;
    bool discarding = false;
    result = 0;
    while (!stopping && (!duration_s || monotonic_ms() - started_ms < duration_s * 1000ULL)) {
        if (ferror(events)) { result = 1; break; }
        if (!poll_tx(&tx) || !receive_packets()) { result = 1; break; }
        struct pollfd input = {STDIN_FILENO, POLLIN, 0};
        int ready = poll(&input, 1, tx.active ? 2 : 10);
        if (ready < 0) {
            if (errno == EINTR) continue;
            emit_error("stdin_poll_failed"); result = 1; break;
        }
        if (input.revents & (POLLERR | POLLNVAL)) {
            emit_error("stdin_poll_error"); result = 1; break;
        }
        if (!(input.revents & (POLLIN | POLLHUP))) continue;
        char bytes[512];
        ssize_t size = read(STDIN_FILENO, bytes, sizeof bytes);
        if (size == 0) { stopping = 1; break; }
        if (size < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) continue;
            emit_error("stdin_read_failed"); result = 1; break;
        }
        for (ssize_t i = 0; i < size && !stopping; ++i) {
            unsigned char ch = (unsigned char)bytes[i];
            if (ch == '\n') {
                if (!discarding) {
                    line[used] = '\0';
                    if (!command(line, &tx)) { result = 1; stopping = 1; }
                }
                used = 0; discarding = false;
            } else if (!discarding) {
                if ((ch < 32 && ch != '\t' && ch != '\r') || ch > 126) {
                    emit_error("non_ascii_command"); discarding = true;
                } else if (used >= sizeof line - 1) {
                    emit_error("command_too_long"); discarding = true;
                } else line[used++] = (char)ch;
            }
        }
    }

cleanup:
    if (tx.active) {
        tx_result(&tx, false, "shutdown_during_tx");
        result = 1;
    }
    if (start_attempted) {
        int aborted = lgw_abort_tx(0);
        int stopped = lgw_stop();
        if (aborted != LGW_HAL_SUCCESS || stopped != LGW_HAL_SUCCESS) result = 1;
        fprintf(events, "{\"type\":\"stopped\",\"abort_ok\":%s,\"stop_ok\":%s}\n",
                aborted == LGW_HAL_SUCCESS ? "true" : "false",
                stopped == LGW_HAL_SUCCESS ? "true" : "false");
    }
    if (fclose(events) != 0) result = 1;
    return result;
}
