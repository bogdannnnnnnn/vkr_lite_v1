#!/usr/bin/env python3
"""Back up the working Pi, deploy v3 offline, activate only after import checks."""
import argparse, getpass, io, re, tarfile, time, zipfile
from pathlib import Path



def build_archive(root, code_only):
    runtime = root.parent / "runtime"
    site = runtime / "web-dist"
    html = (site / "index.html").read_text(encoding="utf-8")
    for asset in re.findall(r'(?:src|href)="(/assets/[^"]+)"', html):
        if not (site / asset.lstrip("/")).is_file():
            raise FileNotFoundError("Нет файла интерфейса: " + asset)

    wheels = [] if code_only else sorted((runtime / "pi-wheels").glob("*.whl"))
    if not code_only and not wheels:
        raise FileNotFoundError("Нет пакетов для офлайн-установки в runtime/pi-wheels")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for directory, destination in [(root / "vibration", "vibration"), (site, "frontend/dist")]:
            for file in sorted(directory.rglob("*")):
                if file.is_file() and "__pycache__" not in file.parts and file.suffix != ".pyc":
                    tar.add(file, arcname=destination + "/" + file.relative_to(directory).as_posix())
        for name in ["hub.py", "app.py", "tools/install_fleet.py", "tools/migrate_archive.py",
                     "tools/simulate_fleet.py"]:
            tar.add(root / name, arcname=name)
        for wheel in wheels:
            with zipfile.ZipFile(wheel) as package:
                if package.testzip() is not None:
                    raise ValueError("Ошибка CRC в " + wheel.name)
            tar.add(wheel, arcname="wheels/" + wheel.name)
    archive.seek(0)
    return archive


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--code-only", action="store_true")
    p.add_argument("--check", action="store_true", help="Только собрать и проверить архив локально")
    a = p.parse_args()
    root = Path(__file__).resolve().parents[1]
    archive = build_archive(root, a.code_only)
    if a.check:
        with tarfile.open(fileobj=archive, mode="r:gz") as bundle:
            print(f"Архив для Pi: {len(bundle.getnames())} файлов, {archive.getbuffer().nbytes} байт")
        return
    import paramiko
    from configure_pi_network import VerifiedKey

    password = getpass.getpass("Пароль pi4: ")
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(VerifiedKey())
    c.connect(
        "192.168.1.20",
        username="pi4",
        password=password,
        timeout=8,
        look_for_keys=False,
        allow_agent=False,
    )

    def run(command, sudo=False):
        i, o, e = c.exec_command(command, timeout=180)
        if sudo:
            i.write(password + "\n")
            i.flush()
            i.channel.shutdown_write()
        text = o.read().decode()
        error = e.read().decode()
        status = o.channel.recv_exit_status()
        if text:
            print(text, flush=True)
        if status:
            raise RuntimeError(error or "Remote command failed")

    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    backup = "/home/pi4/vibration-backups/" + stamp
    run('sudo -S -p "" date -u -s @' + str(int(time.time())), True)
    run("mkdir -p " + backup)
    run(
        "cp /etc/systemd/system/vibration-lab.service "
        + backup
        + "/vibration-lab.service"
    )
    # SQLite online backup, never copy a live WAL database without its transaction state.
    backup_code = (
        "from pathlib import Path; import sqlite3; folder=Path.home()/'.local/share/vibration-lab'; target=Path('"
        + backup
        + "'); [(lambda a,b:(a.backup(b),a.close(),b.close()))(sqlite3.connect(p),sqlite3.connect(target/p.name)) for p in folder.glob('*.sqlite3')]"
    )
    import shlex

    run("/usr/bin/python3 -B -c " + shlex.quote(backup_code))
    run(
        "tar -czf "
        + backup
        + "/project.tar.gz --exclude=wheels -C /home/pi4 vibration-lab"
    )
    s = c.open_sftp()
    s.putfo(archive, "/home/pi4/fleet-update.tar.gz")
    s.close()
    # Do not overwrite mmap'ed native Python libraries while the server is running.
    run('sudo -S -p "" systemctl stop vibration-lab.service', True)
    try:
        run("tar -xzf /home/pi4/fleet-update.tar.gz -C /home/pi4/vibration-lab")
        run("/usr/bin/python3 -B /home/pi4/vibration-lab/tools/install_fleet.py")
        run(
            'sudo -S -p "" sh -c '
            + shlex.quote(
                "rfkill unblock bluetooth; cp /home/pi4/vibration-lab/vibration-lab.service /etc/systemd/system/vibration-lab.service && systemctl daemon-reload && systemctl enable vibration-lab.service && systemctl restart vibration-lab.service"
            ),
            True,
        )
        time.sleep(3)
        run(
            "curl -fsS --retry 10 --retry-delay 2 --retry-connrefused --max-time 5 http://127.0.0.1:8765/api/health"
        )
    except Exception:
        print("Update failed; restoring prior application and service", flush=True)
        run('sudo -S -p "" systemctl stop vibration-lab.service', True)
        run("tar -xzf " + backup + "/project.tar.gz -C /home/pi4")
        run(
            'sudo -S -p "" sh -c '
            + shlex.quote(
                "cp "
                + backup
                + "/vibration-lab.service /etc/systemd/system/vibration-lab.service && systemctl daemon-reload && systemctl restart vibration-lab.service"
            ),
            True,
        )
        raise
    print("Backup:", backup)
    c.close()


if __name__ == "__main__":
    main()
