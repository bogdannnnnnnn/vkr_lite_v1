"""Offline, reproducible illustrative vibration mathematics; no hardware access.

CSV acceleration is int16 counts; --counts-per-g is mandatory for physical input.
Quality is preserved verbatim, not interpreted as a guarantee of usable samples.
"""
import argparse
import csv
import json
import sys
from pathlib import Path

import numpy as np

FS = 800.0
N = 2048
FEATURES = ["RMSvector_g", "crest_vector", "band_RMS10_60_g", "band_RMS60_200_g", "peak_g"]
# Explicit engineering numerical floors, not sensor calibration or alarm limits.
FLOORS = np.array([0.001, 0.1, 0.001, 0.001, 0.001])


def spectrum(axes, fs=FS):
    """Periodic Hann: coherent-gain amplitudes and mean-square-per-bin power.

    power_g2 is |FFT|²/(N*sum(window²)), doubled except DC/Nyquist.
    Its sum equals sum((demeaned_signal*window)²)/sum(window²),
    not necessarily the unwindowed finite-record mean square. Not a PSD.
    """
    axes = np.asarray(axes, dtype=float)
    n = len(axes)
    centered = axes - axes.mean(axis=0)
    window = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n)
    fft = np.fft.rfft(centered * window[:, None], axis=0)
    factor = np.full(len(fft), 2.0)
    factor[0] = 1
    if n % 2 == 0:
        factor[-1] = 1
    amplitude = np.abs(fft) * factor[:, None] / window.sum()
    power = abs(fft) ** 2 * factor[:, None] / (n * np.sum(window**2))
    return np.fft.rfftfreq(n, 1 / fs), amplitude, power


def metrics(axes, rpm=None):
    centered = np.asarray(axes) - np.mean(axes, axis=0)
    norm = np.linalg.norm(centered, axis=1)
    rms = np.sqrt(np.mean(norm**2))
    f, _, power = spectrum(axes)
    p = power.sum(axis=1)
    band = lambda lo, hi: float(p[(f >= lo) & (f < hi)].sum())
    features = np.array([rms, norm.max() / rms if rms else 0,
                         np.sqrt(band(10, 60)), np.sqrt(band(60, 200)), norm.max()])
    orders = {"rpm": rpm, "P1_over_P10_200": None, "P2_over_P10_200": None,
              "out_of_band_orders": []}
    if rpm is not None:
        if not np.isfinite(rpm) or rpm <= 0:
            raise ValueError("RPM must be finite and positive")
        denominator = band(10, 200)
        # ±1.5 bins includes the central Hann main lobe for bin-centered tones.
        for order in (1, 2):
            center = order * rpm / 60
            halfwidth = 1.5 * FS / len(axes)
            if center + halfwidth < 10 or center - halfwidth >= 200:
                orders["out_of_band_orders"].append(order)
                continue
            mask = (abs(f - center) <= 1.5 * FS / len(axes)) & (f >= 10) & (f < 200)
            orders[f"P{order}_over_P10_200"] = float(p[mask].sum() / denominator) if denominator else None
    return features, orders


def fit_baseline(training):
    center = np.median(training, axis=0)
    scale = np.maximum(1.4826 * np.median(abs(training - center), axis=0), FLOORS)
    return center, scale


def score(features, center, scale):
    return float(np.maximum((features - center) / scale, 0).max())


def synthetic(seed, amp1=0.03, amp2=0.008):
    rng = np.random.default_rng(seed)
    t = np.arange(N) / FS
    axes = rng.normal(0, 0.004, (N, 3))
    axes[:, 0] += amp1 * np.sin(2*np.pi*25*t + rng.uniform(0, 2*np.pi))
    axes[:, 1] += amp2 * np.sin(2*np.pi*50*t + rng.uniform(0, 2*np.pi))
    return axes


def transfer(f):
    """Strictly theoretical SDOF: m=1 kg, fn=80 Hz, zeta=.05, U=1e-5 kg m."""
    f = np.asarray(f, dtype=float)
    if np.any(f <= 0):
        raise ValueError("Transfer frequencies must be positive")
    omega = 2*np.pi*f
    m, fn, damping, unbalance = 1., 80., .05, 1e-5
    k = m*(2*np.pi*fn)**2
    c = 2*damping*m*2*np.pi*fn
    force = unbalance*omega**2
    displacement = force / np.sqrt((k-m*omega**2)**2+(c*omega)**2)
    return force, displacement, omega**2*displacement


