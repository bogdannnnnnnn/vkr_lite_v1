#!/usr/bin/env python3
"""Verify an existing ESP32-S3 flash dump and prepare a private app-only backup.

This tool has no serial, network, or device access. Operator evidence is an
attestation, not a way to authenticate a physical board from a file.
"""

import argparse
import errno
import hashlib
import json
import os
import re
import stat
import struct
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import reduce
from operator import xor
from pathlib import Path


SECTOR = 0x1000
TABLE_LIMIT = 0xC00
FLASH_SIZES = {n << 20 for n in (1, 2, 4, 8, 16)}
CHIP_ID = 9  # ESP32-S3 image header and ROM Get Security Info chip ID
ENTRY = struct.Struct("<2sBBII16sI")
ENTRY_MAGIC = b"\xaa\x50"
MD5_PREFIX = b"\xeb\xeb" + b"\xff" * 14
APP_DESC_MAGIC = b"\x32\x54\xcd\xab"
LABEL = re.compile(r"[A-Za-z0-9_.-]{1,16}")
BOARD = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
SHA256 = re.compile(r"[0-9a-f]{64}")
SOURCE_KEYS = {"identity", "flash_size", "partition_table", "active_app", "security"}
DISABLED = {
    "secure_boot", "flash_encryption", "nvs_encryption", "secure_download", "anti_rollback",
}
REPO_ROOT = Path(__file__).resolve().parents[4]


class RecoveryError(ValueError):
    """Unverified or unsupported input; do not write to the board."""


def require(condition, message):
    if not condition:
        raise RecoveryError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_bounded(path, limit, exact=None):
    # Refuse devices and FIFOs before opening anything; also recheck the
    # descriptor to detect changes between lstat and open.
    before = os.lstat(path)
    require(stat.S_ISREG(before.st_mode), "input must be a regular, non-symlink file")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino),
                "input changed while opening")
        if exact is not None:
            require(info.st_size == exact, "dump length differs from expected full flash size")
        require(0 < info.st_size <= limit, "input is empty or exceeds its size limit")
        data = stream.read(limit + 1)
        require(len(data) == info.st_size, "input length changed while reading")
    return data


def exact_keys(obj, keys, context):
    require(isinstance(obj, dict) and obj.keys() == keys,
            f"{context}: missing or unknown fields")


def unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON metadata field")
        obj[key] = value
    return obj


def matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def load_metadata(raw):
    info = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    exact_keys(info, {
        "board", "mac", "chip_id", "chip_revision", "flash_size", "dump_sha256",
        "partition_table_offset", "active_app", "security", "operator", "sources",
    }, "metadata")
    require(matches(info["board"], BOARD), "invalid board ID")
    require(matches(info["mac"], MAC) and info["mac"] not in {
        "00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff",
    }, "invalid manually observed MAC")
    require(type(info["chip_id"]) is int and info["chip_id"] == CHIP_ID,
            "expected ESP32-S3 chip ID 9")
    require(type(info["chip_revision"]) is int and 0 <= info["chip_revision"] < 65535,
            "invalid chip revision (major * 100 + minor)")
    size = info["flash_size"]
    require(type(size) is int and size in FLASH_SIZES, "unsupported explicit full flash size")
    require(matches(info["dump_sha256"], SHA256), "expected an explicit lowercase dump SHA-256")
    offset = info["partition_table_offset"]
    require(type(offset) is int and SECTOR <= offset <= size - SECTOR and offset % SECTOR == 0,
            "invalid explicit partition table offset")
    active = info["active_app"]
    exact_keys(active, {"label", "offset", "next_boot_confirmed"}, "active_app")
    require(matches(active["label"], LABEL), "invalid active app label")
    require(type(active["offset"]) is int and 0 <= active["offset"] < size,
            "invalid explicit active app offset")
    require(active["next_boot_confirmed"] is True, "active slot and next boot must be confirmed")
    exact_keys(info["security"], DISABLED, "security")
    for feature in sorted(DISABLED):
        require(info["security"][feature] is False, f"{feature} must be confirmed disabled")
    exact_keys(info["sources"], SOURCE_KEYS, "sources")
    for name, value in {"operator": info["operator"], **info["sources"]}.items():
        require(isinstance(value, str) and 0 < len(value.strip()) <= 500,
                f"missing or invalid operator evidence reference: {name}")
    return info


@dataclass(frozen=True)
class Partition:
    label: str
    type: int
    subtype: int
    offset: int
    size: int

    @property
    def end(self):
        return self.offset + self.size


