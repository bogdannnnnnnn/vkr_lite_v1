#!/usr/bin/env python3
"""Offline exception for one pinned live ESP-NOW TX snapshot, not general recovery."""

import argparse
import json
import re
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # Do not generate files in the source tree.
from lbt_image import LBT_V1_SHA256, LBT_V1_SIZE, LBT_SHA256, LBT_SIZE
from recovery import (  # noqa: E402
    SECTOR, SHA256, RecoveryError, check_image, exact_keys, load_metadata, matches, parse_table, publish,
    read_bounded, require, sha256, unique_keys,
)


MAC = "14:c1:9f:42:94:b4"
FIELD_VERSION = "1.1.2"
FLASH_SIZE = 0x1000000
BOOT_SIZE = 15104
TABLE_OFFSET = 0x8000
APP0_OFFSET = 0x10000
SLOT_SIZE = 0x640000
APP1_OFFSET = APP0_OFFSET + SLOT_SIZE
OTA_OFFSET, OTA_SIZE = 0xE000, 0x2000
NVS_OFFSET, NVS_SIZE = 0x9000, 0x5000

DUMP_SHA = "84e898f0c1ee88722be18f05f31fe6712c6a76a082920590daf62e5f5c75fcc1"
SLOT_SHA = "42493ae040b536ce19d80bb45ea81411d68143463d1d82dc0948ab359356e437"
BOOT_SHA = "2a71d69b471e20c2bac7fb469f3c6a807b3ebee780e348e5889db0da849ca363"
TABLE_SHA = "9af3af2b74e944337ba85f2b0027ee80df160579a1ab746ba0f95853f618cd60"
OTA_SHA = "f94c5d786a7a8fab06ac5d10e33bf37711a6697636dc037559ea19cc410a17f0"
OLDER_SHA = "96aa394221501a53425cc27f40f034491469b4066e63db7ad95907232fe7bb98"
FIELD_SHA = "bb751f6e1103350af280e7fe9e291625161c0972b4cb5d14e2c5a5376910a62b"
CANDIDATE_SHA = "e2958363fe96a92fd6467777604c9c9d9c52388b5b9cdf1ba2c2675c00fefb87"
CANDIDATE_SIZE = 297120
TXDIAG_SHA = "5f450fbdf28eac9f479c8c712d32d4ee0b3b43c33fb78fcb85ff2cd28409d7f1"
TXDIAG_SIZE = 298928
DUTY10_SHA = "b706498c3d0bdafd5b6712b2182fc5c89406bb167900f2df3ce057edded12f6e"
DUTY10_SIZE = 299216
DEFAULT_IMAGE_PROFILE = "default"
IMAGE_PROFILES = (DEFAULT_IMAGE_PROFILE, "txdiag", "duty10", "lbt10", "lbt10v2")
PROFILE_APPROVAL_MAX_AGE = timedelta(hours=24)

EXTRA_KEYS = {"live_status", "flash_identity"}


def candidate_pin(image_profile):
    require(image_profile in IMAGE_PROFILES, "unsupported image profile")
    if image_profile == "txdiag":
        return TXDIAG_SHA, TXDIAG_SIZE
    if image_profile == "lbt10":
        return LBT_V1_SHA256, LBT_V1_SIZE
    if image_profile == "lbt10v2":
        require(matches(LBT_SHA256, SHA256) and LBT_SHA256 not in (CANDIDATE_SHA, TXDIAG_SHA, DUTY10_SHA, LBT_V1_SHA256)
                and type(LBT_SIZE) is int and 0 < LBT_SIZE < SLOT_SIZE,
                "lbt10v2 candidate pin is not configured")
        return LBT_SHA256, LBT_SIZE
    if image_profile == "duty10":
        require(matches(DUTY10_SHA, SHA256) and DUTY10_SHA not in (CANDIDATE_SHA, TXDIAG_SHA)
                and type(DUTY10_SIZE) is int and 0 < DUTY10_SIZE < SLOT_SIZE,
                "duty10 candidate pin is not configured")
        return DUTY10_SHA, DUTY10_SIZE
    return CANDIDATE_SHA, CANDIDATE_SIZE


