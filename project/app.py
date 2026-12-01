#!/usr/bin/env python3
"""Local ADXL345 bench: USB -> bounded memory / CSV -> browser on localhost."""
import argparse
import csv
import json
import math
import secrets
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    # The Wi-Fi hub imports DSP functions without needing a USB dependency.
    serial = None
    list_ports = None

ROOT = Path(__file__).resolve().parent
CSV_FIELDS = ['session', 'seq', 'read_us', 'received_utc', 'odr_hz',
              'raw_x', 'raw_y', 'raw_z', 'x_g', 'y_g', 'z_g',
              'overrun_events', 'queue_drops', 'tx_drops']


def metrics(points):
    result = []
    for axis in range(3):
        v = [p['g'][axis] for p in points]
        mean = sum(v) / len(v) if v else 0
        rms = math.sqrt(sum((x - mean) ** 2 for x in v) / len(v)) if v else 0
        result.append({'mean': mean, 'rms': rms,
                       'peak': max((abs(x - mean) for x in v), default=0),
                       'p2p': max(v) - min(v) if v else 0})
    return result


def spectrum(points, odr):
    """256-point radix-2 FFT, Hann, single-sided peak amplitude in g."""
    n = 256
    if len(points) < n:
        return None
    p = points[-n:]
    if any(p[i]['seq'] != p[i-1]['seq'] + 1 for i in range(1, n)):
        return None
    if len({x['overrun_events'] for x in p}) > 1:
        return None
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / (n-1)) for i in range(n)]
    amplitude = []
    peaks = []
    for axis in range(3):
        mean = sum(x['g'][axis] for x in p) / n
        a = [complex((x['g'][axis] - mean) * w) for x, w in zip(p, window)]
        j = 0
        for i in range(1, n):
            bit = n >> 1
            while j & bit:
                j ^= bit
                bit >>= 1
            j ^= bit
            if i < j:
                a[i], a[j] = a[j], a[i]
        length = 2
        while length <= n:
            step = complex(math.cos(-2*math.pi/length), math.sin(-2*math.pi/length))
            for start in range(0, n, length):
                w = 1
                for i in range(start, start + length//2):
                    u, v = a[i], a[i+length//2] * w
                    a[i], a[i+length//2] = u+v, u-v
                    w *= step
            length *= 2
        values = [abs(x) * (1 if i in (0, n//2) else 2) / sum(window)
                  for i, x in enumerate(a[:n//2+1])]
        k = max(range(1, len(values)), key=values.__getitem__)
        peaks.append(round(k * odr / n, 2) if values[k] >= 0.015 else None)
        amplitude.append(values)
    return {'amplitudes': amplitude, 'peaks': peaks, 'resolution': odr/n, 'n': n}


class Device:
    def __init__(self, recordings=None):
        if recordings is None:
            recordings = (ROOT.parent / '.local/data/recordings'
                          if ROOT.name == 'project' and (ROOT.parent / 'runtime').is_dir()
                          else ROOT / 'recordings')
        self.recordings = Path(recordings)
        self.lock = threading.RLock()
        self.lifecycle = threading.Lock()
        self.stop = threading.Event()
        self.thread = None
        self.connection = None
        self.port = ''
        self.connected = False
        self.demo = False
        self.error = ''
        self.status = {}
        self.points = deque(maxlen=1000)
        self.log = deque(maxlen=16)
        self.received = self.invalid = self.gaps = self.restarts = 0
        self.last_seq = None
        self.last_sample = 0
        self.last_status = 0
        self.session = ''
        self.record_file = None
        self.writer = None
        self.record_name = ''
        self.record_count = 0

    def _disconnect(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=2)
        if self.connection:
            self.connection.close()
        self.connection = None
        self.thread = None
        with self.lock:
            self.connected = False
            self.stop_recording()

    def disconnect(self):
        with self.lifecycle:
            self._disconnect()

    def connect(self, port, demo=False):
        with self.lifecycle:
            self._disconnect()
            if not demo and port not in [p.device for p in list_ports.comports()]:
                raise ValueError('USB-порт не найден. Обновите список портов.')
            with self.lock:
                self.points.clear()
                self.log.clear()
                self.status = {}
                self.received = self.invalid = self.gaps = self.restarts = 0
                self.last_seq = None
                self.last_sample = self.last_status = 0
                self.error = ''
                self.port, self.demo = port, demo
                self.session = secrets.token_hex(4)
            if not demo:
                self.connection = serial.Serial(port, 115200, timeout=0.2, exclusive=True)
            self.stop.clear()
            self.connected = True
            self.thread = threading.Thread(target=self._simulate if demo else self._read, daemon=True)
            self.thread.start()

    def ingest(self, line):
        with self.lock:
            try:
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError('not object')
                if obj.get('type') == 'status':
                    if obj.get('protocol') != 1 or type(obj.get('ok')) is not bool:
                        raise ValueError('protocol')
                    if obj.get('odr') != 100 or obj.get('range_g') != 4 or obj.get('g_per_lsb') != 0.0039:
                        raise ValueError('unsupported config')
                    for key in ('devid', 'overrun_events', 'queue_drops', 'tx_drops', 'uptime_ms'):
                        if type(obj.get(key)) is not int or obj[key] < 0:
                            raise ValueError(key)
                    if self.status and obj['uptime_ms'] < self.status['uptime_ms']:
                        self._new_session()
                    self.status = obj
                    self.last_status = time.monotonic()
                    return
                if obj.get('type') != 'sample':
                    raise ValueError('unknown message')
                raw = obj.get('raw')
                if not isinstance(raw, list) or len(raw) != 3 or any(type(v) is not int or not -32768 <= v <= 32767 for v in raw):
                    raise ValueError('raw')
                seq, read_us = obj.get('seq'), obj.get('read_us')
                if type(seq) is not int or type(read_us) is not int or not 0 <= seq <= 0xffffffff or not 0 <= read_us <= 0xffffffff:
                    raise ValueError('sequence')
                if not self.status.get('ok') or self.status.get('devid') != 229 or time.monotonic()-self.last_status > 3:
                    return
                if self.last_seq is not None:
                    if seq <= self.last_seq:
                        self._new_session()
                    else:
                        self.gaps += seq - self.last_seq - 1
                self.last_seq = seq
                self.last_sample = time.monotonic()
                self.received += 1
                p = {'seq': seq, 'read_us': read_us, 'raw': raw,
                     'g': [v * self.status['g_per_lsb'] for v in raw],
                     'overrun_events': self.status['overrun_events']}
                self.points.append(p)
                if self.writer:
                    try:
                        self.writer.writerow([self.session, seq, read_us, datetime.now(timezone.utc).isoformat(),
                            self.status['odr'], *raw, *p['g'], self.status['overrun_events'],
                            self.status['queue_drops'], self.status['tx_drops']])
                        self.record_count += 1
                        if self.record_count % 100 == 0:
                            self.record_file.flush()
                    except OSError as exc:
                        self.error = 'Ошибка записи CSV: ' + str(exc)
                        self.stop_recording()
            except (ValueError, TypeError, KeyError):
                self.invalid += 1
                self.log.append(line[:200])

    def _new_session(self):
        self.session = secrets.token_hex(4)
        self.restarts += 1
        self.points.clear()
        self.last_seq = None

    def _read(self):
        pending = b''
        try:
            while not self.stop.is_set():
                chunk = self.connection.read(min(max(self.connection.in_waiting, 1), 4096))
                pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    if line.strip():
                        self.ingest(line.decode('utf-8', errors='replace'))
                if len(pending) > 8192:
                    with self.lock:
                        self.invalid += 1
                        self.log.append('Слишком длинная строка; проверьте прошивку и скорость 115200.')
                    pending = b''
        except (serial.SerialException, OSError) as exc:
            with self.lock:
                self.error = 'USB отключён или недоступен: ' + str(exc)
        finally:
            with self.lock:
                self.connected = False
                self.stop_recording()

    def _simulate(self):
        seq = 0
        while not self.stop.wait(0.01):
            if seq % 100 == 0:
                self.ingest(json.dumps({'type':'status', 'protocol':1, 'ok':True, 'devid':229,
                    'odr':100, 'g_per_lsb':0.0039, 'range_g':4, 'overrun_events':0,
                    'queue_drops':0, 'tx_drops':0, 'irq_count':seq//4, 'uptime_ms':seq*10,
                    'flash_bytes':16777216, 'psram_bytes':8388608}))
            self.ingest(json.dumps({'type':'sample', 'seq':seq, 'read_us':seq*10000,
                'raw':[round(25*math.sin(2*math.pi*5*seq/100)),
                       round(12*math.sin(2*math.pi*8*seq/100)),
                       256+round(5*math.sin(2*math.pi*3*seq/100))]}))
            seq += 1

    def start_recording(self):
        with self.lock:
            if not self.connected or not self.status.get('ok') or time.monotonic()-self.last_sample > 2:
                raise ValueError('Сначала дождитесь показаний датчика.')
            if self.record_file:
                return
            folder = self.recordings
            folder.mkdir(parents=True, exist_ok=True)
            self.record_name = ('demo-' if self.demo else 'adxl345-') + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(2) + '.csv'
            self.record_file = (folder / self.record_name).open('w', newline='', encoding='utf-8')
            self.writer = csv.writer(self.record_file)
            self.writer.writerow(CSV_FIELDS)
            self.record_count = 0

    def stop_recording(self):
        with self.lock:
            if self.record_file:
                try:
                    self.record_file.close()
                except OSError as exc:
                    self.error = 'Ошибка сохранения CSV: ' + str(exc)
            self.record_file = self.writer = None

    def snapshot(self):
        with self.lock:
            points = list(self.points)
            recent = points[-200:]
            age = time.monotonic() - self.last_sample if self.last_sample else None
            status_age = time.monotonic() - self.last_status if self.last_status else None
            return {'connected':self.connected, 'port':self.port, 'demo':self.demo,
                    'error':self.error, 'status':dict(self.status), 'points':points,
                    'received':self.received, 'invalid':self.invalid, 'gaps':self.gaps,
                    'restarts':self.restarts, 'age':age, 'status_age':status_age,
                    'metrics':metrics(recent), 'spectrum':spectrum(points, self.status.get('odr', 100)),
                    'log':list(self.log), 'recording':self.record_file is not None,
                    'record_name':self.record_name, 'record_count':self.record_count}


def make_handler(device):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, body, content_type='application/json; charset=utf-8', code=200):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def trusted(self):
            allowed = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
            host = self.headers.get('Host')
            origin = self.headers.get('Origin')
            return host in allowed and (not origin or origin == 'http://' + host)

        def do_GET(self):
            if not self.trusted():
                return self.send({'error':'Недопустимый адрес запроса'}, code=403)
            path = urlparse(self.path).path
            if path == '/':
                return self.send((ROOT / 'web' / 'index.html').read_bytes(), 'text/html; charset=utf-8')
            if path in ('/app.js', '/style.css'):
                return self.send((ROOT/'web'/path[1:]).read_bytes(), 'text/javascript' if path.endswith('js') else 'text/css')
            if path == '/api/ports':
                return self.send([{'device':p.device, 'description':p.description, 'usb':p.vid is not None}
                                  for p in list_ports.comports()])
            if path == '/api/state':
                return self.send(device.snapshot())
            if path == '/api/download':
                with device.lock:
                    if device.record_file or not device.record_name:
                        return self.send({'error':'Остановите запись перед скачиванием.'}, code=400)
                    file = device.recordings / device.record_name
                    if not file.exists():
                        return self.send({'error':'Файл не найден'}, code=404)
                    name = file.name
                self.send_response(200)
                self.send_header('Content-Type', 'text/csv; charset=utf-8')
                self.send_header('Content-Length', str(file.stat().st_size))
                self.send_header('Content-Disposition', f'attachment; filename="{name}"')
                self.end_headers()
                try:
                    with file.open('rb') as stream:
                        while True:
                            chunk = stream.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            return self.send({'error':'Не найдено'}, code=404)

        def do_POST(self):
            if not self.trusted() or self.headers.get('Content-Type') != 'application/json':
                return self.send({'error':'Недопустимый запрос'}, code=403)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length < 4096:
                    raise ValueError('Размер запроса')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('Формат запроса')
                if self.path == '/api/connect':
                    device.connect(data.get('port', ''), data.get('demo') is True)
                elif self.path == '/api/disconnect':
                    device.disconnect()
                elif self.path == '/api/record/start':
                    device.start_recording()
                elif self.path == '/api/record/stop':
                    device.stop_recording()
                else:
                    return self.send({'error':'Не найдено'}, code=404)
                self.send({'ok':True})
            except (ValueError, serial.SerialException, OSError) as exc:
                self.send({'error':str(exc)}, code=400)
    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765, help='Local HTTP port')
    parser.add_argument('--device', help='Connect this serial port on start')
    parser.add_argument('--recordings', type=Path, help='Каталог для записей CSV')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    device = Device(args.recordings)
    server = ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(device))
    if args.device:
        try:
            device.connect(args.device)
        except (OSError, ValueError) as exc:
            device.error = str(exc)
    url = f'http://127.0.0.1:{args.port}'
    print(f'ADXL345 Test: {url}\nCtrl+C — выход', flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        device.disconnect()
        server.server_close()


if __name__ == '__main__':
    main()
