#!/usr/bin/env python3
"""Summarize archived ESP-to-E106 series offline into a new directory.

Usage: python3 -B gateway/summarize_series.py CAPTURE --out NEW_DIR
CAPTURE is the local series directory containing series.json. Only rows with
matching closure evidence are reanalyzed. Partial and unreached cases remain in
summary.csv with no inferred RF failures. Input archives are never modified.
"""

import argparse
from collections import Counter
import csv
import json
import math
from pathlib import Path
import re
import stat

if __package__:
    from . import analyze_oneway as one
else:
    import analyze_oneway as one


CLOSED = {"closed_all_matched", "closed_some_matches", "closed_no_matches"}
STATS_CAVEAT = (
    "Per-row 95% Wilson interval describes observed matches, assumes independent trials, "
    "and is not an RF loss estimate; packet independence and complete listening are not established."
)
IF_CAVEAT = "R + 2*deviation is a nominal estimate; the 125 kHz E106 IF is not a pass/fail criterion."
CRC_CAVEAT = "Matched frames have HAL CRC_OK; rejected CRC frames are not attributable to this run."
CASE_KEYS = ("rate", "payload", "count", "mode", "sleep", "factor", "ack")
TIMING_KEYS = (
    "sender_wall_us", "sender_ready_to_end_us", "tx_start_local_us", "tx_first_done_local_us",
    "tx_last_done_local_us", "tx_done_span_us", "sender_sleep_us", "sender_sleep_fraction_ready_to_end",
    "sender_gpio_wakes", "sender_timer_wakes", "tx_data_airtime_estimate_us", "hal_nominal_listen_us",
    "observed_goodput_sender_wall_bps", "observed_goodput_tx_airtime_bps",
)
XYZ_KEYS = ("xyz_source_sha256", "xyz_tx_sha256", "xyz_rx_sha256", "xyz_reconstruction_verified")
DUTY10_KEYS = (
    "duty10_benchmark", "tx_implementation", "guarded_min_off_us", "min_tx_done_gap_us",
    "tx_done_gap_consistent", "tx_done_gap_basis",
)
LBT_KEYS = ("lbt10_benchmark", "lbt_result", *DUTY10_KEYS[1:])
REPORT_KEYS = (
    "run_id", "topology", "receiver_topology", "tx_node", "rx_node", "mode", "payload_bytes",
    "intended_count", "sleep", "factor", "ack_enabled", "tx_profile_label", "tx_firmware_sha256",
    "tx_radio_profile", "hal_radio_profile", "tx_occupied_bandwidth_estimate_hz",
    "outside_nominal_rx_bandwidth", "archive_integrity_ok", "tx_integrity_ok", "hal_integrity_ok",
    "tx_raw_hash_verified", "hal_rx_jsonl_sha256", "tx_done_records_validated", "rx_unique_payload_matched",
    "observed_delivery_fraction", "nominal_window_shorter_than_tx_done_span", "time_window_truncation_possible",
    "window_evidence", "hal_summary", "tx_end_counters", "xyz_source_equals_rx", *TIMING_KEYS, *XYZ_KEYS,
)
FIELDS = (
    "case_index", "phase", "rate_bps", "mode", "sleep", "payload_bytes", "count_expected", "factor",
    "profile", "planned_disposition", "recorded_state", "state", "reason", "recorded_firmware_error",
    "run_id", "analysis_dir",
    "tx_done_validated", "unique_payload_matches", "matched_payload_bytes", "unobserved",
    "observed_fraction", "wilson_95_low", "wilson_95_high", "wilson_caveat",
    "physical_crc_payload_match_observed", "observation_includes_all_deliveries",
    "rf_observation", "rf_loss_measured", "time_window_truncation_possible", "window_evidence",
    "sender_wall_basis", *TIMING_KEYS, "sender_acquire_us", "current_ma", "energy_j",
    "hal_crc_ok_matching_records", "hal_crc_rejected", "hal_frame_rejected", "hal_wrong_radio", "crc_caveat",
    *XYZ_KEYS, "xyz_source_equals_rx", "rx_if_bandwidth_hz", "tx_occupied_bandwidth_estimate_hz",
    "outside_nominal_rx_bandwidth", "rx_if_caveat", *DUTY10_KEYS,
)


