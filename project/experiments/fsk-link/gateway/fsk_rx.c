/* Internal executable: use capture.py for reset, SPI ownership and output. */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "loragw_hal.h"

#define FSK_IF 9
#define CENTER_HZ UINT32_C(868900000)
#define DEFAULT_RATE UINT32_C(50000)
#define RATE_STEP UINT32_C(25000) /* Keep the experiment grid in sync with capture.py. */
#define MAX_RATE UINT32_C(250000)
#define SYNC_WORD UINT64_C(0xC194C1)
#define HAL_VERSION "Version: 2.1.0;"
#define MAX_CAPTURE_SECONDS UINT32_C(900) /* Keep in sync with capture.py. */

static volatile sig_atomic_t interrupted;

static void stop(int signum) {
    interrupted = signum;
}

static uint64_t ns(const struct timespec *t) {
    return (uint64_t)t->tv_sec * UINT64_C(1000000000) + (uint64_t)t->tv_nsec;
}

static bool configure(uint32_t rate) {
    struct lgw_conf_board_s board = {
        .com_type = LGW_COM_SPI, .com_path = "/dev/spidev0.0", .clksrc = 0,
    };
    struct lgw_conf_rxrf_s rf = {
        .enable = true, .freq_hz = CENTER_HZ, .type = LGW_RADIO_TYPE_SX1250,
        .tx_enable = false,
    };
    struct lgw_conf_rxrf_s disabled_rf = {0};
    struct lgw_conf_rxif_s disabled_if = {0};
    struct lgw_conf_rxif_s fsk = {
        .enable = true, .rf_chain = 0, .freq_hz = 0, .bandwidth = BW_125KHZ,
        .datarate = rate, .sync_word_size = 3, .sync_word = SYNC_WORD,
    };
    if (lgw_board_setconf(&board) != LGW_HAL_SUCCESS ||
        lgw_rxrf_setconf(0, &rf) != LGW_HAL_SUCCESS ||
        lgw_rxrf_setconf(1, &disabled_rf) != LGW_HAL_SUCCESS) return false;
    for (uint8_t i = 0; i < LGW_IF_CHAIN_NB; ++i) {
        if (lgw_rxif_setconf(i, i == FSK_IF ? &fsk : &disabled_if) != LGW_HAL_SUCCESS)
            return false;
    }
    return true;
}

static bool frame_matches(const struct lgw_pkt_rx_s *p, uint32_t run_id) {
    const uint8_t *b = p->payload;
    if (p->size < 12 || p->size > 255 || b[0] != 0xf5 || b[1] != 1 ||
        (b[2] != 1 && b[2] != 2) || b[11] != 0 || p->size != 12U + b[10])
        return false;
    uint32_t id = (uint32_t)b[4] | ((uint32_t)b[5] << 8) |
                  ((uint32_t)b[6] << 16) | ((uint32_t)b[7] << 24);
    return id == run_id;
}

static void packet(FILE *events, const struct lgw_pkt_rx_s *p, uint32_t run_id,
                   const struct timespec *mono, const struct timespec *wall) {
    const uint8_t *b = p->payload;
    fprintf(events,
            "{\"type\":\"rx\",\"kind\":\"%s\",\"run_id\":%" PRIu32
            ",\"attempt\":%u,\"seq\":%u,\"payload_bytes\":%u"
            ",\"crc_ok\":true,\"crc_status\":%u,\"hal_crc\":%u"
            ",\"rf_chain\":0,\"if_chain\":9,\"freq_hz\":%" PRIu32
            ",\"count_us\":%" PRIu32 ",\"host_monotonic_ns\":%" PRIu64
            ",\"host_realtime_unix_ns\":%" PRIu64 ",\"rssic_uncalibrated\":",
            b[2] == 1 ? "data" : "ack", run_id, (unsigned)b[3],
            (unsigned)b[8] | ((unsigned)b[9] << 8), (unsigned)b[10],
            (unsigned)p->status, (unsigned)p->crc, p->freq_hz, p->count_us, ns(mono), ns(wall));
    if (isfinite(p->rssic)) fprintf(events, "%.2f", p->rssic);
    else fputs("null", events);
    fputs(",\"frame_hex\":\"", events);
    for (unsigned j = 0; j < p->size; ++j) fprintf(events, "%02x", (unsigned)b[j]);
    fputs("\"}\n", events);
}

