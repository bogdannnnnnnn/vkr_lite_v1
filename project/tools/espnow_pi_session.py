#!/usr/bin/env python3
"""Temporary pinned SSH session; password stays in the operator process only."""
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import shlex
import tempfile
import time
import uuid
import paramiko

DIRECTORY = Path('/private/tmp/vkr-espnow-session-20261025')
SOCKET = DIRECTORY / 'control.sock'
FINGERPRINT = 'SHA256:xjRMs6RaGRqQwXbLS5JyBA73sQvxq+0xct49NGuE610'

class PinnedKey(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        actual = 'SHA256:' + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')
        if actual != FINGERPRINT:
            raise paramiko.SSHException('Unexpected Raspberry Pi host key')

def receive(sock):
    chunks = []
    while True:
        part = sock.recv(65536)
        if not part:
            break
        chunks.append(part)
        if sum(map(len, chunks)) > 8 * 1024 * 1024:
            raise ValueError('Request too large')
    return b''.join(chunks)

def exchange(data):
    payload = json.dumps(data).encode()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(180)
        sock.connect(str(SOCKET))
        sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
        return json.loads(receive(sock))

def request():
    data = json.load(sys.stdin)
    incoming = data.pop('input', None)
    if incoming is None:
        result = exchange(data)
    else:
        # Compatibility with an already running helper: confidential stdin goes
        # through a temporary SFTP file inside a private directory, never argv.
        directory = '/home/pi4/espnow-bench/private-inputs'
        remote = directory + '/' + uuid.uuid4().hex + '.json'
        local = None
        try:
            prepared = exchange({'command': 'mkdir -p ' + shlex.quote(directory) + '; chmod 700 ' + shlex.quote(directory)})
            if prepared.get('code') != 0:
                raise RuntimeError('Private stdin directory unavailable')
            fd, local = tempfile.mkstemp(prefix='vkr-espnow-input-', dir='/private/tmp')
            with os.fdopen(fd, 'w') as output:
                output.write(incoming)
            copied = exchange({'op': 'put', 'local': local, 'remote': remote})
            if not copied.get('ok'):
                raise RuntimeError('Private stdin transfer failed')
            command = data['command']
            data['command'] = '( ' + command + ' ) < ' + shlex.quote(remote)
            result = exchange(data)
        finally:
            if local is not None:
                Path(local).unlink(missing_ok=True)
            exchange({'command': 'rm -f ' + shlex.quote(remote)})
    print(json.dumps(result, ensure_ascii=False))

def serve():
    password = getpass.getpass('Пароль pi4 (ввод скрыт): ')
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(PinnedKey())
    client.connect('192.168.1.20', username='pi4', password=password,
                   look_for_keys=False, allow_agent=False, timeout=8,
                   auth_timeout=15, banner_timeout=10)
    client.get_transport().set_keepalive(15)
    DIRECTORY.mkdir(mode=0o700)
    os.chmod(DIRECTORY, 0o700)
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(SOCKET))
    os.chmod(SOCKET, 0o600)
    server.listen(4)
    server.settimeout(10)
    print('Подключено. Оставь это окно открытым до завершения теста ESP-NOW.', flush=True)
    expires = time.monotonic() + 7200
    try:
        while time.monotonic() < expires:
            try:
                connection, _ = server.accept()
            except socket.timeout:
                continue
            close = False
            with connection:
                connection.settimeout(150)
                try:
                    data = json.loads(receive(connection))
                    operation = data.get('op', 'exec')
                    if operation == 'close':
                        close = True
                        result = {'closed': True}
                    elif operation in ('put', 'get'):
                        with client.open_sftp() as sftp:
                            if operation == 'put':
                                sftp.put(data['local'], data['remote'])
                            else:
                                sftp.get(data['remote'], data['local'])
                        result = {'ok': True, 'op': operation}
                    elif operation == 'exec':
                        stdin, stdout, stderr = client.exec_command(data['command'], timeout=min(120, data.get('timeout', 30)))
                        if data.get('sudo'):
                            stdin.write(password + '\n')
                            stdin.flush()
                        stdin.channel.shutdown_write()
                        result = {'stdout': stdout.read().decode(errors='replace'),
                                  'stderr': stderr.read().decode(errors='replace'),
                                  'code': stdout.channel.recv_exit_status()}
                    else:
                        raise ValueError('Unknown operation')
                except Exception as error:
                    result = {'error_type': type(error).__name__}
                rendered = json.dumps(result, ensure_ascii=False)
                if password:
                    rendered = rendered.replace(password, '[redacted]')
                connection.sendall(rendered.encode())
            if close:
                break
    finally:
        client.close()
        password = None
        server.close()
        SOCKET.unlink(missing_ok=True)
        DIRECTORY.rmdir()
        print('Сеанс закрыт.', flush=True)

if __name__ == '__main__':
    if sys.argv[1:] == ['request']:
        request()
    else:
        serve()