class EvidenceError(ValueError):
    """A row did not meet the offline evidence boundary."""


def require(condition, reason):
    if not condition:
        raise EvidenceError(reason)


def archive_path(root, *parts, directory=False):
    """Use only the portable archive layout; reject redirected/special inputs."""
    for index, part in enumerate(parts):
        root = root / part
        is_directory = directory or index < len(parts) - 1
        predicate = stat.S_ISDIR if is_directory else stat.S_ISREG
        try:
            require(predicate(root.lstat().st_mode), f"nonregular archive path: {'/'.join(parts)}")
        except OSError:
            raise EvidenceError(f"unavailable archive path: {'/'.join(parts)}") from None
    return root


def document(root, *parts):
    path = archive_path(root, *parts)
    try:
        return one.read_json(path.read_bytes())
    except (OSError, ValueError):
        raise EvidenceError(f"unreadable archive JSON: {'/'.join(parts)}") from None


def agree(actual, expected, label):
    for key, value in expected.items():
        require(key in actual and one.same(actual[key], value), f"{label}.{key} disagrees")


def check_command(flags, case, run_id, meta):
    require(isinstance(flags, list) and all(isinstance(item, str) for item in flags)
            and flags[:1] == ["capture"], "capture.json has no bench capture command")
    expected = {
        "--role": "TX", "--direction": "A-to-B", "--node-b": "pi4-e106", "--ack": "0",
        "--run-id": run_id, "--rate": case["rate"], "--payload": case["payload"],
        "--mode": case["mode"], "--sleep": case["sleep"], "--factor": case["factor"],
        "--profile": meta["profile"], "--node-a": meta["node"], "--band-hz": meta["band_hz"],
        "--firmware-sha256": meta["firmware_sha256"], "--antenna": meta["antenna"],
        "--separation-cm": meta["separation_cm"],
    }
    if case["mode"] == "xyz":
        require(flags.count("--window-9600") == 1 and "--count" not in flags,
                "bench command does not select the XYZ window")
    else:
        require("--window-9600" not in flags, "bench command unexpectedly selects the XYZ window")
        expected["--count"] = case["count"]
    for flag, value in expected.items():
        require(flags.count(flag) == 1 and flags[flags.index(flag) + 1:flags.index(flag) + 2] == [str(value)],
                f"bench command {flag} disagrees")
    for flag in ("--gateway-rx", "--rx-ready", "--allow-tx"):
        require(flags.count(flag) == 1, f"bench command {flag} missing or repeated")
    require(flags.count("--duty10-benchmark") == int(case.get("duty10_benchmark") is True),
             "bench command duty10 mode disagrees")
    require(flags.count("--lbt10-benchmark") == int(case.get("lbt10_benchmark") is True),
             "bench command LBT mode disagrees")
    approvals = [flags[index + 1:index + 2] for index, flag in enumerate(flags) if flag == "--approve-rate"]
    require(isinstance(meta["approved_rates"], list)
            and approvals == [[str(rate)] for rate in meta["approved_rates"]],
            "bench command approved rates disagree")