def read_input(path, counts_per_g):
    if not np.isfinite(counts_per_g) or counts_per_g <= 0:
        raise ValueError("counts-per-g must be positive")
    groups = {}
    with open(path, newline="") as stream:
        for row in csv.DictReader(stream):
            key = (row.get("session", ""), row.get("first_sample", ""))
            index = int(row["sample_index"] if row.get("sample_index") else row["index"])
            xyz = [int(row[a]) for a in ("x", "y", "z")]
            if any(v < -32768 or v > 32767 for v in xyz):
                raise ValueError("Input axes must be int16 counts")
            groups.setdefault(key, []).append((index, xyz, row.get("quality", "")))
    result = []
    for key, rows in groups.items():
        rows.sort()
        indices = [r[0] for r in rows]
        if len(rows) != N or indices != list(range(indices[0], indices[0]+N)):
            raise ValueError("Each session/first_sample group must contain 2048 contiguous unique samples")
        result.append((key, np.array([r[1] for r in rows])/counts_per_g,
                       sorted(set(r[2] for r in rows))))
    if not result:
        raise ValueError("Empty input")
    return result


def write_csv(path, header, rows):
    with open(path, "w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


def read_archive(path, counts_per_g):
    """Select first clean contiguous window in capture order, never sort/join gaps."""
    project = Path(__file__).resolve().parents[2] / "project"
    sys.path.insert(0, str(project))
    try:
        from tools.espnow_bench import decode_sensor_frame
    finally:
        sys.path.pop(0)
    if counts_per_g is None or not np.isfinite(counts_per_g) or counts_per_g <= 0:
        raise ValueError("Archive requires explicit positive counts-per-g")
    run = []
    samples = []
    with open(path) as stream:
        for line_number, line in enumerate(stream, 1):
            packet = json.loads(line)
            decoded = decode_sensor_frame(packet["frame_hex"])
            for key, value in decoded.items():
                if key in packet and packet[key] != value:
                    raise ValueError(f"Archive decoded field mismatch at line {line_number}: {key}")
            frame = dict(decoded, sender=packet["sender"], capture_line=line_number)
            valid = bool(frame["flags"] & 1) and not (frame["flags"] & 2) and frame["fifo_overruns"] == 0
            previous = run[-1] if run else None
            contiguous = previous is not None and (
                frame["sender"] == previous["sender"] and frame["session"] == previous["session"]
                and frame["seq"] == previous["seq"] + 1
                and frame["first_sample"] == previous["first_sample"] + 32
                and frame["sent_us"] > previous["sent_us"])
            if not valid or not contiguous:
                run, samples = [], []
            if not valid:
                continue
            run.append(frame)
            samples.extend(frame["samples"])
            if len(samples) == N:
                metadata = {
                    "archive": str(path), "sender": frame["sender"], "session": frame["session"],
                    "first_sample": run[0]["first_sample"], "last_sample": frame["first_sample"]+31,
                    "first_seq": run[0]["seq"], "last_seq": frame["seq"],
                    "capture_lines": [r["capture_line"] for r in run],
                    "flags": [r["flags"] for r in run], "fifo_overruns": [r["fifo_overruns"] for r in run],
                    "first_sent_us": run[0]["sent_us"], "last_sent_us": frame["sent_us"],
                    "capture_frame_timestamp_span_s": (frame["sent_us"]-run[0]["sent_us"])/1e6,
                    "timing_note": "sent_us frame timestamp span, not RTC or exact sample duration"}
                return np.array(samples)/counts_per_g, metadata
    raise ValueError("No clean contiguous 2048-sample archive window")


def generate_measured(out, path, counts_per_g):
    axes, metadata = read_archive(path, counts_per_g)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    centered = axes-axes.mean(axis=0)
    write_csv(out/"bench-wave.csv", ["nominal_time_s", "x_demeaned_g", "y_demeaned_g", "z_demeaned_g"],
              ((i/FS, *centered[i]) for i in range(400)))
    f, amplitude, power = spectrum(axes)
    write_csv(out/"bench-spectrum.csv", ["nominal_frequency_Hz", "x_amplitude_g", "y_amplitude_g",
                                        "z_amplitude_g", "vector_power_per_bin_g2"],
              ((f[i], *amplitude[i], power[i].sum()) for i in range(len(f))))
    features, orders = metrics(axes)
    metadata.update(provenance="REAL ADXL345 DESKTOP assembly, not mounted on motor",
                    counts_per_g=counts_per_g, nominal_rate_Hz=FS,
                    timing="800 Hz nominal, not calibrated; no RTC timing used",
                    features=dict(zip(FEATURES, features)), order_metrics=orders)
    (out/"measured-results.json").write_text(json.dumps(metadata, indent=2, allow_nan=False)+"\n")


def generate(out, input_path=None, counts_per_g=None, rpm=None):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    axes = synthetic(18)
    f, amplitude, power = spectrum(axes)
    write_csv(out/"wave.csv", ["time_s", "x_g", "y_g", "z_g"],
              ((i/FS, *axes[i]) for i in range(400)))
    write_csv(out/"spectrum.csv", ["frequency_Hz", "x_amplitude_g", "y_amplitude_g", "z_amplitude_g",
                                  "vector_power_per_bin_g2"],
              ((f[i], *amplitude[i], power[i].sum()) for i in range(len(f))))
    write_csv(out/"motor-orders.csv", ["rpm", "1X_Hz", "2X_Hz", "3X_Hz", "bladepass4_Hz", "bladepass12_Hz"],
              ((r, *(r/60*k for k in (1, 2, 3, 4, 12))) for r in (750, 1000, 1500, 3000)))
    frequencies = np.arange(1., 201.)
    force, displacement, acceleration = transfer(frequencies)
    write_csv(out/"transfer.csv", ["frequency_Hz", "force_N", "displacement_m", "acceleration_m_s2"],
              zip(frequencies, force, displacement, acceleration))
    training_seeds = list(range(18000, 18032))
    center, scale = fit_baseline(np.array([metrics(synthetic(s))[0] for s in training_seeds]))
    rows = []
    for label, base, a1, a2 in (("normal", 18100, .03, .008),
                               ("changed_1X", 18200, .06, .008),
                               ("changed_2X", 18300, .03, .04)):
        for seed in range(base, base+12):
            features, _ = metrics(synthetic(seed, a1, a2))
            rows.append((label, seed, *features, score(features, center, scale)))
    write_csv(out/"math-score.csv", ["synthetic_label", "seed", *FEATURES, "max_positive_z"], rows)
    tone = np.zeros((N, 3))
    tone[:, 0] = .03*np.sin(2*np.pi*25*np.arange(N)/FS)
    _, a, p = spectrum(tone)
    errors = {"rms_error_g": abs(metrics(tone)[0][0] - .03/np.sqrt(2)),
              "amplitude_error_g": abs(a[64, 0]-.03),
              "power_error_g2": abs(p.sum()-.03**2/2)}
    assert max(errors.values()) < 1e-12
    physical = []
    if input_path:
        for key, samples, quality in read_input(input_path, counts_per_g):
            features, orders = metrics(samples, rpm)
            physical.append({"session": key[0], "first_sample": key[1], "quality": quality,
                             "features": dict(zip(FEATURES, features)), "order_metrics": orders})
    report = {
        "provenance": "SYNTHETIC illustrative data, not measured motor performance",
        "sampling": {"fs_Hz": FS, "samples": N, "duration_s": N/FS, "df_Hz": FS/N},
        "working_band": "10 <= f < 200 Hz; conservative choice, NOT metrologically validated",
        "strategy_A": "Raw full XYZ server reference; demeaned vector RMS and periodic-Hann FFT",
        "spectrum": spectrum.__doc__,
        "strategy_B": {"features": FEATURES, "center": center.tolist(), "scale": scale.tolist(),
                       "floors": FLOORS.tolist(), "floor_units": ["g", "dimensionless", "g", "g", "g"],
                       "training_seeds": training_seeds, "generator_seed": 18,
                       "score": "max(0, max((features-median)/max(1.4826*MAD,floor)))",
                       "threshold": None, "warning": "Toy one-class baseline only; no universal thresholds or real-motor performance claims"},
        "strategy_C": {"method": "Known measured RPM only; power within ±1.5 FFT bins of orders, clipped to working band",
                       "synthetic_example_measured_rpm_assumption": metrics(axes, 1500)[1],
                       "missing_rpm": metrics(axes)[1], "alarm_threshold": None,
                       "warning": "Deterministic candidate metrics, not learned; no RPM inference; finite-band leakage may affect ratios"},
        "transfer": {"model": "theoretical SDOF, NOT fitted to actual motor", "m_kg": 1,
                     "fn_Hz": 80, "damping_ratio": .05, "U_kg_m": 1e-5,
                     "formula": "F=U*w^2; x=F/sqrt((k-m*w^2)^2+(c*w)^2); a=w^2*x; k=m*(2*pi*fn)^2; c=2*zeta*m*2*pi*fn"},
        "numerical_verification": {"absolute_tolerance": 1e-12, "errors": errors, "passed": True},
        "physical_input": physical,
    }
    report["strategy_B"]["heldout_score_by_label"] = {
        label: dict(zip(("min", "median", "max"),
                        map(float, (np.min(values), np.median(values), np.max(values)))))
        for label in sorted({r[0] for r in rows})
        for values in [[r[-1] for r in rows if r[0] == label]]}
    (out/"math-results.json").write_text(json.dumps(report, indent=2, allow_nan=False)+"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--input", help="CSV: session,first_sample,index (or sample_index),x,y,z,quality")
    parser.add_argument("--counts-per-g", type=float)
    parser.add_argument("--archive-jsonl", help="Canonical espnow_receiver.py archive export")
    parser.add_argument("--rpm", type=float, help="Externally measured RPM; never inferred")
    args = parser.parse_args()
    if (args.input or args.archive_jsonl) and args.counts_per_g is None:
        parser.error("Physical input requires --counts-per-g")
    if args.archive_jsonl:
        generate_measured(args.output, args.archive_jsonl, args.counts_per_g)
    else:
        generate(args.output, args.input, args.counts_per_g, args.rpm)