static bool parse_uint(const char *arg, uint32_t maximum, uint32_t *out) {
    if (arg[0] < '0' || arg[0] > '9') return false;
    char *end;
    errno = 0;
    unsigned long long parsed = strtoull(arg, &end, 10);
    if (errno || *end != '\0' || parsed > maximum) return false;
    *out = (uint32_t)parsed;
    return true;
}

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "--hal-version") == 0) {
        puts(lgw_version_info());
        return 0;
    }
    uint32_t run_id, duration, fd, rate = DEFAULT_RATE;
    if ((argc != 4 && argc != 5) || !parse_uint(argv[1], UINT32_MAX, &run_id) ||
        !parse_uint(argv[2], MAX_CAPTURE_SECONDS, &duration) || duration == 0 ||
        !parse_uint(argv[3], 1024, &fd) || fd < 3 ||
        (argc == 5 && (!parse_uint(argv[4], MAX_RATE, &rate) ||
                       rate < RATE_STEP || rate % RATE_STEP != 0))) return 2;
    if (strcmp(lgw_version_info(), HAL_VERSION) != 0) {
        fprintf(stderr, "Unsupported linked HAL: %s\n", lgw_version_info());
        return 2;
    }
    FILE *events = fdopen((int)fd, "w");
    if (!events) {
        perror("fdopen");
        return 1;
    }
    struct sigaction action = {0};
    action.sa_handler = stop;
    sigemptyset(&action.sa_mask);
    if (setvbuf(events, NULL, _IOLBF, 0) != 0 ||
        sigaction(SIGTERM, &action, NULL) != 0 || sigaction(SIGINT, &action, NULL) != 0 ||
        !configure(rate) || interrupted || lgw_start() != LGW_HAL_SUCCESS) {
        fputs("FSK RX initialization failed\n", stderr);
        fclose(events);
        return 1; /* Wrapper resets even after partial HAL startup. */
    }

    struct timespec mono, wall;
    uint32_t matched = 0, wrong_radio = 0, crc_rejected = 0, frame_rejected = 0;
    int result = 0;
    if (clock_gettime(CLOCK_MONOTONIC, &mono) != 0)
        result = 1;
    else
        fprintf(events, "{\"type\":\"ready\",\"bitrate_bps\":%" PRIu32 "}\n", rate);
    uint64_t deadline = result ? 0 : ns(&mono) + duration * UINT64_C(1000000000);
    while (!result && !interrupted && ns(&mono) < deadline) {
        struct lgw_pkt_rx_s packets[16];
        int n = lgw_receive(16, packets);
        if (n < 0 || n > 16 || clock_gettime(CLOCK_MONOTONIC, &mono) != 0 ||
            clock_gettime(CLOCK_REALTIME, &wall) != 0) {
            fputs("FSK RX read or clock failure\n", stderr);
            result = 1;
            break;
        }
        for (int i = 0; i < n; ++i) {
            const struct lgw_pkt_rx_s *p = &packets[i];
            if (p->modulation != MOD_FSK || p->if_chain != FSK_IF || p->rf_chain != 0 ||
                p->freq_hz != CENTER_HZ || p->datarate != rate) ++wrong_radio;
            else if (p->status != STAT_CRC_OK) ++crc_rejected;
            else if (!frame_matches(p, run_id)) ++frame_rejected;
            else {
                packet(events, p, run_id, &mono, &wall);
                ++matched;
            }
        }
        if (ferror(events)) {
            result = 1;
            break;
        }
        if (n == 0 && !interrupted)
            nanosleep(&(struct timespec){.tv_nsec = 10000000}, NULL);
        if (clock_gettime(CLOCK_MONOTONIC, &mono) != 0) result = 1;
    }
    int hal_stopped = lgw_stop() == LGW_HAL_SUCCESS;
    fprintf(events, "{\"type\":\"summary\",\"matched\":%" PRIu32
            ",\"wrong_radio\":%" PRIu32 ",\"crc_rejected\":%" PRIu32
            ",\"frame_rejected\":%" PRIu32 ",\"hal_stopped\":%s,\"signal\":%d}\n",
            matched, wrong_radio, crc_rejected, frame_rejected,
            hal_stopped ? "true" : "false", (int)interrupted);
    if (fclose(events) != 0 || !hal_stopped) result = 1;
    return result;
}
