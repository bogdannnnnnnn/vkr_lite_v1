#!/usr/bin/env python3
"""Upload the offline-capable app to the verified Pi and install its service."""
import getpass
import argparse
from pathlib import Path
import posixpath

import paramiko
from configure_pi_network import VerifiedKey


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--update-only',action='store_true',help='Update the site without reconfiguring Wi-Fi')
    args=parser.parse_args()
    password=getpass.getpass('Пароль пользователя pi4: ')
    client=paramiko.SSHClient();client.set_missing_host_key_policy(VerifiedKey())
    client.connect('192.168.1.20',username='pi4',password=password,timeout=7,
                   look_for_keys=False,allow_agent=False)
    print('Authenticated on Pi',flush=True)
    root=Path(__file__).resolve().parent.parent
    remote='/home/pi4/vibration-lab'
    _,stdout,stderr=client.exec_command('mkdir -p /home/pi4/vibration-lab/web /home/pi4/vibration-lab/tools')
    if stdout.channel.recv_exit_status():raise RuntimeError(stderr.read().decode())
    sftp=client.open_sftp()
    for file in ['app.py','hub.py','web/index.html','web/app.js','web/style.css','tools/install_pi.py']:
        sftp.put(str(root/file),posixpath.join(remote,file))
    sftp.close()
    print('Project uploaded; restarting service' if args.update_only else 'Project uploaded; configuring AP and service',flush=True)
    command=('sudo -S -p "" systemctl restart vibration-lab.service' if args.update_only else
             'sudo -S -p "" /usr/bin/python3 -B /home/pi4/vibration-lab/tools/install_pi.py')
    stdin,stdout,stderr=client.exec_command(command,timeout=90)
    stdin.write(password+'\n');stdin.flush();stdin.channel.shutdown_write()
    print(stdout.read().decode(),flush=True)
    error=stderr.read().decode()
    if error:print(error,flush=True)
    code=stdout.channel.recv_exit_status()
    client.close()
    if code:raise SystemExit(code)


if __name__=='__main__':main()