def check_case(case, meta):
    rate, payload, count = (case.get(key) for key in ("rate", "payload", "count"))
    factor = case.get("factor")
    duty10 = meta.get("duty10_benchmark") is True
    lbt = meta.get("lbt10_benchmark") is True
    lbt_implementation = one.lbt_archive_implementation(meta.get("firmware_sha256"))
    require((case.get("lbt10_benchmark") is True) == lbt and not (duty10 and lbt)
            and lbt == bool(lbt_implementation), "case LBT mode disagrees")
    require((case.get("duty10_benchmark") is True) == duty10, "case duty10 mode disagrees")
    require(case.get("phase") in ("baseline", "screen", "sleep-comparison", "xyz")
            and one.uint(rate) and rate in one.TX_PROFILES and one.uint(payload)
            and payload in (48, 96, 192) and one.uint(count, 1, 300)
            and case.get("mode") in ("syn", "xyz") and (case["phase"] == "xyz") == (case["mode"] == "xyz")
            and (case["mode"] != "xyz" or payload * count == one.XYZ_BYTES)
            and case.get("sleep") in ("awake", "light")
             and (one.uint(factor, 110, 1000) or ((duty10 or lbt) and one.same(factor, one.DUTY10_FACTOR)))
            and case.get("ack") is False and one.uint(case.get("listen_s"), 1, one.MAX_CAPTURE_SECONDS),
            "invalid planned case")
    if duty10:
        require(one.duty10_pinned(meta.get("firmware_sha256"))
                and meta.get("expected_implementation") == one.DUTY10_IMPLEMENTATION
                and one.duty10_shape(rate, payload, count, case["mode"], case["sleep"], factor)
                and case["phase"] == ("baseline" if factor == 110 else "xyz" if case["mode"] == "xyz" else "screen"),
                "invalid pinned duty10 benchmark firmware or case profile")
    if lbt:
        require(meta.get("expected_implementation") == lbt_implementation
                and one.lbt_shape(rate, payload, count, case["mode"], case["sleep"], factor)
                and (case["phase"], count, case["mode"], factor) in one.LBT_ROWS,
                "invalid pinned LBT benchmark firmware or case profile")
    occupied = rate + 2 * one.TX_PROFILES[rate][0]
    agree(case, {"tx_occupied_bandwidth_estimate_hz": occupied,
                 "outside_nominal_rx_bandwidth": occupied > one.RX_IF_HZ}, "case")


