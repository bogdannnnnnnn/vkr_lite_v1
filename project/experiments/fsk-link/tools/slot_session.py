#!/usr/bin/env python3
"""One-board app0 session. Enter native USB download mode once before flash I/O."""

import argparse
import ctypes as C
import hashlib
import importlib
import io
import json
import os
import stat
import sys
import traceback
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True
from known_slot import (  # noqa: E402
    APP0_OFFSET, DEFAULT_IMAGE_PROFILE, DUMP_SHA, FLASH_SIZE, IMAGE_PROFILES, MAC,
    SLOT_SHA, SLOT_SIZE, TABLE_OFFSET, candidate_pin, erase_length, load_profile_metadata,
)
from recovery import (  # noqa: E402
    REPO_ROOT, RecoveryError, check_image, read_bounded, require, sha256, unique_keys,
)

PORT = "/dev/cu.usbmodem101"
USB_ID = (0x303A, 0x1001)
CHIP = 9
REVISION = 2
FLASH_ID = 0x1820C2  # wire order: manufacturer c2, device 20 18 (16 MiB)
SDK = REPO_ROOT / ".local/pio/fsk/sdk/packages/tool-esptoolpy"
PREFLIGHT = "prewrite-table-through-app0.bin"
PRIVATE_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Inputs:
    dump: bytes
    original: bytes
    candidate: bytes
    rollback: bytes
    installed: bytes


def load_inputs(args):
    require(args.port == PORT, "only the pinned native USB port is supported")
    require(args.confirm_offline_replay, "attest to a separate successful exact offline replay")
    write = args.stage != "check"
    require(args.arm_write == write, "writes require --arm-write; check must not be armed")
    if args.stage == "install":
        require(args.confirm_fresh_preflight and args.prewrite_read is not None,
                "install requires --prewrite-read and --confirm-fresh-preflight")
    else:
        require(not args.confirm_fresh_preflight and args.prewrite_read is None,
                "prewrite options are for install only")

    dump = read_bounded(args.dump, FLASH_SIZE, exact=FLASH_SIZE)
    require(sha256(dump) == DUMP_SHA, "pinned original dump SHA-256 mismatch")
    manifest = json.loads(read_bounded(args.kit / "manifest.json", 65536), object_pairs_hook=unique_keys)
    require(isinstance(manifest, dict) and manifest.get("schema") == "known-slot/1",
            "expected known-slot publication manifest")
    # Legacy publications without a profile are standard candidates only.
    require(not (args.stage == "install" and args.image_profile == "lbt10"),
            "LBT v1 installation retired; existing kits remain usable for restore")
    require(manifest.get("image_profile", DEFAULT_IMAGE_PROFILE) == args.image_profile,
            "manifest image profile does not match the selected image profile")
    metadata = load_profile_metadata(json.dumps(manifest["operator_metadata"]).encode(),
                                    args.image_profile, for_restore=args.stage == "restore")
    candidate_sha, candidate_size = candidate_pin(args.image_profile)
    require(metadata["chip_revision"] == REVISION
            and metadata["flash_identity"]["manufacturer_id"] == "c2"
            and metadata["flash_identity"]["device_id"] == "2018",
            "manifest revision or flash identity mismatch")
    require(manifest["source_dump"]["size"] == FLASH_SIZE
            and manifest["source_dump"]["sha256"] == DUMP_SHA
            and manifest["historical_replay"]["full_slot_exact"] is True,
            "manifest does not record exact replay of the pinned dump")

    def artifact(name, role, size):
        data = read_bounded(args.kit / name, size, exact=size)
        require(manifest["artifacts"][name] == {
            "role": role, "offset": APP0_OFFSET, "size": size, "sha256": sha256(data),
        }, f"manifest artifact mismatch: {name}")
        return data

    original = artifact("original-app-slot.bin", "backup_only_full_slot", SLOT_SIZE)
    require(sha256(original) == SLOT_SHA and original == dump[APP0_OFFSET:APP0_OFFSET + SLOT_SIZE],
            "original app0 does not match pinned dump and slot SHA-256")
    candidate = artifact("candidate-app.bin", "app_only_install", candidate_size)
    require(sha256(candidate) == candidate_sha, "pinned candidate SHA-256 mismatch")
    check_image(candidate, REVISION)
    footprint = erase_length(candidate)
    require(0 < footprint < SLOT_SIZE, "candidate footprint exceeds app0 scope")
    rollback = artifact("rollback-prefix.bin", "app_only_rollback_prefix", footprint)
    require(rollback == original[:footprint], "rollback prefix differs from original affected sectors")
    installed = candidate.ljust(footprint, b"\xff") + original[footprint:]
    require(manifest["install"] == {
        "offset": APP0_OFFSET, "erase_size": footprint,
        "expected_footprint_sha256": sha256(installed[:footprint]),
        "expected_full_slot_sha256": sha256(installed),
    } and manifest["rollback_verification"] == {
        "offset": APP0_OFFSET, "size": SLOT_SIZE, "sha256": SLOT_SHA,
        "verify_entire_slot_readback": True,
    } and manifest["rollback_verification"]["verify_entire_slot_readback"] is True,
            "manifest install or rollback model mismatch")

    if args.stage == "install":
        expected = dump[TABLE_OFFSET:APP0_OFFSET + SLOT_SIZE]
        require(read_bounded(args.prewrite_read, len(expected), exact=len(expected)) == expected,
                "separate fresh prewrite read differs from original table through full app0")
    return Inputs(dump, original, candidate, rollback, installed)