def parse_table(sector, table_offset, flash_size):
    """Parse ESP-IDF gen_esp32part format (unsigned, with mandatory MD5)."""
    require(len(sector) == SECTOR, "truncated partition table sector")
    partitions = []
    labels = set()
    app_subtypes = set()
    for i in range(0, TABLE_LIMIT, ENTRY.size):
        record = sector[i:i + ENTRY.size]
        if record[:2] == MD5_PREFIX[:2]:
            require(record[:16] == MD5_PREFIX, "invalid partition table MD5 record")
            require(record[16:] == hashlib.md5(sector[:i]).digest(),
                    "partition table MD5 mismatch")
            tail = sector[i + ENTRY.size:]
            require(i + ENTRY.size < TABLE_LIMIT and tail == b"\xff" * len(tail),
                    "missing partition table terminator or unsupported table trailer")
            break
        magic, kind, subtype, offset, size, raw_label, flags = ENTRY.unpack(record)
        require(magic == ENTRY_MAGIC, "invalid partition magic or missing table MD5")
        require(flags == 0, "encrypted or unsupported partition flags")
        name, _, pad = raw_label.partition(b"\0")
        require(not any(pad), "invalid partition label padding")
        label = name.decode("ascii")
        require(matches(label, LABEL) and label not in labels, "invalid or duplicate partition label")
        labels.add(label)
        require(kind in (0, 1) or 0x40 <= kind <= 0xFE, "unsupported partition type")
        if kind == 0:
            require(subtype in (0, 0x20) or 0x10 <= subtype <= 0x1F,
                    "unsupported app partition subtype")
            require(subtype not in app_subtypes, "duplicate app partition subtype")
            app_subtypes.add(subtype)
        align = 0x10000 if kind == 0 else SECTOR
        require(offset % align == 0 and size > 0 and size % SECTOR == 0,
                f"unaligned or empty partition: {label}")
        part = Partition(label, kind, subtype, offset, size)
        require(offset >= table_offset + SECTOR and part.end <= flash_size,
                f"partition conflicts with boot/table region or exceeds flash: {label}")
        partitions.append(part)
    else:
        raise RecoveryError("missing partition table MD5/terminator")
    require(bool(partitions), "empty partition table")
    ordered = sorted(partitions, key=lambda p: p.offset)
    for left, right in zip(ordered, ordered[1:]):
        require(left.end <= right.offset, f"overlap: {left.label} / {right.label}")
    return partitions


def check_image(image, revision):
    """Check unsigned ESP-IDF app container, not the behavior of its code."""
    require(len(image) >= 24 and image[0] == 0xE9, "invalid or truncated ESP image header")
    count = image[1]
    require(1 <= count <= 16, "invalid ESP image segment count")
    chip_id, min_legacy, min_full, max_full = struct.unpack_from("<HBHH", image, 12)
    require(chip_id == CHIP_ID, "image chip ID is not ESP32-S3 (9)")
    # Use the same legacy/full revision selection as esptool 4.5.1 for S3.
    if max_full == 0 or (max_full == 65535 and min_full == 0 and min_legacy != 0):
        compatible = revision // 100 >= min_legacy
    else:
        compatible = min_full <= revision <= max_full
    require(compatible, "image does not support the observed chip revision")
    require(not any(image[19:23]) and image[23] in (0, 1), "unsupported ESP image header")
    pos = 24
    checksum = 0xEF
    for index in range(count):
        require(pos + 8 <= len(image), "truncated ESP segment header")
        address, size = struct.unpack_from("<II", image, pos)
        pos += 8
        require(size % 4 == 0 and pos + size <= len(image) and address + size <= 1 << 32,
                "invalid or truncated ESP segment")
        if index == 0:
            require(size >= 256 and image[pos:pos + 4] == APP_DESC_MAGIC,
                    "missing ESP-IDF app descriptor (not a standalone app)")
        checksum = reduce(xor, memoryview(image)[pos:pos + size], checksum)
        pos += size
    end = pos | 15  # last byte of the 16-byte-aligned checksum block
    require(end < len(image) and not any(image[pos:end]) and image[end] == checksum,
            "invalid or truncated ESP checksum block")
    end += 1
    if image[23]:
        require(end + 32 <= len(image) and hashlib.sha256(image[:end]).digest() == image[end:end + 32],
                "invalid or truncated ESP image SHA-256")
        end += 32
    tail = image[end:]
    require(tail == b"\xff" * len(tail) and len(image) % 4 == 0,
            "unsupported image trailer (expected only word-aligned erased padding)")
    return end


