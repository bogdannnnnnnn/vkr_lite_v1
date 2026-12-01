#!/usr/bin/env python3
"""One-time direct Ethernet setup. Password is prompted, never written to disk."""
import base64
import getpass
import hashlib
import socket
import time

import paramiko

HOST = 'fe80::e65f:1ff:fe52:f3bb%en8'
FINGERPRINT = 'SHA256:xjRMs6RaGRqQwXbLS5JyBA73sQvxq+0xct49NGuE610'


class VerifiedKey(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        fingerprint = 'SHA256:' + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')
        if fingerprint != FINGERPRINT:
            raise paramiko.SSHException('SSH host key does not match the Pi already inspected')


def main():
    password = getpass.getpass('Пароль пользователя pi4: ')
    deadline = time.monotonic()+180
    while time.monotonic()<deadline:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(VerifiedKey())
        try:
            client.connect(HOST, username='pi4', password=password, timeout=2,
                           auth_timeout=5, banner_timeout=3, look_for_keys=False, allow_agent=False)
            print('SSH authenticated; configuring direct Ethernet', flush=True)
            command = """sudo -S -p '' sh -c 'nmcli connection show vkr-direct >/dev/null 2>&1 || nmcli connection add type ethernet ifname eth0 con-name vkr-direct ipv4.method manual ipv4.addresses 192.168.1.20/24 ipv4.never-default yes ipv6.method link-local connection.autoconnect yes connection.autoconnect-priority 100; nmcli connection up vkr-direct; ip -brief address'"""
            stdin, stdout, stderr = client.exec_command(command, timeout=20)
            stdin.write(password+'\n');stdin.flush();stdin.channel.shutdown_write()
            try:
                print(stdout.read().decode(), flush=True)
                err=stderr.read().decode()
                if err:print(err,flush=True)
            except (OSError,EOFError):
                print('Connection changed during network activation; verify 192.168.1.20',flush=True)
            finally:client.close()
            return
        except paramiko.AuthenticationException:
            raise SystemExit('SSH authentication failed')
        except (OSError,EOFError,paramiko.SSHException):
            client.close();time.sleep(2)
    raise SystemExit('Pi did not become reachable; no successful configuration confirmed')


if __name__ == '__main__':main()