@contextmanager
def evidence_directory(path):
    path = Path(path)
    parent = path.parent.resolve(strict=True)
    require(parent != REPO_ROOT and REPO_ROOT not in parent.parents,
            "evidence must be outside the source tree")
    fd = os.open(parent, PRIVATE_DIR)
    try:
        # A non-private parent could rename or replace the new directory entry.
        info = os.fstat(fd)
        require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0,
                "evidence parent must be user-owned and private (0700)")
        os.mkdir(path.name, mode=0o700, dir_fd=fd)
        directory = os.open(path.name, PRIVATE_DIR, dir_fd=fd)
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(fd)


def save(directory, name, data):
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype = result
    fn.argtypes = args
    return fn


class NativePort:
    """Targeted IOKit lookup by exact callout path, not serial port discovery."""

    def __init__(self):
        require(sys.platform == "darwin", "pinned native USB port requires macOS")
        io_kit = C.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ptr, uint, sint, text = C.c_void_p, C.c_uint32, C.c_int32, C.c_char_p
        self.match = _bind(io_kit, "IOServiceMatching", ptr, text)
        self.service = _bind(io_kit, "IOServiceGetMatchingService", uint, uint, ptr)
        self.property = _bind(io_kit, "IORegistryEntryCreateCFProperty", ptr, uint, ptr, ptr, uint)
        self.parent = _bind(io_kit, "IORegistryEntryGetParentEntry", sint, uint, text, C.POINTER(uint))
        self.entry_id = _bind(io_kit, "IORegistryEntryGetRegistryEntryID", sint, uint, C.POINTER(C.c_uint64))
        self.release_io = _bind(io_kit, "IOObjectRelease", sint, uint)
        self.string = _bind(cf, "CFStringCreateWithCString", ptr, ptr, text, uint)
        self.dictionary = _bind(cf, "CFDictionaryCreateMutable", ptr, ptr, C.c_long, ptr, ptr)
        self.set = _bind(cf, "CFDictionarySetValue", None, ptr, ptr, ptr)
        self.type_id = _bind(cf, "CFGetTypeID", C.c_ulong, ptr)
        self.number_type = _bind(cf, "CFNumberGetTypeID", C.c_ulong)
        self.number = _bind(cf, "CFNumberGetValue", C.c_bool, ptr, C.c_long, ptr)
        self.release = _bind(cf, "CFRelease", None, ptr)
        self.cf = cf  # keep framework symbols alive

    def _number(self, entry, name):
        key = self.string(None, name, 0x08000100)  # UTF-8
        try:
            value = self.property(entry, key, None, 0)
        finally:
            self.release(key)
        if not value:
            return None
        try:
            n = C.c_int32()
            require(self.type_id(value) == self.number_type() and self.number(value, 3, C.byref(n)),
                    "invalid IOKit USB identity property")
            return n.value
        finally:
            self.release(value)

    def identity(self):
        keys = [self.string(None, s, 0x08000100)
                for s in (b"IOPropertyMatch", b"IOCalloutDevice", PORT.encode())]
        # These callbacks retain and compare CF values by content.
        callbacks = [C.addressof((C.c_byte * 1).in_dll(self.cf, name))
                     for name in ("kCFTypeDictionaryKeyCallBacks", "kCFTypeDictionaryValueCallBacks")]
        props = self.dictionary(None, 0, *callbacks)
        try:
            match = self.match(b"IOSerialBSDClient")
            self.set(props, keys[1], keys[2])
            self.set(match, keys[0], props)
            entry = self.service(0, match)  # consumes match
        finally:
            self.release(props)
            for key in keys:
                self.release(key)
        require(entry != 0, "pinned native USB callout device unavailable")
        try:
            service_id = C.c_uint64()
            require(self.entry_id(entry, C.byref(service_id)) == 0, "cannot identify serial service")
            for _ in range(16):
                vid = self._number(entry, b"idVendor")
                pid = self._number(entry, b"idProduct")
                if vid is not None or pid is not None:
                    require((vid, pid) == USB_ID, "native USB VID/PID mismatch")
                    usb_id = C.c_uint64()
                    require(self.entry_id(entry, C.byref(usb_id)) == 0, "cannot identify USB device")
                    return service_id.value, usb_id.value
                parent = C.c_uint32()
                if self.parent(entry, b"IOService", C.byref(parent)) != 0:
                    break
                self.release_io(entry)
                entry = parent.value
            require(False, "native USB identity is missing")
        finally:
            self.release_io(entry)


