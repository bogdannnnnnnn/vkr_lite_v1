import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import recovery


FLASH = 0x100000
TABLE = 0xA000  # deliberately not a stock offset
APP = 0x20000
SLOT = 0x10000


def image(chip=9, revision=0, payload=0x5A, digest=True):
    head = bytearray(24)
    head[:2] = b"\xe9\x01"
    struct.pack_into("<I", head, 4, 0x40380000)
    struct.pack_into("<HBHH", head, 12, chip, 0, revision, 65535)
    head[23] = digest
    data = struct.pack("<I", 0xABCD5432) + bytes([payload]) * 252
    raw = bytes(head) + struct.pack("<II", 0x3C000020, len(data)) + data
    checksum = 0xEF
    for byte in data:
        checksum ^= byte
    raw += bytes(15 - len(raw) % 16) + bytes([checksum])
    return raw + hashlib.sha256(raw).digest() if digest else raw


def record(name, kind, subtype, offset, size, flags=0):
    return struct.pack("<2sBBII16sI", b"\xaa\x50", kind, subtype, offset, size,
                       name.encode(), flags)


def table(records, with_md5=True):
    raw = b"".join(records)
    if with_md5:
        raw += b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(raw).digest()
    return raw.ljust(4096, b"\xff")


def records(subtype=0x10, flags=0):
    return [
        record("cfg", 1, 2, 0xB000, 0x2000),
        record("keys", 1, 4, 0xD000, 0x1000),
        record("select", 1, 0, 0xE000, 0x2000),
        record("app0", 0, subtype, APP, SLOT, flags),
        record("app1", 0, 0x11, 0x30000, SLOT),
    ]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        private_tmp = Path(tempfile.gettempdir())
        self.tmp = tempfile.TemporaryDirectory(dir=private_tmp)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dump_path = self.root / "dump.bin"
        self.metadata_path = self.root / "metadata.json"
        self.candidate_path = self.root / "build.bin"
        self.out = self.root / "out"
        self.out.mkdir(mode=0o700)
        self.original = image()
        self.dump = bytearray(b"\xff" * FLASH)
        self.dump[TABLE:TABLE + 4096] = table(records())
        self.dump[0xB000:0xD000] = b"N" * 0x2000
        self.dump[0xD000:0xE000] = b"K" * 0x1000
        self.dump[APP:APP + len(self.original)] = self.original
        self.metadata = {
            "board": "board-1",
            "mac": "02:08:00:00:00:01",
            "chip_id": 9,
            "chip_revision": 2,
            "flash_size": FLASH,
            "dump_sha256": "",
            "partition_table_offset": TABLE,
            "active_app": {"label": "app0", "offset": APP, "next_boot_confirmed": True},
            "security": dict.fromkeys(recovery.DISABLED, False),
            "operator": "offline fixture",
            "sources": {name: "offline fixture " + name for name in recovery.SOURCE_KEYS},
        }

    def save(self, correct_hash=True):
        self.dump_path.write_bytes(self.dump)
        if correct_hash:
            self.metadata["dump_sha256"] = hashlib.sha256(self.dump).hexdigest()
        self.metadata_path.write_text(json.dumps(self.metadata), encoding="utf-8")

    def prepare(self, candidate=None):
        return recovery.prepare(self.dump_path, self.metadata_path, self.out, candidate)

    def reject(self, text, candidate=None, correct_hash=True):
        self.save(correct_hash=correct_hash)
        with self.assertRaisesRegex(recovery.RecoveryError, text):
            self.prepare(candidate)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_cli_writes_private_verified_artifacts_and_does_not_overwrite(self):
        self.save()
        candidate = image(payload=0xAB, digest=False)
        self.candidate_path.write_bytes(candidate)
        args = [sys.executable, "-B", str(TOOLS / "recovery.py"),
                "--dump", str(self.dump_path), "--metadata", str(self.metadata_path),
                "--output-root", str(self.out), "--candidate", str(self.candidate_path)]
        completed = subprocess.run(args, check=True, capture_output=True, text=True)
        manifest_path = Path(completed.stdout.strip())
        self.assertEqual(manifest_path, self.out.resolve() / "board-1" / "manifest.json")
        manifest = json.loads(manifest_path.read_bytes())
        self.assertIn("physical board binding", manifest["scope"])
        self.assertEqual(manifest["source_dump"]["sha256"], self.metadata["dump_sha256"])
        self.assertEqual(manifest["active_partition"]["offset"], APP)
        self.assertEqual(manifest["candidate_app_image_size"], len(candidate))
        outputs = {
            "original-app-slot.bin": self.dump[APP:APP + SLOT],
            "candidate-app.bin": candidate,
            "partition-table.bin": self.dump[TABLE:TABLE + 4096],
            "nvs-0000b000.bin": b"N" * 0x2000,
            "nvs-keys-0000d000.bin": b"K" * 0x1000,
            "otadata-0000e000.bin": b"\xff" * 0x2000,
            "operator-metadata.json": self.metadata_path.read_bytes(),
        }
        self.assertEqual(stat.S_IMODE(manifest_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
        for name, expected in outputs.items():
            path = manifest_path.with_name(name)
            self.assertEqual(path.read_bytes(), expected)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            artifact = manifest["artifacts"][name]
            self.assertEqual(artifact["size"], len(expected))
            self.assertEqual(artifact["sha256"], hashlib.sha256(expected).hexdigest())
        before = manifest_path.read_bytes()
        repeated = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(repeated.returncode, 1)
        self.assertIn("already exists", repeated.stderr)
        self.assertEqual(manifest_path.read_bytes(), before)

    def test_factory_with_original_candidate_and_without_ota_or_keys(self):
        entries = records(subtype=0)
        self.dump[TABLE:TABLE + 4096] = table([entries[0], entries[3]])
        self.save()
        manifest_path = self.prepare()
        self.assertEqual(manifest_path.with_name("candidate-app.bin").read_bytes(), self.original)
        self.assertEqual(len(manifest_path.with_name("original-app-slot.bin").read_bytes()), SLOT)

    def test_bad_dump_lengths_and_hash(self):
        self.dump.pop()
        self.reject("dump length")
        self.dump.extend(b"\xff\xff")
        self.reject("dump length")
        self.dump.pop()
        self.metadata["dump_sha256"] = "0" * 64
        self.reject("dump SHA-256", correct_hash=False)

    def test_table_is_not_guessed(self):
        self.metadata["partition_table_offset"] += 4096
        self.reject("invalid partition magic")

    def test_bad_tables(self):
        good = table(records())
        variants = [
            ("MD5 mismatch", good[:5 * 32 + 16] + bytes(16) + good[6 * 32:]),
            ("invalid partition table MD5 record", good[:5 * 32 + 2] + b"\0" + good[5 * 32 + 3:]),
            ("missing table MD5", table(records(), with_md5=False)),
            ("table trailer", good[:-1] + b"\0"),
            ("overlap", table(records() + [record("other", 1, 0x80, APP + 4096, 4096)])),
            ("conflicts with boot/table", table(records() + [record("other", 1, 0x80, TABLE, 4096)])),
            ("exceeds flash", table(records() + [record("other", 1, 0x80, FLASH - 4096, 8192)])),
            ("encrypted or unsupported", table(records(flags=1))),
            ("encrypted or unsupported", table(records(flags=0x100))),
            ("duplicate partition label", table(records() + [record("app0", 1, 0x80, 0x80000, 4096)])),
        ]
        for message, data in variants:
            with self.subTest(message=message):
                self.dump[TABLE:TABLE + 4096] = data
                self.reject(message)

    def test_active_mismatch_unconfirmed_and_unsupported(self):
        self.metadata["active_app"]["offset"] = 0x30000
        self.reject("label/offset")
        self.metadata["active_app"]["offset"] = APP
        self.metadata["active_app"]["next_boot_confirmed"] = False
        self.reject("next boot must be confirmed")
        self.metadata["active_app"]["next_boot_confirmed"] = True
        self.dump[TABLE:TABLE + 4096] = table(records(subtype=0x20))
        self.reject("unsupported active slot")
        entries = records()
        self.dump[TABLE:TABLE + 4096] = table(entries[:2] + entries[3:])
        self.reject("requires an otadata partition")

    def test_security_and_chip_claims_must_be_explicit(self):
        for flag in self.metadata["security"]:
            for value in (True, None, 0, "false"):
                with self.subTest(flag=flag, value=value):
                    self.metadata["security"][flag] = value
                    self.reject(flag + " must be confirmed disabled")
            self.metadata["security"][flag] = False
        self.metadata["chip_id"] = 5
        self.reject("expected ESP32-S3")

    def test_bad_images(self):
        variants = [
            ("size limit", b"\xff" * (SLOT + 1)),
            ("chip ID is not", image(chip=5)),
            ("chip revision", image(revision=3)),
            ("truncated ESP segment", self.original[:50]),
            ("checksum block", self.original[:-33] + bytes([self.original[-33] ^ 1]) + self.original[-32:]),
            ("image SHA-256", self.original[:-1] + bytes([self.original[-1] ^ 1])),
            ("image SHA-256", self.original[:-14]),
            ("trailer", self.original + b"\0" * 16),
            ("app descriptor", self.original[:32] + b"\0" * 4 + self.original[36:]),
        ]
        for message, data in variants:
            with self.subTest(message=message):
                self.candidate_path.write_bytes(data)
                self.reject(message, self.candidate_path)
        self.dump[APP + 12] = 5
        self.reject("chip ID is not")

    def test_refuses_public_root_and_existing_board_symlink(self):
        self.save()
        self.out.chmod(0o755)
        with self.assertRaisesRegex(recovery.RecoveryError, "no group/other access"):
            self.prepare()
        self.out.chmod(0o700)
        (self.out / "board-1").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(recovery.RecoveryError, "already exists"):
            self.prepare()
        self.assertFalse((self.root / "manifest.json").exists())

    def test_refuses_nonregular_inputs_and_duplicate_metadata(self):
        self.save()
        os.mkfifo(self.candidate_path)
        with self.assertRaisesRegex(recovery.RecoveryError, "regular, non-symlink"):
            self.prepare(self.candidate_path)
        self.metadata_path.write_text('{"chip_id": 9, "chip_id": 9}', encoding="utf-8")
        with self.assertRaisesRegex(recovery.RecoveryError, "duplicate JSON"):
            self.prepare()
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
