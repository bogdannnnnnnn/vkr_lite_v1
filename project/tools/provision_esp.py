#!/usr/bin/env python3
"""Copy the Pi's private network settings into ESP NVS over USB, without logging them."""
import argparse
import getpass
import json
import re
import shlex
import time

import paramiko
import serial
from serial.tools import list_ports
from configure_pi_network import VerifiedKey


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--port')
    parser.add_argument('--existing', action='store_true',
                        help='Restore the attached registered ESP using its current individual key from Pi')
    args=parser.parse_args()
    ports=[p.device for p in list_ports.comports() if p.vid==0x303A]
    port=args.port or (ports[0] if len(ports)==1 else None)
    if not port:raise SystemExit('Specify --port for the ESP USB device')
    device = None
    if args.existing:
        with serial.Serial(port, 115200, timeout=.3, exclusive=True) as usb:
            usb.reset_input_buffer()
            usb.write(b'{"command":"setup_info"}\n')
            usb.flush()
            end = time.monotonic() + 5
            while time.monotonic() < end:
                try:
                    obj = json.loads(usb.readline(2048))
                except ValueError:
                    continue
                if isinstance(obj, dict) and 'ssid' in obj and 'device_id' in obj:
                    device = obj['device_id']
                    break
        if not isinstance(device, str) or not re.fullmatch(r'esp-[0-9a-f]{12}', device):
            raise SystemExit('Could not identify the running ESP over USB; no settings changed')
        print('Restoring registered device:', device, flush=True)
    password=getpass.getpass('Пароль пользователя pi4: ')
    client=paramiko.SSHClient();client.set_missing_host_key_policy(VerifiedKey())
    client.connect('192.168.1.20',username='pi4',password=password,timeout=7,look_for_keys=False,allow_agent=False)
    # A headless offline Pi may boot with the timestamp saved in its SD image.
    if not args.existing:
        stdin,stdout,stderr=client.exec_command('sudo -S -p "" sh -c \'date -u -s @'+str(int(time.time()))+'; if command -v fake-hwclock >/dev/null; then fake-hwclock save; fi\'')
        stdin.write(password+'\n');stdin.flush();stdin.channel.shutdown_write()
        if stdout.channel.recv_exit_status():raise SystemExit('Could not synchronise Pi time: '+stderr.read().decode())
        print('Pi clock synchronised with this Mac.',flush=True)
    sftp=client.open_sftp()
    with sftp.open('/home/pi4/.config/vibration-lab/private.json') as f:config=json.load(f)
    sftp.close()
    if args.existing:
        code = (
            "import sqlite3,json; "
            "db=sqlite3.connect('file:/home/pi4/.local/share/vibration-lab/fleet.sqlite3?mode=ro',uri=True); "
            "r=db.execute('SELECT token,enabled FROM devices WHERE id=?',"
            + repr((device,)) + ").fetchone(); "
            "print(json.dumps({'token':r[0] if r and r[1] else None})); db.close()"
        )
        _, stdout, stderr = client.exec_command('python3 -B -c ' + shlex.quote(code), timeout=15)
        reply = stdout.read()
        if stdout.channel.recv_exit_status():
            client.close()
            raise SystemExit('Could not read the device registration; no settings changed')
        key = json.loads(reply).get('token')
        if not isinstance(key, str) or len(key) < 32:
            client.close()
            raise SystemExit('This device is not registered or is disabled on Pi; no settings changed')
        config['token'] = key
    client.close()
    command={'command':'set_network',**{k:config[k] for k in ('ssid','password','url','token')}}
    with serial.Serial(port,115200,timeout=.3,exclusive=True) as usb:
        usb.reset_input_buffer()
        usb.write((json.dumps(command,separators=(',',':'))+'\n').encode())
        usb.flush()
        end=time.monotonic()+8
        while time.monotonic()<end:
            line=usb.readline(2048)
            try:obj=json.loads(line)
            except ValueError:continue
            if obj.get('type')=='network_config':
                if obj.get('ok'):
                    print('ESP network settings saved; restarting. Secrets were not printed.')
                    return
                raise SystemExit('ESP rejected the network settings')
    raise SystemExit('No configuration acknowledgement; verify the stream on Pi before retrying')


if __name__=='__main__':main()
