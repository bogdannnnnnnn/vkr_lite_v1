import hashlib
import io
import json
import stat
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_recovery import image

import known_slot
import recovery
import slot_session as session


APP, TABLE = session.APP0_OFFSET, session.TABLE_OFFSET
SLOT = 0x4000
FLASH = 0x100000
SECRET = "never-log-sensitive-packet"


class FakeBoard:
    CHIP_NAME = "ESP32-S3"
    IMAGE_CHIP_ID = 9
    secure_download_mode = False

    def __init__(self, flash):
        self.IS_STUB = False
        self.flash = bytearray(flash)
        self.events = []
        self.flags = 0
        self.crypt = 0
        self.chip = 9
        self.rev = 2
        self.mac = bytes.fromhex("14c19f4294b4")
        self.native = True
        self.jedec = 0x1820C2
        self.write_error = False
        self.corrupt_after = None
        self.port_lost_after_write = False
        self.corrupt_read = None
        self.context_open = False

    @contextmanager
    def connect(self, port):
        assert port == session.PORT and not self.context_open
        self.events.append("open")
        self.context_open = True
        try:
            yield self, self.verify_port, self.write_flash
        finally:
            self.events.append("close")
            self.context_open = False

    def verify_port(self, esp):
        assert esp is self and self.context_open
        if self.port_lost_after_write and any(e[0] == "write" for e in self.events):
            raise OSError(SECRET)

    def get_security_info(self):
        assert not self.IS_STUB
        self.events.append("security")
        return dict(chip_id=self.chip, flags=self.flags, flash_crypt_cnt=self.crypt)

    def get_secure_boot_enabled(self):
        return False

    def get_flash_encryption_enabled(self):
        return False

    def get_chip_revision(self):
        return self.rev

    def read_mac(self):
        return self.mac

    def uses_usb_jtag_serial(self):
        return self.native

    def flash_spi_attach(self, mode):
        assert mode == 0 and not self.IS_STUB

    def flash_id(self):
        assert not self.IS_STUB
        return self.jedec

    def disable_rtc_watchdog(self):
        assert not self.IS_STUB

    def run_stub(self):
        self.events.append("stub")
        assert not self.IS_STUB
        self.IS_STUB = True
        return self

    def flash_md5sum(self, offset, size):
        assert self.IS_STUB and self.context_open
        self.events.append(("md5", offset, size))
        return hashlib.md5(self.flash[offset:offset + size]).hexdigest()

    def read_flash(self, offset, size):
        assert self.IS_STUB and self.context_open
        self.events.append(("read", offset, size))
        raw = bytes(self.flash[offset:offset + size])
        if self.corrupt_read == (offset, size):
            return bytes([raw[0] ^ 1]) + raw[1:]
        return raw

    def write_flash(self, esp, args):
        assert esp is self and self.IS_STUB and self.context_open
        options = vars(args).copy()
        [(offset, stream)] = options.pop("addr_filename")
        assert options == dict(
            compress=True, no_compress=False, no_stub=False, force=False,
            encrypt=False, encrypt_files=None, ignore_flash_encryption_efuse_setting=False,
            erase_all=False, verify=False, flash_mode="keep", flash_freq="keep",
            flash_size="keep",
        )
        data = stream.read()
        self.events.append(("write", offset, data))
        footprint = known_slot.erase_length(data)
        self.flash[offset:offset + footprint] = data.ljust(footprint, b"\xff")
        if self.corrupt_after is not None:
            self.flash[self.corrupt_after] ^= 1
        if self.write_error:
            print(SECRET)
            raise OSError(SECRET)

    def hard_reset(self):
        assert self.IS_STUB and self.context_open
        self.events.append("reset")


class SlotSessionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.kit = self.root / "kit"
        self.kit.mkdir()
        self.out = self.root / "evidence"
        self.dump_path = self.root / "original.bin"
        self.prewrite = self.root / session.PREFLIGHT
        self.original = image() + b"K" * (SLOT - len(image()))
        self.dump = b"P" * APP + self.original + b"\xff" * (FLASH - APP - SLOT)
        self.candidate = image(payload=0xAB)
        self.footprint = known_slot.erase_length(self.candidate)
        self.rollback = self.original[:self.footprint]
        self.installed = self.candidate.ljust(self.footprint, b"\xff") + self.original[self.footprint:]
        dump_sha = session.sha256(self.dump)
        slot_sha = session.sha256(self.original)
        for module, data in (
            (session, dict(DUMP_SHA=dump_sha, SLOT_SHA=slot_sha, FLASH_SIZE=FLASH, SLOT_SIZE=SLOT)),
            (known_slot, dict(DUMP_SHA=dump_sha, FLASH_SIZE=FLASH,
                              CANDIDATE_SHA=session.sha256(self.candidate), CANDIDATE_SIZE=len(self.candidate))),
        ):
            guard = patch.multiple(module, **data)
            guard.start()
            self.addCleanup(guard.stop)
        self.dump_path.write_bytes(self.dump)
        self.prewrite.write_bytes(self.dump[TABLE:APP + SLOT])
        metadata = {
            "board": "offline-test", "mac": session.MAC, "chip_id": 9, "chip_revision": 2,
            "flash_size": FLASH, "dump_sha256": dump_sha, "partition_table_offset": TABLE,
            "active_app": {"label": "app0", "offset": APP, "next_boot_confirmed": True},
            "security": dict.fromkeys(recovery.DISABLED, False),
            "operator": "offline-test", "sources": dict.fromkeys(recovery.SOURCE_KEYS, "offline-test"),
            "live_status": {"version": "1.1.2", "mac": session.MAC, "role": "tx",
                            "running": True, "evidence": "offline-test"},
            "flash_identity": {"manufacturer_id": "c2", "device_id": "2018", "evidence": "offline-test"},
            "temporary_replacement_authorized": True,
        }
        self.manifest = {
            "schema": "known-slot/1", "operator_metadata": metadata,
            "source_dump": {"size": FLASH, "sha256": dump_sha},
            "historical_replay": {"full_slot_exact": True},
            "install": {"offset": APP, "erase_size": self.footprint,
                        "expected_full_slot_sha256": session.sha256(self.installed),
                        "expected_footprint_sha256": session.sha256(self.installed[:self.footprint])},
            "rollback_verification": {"offset": APP, "size": SLOT, "sha256": slot_sha,
                                      "verify_entire_slot_readback": True},
            "artifacts": {},
        }
        for name, role, data in (
            ("original-app-slot.bin", "backup_only_full_slot", self.original),
            ("candidate-app.bin", "app_only_install", self.candidate),
            ("rollback-prefix.bin", "app_only_rollback_prefix", self.rollback),
        ):
            (self.kit / name).write_bytes(data)
            self.manifest["artifacts"][name] = {
                "role": role, "offset": APP, "size": len(data), "sha256": session.sha256(data),
            }
        self.save_manifest()

    def save_manifest(self):
        (self.kit / "manifest.json").write_text(json.dumps(self.manifest))

    def command(self, stage, board, *, omit=None, profile=None):
        args = ["--dump", str(self.dump_path), "--kit", str(self.kit), "--out", str(self.out),
                "--port", session.PORT, "--stage", stage, "--confirm-offline-replay"]
        if stage != "check":
            args += ["--arm-write"]
        if stage == "install":
            args += ["--prewrite-read", str(self.prewrite), "--confirm-fresh-preflight"]
        if profile is not None:
            args += ["--image-profile", profile]
        if omit:
            args.remove(omit)
        err, out = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = session.main(args, connect=board.connect)
        return result, out.getvalue() + err.getvalue()

    def candidate_board(self):
        return FakeBoard(self.dump[:APP] + self.installed + self.dump[APP + SLOT:])

    def assert_rejected(self, stage, board, text, *, opened, wrote=False, profile=None):
        result, diagnostics = self.command(stage, board, profile=profile)
        self.assertEqual(result, 1)
        self.assertIn(text, diagnostics)
        self.assertNotIn(SECRET, diagnostics)
        self.assertEqual("open" in board.events, opened)
        self.assertEqual(any(e[0] == "write" for e in board.events), wrote)
        self.assertNotIn("reset", board.events)

    def test_check_is_readonly_and_saves_private_full_preflight(self):
        board = FakeBoard(self.dump)
        self.assertEqual(self.command("check", board)[0], 0)
        self.assertEqual(board.events, [
            "open", "security", "stub", ("read", TABLE, APP - TABLE), ("md5", 0, TABLE),
            ("md5", APP, SLOT), ("read", APP, SLOT), ("md5", APP, SLOT),
            ("read", TABLE, APP - TABLE), ("md5", 0, TABLE), "reset", "close",
        ])
        readback = self.out / session.PREFLIGHT
        self.assertEqual(readback.read_bytes(), self.dump[TABLE:APP + SLOT])
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(readback.stat().st_mode), 0o600)
        self.assert_rejected("check", FakeBoard(self.dump), "device not opened", opened=False)

    def test_install_checks_rounded_read_and_untouched_tail_before_reset(self):
        board = FakeBoard(self.dump)
        status, message = self.command("install", board)
        self.assertEqual(status, 0)
        self.assertIn("Verify boot manually", message)
        self.assertEqual(board.events[6:], [
            ("write", APP, self.candidate), ("read", APP, self.footprint),
            ("md5", APP + self.footprint, SLOT - self.footprint),
            ("read", TABLE, APP - TABLE), ("md5", 0, TABLE), "reset", "close",
        ])
        self.assertEqual(board.flash, self.candidate_board().flash)
        self.assertEqual((self.out / "installed-app0-footprint.bin").read_bytes(),
                         self.installed[:self.footprint])

    def test_restore_writes_only_prefix_and_compares_entire_slot(self):
        board = self.candidate_board()
        self.assertEqual(self.command("restore", board)[0], 0)
        self.assertEqual(board.events[6:], [
            ("read", APP, self.footprint), ("write", APP, self.rollback), ("read", APP, SLOT),
            ("read", TABLE, APP - TABLE), ("md5", 0, TABLE), "reset", "close",
        ])
        self.assertEqual(board.flash, self.dump)
        self.assertEqual((self.out / "restored-app0-full.bin").read_bytes(), self.original)

    def test_write_needs_arm_and_both_install_attestations(self):
        for option in ("--arm-write", "--confirm-offline-replay", "--confirm-fresh-preflight"):
            with self.subTest(option=option):
                board = FakeBoard(self.dump)
                self.assertEqual(self.command("install", board, omit=option)[0], 1)
                self.assertEqual(board.events, [])

    def test_manifest_and_fresh_read_tamper_are_rejected_offline(self):
        self.manifest["historical_replay"]["full_slot_exact"] = False
        self.save_manifest()
        self.assert_rejected("install", FakeBoard(self.dump), "exact replay", opened=False)
        self.manifest["historical_replay"]["full_slot_exact"] = True
        self.save_manifest()
        data = self.prewrite.read_bytes()
        self.prewrite.write_bytes(b"X" + data[1:])
        self.assert_rejected("install", FakeBoard(self.dump), "fresh prewrite", opened=False)

    def test_pinned_inputs_and_rollback_refuse_tamper_even_with_updated_manifest_hash(self):
        for name, msg in (("candidate-app.bin", "pinned candidate"),
                          ("original-app-slot.bin", "pinned dump and slot"),
                          ("rollback-prefix.bin", "rollback prefix differs")):
            with self.subTest(name=name):
                path = self.kit / name
                original = path.read_bytes()
                tampered = bytes([original[0] ^ 1]) + original[1:]
                path.write_bytes(tampered)
                self.manifest["artifacts"][name]["sha256"] = session.sha256(tampered)
                self.save_manifest()
                self.assert_rejected("install", FakeBoard(self.dump), msg, opened=False)
                path.write_bytes(original)
                self.manifest["artifacts"][name]["sha256"] = session.sha256(original)
                self.save_manifest()
        self.dump_path.write_bytes(b"X" + self.dump[1:])
        self.assert_rejected("install", FakeBoard(self.dump), "dump SHA-256", opened=False)

    def test_rom_identity_and_security_fail_before_stub(self):
        for i, (field, wrong, msg) in enumerate((
            ("mac", bytes(6), "ROM revision, MAC or USB"),
            ("rev", 3, "ROM revision, MAC or USB"),
            ("native", False, "ROM revision, MAC or USB"),
            ("jedec", 0x1720C2, "flash identity/capacity"),
            ("chip", 8, "ROM chip/security"),
            ("flags", 1, "ROM chip/security"),
            ("crypt", 1, "ROM chip/security"),
        )):
            with self.subTest(field=field):
                self.out = self.root / f"identity-{i}"
                board = FakeBoard(self.dump)
                setattr(board, field, wrong)
                self.assert_rejected("install", board, msg, opened=True)
                self.assertNotIn("stub", board.events)

    def test_stage_rejects_wrong_slot_protected_or_boot_state(self):
        self.assert_rejected("restore", FakeBoard(self.dump), "current full app0", opened=True)
        self.out = self.root / "wrong-slot"
        self.assert_rejected("install", self.candidate_board(), "current full app0", opened=True)
        for i, (offset, msg) in enumerate(((TABLE + 0x1000, "table/NVS/otadata"), (0, "boot region"))):
            self.out = self.root / f"stage-{i}"
            board = FakeBoard(self.dump)
            board.flash[offset] ^= 1
            self.assert_rejected("install", board, msg, opened=True)

    def test_restore_candidate_md5_is_not_a_substitute_for_byte_comparison(self):
        board = self.candidate_board()
        board.corrupt_read = (APP, self.footprint)
        self.assert_rejected("restore", board, "restore candidate footprint", opened=True)

    def test_failure_after_install_mutation_never_resets(self):
        for i, (field, value, msg) in enumerate((
            ("write_error", True, "no reset requested"),
            ("port_lost_after_write", True, "no reset requested"),
            ("corrupt_after", APP + len(self.candidate), "footprint byte comparison"),
            ("corrupt_after", APP + self.footprint, "untouched app0 tail"),
            ("corrupt_after", TABLE + 0x6000, "table/NVS/otadata"),
            ("corrupt_after", 0, "boot region"),
        )):
            with self.subTest(case=i):
                self.out = self.root / f"failed-{i}"
                board = FakeBoard(self.dump)
                setattr(board, field, value)
                self.assert_rejected("install", board, msg, opened=True, wrote=True)

    def test_failure_after_restore_saves_full_readback_and_never_resets(self):
        board = self.candidate_board()
        board.corrupt_after = APP + SLOT - 1
        self.assert_rejected("restore", board, "full app0 byte comparison", opened=True, wrote=True)
        saved = (self.out / "restored-app0-full.bin").read_bytes()
        self.assertEqual(saved, bytes(board.flash[APP:APP + SLOT]))
        self.assertNotEqual(saved, self.original)

    def set_profile_approval(self, profile, hours_ago=1):
        metadata = self.manifest["operator_metadata"]
        metadata.pop("temporary_replacement_authorized", None)
        when = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        metadata[f"{profile}_approval"] = {
            "authorized": True, "approved_utc": when.replace("+00:00", "Z"),
            "evidence": f"separate synthetic {profile} approval",
        }

    def use_profile_kit(self, profile):
        self.candidate = image(payload={"txdiag": 0xCD, "duty10": 0xD1}[profile])
        self.installed = self.candidate.ljust(self.footprint, b"\xff") + self.original[self.footprint:]
        pin = profile.upper()
        guard = patch.multiple(known_slot, **{
            f"{pin}_SHA": session.sha256(self.candidate), f"{pin}_SIZE": len(self.candidate),
        })
        guard.start()
        self.addCleanup(guard.stop)
        self.manifest["image_profile"] = profile
        self.set_profile_approval(profile)
        (self.kit / "candidate-app.bin").write_bytes(self.candidate)
        self.manifest["artifacts"]["candidate-app.bin"]["sha256"] = session.sha256(self.candidate)
        self.manifest["install"]["expected_full_slot_sha256"] = session.sha256(self.installed)
        self.manifest["install"]["expected_footprint_sha256"] = session.sha256(
            self.installed[:self.footprint])
        self.save_manifest()

    def test_txdiag_rejects_cross_profile_relabeling_and_reused_approval_offline(self):
        baseline = FakeBoard(self.dump)
        for stage in ("check", "install", "restore"):
            self.assert_rejected(stage, baseline, "manifest image profile", opened=False,
                                 profile="txdiag")
        self.manifest["image_profile"] = "txdiag"
        self.save_manifest()
        self.assert_rejected("install", baseline, "txdiag_approval", opened=False, profile="txdiag")
        self.set_profile_approval("txdiag")
        self.save_manifest()
        # Model equal-length candidates to prove rejection by hash, not size.
        with patch.object(known_slot, "TXDIAG_SIZE", len(self.candidate)):
            self.assert_rejected("install", baseline, "pinned candidate", opened=False, profile="txdiag")
        self.use_profile_kit("txdiag")
        for stage in ("check", "install", "restore"):
            self.assert_rejected(stage, baseline, "manifest image profile", opened=False)

    def test_txdiag_install_requires_fresh_checks_and_restore_verifies_entire_slot(self):
        self.use_profile_kit("txdiag")
        baseline = FakeBoard(self.dump)
        self.set_profile_approval("txdiag", hours_ago=25)
        self.save_manifest()
        self.assert_rejected("install", baseline, "approval must be fresh", opened=False,
                             profile="txdiag")
        self.set_profile_approval("txdiag")
        self.save_manifest()
        wrong_board = FakeBoard(self.dump)
        wrong_board.mac = bytes(6)
        self.assert_rejected("install", wrong_board, "ROM revision, MAC", opened=True,
                             profile="txdiag")
        self.out = self.root / "install-diagnostics"
        self.assertEqual(self.command("install", baseline, profile="txdiag")[0], 0)
        self.assertEqual(baseline.flash, self.candidate_board().flash)
        self.assertIn(("md5", APP + self.footprint, SLOT - self.footprint), baseline.events)

        self.set_profile_approval("txdiag", hours_ago=25)  # expiry must not strand the app
        self.save_manifest()
        self.out = self.root / "wrong-restore-diagnostics"
        self.assert_rejected("restore", FakeBoard(self.dump), "current full app0", opened=True,
                             profile="txdiag")
        self.out = self.root / "restore-diagnostics"
        board = self.candidate_board()
        self.assertEqual(self.command("restore", board, profile="txdiag")[0], 0)
        self.assertEqual(board.events[6:], [
            ("read", APP, self.footprint), ("write", APP, self.rollback), ("read", APP, SLOT),
            ("read", TABLE, APP - TABLE), ("md5", 0, TABLE), "reset", "close",
        ])
        self.assertEqual(board.flash, self.dump)
        self.assertEqual((self.out / "restored-app0-full.bin").read_bytes(), self.original)

    def test_duty10_rejects_reuse_of_default_and_txdiag_kits_offline(self):
        board = FakeBoard(self.dump)
        for stage in ("check", "install", "restore"):
            self.assert_rejected(stage, board, "manifest image profile", opened=False,
                                 profile="duty10")
        self.manifest["image_profile"] = "duty10"
        self.save_manifest()
        self.assert_rejected("install", board, "duty10_approval", opened=False, profile="duty10")

        self.use_profile_kit("txdiag")
        self.assert_rejected("install", board, "manifest image profile", opened=False,
                             profile="duty10")
        self.manifest["image_profile"] = "duty10"
        self.save_manifest()
        self.assert_rejected("install", board, "duty10_approval", opened=False, profile="duty10")
        del self.manifest["operator_metadata"]["txdiag_approval"]
        self.set_profile_approval("duty10")
        self.save_manifest()
        duty10 = image(payload=0xD1)
        with patch.multiple(known_slot, DUTY10_SHA=None, DUTY10_SIZE=None):
            self.assert_rejected("install", board, "duty10 candidate pin is not configured",
                                 opened=False, profile="duty10")
        with patch.multiple(known_slot, DUTY10_SHA=session.sha256(duty10), DUTY10_SIZE=len(duty10)):
            self.assert_rejected("install", board, "pinned candidate SHA-256 mismatch",
                                 opened=False, profile="duty10")
        self.use_profile_kit("duty10")
        for stage in ("check", "install", "restore"):
            for profile in (None, "txdiag"):
                self.assert_rejected(stage, board, "manifest image profile", opened=False,
                                     profile=profile)
        self.assertFalse(self.out.exists())

    def test_duty10_fresh_check_and_install_then_restore_with_expired_approval(self):
        self.use_profile_kit("duty10")
        self.set_profile_approval("duty10", hours_ago=25)
        self.save_manifest()
        for stage in ("check", "install"):
            self.assert_rejected(stage, FakeBoard(self.dump), "duty10 approval must be fresh",
                                 opened=False, profile="duty10")
        self.set_profile_approval("duty10")
        self.save_manifest()
        baseline = FakeBoard(self.dump)
        self.assertEqual(self.command("check", baseline, profile="duty10")[0], 0)
        self.assertFalse(any(e[0] == "write" for e in baseline.events))
        self.prewrite = self.out / session.PREFLIGHT
        self.out = self.root / "install-duty10"
        self.assertEqual(self.command("install", FakeBoard(self.dump), profile="duty10")[0], 0)
        self.assertEqual((self.out / "installed-app0-footprint.bin").read_bytes(),
                         self.installed[:self.footprint])

        self.set_profile_approval("duty10", hours_ago=25)
        self.save_manifest()
        self.out = self.root / "restore-duty10"
        board = self.candidate_board()
        self.assertEqual(self.command("restore", board, profile="duty10")[0], 0)
        self.assertEqual(board.events[6:], [
            ("read", APP, self.footprint), ("write", APP, self.rollback), ("read", APP, SLOT),
            ("read", TABLE, APP - TABLE), ("md5", 0, TABLE), "reset", "close",
        ])
        self.assertEqual(board.flash, self.dump)
        self.assertEqual((self.out / "restored-app0-full.bin").read_bytes(), self.original)

    def test_duty10_restore_rejects_tail_or_protected_partition_corruption_without_reset(self):
        self.use_profile_kit("duty10")
        for i, (offset, message) in enumerate((
            (APP + SLOT - 1, "full app0 byte comparison"),
            (TABLE + 0x1000, "table/NVS/otadata"),
        )):
            with self.subTest(offset=offset):
                self.out = self.root / f"duty10-restore-corrupt-{i}"
                board = self.candidate_board()
                board.corrupt_after = offset
                self.assert_rejected("restore", board, message, opened=True, wrote=True,
                                     profile="duty10")


if __name__ == "__main__":
    unittest.main()