def closed_inputs(root, attempt, case, meta, *, terminal_lbt=False):
    run_id = attempt["run_id"]
    row_dir = archive_path(root, str(run_id), directory=True)
    row = document(row_dir, "capture.json")
    agree(row, {"run_id": run_id, "row": case, "state": attempt["state"], "tx_arm_attempted": True,
                "pi_exit": 0, "pi_closed_metadata": True}, "capture.json")
    require("reason" in attempt, "series attempt is missing closure reason")
    agree(row, {"reason": attempt["reason"]}, "capture.json")
    check_command(row.get("bench_argv"), case, run_id, meta)

    tx_dir = archive_path(row_dir, "tx", str(run_id), directory=True)
    hal_dir = archive_path(row_dir, "pi", directory=True)
    tx = document(tx_dir, "manifest.json")
    agree(tx, {**{key: case[key] for key in CASE_KEYS}, "run_id": run_id,
                "status": "partial" if terminal_lbt else "complete",
               "capture_role": "TX", "topology": one.TX_TOPOLOGY, "direction": "A-to-B", "rx_node": "pi4-e106",
               "tx_node": meta["node"], "profile": meta["profile"], "firmware_sha256": meta["firmware_sha256"],
               "band_hz": meta["band_hz"], "antenna": meta["antenna"], "separation_cm": meta["separation_cm"],
                "approved_rates": meta["approved_rates"], "tx_authorized": True}, "TX manifest")
    if not terminal_lbt:
        agree(tx, {"reasons": []}, "TX manifest")
    require((tx.get("duty10_benchmark") is True) == (case.get("duty10_benchmark") is True),
             "TX manifest duty10 mode disagrees")
    require((tx.get("lbt10_benchmark") is True) == (case.get("lbt10_benchmark") is True),
             "TX manifest LBT mode disagrees")
    archive_path(tx_dir, "tx.jsonl")
    if case.get("lbt10_benchmark") is True:
        archive_path(tx_dir, one.CCA_FILE)
        for key in ("esp_initial_info", "esp_prearm_info"):
            info = one.object_or_empty(row.get(key))
            agree(info, {"event": "info", "node": meta["node"], "version": "fsk-link-1",
                         "state": "stopped", "hz": one.HZ, "power_dbm": one.POWER_DBM,
                         "implementation": one.lbt_archive_implementation(meta["firmware_sha256"])}, key)
            require(all(one.uint(info.get(k)) for k in ("t_us", "next_tx_us", "boot_hold_us"))
                    and info["boot_hold_us"] > 0, f"{key} lacks valid ESP guard evidence")
        fresh = row["esp_prearm_info"]
        require(fresh["t_us"] >= max(fresh["next_tx_us"], fresh["boot_hold_us"])
                and fresh["t_us"] > row["esp_initial_info"]["t_us"]
                and fresh["boot_hold_us"] == row["esp_initial_info"]["boot_hold_us"],
                "pre-arm ESP guard did not open")
    pi = document(hal_dir, "run.json")
    agree(pi, {"run_id": run_id, "bitrate_bps": case["rate"], "state": "complete", "signal": 0,
               "rx_worker_exit": 0, "topology": one.RX_TOPOLOGY, "duration_s": case["listen_s"]}, "Pi run")
    require(one.uint(pi.get("ended_unix_ns"), 1), "Pi run has no closing timestamp")
    for name in ("run.json", "rx.jsonl", "hal.log"):
        archive_path(hal_dir, name)
        require(not (hal_dir / (name + ".partial")).is_symlink()
                and not (hal_dir / (name + ".partial")).exists(), "Pi archive still has a partial copy")
    try:
        with archive_path(hal_dir, "rx.jsonl").open("rb") as stream:
            first = stream.readline()
        require(first == archive_path(row_dir, "pi-ready.jsonl").read_bytes(),
                "Pi copied ready differs from pre-arm ready")
        ready = one.read_json(first)
    except (OSError, ValueError) as exc:
        if isinstance(exc, EvidenceError):
            raise
        raise EvidenceError("Pi ready record unavailable") from None
    agree(ready, {"type": "ready", "bitrate_bps": case["rate"]}, "Pi ready")
    require(one.same(row.get("pi_ready"), ready), "capture.json.pi_ready disagrees")
    recorded_report = document(row_dir, "analysis.json")
    return row, tx_dir, hal_dir, recorded_report


