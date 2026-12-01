#!/usr/bin/env python3
"""Control and observe the ESP's authenticated raw-LoRa link over USB."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import serial
from esp_usb import select_port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'configure', 'send', 'observe'))
    parser.add_argument('--port')
    parser.add_argument('--frequency', type=int, choices=(868900000, 869100000))
    parser.add_argument('--sf', type=int, choices=(5, 6, 7, 8, 9))
    parser.add_argument('--bandwidth', type=int, choices=(125000, 250000))
    parser.add_argument('--mode', choices=('summary', 'samples'))
    parser.add_argument('--power', type=int, choices=range(-9, 11))
    parser.add_argument('--interval', type=int)
    parser.add_argument('--attempts', type=int, choices=(1, 2, 3))
    switches = parser.add_mutually_exclusive_group()
    switches.add_argument('--enable', action='store_true')
    switches.add_argument('--disable', action='store_true')
    parser.add_argument('--seconds', type=float, default=10)
    parser.add_argument('--wait', type=float, default=0,
                        help='After send, wait for matching authenticated ACK or explicit failure')
    args = parser.parse_args()
    if args.interval is not None and args.interval < 8:
        parser.error('Interval must be at least 8 seconds (60 in summary mode)')
    if not 0 <= args.wait <= 600 or not 0 < args.seconds <= 3600:
        parser.error('Observation duration out of range')
    if args.action != 'configure' and any((args.frequency, args.sf, args.power is not None,
                                           args.interval, args.attempts, args.enable, args.disable,
                                           args.bandwidth, args.mode)):
        parser.error('Configuration flags require configure')
    command = {'command': {'configure':'lora_config','send':'lora_send'}.get(args.action,'lora_status')}
    if args.action == 'configure':
        for key,value in (('frequency_hz',args.frequency),('sf',args.sf),('power_dbm',args.power),
                           ('interval_s',args.interval),('max_attempts',args.attempts),
                           ('bandwidth_hz',args.bandwidth),('mode',args.mode)):
            if value is not None: command[key]=value
        if args.enable or args.disable: command['enable']=args.enable
    port = select_port(parser,args.port)
    project = Path(__file__).resolve().parents[1]
    state = project.parent / ".local" if project.name == "project" and (project / "platformio.ini").is_file() else project
    directory = state / "verification"
    directory.mkdir(parents=True, exist_ok=True)
    output=directory/('lora-link-usb-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'.json')
    report={'started_utc':datetime.now(timezone.utc).isoformat(),'port':port,
            'command':command,'statuses':[],'responses':[],'ok':False}
    try:
        with serial.Serial(port,115200,timeout=.2,exclusive=True) as usb:
            usb.reset_input_buffer()
            def read(seconds):
                deadline=time.monotonic()+seconds
                while time.monotonic()<deadline:
                    try: row=json.loads(usb.readline(16384))
                    except (ValueError,UnicodeError): continue
                    if not isinstance(row,dict): continue
                    kind=row.get('type')
                    if kind=='status':
                        report['statuses'].append(row)
                        return row
                    if kind in ('lora_status','lora_config','lora_send'):
                        report['responses'].append(row)
                        return row
                return None
            deadline=time.monotonic()+8
            initial=None
            while time.monotonic()<deadline:
                row=read(1)
                if row and row.get('type')=='status': initial=row;break
            if not initial or initial.get('firmware')!='3.0.7':
                raise RuntimeError('Expected running LoRa link firmware 3.0.7')
            report['status_before']=initial
            usb.write((json.dumps(command)+'\n').encode('ascii'));usb.flush()
            response=None
            deadline=time.monotonic()+8
            while time.monotonic()<deadline:
                row=read(1)
                if row and row.get('type')==command['command']:
                    response=row;break
            if response is None: raise RuntimeError('No command response')
            print(json.dumps(response,ensure_ascii=False),flush=True)
            if not response.get('ok'): raise RuntimeError(response.get('error','Command rejected'))
            report['ok']=True
            if args.action=='send' and args.wait:
                report['ok']=False
                target=response['sequence']
                progress=None
                deadline=time.monotonic()+args.wait
                while time.monotonic()<deadline:
                    usb.write(b'{"command":"lora_status"}\n');usb.flush()
                    until=time.monotonic()+2
                    while time.monotonic()<until:
                        row=read(.5)
                        if not row or row.get('type')!='lora_status':continue
                        current=(row.get('tx_attempts'),row.get('pending_attempts'),row.get('last_error'))
                        if current!=progress:
                            print(json.dumps({'waiting_for_ack':target,'tx_attempts':row.get('tx_attempts'),
                                              'pending_attempts':row.get('pending_attempts'),
                                              'last_error':row.get('last_error'),
                                              'duty_wait_ms':row.get('duty_wait_ms')}),flush=True)
                            progress=current
                        if row.get('acked',0)>0 and row.get('last_acked_sequence')==target:
                            report['ok']=True;report['ack_confirmed']=row
                            print(json.dumps({'ack_confirmed':True,'sequence':target,'status':row}),flush=True)
                            break
                        if not row.get('pending') and row.get('last_sequence')==target:
                            raise RuntimeError('Frame completed without ACK: '+row.get('last_error','unknown'))
                    if report['ok']:break
                if not report['ok']:raise RuntimeError('ACK observation deadline exceeded; frame may remain pending')
            elif args.action=='observe':
                deadline=time.monotonic()+args.seconds
                while time.monotonic()<deadline:
                    row=read(1)
                    if row and row.get('type')=='status':
                        print(json.dumps({k:row.get(k) for k in ('uptime_ms','ok','odr','overrun_events','queue_drops','lora')}),flush=True)
    except Exception as exc:
        report['ok']=False;report['error']=str(exc)
    finally:
        report['finished_utc']=datetime.now(timezone.utc).isoformat()
        output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print('Report:',output,flush=True)
    if not report['ok']:raise SystemExit(report.get('error','Failed'))


if __name__=='__main__':main()
