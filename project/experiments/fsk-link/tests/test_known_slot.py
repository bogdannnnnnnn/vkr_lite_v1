import hashlib
import io
import json
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import known_slot as k


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def image(payload_size, fill):
    header = bytearray(24)
    header[:2] = b"\xe9\x01"
    struct.pack_into("<HBHH", header, 12, 9, 0, 0, 65535)
    header[23] = 1
    data = b"\x32\x54\xcd\xab" + bytes([fill]) * (payload_size - 4)
    raw = bytes(header) + struct.pack("<II", 0x3C000020, len(data)) + data
    checksum = 0xEF
    for byte in data:
        checksum ^= byte
    raw += bytes(15 - len(raw) % 16) + bytes([checksum])
    return raw + hashlib.sha256(raw).digest()


def partitions():
    raw = b"".join(struct.pack("<2sBBII16sI", b"\xaa\x50", kind, subtype,
                               offset, length, label, 0)
                   for label, kind, subtype, offset, length in [
                       (b"nvs", 1, 2, k.NVS_OFFSET, k.NVS_SIZE),
                       (b"otadata", 1, 0, k.OTA_OFFSET, k.OTA_SIZE),
                       (b"app0", 0, 0x10, k.APP0_OFFSET, k.SLOT_SIZE),
                       (b"app1", 0, 0x11, k.APP1_OFFSET, k.SLOT_SIZE),
                   ])
    raw += b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(raw).digest()
    return raw.ljust(k.SECTOR, b"\xff")


class KnownSlotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.out = path / "out"
        self.out.mkdir(mode=0o700)
        self.dump_path, self.metadata_path, self.older_path, self.field_path, self.ota_path, \
            self.candidate_path, self.readback = [path / name for name in (
                "dump", "metadata.json", "older.bin", "field.bin", "boot_app0.bin",
                "candidate.bin", "readback.bin")]
        self.older = image(0x5000, 0x33)
        self.field = image(0x800, 0x66)
        self.candidate = image(0x2100, 0xAA)
        # Build bytes independently of known_slot.replay_write: the shorter
        # field write clears exactly one sector, and the older bytes remain.
        original = self.older.ljust(k.SLOT_SIZE, b"\xff")
        self.original = self.field.ljust(0x1000, b"\xff") + original[0x1000:]
        self.ota = b"\x01" + b"\xff" * (k.OTA_SIZE - 1)
        table = partitions()
        boot = b"B" * k.BOOT_SIZE
        self.dump = bytearray(b"\xff") * k.FLASH_SIZE
        self.dump[:k.BOOT_SIZE] = boot
        self.dump[k.TABLE_OFFSET:k.TABLE_OFFSET + k.SECTOR] = table
        self.dump[k.NVS_OFFSET:k.NVS_OFFSET + k.NVS_SIZE] = b"N" * k.NVS_SIZE
        self.dump[k.OTA_OFFSET:k.OTA_OFFSET + k.OTA_SIZE] = self.ota
        self.dump[k.APP0_OFFSET:k.APP0_OFFSET + k.SLOT_SIZE] = self.original
        self.pins = {"DUMP_SHA": digest(self.dump), "SLOT_SHA": digest(self.original),
                     "BOOT_SHA": digest(boot), "TABLE_SHA": digest(table), "OTA_SHA": digest(self.ota),
                     "OLDER_SHA": digest(self.older), "FIELD_SHA": digest(self.field),
                     "CANDIDATE_SHA": digest(self.candidate), "CANDIDATE_SIZE": len(self.candidate)}
        self.metadata = {
            "board": "offline-fixture",
            "mac": k.MAC,
            "chip_id": 9,
            "chip_revision": 2,
            "flash_size": k.FLASH_SIZE,
            "dump_sha256": self.pins["DUMP_SHA"],
            "partition_table_offset": k.TABLE_OFFSET,
            "active_app": {"label": "app0", "offset": k.APP0_OFFSET, "next_boot_confirmed": True},
            "security": dict.fromkeys(("secure_boot", "flash_encryption", "nvs_encryption",
                                       "secure_download", "anti_rollback"), False),
            "operator": "offline fixture",
            "sources": dict.fromkeys(("identity", "flash_size", "partition_table",
                                      "active_app", "security"), "offline fixture"),
            "live_status": {"version": "1.1.2", "mac": k.MAC.upper(), "running": True,
                            "role": "tx", "evidence": "synthetic live reply"},
            "flash_identity": {"manufacturer_id": "ef", "device_id": "4018",
                               "evidence": "synthetic flash reply"},
            "temporary_replacement_authorized": True,
        }
        for path, data in ((self.older_path, self.older), (self.field_path, self.field),
                           (self.ota_path, self.ota), (self.candidate_path, self.candidate)):
            path.write_bytes(data)

    def prepare(self, profile="default", *, via_cli=False):
        self.dump_path.write_bytes(self.dump)
        self.metadata_path.write_text(json.dumps(self.metadata), encoding="utf-8")
        with patch.multiple(k, **self.pins):
            if via_cli:
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(k.main([
                        "--image-profile", profile, "--dump", str(self.dump_path),
                        "--metadata", str(self.metadata_path), "--older", str(self.older_path),
                        "--field", str(self.field_path), "--boot-app0", str(self.ota_path),
                        "--candidate", str(self.candidate_path), "--output-root", str(self.out),
                    ]), 0)
                return Path(out.getvalue().strip())
            return k.prepare(self.dump_path, self.metadata_path, self.older_path, self.field_path,
                             self.ota_path, self.candidate_path, self.out, image_profile=profile)

    def reject(self, message, profile="default"):
        with self.assertRaisesRegex(ValueError, message):
            self.prepare(profile)
        self.assertEqual(list(self.out.iterdir()), [])

    def repin_dump(self):
        self.pins["DUMP_SHA"] = self.metadata["dump_sha256"] = digest(self.dump)

    def test_exact_stale_tail_and_cross_sector_rollback(self):
        path = self.prepare()
        manifest = json.loads(path.read_text())
        self.assertEqual(manifest["image_profile"], "default")
        self.assertEqual(manifest["historical_replay"],
                         {"older_erase_size": 0x6000, "field_erase_size": 0x1000,
                          "full_slot_exact": True})
        self.assertEqual(manifest["rollback_verification"]["size"], k.SLOT_SIZE)
        self.assertEqual(manifest["install"]["erase_size"], 0x3000)
        overwritten = self.candidate.ljust(0x3000, b"\xff")
        self.assertEqual(manifest["install"]["expected_full_slot_sha256"],
                         digest(overwritten + self.original[0x3000:]))
        for name, expected in {
            "original-app-slot.bin": self.original, "rollback-prefix.bin": self.original[:0x3000],
            "candidate-app.bin": self.candidate, "partition-table.bin": partitions(),
            "nvs-00009000.bin": b"N" * k.NVS_SIZE, "otadata-0000e000.bin": self.ota,
        }.items():
            self.assertEqual(path.with_name(name).read_bytes(), expected)
            self.assertEqual(manifest["artifacts"][name]["sha256"], digest(expected))
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.prepare()

    def test_rejects_live_dump_tampering_then_checks_component_pins(self):
        self.dump[0] ^= 1
        self.reject("live full dump")
        self.repin_dump()
        self.reject("bootloader prefix")
        self.dump[0] ^= 1
        self.dump[k.TABLE_OFFSET] ^= 1
        self.repin_dump()
        self.reject("partition table sector")

    def test_rejects_ota_diff_and_non_erased_app1_even_after_fixture_repin(self):
        self.dump[k.OTA_OFFSET + 4096] ^= 1
        self.repin_dump()
        self.reject("live OTA data differs")
        self.dump[k.OTA_OFFSET + 4096] ^= 1
        self.dump[k.APP1_OFFSET + k.SLOT_SIZE - 1] = 0
        self.repin_dump()
        self.reject("app1 is not erased")

    def test_pins_each_binary_and_checks_unsigned_original_without_sanitizing(self):
        for path, expected, raw in (
            (self.older_path, "older_app", self.older), (self.field_path, "field_app", self.field),
            (self.candidate_path, "candidate", self.candidate),
            (self.ota_path, "trusted SDK boot_app0", self.ota),
        ):
            with self.subTest(path=path):
                path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
                self.reject(f"pinned SHA-256 mismatch: {expected}")
                path.write_bytes(raw)
        bad_field = self.field + bytes(4)
        self.field_path.write_bytes(bad_field)
        self.pins["FIELD_SHA"] = digest(bad_field)
        self.reject("field_app: unsupported image trailer")

    def test_replay_rejects_unexplained_byte_outside_rollback_prefix(self):
        self.dump[k.APP0_OFFSET + 0x4100] ^= 1
        self.repin_dump()
        self.reject("live app0 slot")
        self.pins["SLOT_SHA"] = digest(self.dump[k.APP0_OFFSET:k.APP0_OFFSET + k.SLOT_SIZE])
        self.reject("two-write replay differs from live app0")

    def test_requires_attestations(self):
        self.metadata["live_status"]["running"] = 1
        self.reject("live status must attest")
        self.metadata["live_status"]["running"] = True
        self.metadata["temporary_replacement_authorized"] = False
        self.reject("explicit authorization")
        self.metadata["temporary_replacement_authorized"] = True
        self.metadata["flash_identity"]["evidence"] = ""
        self.reject("flash identity")
        self.metadata["flash_identity"]["evidence"] = "synthetic reply"
        self.metadata["security"]["secure_boot"] = True
        self.reject("secure_boot must be confirmed disabled")

    def test_rollback_verification_cannot_accept_prefix_or_tail_tamper(self):
        with patch.object(k, "SLOT_SHA", digest(self.original)):
            self.readback.write_bytes(self.original[:0x3000])
            with self.assertRaisesRegex(ValueError, "entire app0 slot"):
                k.verify_rollback(self.readback)
            self.readback.write_bytes(self.original[:-1] + b"\x00")
            with self.assertRaisesRegex(ValueError, "full app0 rollback readback"):
                k.verify_rollback(self.readback)
            self.readback.write_bytes(self.original)
            k.verify_rollback(self.readback)

    def set_profile_approval(self, profile, hours_ago=1):
        self.metadata.pop("temporary_replacement_authorized", None)
        timestamp = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        self.metadata[f"{profile}_approval"] = {
            "authorized": True, "approved_utc": timestamp.replace("+00:00", "Z"),
            "evidence": f"separate synthetic {profile} approval",
        }

    def test_txdiag_preparation_binds_separate_approval_and_fixed_size_and_sha(self):
        self.reject("txdiag_approval", "txdiag")
        self.set_profile_approval("txdiag", hours_ago=25)
        self.reject("approval must be fresh", "txdiag")
        self.set_profile_approval("txdiag", hours_ago=-1)
        self.reject("approval must be fresh", "txdiag")
        self.set_profile_approval("txdiag")
        self.reject("temporary_replacement_authorized")
        diag = image(0x3500, 0xC8)
        self.pins.update(TXDIAG_SHA=digest(diag), TXDIAG_SIZE=len(diag))
        self.metadata["txdiag_approval"]["sha256"] = digest(self.candidate)
        self.reject("txdiag_approval: missing or unknown fields", "txdiag")
        del self.metadata["txdiag_approval"]["sha256"]
        self.reject("pinned candidate size mismatch", "txdiag")
        self.candidate_path.write_bytes(image(0x3500, 0xD9))
        self.reject("pinned SHA-256 mismatch: candidate", "txdiag")
        self.candidate_path.write_bytes(diag)
        path = self.prepare("txdiag", via_cli=True)
        manifest = json.loads(path.read_text())
        self.assertEqual(manifest["image_profile"], "txdiag")
        self.assertEqual(manifest["app_sources"]["candidate"]["sha256"], digest(diag))
        self.assertEqual(manifest["operator_metadata"]["txdiag_approval"],
                         self.metadata["txdiag_approval"])
        self.assertEqual(path.with_name("rollback-prefix.bin").read_bytes(),
                         self.original[:0x4000])

    def test_lbt_v2_authorization_is_specific_to_new_binary(self):
        fw = image(0x4100, 0xD4)
        digest_v2 = digest(fw)
        self.pins.update(LBT_SHA256=digest_v2, LBT_SIZE=len(fw))
        self.set_profile_approval("lbt10")
        self.reject("lbt10v2_approval", "lbt10v2")
        del self.metadata["lbt10_approval"]
        self.set_profile_approval("lbt10v2")
        self.reject("missing or unknown fields", "lbt10v2")
        approval = self.metadata["lbt10v2_approval"]
        approval.update(firmware_sha256=k.LBT_V1_SHA256, size=len(fw), implementation="fsk-link-lbt10-2")
        self.reject("does not match", "lbt10v2")
        approval.update(firmware_sha256=digest_v2, implementation="fsk-link-lbt10-1")
        self.reject("does not match", "lbt10v2")
        approval.update(implementation="fsk-link-lbt10-2", size=len(fw) - 1)
        self.reject("does not match", "lbt10v2")
        approval.update(size=len(fw))
        self.candidate_path.write_bytes(fw)
        manifest = json.loads(self.prepare("lbt10v2", via_cli=True).read_text())
        self.assertEqual(manifest["app_sources"]["candidate"]["sha256"], digest_v2)

    def test_duty10_prep_needs_its_own_fresh_approval_and_exact_pin(self):
        duty10 = image(0x4100, 0xD1)
        self.reject("duty10_approval", "duty10")
        self.set_profile_approval("txdiag")
        self.reject("duty10_approval", "duty10")
        self.set_profile_approval("duty10")
        self.reject("missing or unknown fields", "duty10")  # old approval may not be retained
        del self.metadata["txdiag_approval"]
        for hours_ago in (25, -1):
            with self.subTest(hours_ago=hours_ago):
                self.set_profile_approval("duty10", hours_ago=hours_ago)
                self.reject("duty10 approval must be fresh", "duty10")
        self.set_profile_approval("duty10")
        self.metadata["duty10_approval"]["evidence"] = " "
        self.reject("invalid separate duty10 approval evidence", "duty10")
        self.set_profile_approval("duty10")
        self.pins.update(DUTY10_SHA=None, DUTY10_SIZE=None)
        self.reject("duty10 candidate pin is not configured", "duty10")
        self.pins.update(DUTY10_SHA=digest(duty10), DUTY10_SIZE=len(duty10))
        self.reject("pinned candidate size mismatch", "duty10")
        self.candidate_path.write_bytes(image(0x4100, 0xD2))
        self.reject("pinned SHA-256 mismatch: candidate", "duty10")
        self.candidate_path.write_bytes(duty10)
        path = self.prepare("duty10", via_cli=True)
        manifest = json.loads(path.read_text())
        self.assertEqual(manifest["image_profile"], "duty10")
        self.assertEqual(manifest["operator_metadata"]["duty10_approval"],
                         self.metadata["duty10_approval"])
        self.assertEqual(manifest["app_sources"]["candidate"]["sha256"], digest(duty10))
        self.assertEqual(manifest["app_sources"]["candidate"]["size"], len(duty10))
        self.assertEqual(path.with_name("candidate-app.bin").read_bytes(), duty10)
        self.assertEqual(path.with_name("rollback-prefix.bin").read_bytes(), self.original[:0x5000])


if __name__ == "__main__":
    unittest.main()
