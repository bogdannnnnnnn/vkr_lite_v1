#!/usr/bin/env python3
"""LAN receiver and seven-day archive for a single ADXL345. Standard library only."""
import argparse
import csv
import hashlib
import hmac
import io
import json
import math
import os
import secrets
import shutil
import sqlite3
import threading
import time
import zlib
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app import metrics, spectrum

ROOT = Path(__file__).resolve().parent
RETENTION = 7 * 86400


class Hub:
    def __init__(self, folder, token):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.folder / 'history.sqlite3'), check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS batches (
            device TEXT NOT NULL, boot TEXT NOT NULL, batch INTEGER NOT NULL,
            received REAL NOT NULL, first_seq INTEGER, last_seq INTEGER,
            status TEXT NOT NULL, data BLOB NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(device,boot,batch));
          CREATE INDEX IF NOT EXISTS batches_time ON batches(received);
          CREATE TABLE IF NOT EXISTS summaries (
            received REAL PRIMARY KEY, device TEXT, boot TEXT, count INTEGER,
            rms_x REAL,rms_y REAL,rms_z REAL, peak REAL, magnitude REAL, gaps INTEGER);
        ''')
        self.points = deque(maxlen=1000)
        self.status = {}
        self.device = self.boot = ''
        self.last_seq = None
        self.last_batch = -1
        self.last_seen = self.last_sample = 0
        self.received = self.gaps = self.duplicates = 0
        self.error = ''
        self.summary_at = self.cleanup_at = 0
        self.cache_at = 0
        self.cached_metrics = metrics([])
        self.cached_spectrum = None

    @staticmethod
    def validate(obj):
        if not isinstance(obj, dict) or obj.get('protocol') != 2:
            raise ValueError('Ожидается protocol=2')
        for key in ('device_id', 'boot_id'):
            v = obj.get(key)
            if not isinstance(v, str) or not 1 <= len(v) <= 64 or not all(c.isalnum() or c in '-_' for c in v):
                raise ValueError('Неверный ' + key)
        if type(obj.get('batch_id')) is not int or not 0 <= obj['batch_id'] < 2**32:
            raise ValueError('Неверный batch_id')
        status = obj.get('status')
        if not isinstance(status, dict) or status.get('protocol') != 1 or type(status.get('ok')) is not bool:
            raise ValueError('Неверный status')
        if status.get('odr') != 100 or status.get('g_per_lsb') != .0039 or status.get('range_g') != 4:
            raise ValueError('Неподдерживаемые параметры измерения')
        for key in ('devid', 'uptime_ms', 'overrun_events', 'queue_drops', 'tx_drops'):
            if type(status.get(key)) is not int or not 0 <= status[key] < 2**32:
                raise ValueError('Неверный счётчик ' + key)
        samples = obj.get('samples')
        if not isinstance(samples, list) or len(samples) > 100:
            raise ValueError('Не более 100 отсчётов в пакете')
        if samples and (status['ok'] is not True or status['devid'] != 229):
            raise ValueError('Измерения от неподтверждённого датчика')
        previous = -1
        for s in samples:
            if not isinstance(s, list) or len(s) != 5 or any(type(v) is not int for v in s):
                raise ValueError('Отсчёт: [seq, read_us, raw_x, raw_y, raw_z]')
            if not previous < s[0] < 2**32 or not 0 <= s[1] < 2**32 or any(not -32768 <= v <= 32767 for v in s[2:]):
                raise ValueError('Неверный отсчёт или порядок номеров')
            previous = s[0]
        return obj

    def ingest(self, obj):
        self.validate(obj)
        now = time.time()
        device, boot, batch = obj['device_id'], obj['boot_id'], obj['batch_id']
        samples, status = obj['samples'], obj['status']
        canonical = json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()
        digest = hashlib.sha256(canonical).hexdigest()
        with self.lock:
            prior = self.db.execute('SELECT digest FROM batches WHERE device=? AND boot=? AND batch=?',
                                    (device, boot, batch)).fetchone()
            if prior:
                if prior[0] != digest:
                    raise ValueError('Повторный batch_id с другим содержимым')
                self.duplicates += 1
                return {'ok': True, 'batch_id': batch, 'duplicate': True}
            if self.device and self.device != device and time.monotonic()-self.last_seen < 5:
                raise ValueError('Другой датчик уже передаёт данные')
            if boot == self.boot and (batch <= self.last_batch or (samples and self.last_seq is not None and samples[0][0] <= self.last_seq)):
                raise ValueError('Устаревший пакет')
            try:
                self.db.execute('INSERT INTO batches VALUES (?,?,?,?,?,?,?,?,?)',
                    (device, boot, batch, now, samples[0][0] if samples else None,
                     samples[-1][0] if samples else None, json.dumps(status),
                     zlib.compress(json.dumps(samples, separators=(',', ':')).encode()), digest))
                self.db.commit()
            except sqlite3.Error as exc:
                self.db.rollback()
                self.error = 'Не удалось сохранить данные: ' + str(exc)
                raise RuntimeError(self.error)
            if boot != self.boot or device != self.device:
                self.points.clear()
                self.last_seq = None
                self.last_batch = -1
            self.device, self.boot, self.last_batch = device, boot, batch
            self.status = dict(status)
            self.last_seen = time.monotonic()
            for seq, read_us, x, y, z in samples:
                if self.last_seq is not None:
                    self.gaps += seq-self.last_seq-1
                self.last_seq = seq
                self.received += 1
                self.points.append({'seq':seq, 'read_us':read_us, 'raw':[x,y,z],
                                    'g':[v*.0039 for v in (x,y,z)],
                                    'overrun_events':status['overrun_events']})
            if samples:
                self.last_sample = time.monotonic()
            self.error = ''
            if now-self.summary_at >= 1 and samples:
                self.summary_at = now
                values = metrics(list(self.points)[-100:])
                mag = math.sqrt(sum(v*v for v in self.points[-1]['g']))
                self.db.execute('INSERT OR REPLACE INTO summaries VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (now, device, boot, len(samples), *[v['rms'] for v in values],
                     max(v['peak'] for v in values), mag, self.gaps))
                self.db.commit()
            self.maintain()
            return {'ok':True, 'batch_id':batch, 'duplicate':False}

    def maintain(self):
        now=time.time()
        with self.lock:
            if now-self.cleanup_at >= 60:
                self.cleanup_at=now
                self.db.execute('DELETE FROM batches WHERE received < ?', (now-RETENTION,))
                self.db.execute('DELETE FROM summaries WHERE received < ?', (now-RETENTION,))
                self.db.commit()
                self.db.execute('PRAGMA wal_checkpoint(PASSIVE)')

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            points = list(self.points)
            age = now-self.last_sample if self.last_sample else None
            if now-self.cache_at >= .5:
                self.cached_metrics = metrics(points[-200:])
                self.cached_spectrum = spectrum(points, 100)
                self.cache_at = now
            disk = shutil.disk_usage(self.folder)
            return {'connected':bool(self.last_seen and now-self.last_seen < 5),
                    'port':'Wi-Fi → Raspberry Pi', 'demo':False, 'error':self.error,
                    'status':self.status, 'points':points, 'received':self.received,
                    'invalid':0, 'gaps':self.gaps, 'restarts':0, 'age':age,
                    'status_age':now-self.last_seen if self.last_seen else None,
                    'metrics':self.cached_metrics, 'spectrum':self.cached_spectrum,
                    'log':[], 'recording':False, 'record_name':'', 'record_count':0,
                    'hub':True, 'device_id':self.device, 'boot_id':self.boot,
                    'duplicates':self.duplicates, 'retention_days':7,
                    'disk_free_bytes':disk.free, 'server_time':time.time()}

    def history(self, start, end):
        step = max(1, math.ceil((end-start)/800))
        with self.lock:
            rows = self.db.execute('''SELECT CAST(received / ? AS INTEGER)*?,
                AVG(rms_x),AVG(rms_y),AVG(rms_z),MAX(peak),AVG(magnitude)
                FROM summaries WHERE received BETWEEN ? AND ?
                GROUP BY CAST(received / ? AS INTEGER) ORDER BY received''',
                (step,step,start,end,step)).fetchall()
        return {'step_seconds':step, 'points':[dict(zip(
            ['time','rms_x','rms_y','rms_z','peak','magnitude'],row)) for row in rows]}

    def export(self, start, end):
        # A separate connection allows streaming an archive without holding the live lock.
        db = sqlite3.connect(str(self.folder/'history.sqlite3'))
        try:
            rows = db.execute('SELECT device,boot,received,status,data FROM batches WHERE received BETWEEN ? AND ? ORDER BY received', (start,end))
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(['device_id','session','seq','read_us','received_utc','odr_hz',
                             'raw_x','raw_y','raw_z','x_g','y_g','z_g','overrun_events','queue_drops','tx_drops'])
            yield buffer.getvalue().encode()
            for device,boot,received,status,blob in rows:
                buffer.seek(0); buffer.truncate(0)
                status = json.loads(status)
                stamp = datetime.fromtimestamp(received,timezone.utc).isoformat()
                for seq,read_us,x,y,z in json.loads(zlib.decompress(blob)):
                    writer.writerow([device,boot,seq,read_us,stamp,100,x,y,z,
                                     x*.0039,y*.0039,z*.0039,status['overrun_events'],
                                     status['queue_drops'],status['tx_drops']])
                yield buffer.getvalue().encode()
        finally:
            db.close()


def handler_for(hub, hosts):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def trusted(self):
            host = self.headers.get('Host', '')
            origin = self.headers.get('Origin')
            return host in hosts and (not origin or origin == 'http://'+host)

        def send(self, data, code=200, kind='application/json; charset=utf-8'):
            body = data if isinstance(data,bytes) else json.dumps(data,ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type',kind)
            self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.end_headers()
            try:self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):pass

        def do_POST(self):
            if not self.trusted():
                return self.send({'error':'Недопустимый адрес'},403)
            if self.path != '/api/v1/ingest':
                return self.send({'error':'Сбор работает автоматически на Pi'},404)
            if not hmac.compare_digest(self.headers.get('Authorization',''), 'Bearer '+hub.token):
                return self.send({'error':'Неверный ключ датчика'},401)
            try:
                n = int(self.headers.get('Content-Length','0'))
                if not 0 < n <= 32768:
                    raise ValueError('Недопустимый размер пакета')
                body = self.rfile.read(n)
                if len(body) != n:
                    raise ValueError('Неполный пакет')
                self.send(hub.ingest(json.loads(body)))
            except (ValueError, TypeError, UnicodeDecodeError) as exc:
                self.send({'error':str(exc)},400)
            except (RuntimeError, sqlite3.Error) as exc:
                self.send({'error':str(exc)},503)

        def do_GET(self):
            if not self.trusted():
                return self.send({'error':'Недопустимый адрес'},403)
            parsed = urlparse(self.path)
            if parsed.path in ('/','/app.js','/style.css'):
                file = ROOT/'web'/('index.html' if parsed.path == '/' else parsed.path[1:])
                kind = {'/':'text/html; charset=utf-8','/app.js':'text/javascript','/style.css':'text/css'}[parsed.path]
                return self.send(file.read_bytes(),kind=kind)
            if parsed.path == '/api/state':
                return self.send(hub.snapshot())
            if parsed.path == '/api/ports':
                return self.send([])
            if parsed.path == '/api/health':
                return self.send({'ok':True,'service':'vibration-lab','protocol':2})
            if parsed.path in ('/api/history','/api/export'):
                try:
                    query = parse_qs(parsed.query)
                    start,end = float(query.get('start',[time.time()-3600])[0]),float(query.get('end',[time.time()])[0])
                    if not all(math.isfinite(x) for x in (start,end)) or not 0 < end-start <= RETENTION+1:
                        raise ValueError('Выберите интервал от 1 секунды до 7 дней')
                    if parsed.path == '/api/history':
                        return self.send(hub.history(start,end))
                    self.send_response(200)
                    self.send_header('Content-Type','text/csv; charset=utf-8')
                    self.send_header('Content-Disposition','attachment; filename="vibration-history.csv"')
                    self.send_header('Connection','close')
                    self.end_headers()
                    self.close_connection = True
                    for block in hub.export(start,end):
                        self.wfile.write(block)
                except ValueError as exc:
                    return self.send({'error':str(exc)},400)
                except (BrokenPipeError,ConnectionResetError):pass
                return
            self.send({'error':'Не найдено'},404)
    return Handler


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--bind',default='0.0.0.0')
    p.add_argument('--port',type=int,default=8765)
    p.add_argument('--config',type=Path,default=Path.home()/'.config/vibration-lab/private.json')
    p.add_argument('--data',type=Path,default=Path.home()/'.local/share/vibration-lab')
    args=p.parse_args()
    config=json.loads(args.config.read_text())
    if not isinstance(config.get('token'),str) or len(config['token'])<32:
        p.error('Нужен ключ датчика длиной не менее 32 символов')
    hub=Hub(args.data,config['token'])
    hosts={f'{h}:{args.port}' for h in config.get('hosts',['127.0.0.1','localhost','pi4.local','192.168.1.20','10.42.0.1'])}
    class Server(ThreadingHTTPServer):
        def service_actions(self):
            try:hub.maintain()
            except sqlite3.Error as exc:hub.error='Ошибка обслуживания архива: '+str(exc)
    server=Server((args.bind,args.port),handler_for(hub,hosts))
    print(f'Vibration Lab listening on {args.bind}:{args.port}',flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:
        server.server_close();hub.db.close()


if __name__=='__main__':main()