def write_private(directory, name, data):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def publish(root, board, files, manifest):
    root = Path(root)
    resolved = root.resolve(strict=True)
    require(resolved != REPO_ROOT and REPO_ROOT not in resolved.parents,
            "output root must be outside the repository")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, directory_flags)
    try:
        info = os.fstat(root_fd)
        require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0,
                "output root must be owned by this user with no group/other access (chmod 700)")
        try:
            os.mkdir(board, mode=0o700, dir_fd=root_fd)
        except FileExistsError as exc:
            raise RecoveryError("per-board backup already exists; choose a fresh private output root") from exc
        board_fd = os.open(board, directory_flags, dir_fd=root_fd)
        try:
            for name, data in files.items():
                write_private(board_fd, name, data)
            # Publish a manifest only after every artifact has been saved. A
            # failed run leaves a private, non-reusable directory.
            raw = (json.dumps(manifest, indent=2, ensure_ascii=True) + "\n").encode()
            write_private(board_fd, ".manifest-incomplete", raw)
            os.link(".manifest-incomplete", "manifest.json", src_dir_fd=board_fd, dst_dir_fd=board_fd)
            os.unlink(".manifest-incomplete", dir_fd=board_fd)
        finally:
            os.close(board_fd)
    finally:
        os.close(root_fd)
    return resolved / board / "manifest.json"


def prepare(dump_path, metadata_path, output_root, candidate_path=None):
    metadata_bytes = read_bounded(metadata_path, 8192)
    info = load_metadata(metadata_bytes)
    full_size = info["flash_size"]
    dump = read_bounded(dump_path, full_size, exact=full_size)
    dump_hash = sha256(dump)
    require(dump_hash == info["dump_sha256"], "dump SHA-256 differs from operator metadata")
    table_offset = info["partition_table_offset"]
    table = dump[table_offset:table_offset + SECTOR]
    parts = parse_table(table, table_offset, full_size)
    claimed = info["active_app"]
    active = next((p for p in parts if p.label == claimed["label"]), None)
    require(active is not None and active.offset == claimed["offset"],
            "confirmed active label/offset do not match partition table")
    require(active.type == 0 and (active.subtype == 0 or 0x10 <= active.subtype <= 0x1F),
            "unsupported active slot (only factory and regular OTA apps)")
    boot_data = [p for p in parts if (p.type, p.subtype) == (1, 0)]
    require(len(boot_data) <= 1 and all(p.size == 2 * SECTOR for p in boot_data),
            "unsupported OTA selection data layout")
    require(active.subtype == 0 or len(boot_data) == 1, "active OTA slot requires an otadata partition")
    nvs = [p for p in parts if (p.type, p.subtype) == (1, 2)]
    keys = [p for p in parts if (p.type, p.subtype) == (1, 4)]
    require(bool(nvs), "no NVS data partition in dump")
    require(all(p.size == SECTOR for p in keys), "unsupported NVS keys partition size")
    original = dump[active.offset:active.end]
    revision = info["chip_revision"]
    try:
        original_size = check_image(original, revision)
        candidate = read_bounded(candidate_path, active.size) if candidate_path is not None else original[:original_size]
    except RecoveryError as exc:
        raise RecoveryError(f"original slot or candidate input: {exc}") from exc
    try:
        candidate_size = check_image(candidate, revision)
    except RecoveryError as exc:
        raise RecoveryError(f"candidate app: {exc}") from exc

    files = {}
    artifacts = {}

    def add(name, data, role, offset=None):
        files[name] = data
        artifacts[name] = {"role": role, "offset": offset, "size": len(data), "sha256": sha256(data)}

    add("operator-metadata.json", metadata_bytes, "operator_evidence")
    add("original-app-slot.bin", original, "app_only_restore", active.offset)
    add("candidate-app.bin", candidate, "app_only_install", active.offset)
    add("partition-table.bin", table, "backup_only", table_offset)
    for group, prefix in ((nvs, "nvs"), (keys, "nvs-keys"), (boot_data, "otadata")):
        for part in group:
            add(f"{prefix}-{part.offset:08x}.bin", dump[part.offset:part.end], "backup_only", part.offset)

    manifest = {
        "schema": 1,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "offline consistency only; physical board binding and next boot are not verified",
        "operator_metadata": info,
        "source_dump": {"name": Path(dump_path).name, "size": full_size, "sha256": dump_hash},
        "candidate_source": (Path(candidate_path).name if candidate_path is not None
                             else "verified image prefix of original app slot"),
        "active_partition": asdict(active),
        "original_app_image_size": original_size,
        "candidate_app_image_size": candidate_size,
        "partitions": [asdict(part) for part in parts],
        "artifacts": artifacts,
    }
    return publish(output_root, info["board"], files, manifest)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump", type=Path, required=True, help="existing full plaintext flash dump")
    parser.add_argument("--metadata", type=Path, required=True, help="explicit operator evidence JSON")
    parser.add_argument("--output-root", type=Path, required=True, help="existing private directory outside the repo")
    parser.add_argument("--candidate", type=Path, help="standalone app bin (default: original app image)")
    args = parser.parse_args(argv)
    try:
        result = prepare(args.dump, args.metadata, args.output_root, args.candidate)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            parser.exit(1, "recovery: refusing symlink input or output directory\n")
        parser.exit(1, f"recovery: {exc}\n")
    except (ValueError, RecursionError) as exc:
        parser.exit(1, f"recovery: {exc}\n")
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