def load_esptool():
    require((SDK / "esptool/__init__.py").is_file(), "missing shipped esptool 4.5.1 SDK")
    require(not any(name == "esptool" or name.startswith("esptool.") for name in sys.modules),
            "cannot reuse a pre-imported esptool package")
    sys.path.insert(0, str(SDK))
    try:
        module = importlib.import_module("esptool")
    finally:
        sys.path.pop(0)
    require(module.__version__ == "4.5.1"
            and Path(module.__file__).resolve() == (SDK / "esptool/__init__.py").resolve(),
            "only shipped esptool 4.5.1 is allowed")
    return module


@contextmanager
def open_rom(port):
    require(port == PORT, "only the pinned native USB port is supported")
    sdk = load_esptool()
    native = NativePort()
    session_id = native.identity()
    node = os.stat(port, follow_symlinks=False)
    require(stat.S_ISCHR(node.st_mode), "pinned port must be a native character device")

    # Keep one descriptor through the intentional entry reset and all flash I/O.
    # Explicit usb_reset uses the S3 USB-JTAG reset sequence (no port search).
    serial = sdk.loader.serial.Serial(port=None, baudrate=115200, exclusive=True)
    serial.port = port
    serial.dtr = serial.rts = False
    try:
        serial.open()
        fd = serial.fileno()

        def verify_port(esp):
            live = os.stat(port, follow_symlinks=False)
            opened = os.fstat(fd)
            key = lambda s: (s.st_dev, s.st_ino, s.st_rdev)
            require(esp._port is serial and serial.is_open and serial.port == port
                    and serial.fileno() == fd and key(node) == key(live) == key(opened)
                    and native.identity() == session_id, "native USB session changed")

        rom = sdk.targets.ESP32S3ROM(serial)
        verify_port(rom)
        require(sdk.loader.cfg.get("custom_reset_sequence") is None,
                "custom reset sequence is not supported")
        rom.connect(mode="usb_reset", attempts=1)
        verify_port(rom)
        require(not rom.sync_stub_detected, "a fresh ROM session is required for security checks")
        yield rom, verify_port, sdk.cmds.write_flash
    finally:
        # No DTR/RTS changes, reconnect or reset on failure.
        serial.close()