def load_profile_metadata(raw, image_profile=DEFAULT_IMAGE_PROFILE, *, for_restore=False):
    require(image_profile in IMAGE_PROFILES, "unsupported image profile")
    dedicated_approval = image_profile != DEFAULT_IMAGE_PROFILE
    approval_key = f"{image_profile}_approval" if dedicated_approval else "temporary_replacement_authorized"
    extras = EXTRA_KEYS | {approval_key}
    info = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    require(isinstance(info, dict) and extras <= info.keys(),
            f"known-slot metadata requires live status, flash identity and {approval_key}")
    base = load_metadata(json.dumps({k: v for k, v in info.items() if k not in extras}).encode())
    require(base["mac"] == MAC and base["flash_size"] == FLASH_SIZE
            and base["dump_sha256"] == DUMP_SHA and base["partition_table_offset"] == TABLE_OFFSET,
            "operator metadata does not match the pinned board/dump profile")
    require(base["active_app"]["label"] == "app0" and base["active_app"]["offset"] == APP0_OFFSET,
            "operator must confirm the known active app0 offset")
    if dedicated_approval:
        approval = info[approval_key]
        fields = {"authorized", "approved_utc", "evidence"}
        if image_profile == "lbt10v2":
            fields |= {"firmware_sha256", "size", "implementation"}
        exact_keys(approval, fields, approval_key)
        if image_profile == "lbt10v2":
            expected_hash, size = candidate_pin(image_profile)
            require(approval["firmware_sha256"] == expected_hash and type(approval["size"]) is int
                    and approval["size"] == size and approval["implementation"] == "fsk-link-lbt10-2",
                    "approval does not match the pinned LBT v2 image")
        require(approval["authorized"] is True, f"separate explicit {image_profile} approval is required")
        timestamp = approval["approved_utc"]
        require(matches(timestamp, re.compile(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
        )), f"{image_profile} approval needs an RFC3339 UTC timestamp ending in Z")
        try:
            approved = datetime.fromisoformat(timestamp[:-1] + "+00:00")
        except ValueError as exc:
            raise RecoveryError(f"invalid {image_profile} approval timestamp") from exc
        age = datetime.now(timezone.utc) - approved
        # An expiry must not strand an already installed non-default image.
        require(age >= timedelta(0) and (for_restore or age <= PROFILE_APPROVAL_MAX_AGE),
                f"{image_profile} approval must be fresh (last 24 hours; no expiry for restore)")
        evidence = approval["evidence"]
        require(isinstance(evidence, str) and 0 < len(evidence.strip()) <= 500,
                f"missing or invalid separate {image_profile} approval evidence reference")
    else:
        require(info[approval_key] is True,
                "explicit authorization to temporarily replace app0 is required")
    live = info["live_status"]
    exact_keys(live, {"version", "mac", "running", "role", "evidence"}, "live_status")
    require(live["version"] == FIELD_VERSION and isinstance(live["mac"], str)
            and live["mac"].lower() == MAC and live["running"] is True and live["role"] == "tx",
            "live status must attest the pinned running ESP-NOW TX field version and MAC")
    flash = info["flash_identity"]
    exact_keys(flash, {"manufacturer_id", "device_id", "evidence"}, "flash_identity")
    require(matches(flash["manufacturer_id"], re.compile("[0-9a-f]{2}"))
            and matches(flash["device_id"], re.compile("[0-9a-f]{4}")),
            "expected the observed flash_id manufacturer (2 hex) and device (4 hex)")
    for kind, data in (("live status", live), ("flash identity", flash)):
        evidence = data["evidence"]
        require(isinstance(evidence, str) and 0 < len(evidence.strip()) <= 500,
                f"missing or invalid operator evidence reference: {kind}")
    return info


def pinned(data, expected, what):
    require(sha256(data) == expected, f"pinned SHA-256 mismatch: {what}")


def erase_length(image):
    return (len(image) + SECTOR - 1) // SECTOR * SECTOR


