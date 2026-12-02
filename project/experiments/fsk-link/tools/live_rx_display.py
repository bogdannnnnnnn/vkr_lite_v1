"""Safe, line-oriented display of Pi RX, local ESP CCA and reconciliation.

CaseDisplay's expected argument is the expected *packet count*, not bytes.
feed consumes decoded fsk_rx JSON objects; summary consumes the result of
analyze_oneway.analyze. Neither method reads files or performs analysis.
"""

import math
import re
import struct


_HEADER = struct.Struct("<BBBBIHBB")


def _uint(value, maximum):
    return type(value) is int and 0 <= value <= maximum


class CaseDisplay:
    def __init__(self, run_id, rate=None, expected=None):
        if not _uint(run_id, 0xffffffff) or run_id == 0:
            raise ValueError("run_id must be a positive uint32")
        if rate is not None and (not _uint(rate, 10000000) or rate == 0):
            raise ValueError("rate must be a positive bitrate")
        if expected is not None and (not _uint(expected, 65536) or expected == 0):
            raise ValueError("expected must be a positive packet count")
        self.run_id = run_id
        self.rate = rate
        self.expected = expected
        self._seen = set()
        self._duplicates = 0
        self._unknown = 0
        self._cca_seen = set()

    def cca(self, event):
        """Return (valid, display line); valid duplicate checks have no line."""
        if (not isinstance(event, dict) or not ("type" in event or "event" in event)
                or any(event[key] != "cca" for key in ("type", "event") if key in event)
                or type(event.get("run_id")) is not int or event["run_id"] != self.run_id):
            return False, None
        seq, check, samples, peak, threshold, listen, stamp = (
            event.get(key) for key in ("seq", "check", "samples", "peak_dbm_x2",
                                       "threshold_dbm_x2", "listen_us", "t_us"))
        if (not _uint(seq, 65535) or (self.expected is not None and seq >= self.expected)
                or not _uint(check, 4) or check == 0 or not _uint(samples, 0xffffffff)
                or type(threshold) is not int or threshold != -180
                or not _uint(listen, 0x7fffffffffffffff)
                or not _uint(stamp, 0x7fffffffffffffff) or listen > stamp
                or "peak_dbm_x2" not in event):
            return False, None
        if samples == 0:
            if peak is not None:
                return False, None
        elif not (type(peak) in (int, float) and -255 <= peak <= 0 and peak == int(peak)):
            return False, None
        decision = event.get("decision")
        if decision == "clear" and samples >= 2 and listen >= 5000 and peak < threshold:
            status = "канал свободен | передача разрешена CCA; TxDone и приём не подтверждены"
        elif decision == "busy" and samples >= 1 and peak >= threshold:
            status = ("канал занят | передачи не было: исчерпаны проверки CCA" if check == 4 else
                      "канал занят | на этой проверке передачи не было")
        elif decision == "error":
            status = "состояние канала неизвестно | передачи не было: ошибка CCA"
        else:
            return False, None
        key = seq, check
        if key in self._cca_seen:
            return True, None
        self._cca_seen.add(key)
        peak_text = f"{peak / 2:g} дБм" if peak is not None else "неизвестно"
        return True, (f"CCA ESP | запуск {self.run_id} | seq {seq} | проверка {check} | {status} | "
                      f"пик {peak_text}, порог −90 дБм, отсчётов {samples}, "
                      f"прослушивание {listen} мкс, время ESP {stamp} мкс")

    def feed(self, event):
        if not isinstance(event, dict):
            return None
        if event.get("type") == "summary":
            keys = ("matched", "crc_rejected", "frame_rejected")
            if event.get("hal_stopped") is not True or not all(
                _uint(event.get(key), 0xffffffff) for key in keys
            ):
                return None
            return (f"RX | запуск {self.run_id} | окно Pi закрыто | "
                    f"принято {event['matched']}, отклонено по CRC {event['crc_rejected']}, "
                    f"отклонено по кадру {event['frame_rejected']} | "
                    "счётчики окна Pi: не все относятся только к нашему передатчику; "
                    "это не сверка байтов")
        if event.get("type") == "ready":
            rate = event.get("bitrate_bps")
            if self.rate is None and _uint(rate, 10000000) and rate:
                self.rate = rate
            return None
        if (event.get("type") != "rx" or type(event.get("run_id")) is not int
                or event["run_id"] != self.run_id or event.get("kind") != "data"):
            return None

        seq = event.get("seq")
        valid_seq = _uint(seq, 65535) and (self.expected is None or seq < self.expected)
        # A length is shown only when the received frame and its header agree
        # with the decoded event. The 12 header bytes are never payload.
        n, frame = event.get("payload_bytes"), event.get("frame_hex")
        payload = "?"
        if (_uint(n, 243) and isinstance(frame, str)
                and len(frame) == 2 * (_HEADER.size + n)
                and re.fullmatch(r"[0-9a-fA-F]+", frame)):
            raw = bytes.fromhex(frame)
            magic, version, kind, attempt, run, header_seq, size, reserved = _HEADER.unpack_from(raw)
            if (magic, version, kind, run, size, reserved) == (0xf5, 1, 1, self.run_id, n, 0) and (
                valid_seq and header_seq == seq and _uint(event.get("attempt"), 255)
                and attempt == event["attempt"]
            ):
                payload = str(n)
        if not valid_seq or payload == "?":
            self._unknown += 1
            status, seq_text = "неизвестно", "?"
        elif seq in self._seen:
            self._duplicates += 1
            status, seq_text = "дубликат", str(seq)
        else:
            self._seen.add(seq)
            status, seq_text = "новый", str(seq)

        crc_ok, crc_status = event.get("crc_ok"), event.get("crc_status")
        if crc_ok is True and type(crc_status) is int and crc_status == 16:
            crc = "OK"
        elif crc_ok is False and type(crc_status) is int and crc_status != 16:
            crc = "ошибка"
        else:
            crc = "неизвестно"
        rssi = event.get("rssic_uncalibrated")
        if type(rssi) in (int, float):
            try:
                rssi_text = f"{rssi:.2f}" if math.isfinite(rssi) and abs(rssi) <= 10000 else "?"
            except OverflowError:
                rssi_text = "?"
        else:
            rssi_text = "?"
        rate = self.rate
        event_rate = event.get("bitrate_bps")
        if event_rate is not None and (not _uint(event_rate, 10000000) or not event_rate
                                       or (rate is not None and rate != event_rate)):
            rate = None
        elif rate is None and _uint(event_rate, 10000000) and event_rate:
            rate = event_rate
        rate_text = str(rate) if rate is not None else "?"
        total = f"/{self.expected}" if self.expected is not None else ""
        return (f"RX | запуск {self.run_id} | FSK {rate_text} бит/с | seq {seq_text} | "
                f"данные {payload} байт | CRC Pi: {crc} | RSSI {rssi_text} (без калибровки) | "
                f"{status} | уникальных {len(self._seen)}{total}, "
                f"дубликатов {self._duplicates}, неизвестных {self._unknown}")

    def summary(self, report):
        if not isinstance(report, dict) or type(report.get("run_id")) is not int \
                or report["run_id"] != self.run_id:
            return None
        count, n, matched = (report.get(k) for k in
                             ("intended_count", "payload_bytes", "rx_unique_payload_matched"))
        definitive = (report.get("archive_integrity_ok") is True
                      and report.get("tx_integrity_ok") is True
                      and report.get("hal_integrity_ok") is True
                      and report.get("tx_raw_hash_verified") is True
                      and _uint(count, 65536) and count > 0
                      and _uint(n, 243) and n > 0
                      and _uint(matched, count)
                      and (self.expected is None or count == self.expected))
        if definitive:
            result = (f"сверено совпавших данных {matched * n}/{count * n} байт, "
                      f"пакетов {matched}/{count}")
        else:
            result = "сверка байтов не подтверждена"
        return f"Итог | запуск {self.run_id} | {result} (анализ архива; CRC Pi — отдельно)"