class WriteImage(io.BytesIO):
    name = "pinned-app0-image"


def write_app0(stub, write_flash, data):
    require(stub.IS_STUB and not stub.secure_download_mode
            and 0 < len(data) <= erase_length(data) < SLOT_SIZE and len(data) % 4 == 0,
            "invalid scoped stub write")
    with WriteImage(data) as image:
        # Call the shipped command directly: main() can enumerate/re-run a
        # stub and its --after handling is outside our verification boundary.
        # Compression matters: the uncompressed command pads to a write block.
        write_flash(stub, argparse.Namespace(
            addr_filename=[(APP0_OFFSET, image)], compress=True, no_compress=False,
            no_stub=False, force=False, encrypt=False, encrypt_files=None,
            ignore_flash_encryption_efuse_setting=False, erase_all=False, verify=False,
            flash_mode="keep", flash_freq="keep", flash_size="keep",
        ))


def run_stage(stage, inputs, directory, rom, verify_port, write_flash):
    require(stage in ("check", "install", "restore"), "invalid stage")
    verify_port(rom)
    require(not rom.IS_STUB and not rom.secure_download_mode
            and rom.CHIP_NAME == "ESP32-S3" and rom.IMAGE_CHIP_ID == CHIP,
            "not a live ESP32-S3 ROM connection")
    security = rom.get_security_info()
    require(security["chip_id"] == CHIP and security["flags"] == 0 and security["flash_crypt_cnt"] == 0
            and not rom.get_secure_boot_enabled() and not rom.get_flash_encryption_enabled(),
            "ROM chip/security mismatch")
    require(rom.get_chip_revision() == REVISION and bytes(rom.read_mac()).hex() == MAC.replace(":", "")
            and rom.uses_usb_jtag_serial(), "ROM revision, MAC or USB transport mismatch")
    rom.flash_spi_attach(0)
    require(rom.flash_id() == FLASH_ID, "ROM SPI flash identity/capacity mismatch")
    verify_port(rom)
    rom.disable_rtc_watchdog()
    stub = rom.run_stub()  # one upload, same open port; all flash I/O uses this object
    verify_port(stub)
    require(stub.IS_STUB and not stub.secure_download_mode, "expected connected plaintext stub")

    def checked(fn, *args):
        verify_port(stub)
        result = fn(*args)
        verify_port(stub)
        return result

    def md5(address, expected, message):
        require(checked(stub.flash_md5sum, address, len(expected)) == hashlib.md5(expected).hexdigest(),
                message)

    def protected():
        # One comparison includes partition table, NVS and otadata. Only the
        # explicit check stage saves these bytes, in private prewrite evidence.
        data = checked(stub.read_flash, TABLE_OFFSET, APP0_OFFSET - TABLE_OFFSET)
        require(data == inputs.dump[TABLE_OFFSET:APP0_OFFSET], "table/NVS/otadata differ from original dump")
        md5(0, inputs.dump[:TABLE_OFFSET], "boot region differs from original dump")
        return data

    before_app = protected()
    expected = inputs.installed if stage == "restore" else inputs.original
    md5(APP0_OFFSET, expected, "current full app0 does not match required stage state")
    footprint = len(inputs.rollback)
    if stage == "check":
        slot = checked(stub.read_flash, APP0_OFFSET, SLOT_SIZE)
        require(slot == inputs.original, "read-only full app0 comparison failed")
        md5(APP0_OFFSET, inputs.original, "post-check full app0 MD5 mismatch")
    elif stage == "install":
        save(directory, "write-attempt.json", b'{"stage":"install","offset":65536}\n')
        checked(write_app0, stub, write_flash, inputs.candidate)
        prefix = checked(stub.read_flash, APP0_OFFSET, footprint)
        require(prefix == inputs.installed[:footprint], "install footprint byte comparison failed")
        md5(APP0_OFFSET + footprint, inputs.original[footprint:], "install changed the untouched app0 tail")
    else:
        # The full-slot MD5 is additive to a fresh byte comparison of the
        # candidate and erased gap before allowing the rollback write.
        require(checked(stub.read_flash, APP0_OFFSET, footprint) == inputs.installed[:footprint],
                 "restore candidate footprint byte comparison failed")
        save(directory, "write-attempt.json", b'{"stage":"restore","offset":65536}\n')
        checked(write_app0, stub, write_flash, inputs.rollback)
        slot = checked(stub.read_flash, APP0_OFFSET, SLOT_SIZE)
        save(directory, "restored-app0-full.bin", slot)
        require(slot == inputs.original and sha256(slot) == SLOT_SHA,
                "restore full app0 byte comparison or pinned SHA-256 failed")
    protected()
    if stage == "check":
        save(directory, PREFLIGHT, before_app + slot)
    elif stage == "install":
        save(directory, "installed-app0-footprint.bin", prefix)
    verify_port(stub)
    return stub