def replay_write(slot, image):
    """Model the sector-aligned erase then binary write, with no tail rewriting."""
    end = erase_length(image)
    require(0 < end <= len(slot), "image erase footprint exceeds app0")
    slot[:end] = image + b"\xff" * (end - len(image))
    return end


def require_partition(parts, label, kind, subtype, offset, size):
    require(any((p.label, p.type, p.subtype, p.offset, p.size) ==
                (label, kind, subtype, offset, size) for p in parts),
            f"pinned partition layout mismatch: {label}")


def prepare(dump_path, metadata_path, older_path, field_path, ota_path, candidate_path, output_root,
            *, image_profile=DEFAULT_IMAGE_PROFILE):
    metadata_bytes = read_bounded(metadata_path, 8192)
    info = load_profile_metadata(metadata_bytes, image_profile)
    candidate_sha, candidate_size = candidate_pin(image_profile)
    dump = read_bounded(dump_path, FLASH_SIZE, exact=FLASH_SIZE)
    pinned(dump, DUMP_SHA, "live full dump")
    pinned(dump[:BOOT_SIZE], BOOT_SHA, "bootloader prefix")
    table = dump[TABLE_OFFSET:TABLE_OFFSET + SECTOR]
    pinned(table, TABLE_SHA, "partition table sector")
    parts = parse_table(table, TABLE_OFFSET, FLASH_SIZE)
    require_partition(parts, "app0", 0, 0x10, APP0_OFFSET, SLOT_SIZE)
    require_partition(parts, "app1", 0, 0x11, APP1_OFFSET, SLOT_SIZE)
    require_partition(parts, "otadata", 1, 0, OTA_OFFSET, OTA_SIZE)
    require_partition(parts, "nvs", 1, 2, NVS_OFFSET, NVS_SIZE)

    ota = dump[OTA_OFFSET:OTA_OFFSET + OTA_SIZE]
    trusted_ota = read_bounded(ota_path, OTA_SIZE, exact=OTA_SIZE)
    pinned(trusted_ota, OTA_SHA, "trusted SDK boot_app0.bin")
    require(ota == trusted_ota, "live OTA data differs from pinned SDK boot_app0")
    require(dump[APP1_OFFSET:APP1_OFFSET + SLOT_SIZE] == b"\xff" * SLOT_SIZE,
            "app1 is not erased")
    original = dump[APP0_OFFSET:APP0_OFFSET + SLOT_SIZE]
    pinned(original, SLOT_SHA, "live app0 slot")

    paths = {"older_app": older_path, "field_app": field_path, "candidate": candidate_path}
    checks = {"older_app": OLDER_SHA, "field_app": FIELD_SHA, "candidate": candidate_sha}
    images = {}
    source_info = {}
    for name, path in paths.items():
        image = read_bounded(path, SLOT_SIZE)
        if name == "candidate":
            require(len(image) == candidate_size, "pinned candidate size mismatch")
        pinned(image, checks[name], name)
        try:
            image_size = check_image(image, info["chip_revision"])
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc
        images[name] = image
        source_info[name] = {"name": Path(path).name, "size": len(image),
                             "image_size": image_size, "sha256": checks[name]}

    # This profile explains all original bytes by a two-write history. Do not
    # sanitize the stale tail, and do not pass a modified dump to check_image.
    replay = bytearray(b"\xff") * SLOT_SIZE
    older_erase = replay_write(replay, images["older_app"])
    field_erase = replay_write(replay, images["field_app"])
    require(replay == original, "two-write replay differs from live app0 (including stale tail)")

    candidate = images["candidate"]
    footprint_size = replay_write(replay, candidate)
    rollback_prefix = original[:footprint_size]
    installed_footprint_sha = sha256(replay[:footprint_size])
    installed_slot_sha = sha256(replay)
    replay_write(replay, rollback_prefix)
    require(replay == original, "rollback prefix replay differs from live app0")

    files = {}
    artifacts = {}

    def add(name, data, role, offset=None):
        files[name] = data
        artifacts[name] = {"role": role, "offset": offset, "size": len(data), "sha256": sha256(data)}

    add("operator-metadata.json", metadata_bytes, "operator_evidence")
    add("partition-table.bin", table, "backup_only", TABLE_OFFSET)
    add(f"otadata-{OTA_OFFSET:08x}.bin", ota, "backup_only", OTA_OFFSET)
    for part in parts:
        if part.type == 1 and part.subtype in (2, 4):
            prefix = "nvs" if part.subtype == 2 else "nvs-keys"
            require(part.subtype == 2 or part.size == SECTOR, "unsupported NVS keys size")
            add(f"{prefix}-{part.offset:08x}.bin", dump[part.offset:part.end], "backup_only", part.offset)
    add("original-app-slot.bin", original, "backup_only_full_slot", APP0_OFFSET)
    add("candidate-app.bin", candidate, "app_only_install", APP0_OFFSET)
    add("rollback-prefix.bin", rollback_prefix, "app_only_rollback_prefix", APP0_OFFSET)
    manifest = {
        "schema": "known-slot/1",
        "image_profile": image_profile,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "exact historical snapshot only; physical board binding is an operator check",
        "operator_metadata": info,
        "source_dump": {"name": Path(dump_path).name, "size": FLASH_SIZE, "sha256": DUMP_SHA},
        "bootloader": {"offset": 0, "size": BOOT_SIZE, "sha256": BOOT_SHA},
        "trusted_boot_app0": {"name": Path(ota_path).name, "size": OTA_SIZE, "sha256": OTA_SHA},
        "app1": {"offset": APP1_OFFSET, "size": SLOT_SIZE, "all_ff": True},
        "app_sources": source_info,
        "historical_replay": {"older_erase_size": older_erase, "field_erase_size": field_erase,
                              "full_slot_exact": True},
        "partitions": [asdict(part) for part in parts],
        "install": {"offset": APP0_OFFSET, "erase_size": footprint_size,
                    "expected_footprint_sha256": installed_footprint_sha,
                    "expected_full_slot_sha256": installed_slot_sha},
        "rollback_verification": {"offset": APP0_OFFSET, "size": SLOT_SIZE, "sha256": SLOT_SHA,
                                  "verify_entire_slot_readback": True},
        "artifacts": artifacts,
    }
    return publish(output_root, info["board"], files, manifest)