def validated_stats(report, recorded, attempt, evidence, case, meta):
    agree(recorded, {key: report[key] for key in REPORT_KEYS}, "recorded analysis")
    agree(report, {"run_id": attempt["run_id"], "payload_bytes": case["payload"],
                   "intended_count": case["count"], "mode": case["mode"], "sleep": case["sleep"],
                   "factor": case["factor"], "archive_integrity_ok": True, "tx_integrity_ok": True,
                   "hal_integrity_ok": True, "tx_raw_hash_verified": True,
                   "nominal_window_shorter_than_tx_done_span": False,
                   "tx_done_records_validated": case["count"], "ack_enabled": False,
                   "tx_profile_label": meta["profile"], "tx_firmware_sha256": meta["firmware_sha256"],
                   "hal_nominal_listen_us": case["listen_s"] * 1_000_000,
                   "tx_occupied_bandwidth_estimate_hz": case["tx_occupied_bandwidth_estimate_hz"],
                   "outside_nominal_rx_bandwidth": case["outside_nominal_rx_bandwidth"]}, "fresh analysis")
    agree(report["tx_radio_profile"], {"rate": case["rate"]}, "fresh TX radio profile")
    agree(report["hal_radio_profile"], {"bitrate_bps": case["rate"], "bandwidth_hz": one.RX_IF_HZ},
          "fresh HAL radio profile")
    lbt = case.get("lbt10_benchmark") is True
    if case.get("duty10_benchmark") is True or lbt:
        agree(recorded, {key: report[key] for key in (LBT_KEYS if lbt else DUTY10_KEYS)}, "recorded analysis")
        agree(report, {"lbt10_benchmark" if lbt else "duty10_benchmark": True,
                       "tx_implementation": (one.lbt_archive_implementation(meta["firmware_sha256"])
                                             if lbt else one.DUTY10_IMPLEMENTATION),
                       "tx_done_gap_consistent": True if case["count"] > 1 else None}, "fresh analysis")
        agree(attempt, {key: case[key] for key in ("phase", "rate", "factor", "count", "mode")}, "series attempt")
        for label, item in (("series attempt", attempt), ("capture.json", evidence)):
            agree(item, {"verified_useful_bps": report["observed_goodput_sender_wall_bps"]}, label)
            if lbt:
                agree(item, {"lbt_result": report["lbt_result"]}, label)
        if lbt:
            agree(report["lbt_result"], {"status": "reconciled", "outcome": "complete",
                                         "tx_with_clear": case["count"]}, "fresh LBT result")
    sent, matched = report["tx_done_records_validated"], report["rx_unique_payload_matched"]
    require(one.uint(matched, 0, sent), "fresh analysis has invalid matched delivery count")
    stats = dict(unique_tx_done=sent, unique_payload_matches=matched, unobserved=sent - matched,
                 observed_fraction=matched / sent, rf_loss_measured=False)
    state = "closed_all_matched" if matched == sent else "closed_some_matches" if matched else "closed_no_matches"
    require(attempt["state"] == state, "recorded closed state disagrees with fresh analysis")
    require(one.same(report.get("observed_delivery_fraction"), stats["observed_fraction"]),
            "fresh analysis observed fraction disagrees")
    require(one.same(attempt.get("stats"), stats), "series attempt stats disagree with fresh analysis")
    require(one.same(evidence.get("stats"), stats), "capture.json stats disagree with fresh analysis")
    require(case["mode"] != "xyz" or matched != sent or report["xyz_reconstruction_verified"] is True,
            "complete XYZ capture lacks verified reconstruction")
    return stats


def wilson(successes, trials):
    z = 1.959963984540054
    p = successes / trials
    divisor = 1 + z * z / trials
    center = (p + z * z / (2 * trials)) / divisor
    radius = z * math.sqrt((p * (1 - p) + z * z / (4 * trials)) / trials) / divisor
    return max(0, center - radius), min(1, center + radius)


def scalar(value):
    return value if type(value) in (str, int, float, bool) else None


def base_row(index, case, meta):
    row = {
        "case_index": index, "phase": scalar(case.get("phase")), "rate_bps": scalar(case.get("rate")),
        "mode": scalar(case.get("mode")), "sleep": scalar(case.get("sleep")),
        "payload_bytes": scalar(case.get("payload")), "count_expected": scalar(case.get("count")),
        "factor": scalar(case.get("factor")), "profile": scalar(meta.get("profile")),
        "planned_disposition": scalar(case.get("disposition")), "rf_loss_measured": False,
        "rf_observation": "unavailable", "wilson_caveat": STATS_CAVEAT, "crc_caveat": CRC_CAVEAT,
        "rx_if_caveat": IF_CAVEAT,
    }
    if meta.get("lbt10_benchmark") is True:
        row.update(lbt10_benchmark=True, lbt_result=one.lbt_unavailable())
    return row