def main(argv=None, *, connect=open_rom):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump", type=Path, required=True)
    parser.add_argument("--kit", type=Path, required=True, help="known_slot publication directory")
    parser.add_argument("--out", type=Path, required=True, help="fresh private evidence dir outside source tree")
    parser.add_argument("--port", required=True, choices=[PORT])
    parser.add_argument("--stage", required=True, choices=["check", "install", "restore"])
    parser.add_argument("--image-profile", choices=IMAGE_PROFILES, default=DEFAULT_IMAGE_PROFILE,
                        help="must match the kit; txdiag and duty10 each require dedicated approval")
    parser.add_argument("--arm-write", action="store_true", help="permit only the selected app0 prefix write")
    parser.add_argument("--confirm-offline-replay", action="store_true",
                        help="attest that separate known_slot exact replay has succeeded")
    parser.add_argument("--prewrite-read", type=Path, help=f"separate fresh {PREFLIGHT} (install only)")
    parser.add_argument("--confirm-fresh-preflight", action="store_true",
                        help="attest prewrite read is fresh and from this board (install only)")
    args = parser.parse_args(argv)
    reset_attempted = False
    hardware_started = False
    try:
        inputs = load_inputs(args)
        with evidence_directory(args.out) as directory:
            hardware_started = True
            # Vendor diagnostics can contain packet bytes. Don't log them.
            with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
                with connect(args.port) as (rom, verify_port, write_flash):
                    stub = run_stage(args.stage, inputs, directory, rom, verify_port, write_flash)
                    reset_attempted = True
                    stub.hard_reset()
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        # Only print safe assertion messages, never vendor errors or arbitrary
        # exception details with data from the board.
        detail = str(exc) if isinstance(exc, RecoveryError) else type(exc).__name__
        frames = traceback.extract_tb(exc.__traceback__)[-5:]
        detail += " [" + " > ".join(f"{Path(f.filename).name}:{f.lineno}" for f in frames) + "]"
        if hardware_started:
            state = ("reset was attempted; verify boot manually" if reset_attempted else
                     "no reset requested; leave the board in the loader and investigate")
        else:
            state = "device not opened"
        print(f"slot-session: {detail}; {state}", file=sys.stderr)
        return 1
    print(f"{args.stage}: comparison passed; native reset requested. Verify boot manually "
          "(native CDC may require manual EN). No app arming was performed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
