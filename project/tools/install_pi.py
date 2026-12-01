#!/usr/bin/env python3
"""Run as root on Pi, after project upload. Keeps credentials outside the project."""
import json
import os
from pathlib import Path
import pwd
import secrets
import subprocess


def run(*args):
    result = subprocess.run(args, text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'Configuration command failed')
    return result.stdout


def main():
    if os.geteuid()!=0:
        raise SystemExit('Run with sudo')
    account=pwd.getpwnam('pi4')
    home=Path(account.pw_dir)
    directory=home/'.config/vibration-lab'
    directory.mkdir(parents=True,exist_ok=True)
    os.chown(directory,account.pw_uid,account.pw_gid)
    os.chmod(directory,0o700)
    file=directory/'private.json'
    if file.exists():
        config=json.loads(file.read_text())
    else:
        config={'ssid':'VibrationLab-Pi4','password':secrets.token_urlsafe(15),
                'token':secrets.token_hex(32),'url':'http://10.42.0.1:8765',
                'hosts':['127.0.0.1','localhost','pi4','pi4.local','192.168.1.20','10.42.0.1']}
        fd=os.open(file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:json.dump(config,stream)
        os.chown(file,account.pw_uid,account.pw_gid)
    run('rfkill','unblock','wifi')
    run('nmcli','radio','wifi','on')
    # Preserve an existing regulatory domain. Channel 6 uses the 2.4 GHz band.
    reg=run('iw','reg','get')
    if 'country 00:' in reg and 'country RU:' not in reg:
        run('raspi-config','nonint','do_wifi_country','RU')
    exists=subprocess.run(['nmcli','connection','show','vkr-sensor-ap'],capture_output=True).returncode==0
    if not exists:
        run('nmcli','connection','add','type','wifi','ifname','wlan0','con-name','vkr-sensor-ap',
            'ssid',config['ssid'],'802-11-wireless.mode','ap')
    run('nmcli','connection','modify','vkr-sensor-ap',
        '802-11-wireless.band','bg','802-11-wireless.channel','6',
        '802-11-wireless.powersave','2','wifi-sec.key-mgmt','wpa-psk',
        'wifi-sec.proto','rsn','wifi-sec.psk',config['password'],
        'ipv4.method','shared','ipv4.addresses','10.42.0.1/24',
        'ipv6.method','disabled','connection.autoconnect','yes',
        'connection.autoconnect-priority','200')
    run('nmcli','connection','up','vkr-sensor-ap')
    unit='''[Unit]
Description=Vibration Lab sensor receiver and dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi4
WorkingDirectory=/home/pi4/vibration-lab
ExecStart=/usr/bin/python3 -B /home/pi4/vibration-lab/hub.py
Restart=on-failure
RestartSec=2
UMask=0077
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
'''
    Path('/etc/systemd/system/vibration-lab.service').write_text(unit)
    run('systemctl','daemon-reload')
    run('systemctl','enable','--now','vibration-lab.service')
    run('systemctl','restart','vibration-lab.service')
    print('Wi-Fi AP configured; dashboard service:',run('systemctl','is-active','vibration-lab.service').strip())
    print(run('ip','-brief','address'))
    print('Dashboard: http://192.168.1.20:8765')
    print('Credentials stored privately on Pi; not printed.')


if __name__=='__main__':main()