def attempted_row(row, root, out, case, attempt, meta, duplicates):
    run_id, state = attempt.get("run_id"), attempt.get("state")
    row.update(state="partial", run_id=run_id if one.uint(run_id, 1, 0xffffffff) else None,
               recorded_state=scalar(state))
    reason = attempt.get("reason")
    if isinstance(reason, str):
        # Preserve a machine-readable producer diagnostic but never copy raw
        # exception text, which can include local or remote archive paths.
        match = re.search(r"""firmware error: \{[^\r\n]*?['"]reason['"]:\s*['"]([a-z][a-z0-9_]{0,62})['"]""",
                          reason)
        if match:
            row["recorded_firmware_error"] = match[1]
    try:
        check_case(case, meta)
        require(one.uint(run_id, 1, 0xffffffff) and run_id not in duplicates,
                 "missing, invalid or duplicate run ID")
        if case.get("lbt10_benchmark") is True and state == "partial":
            result = one.object_or_empty(attempt.get("lbt_result"))
            if result.get("status") == "reconciled" and result.get("outcome") in one.LBT_FAILURES:
                evidence, tx_dir, hal_dir, recorded = closed_inputs(root, attempt, case, meta, terminal_lbt=True)
                report = one.analyze(tx_dir, hal_dir)
                require(report["tx_integrity_ok"] is True, "terminal LBT evidence could not be verified")
                agree(report, {"lbt_result": result}, "fresh analysis")
                agree(evidence, {"lbt_result": result}, "capture.json")
                agree(recorded, {"lbt_result": result}, "recorded analysis")
                row.update(lbt_result=result, reason=result["outcome"],
                           recorded_firmware_error=result["outcome"])
                return row
        require(isinstance(state, str) and state in CLOSED, "series attempt did not close as validated")
        evidence, tx_dir, hal_dir, recorded = closed_inputs(root, attempt, case, meta)
        report = one.analyze(tx_dir, hal_dir, output_dir=out / str(run_id), samples=True)
        row["analysis_dir"] = str(run_id)
        stats = validated_stats(report, recorded, attempt, evidence, case, meta)
    except EvidenceError as exc:
        row["reason"] = str(exc)
        return row
    except (OSError, ValueError, KeyError, RuntimeError):
        row["reason"] = "offline analysis could not be verified"
        return row
    sent, matched = stats["unique_tx_done"], stats["unique_payload_matches"]
    low, high = wilson(matched, sent)
    summary = report["hal_summary"]
    row.update(
        state=state, tx_done_validated=sent, unique_payload_matches=matched,
        matched_payload_bytes=matched * case["payload"], unobserved=stats["unobserved"],
        observed_fraction=stats["observed_fraction"], wilson_95_low=low, wilson_95_high=high,
        physical_crc_payload_match_observed=matched > 0, observation_includes_all_deliveries=matched == sent,
        rf_observation=("all_payloads_observed" if matched == sent else
                        "physical_match_with_unobserved_deliveries" if matched else
                        "no_validated_matches_inconclusive"),
        time_window_truncation_possible=report["time_window_truncation_possible"],
        window_evidence=report["window_evidence"], sender_wall_basis=report["sender_wall_basis"],
        sender_acquire_us=report["tx_end_counters"]["acquire_us"],
        hal_crc_ok_matching_records=summary["matched"], hal_crc_rejected=summary["crc_rejected"],
        hal_frame_rejected=summary["frame_rejected"], hal_wrong_radio=summary["wrong_radio"],
        rx_if_bandwidth_hz=report["hal_radio_profile"]["bandwidth_hz"],
        tx_occupied_bandwidth_estimate_hz=report["tx_occupied_bandwidth_estimate_hz"],
        outside_nominal_rx_bandwidth=report["outside_nominal_rx_bandwidth"],
        xyz_source_equals_rx=report["xyz_source_equals_rx"],
        current_ma=report["current_ma"], energy_j=report["energy_j"],
        **{key: report[key] for key in TIMING_KEYS},
        **{key: report.get(key) for key in DUTY10_KEYS},
        **{key: report[key] if case["mode"] == "xyz" else None for key in XYZ_KEYS},
    )
    if case.get("lbt10_benchmark") is True:
        row.update(lbt_result=report["lbt_result"])
    return row