def verify_rollback(readback_path):
    raw = read_bounded(readback_path, SLOT_SIZE)
    require(len(raw) == SLOT_SIZE, "rollback readback must cover the entire app0 slot")
    pinned(raw, SLOT_SHA, "full app0 rollback readback")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump", type=Path, help="existing full live flash dump")
    parser.add_argument("--metadata", type=Path, help="normal recovery JSON with known-slot attestations")
    parser.add_argument("--older", type=Path, help="pinned older standalone app binary")
    parser.add_argument("--field", type=Path, help="pinned field 1.1.2 standalone app binary")
    parser.add_argument("--boot-app0", type=Path, help="pinned trusted SDK boot_app0.bin")
    parser.add_argument("--candidate", type=Path, help="pinned FSK standalone app binary")
    parser.add_argument("--image-profile", choices=IMAGE_PROFILES, default=DEFAULT_IMAGE_PROFILE,
                        help="select the candidate pin; each non-default profile requires its own approval")
    parser.add_argument("--output-root", type=Path, help="existing private directory outside the repo")
    parser.add_argument("--verify-rollback", type=Path, metavar="FULL_APP0_READBACK",
                        help="instead verify an existing readback of all 6553600 app0 bytes")
    args = parser.parse_args(argv)
    inputs = (args.dump, args.metadata, args.older, args.field, args.boot_app0,
              args.candidate, args.output_root)
    try:
        if args.verify_rollback is not None:
            if any(path is not None for path in inputs):
                parser.error("--verify-rollback cannot be combined with preparation options")
            verify_rollback(args.verify_rollback)
            print("Full app0 readback matches the pinned original slot SHA-256.")
        else:
            if any(path is None for path in inputs):
                parser.error("preparation requires --dump --metadata --older --field --boot-app0 "
                             "--candidate --output-root")
            print(prepare(*inputs, image_profile=args.image_profile))
    except (OSError, ValueError, RecursionError) as exc:
        parser.exit(1, f"known-slot: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