def duty10_result(rows):
    """Best positive, verified finite observations; never a sustainability claim."""
    best = {"closed_all_matched": None, "closed_some_matches": None}
    for row in rows:
        if row.get("factor") != one.DUTY10_FACTOR or row.get("state") not in best:
            continue
        bps = row.get("verified_useful_bps")
        if not one.number(bps) or bps <= 0:
            continue
        state = row["state"]
        if best[state] is None or bps > best[state]["verified_useful_bps"]:
            best[state] = {key: row.get(key) for key in
                           ("run_id", "phase", "rate", "count", "mode", "factor", "verified_useful_bps", "state")}
    return {
        "best_observed": max((row for row in best.values() if row is not None),
                             key=lambda row: row["verified_useful_bps"], default=None),
        "best_all_deliveries_observed": best["closed_all_matched"],
        "best_partial_delivery_observed": best["closed_some_matches"],
        "sustainable_throughput_verified": False,
        "basis": ("Matched payload bits / sender-local start-to-end time. Excludes pre-start acquisition and "
                  "post-final-frame pacing; finite runs do not establish sustainable throughput."),
    }


def summarize(capture, out):
    root = Path(capture).resolve(strict=True)
    out = Path(out)
    destination = out.resolve()
    require(root not in (destination, *destination.parents), "output must be outside the capture directory")
    series = document(root, "series.json")
    cases, attempts, meta = (series.get(key) for key in ("cases", "attempts", "metadata"))
    require(series.get("executed") is True and series.get("state") in ("partial", "complete")
            and isinstance(cases, list) and isinstance(attempts, list) and isinstance(meta, dict),
             "series.json is not an executed series")
    lbt = meta.get("lbt10_benchmark") is True
    if lbt:
        require(meta.get("speed_only") is not True
                and len(cases) == len(one.LBT_ROWS) and all(isinstance(case, dict) for case in cases)
                and all(one.same([case.get(k) for k in ("phase", "count", "mode", "factor")], list(shape))
                        for case, shape in zip(cases, one.LBT_ROWS)), "invalid LBT series plan")
        for case in cases:
            check_case(case, meta)
    counts = Counter(item["run_id"] for item in attempts if isinstance(item, dict)
                     and one.uint(item.get("run_id"), 1, 0xffffffff))
    duplicates = {run_id for run_id, count in counts.items() if count > 1}
    out.mkdir(exist_ok=False)
    rows = []
    next_attempt = 0
    for index, data in enumerate(cases, 1):
        case = one.object_or_empty(data)
        row = base_row(index, case, meta)
        disposition = case.get("disposition")
        if disposition == "planned":
            if next_attempt < len(attempts):
                attempt = one.object_or_empty(attempts[next_attempt])
                attempted_row(row, root, out, case, attempt, meta, duplicates)
                next_attempt += 1
            else:
                row.update(state="not_reached", reason="no attempt recorded for this planned case")
        elif disposition in ("not_approved", "over_worker_limit"):
            row.update(state=disposition, reason="case excluded by series plan")
        else:
            row.update(state="partial", reason="invalid planned disposition")
        rows.append(row)
    for item in attempts[next_attempt:]:
        attempt = one.object_or_empty(item)
        row = base_row(None, {}, meta)
        run_id = attempt.get("run_id")
        row.update(state="partial", run_id=run_id if one.uint(run_id, 1, 0xffffffff) else None,
                   recorded_state=scalar(attempt.get("state")), reason="attempt has no planned case")
        rows.append(row)
    with (out / "summary.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=(*FIELDS, "lbt10_benchmark", "lbt_result") if lbt else FIELDS)
        writer.writeheader()
        writer.writerows((dict(row, lbt_result=json.dumps(row["lbt_result"])) for row in rows) if lbt else rows)
    if meta.get("duty10_benchmark") is True:
        result = duty10_result(
            dict(row, rate=row.get("rate_bps"), count=row.get("count_expected"),
                 verified_useful_bps=row.get("observed_goodput_sender_wall_bps")) for row in rows
        )
        with (out / "duty10-result.json").open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write("\n")
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="new directory outside the source capture")
    args = parser.parse_args(argv)
    try:
        summarize(args.capture, args.out)
    except (OSError, EvidenceError) as exc:
        parser.exit(1, f"summarize_series: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
