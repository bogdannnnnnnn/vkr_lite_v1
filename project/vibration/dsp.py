"""Versioned DSP shared by live, replay and simulator; g and Hz throughout."""

import numpy as np

VERSION = "v1"
BANDS = [(1, 10), (10, 25), (25, 45), (45, 100), (100, 200), (200, 350)]
KEYS = ["rms", "peak", "p2p", "crest", "kurtosis"]


def analyze(raw, odr):
    n = 2048 if odr == 800 else 256
    a = np.asarray(raw[-n:], dtype=float) * 0.0039
    if a.shape != (n, 3):
        return None
    means = a.mean(axis=0)
    ac = a - means
    rms = np.sqrt((ac**2).mean(axis=0))
    peak = np.abs(ac).max(axis=0)
    window = np.hanning(n)
    fft = np.fft.rfft(ac * window[:, None], axis=0)
    amplitude = np.abs(fft) * 2 / window.sum()
    amplitude[[0, -1]] /= 2
    power = np.abs(fft) ** 2 / (n * (window**2).sum())
    power[1:-1] *= 2
    freq = np.fft.rfftfreq(n, 1 / odr)
    axes = []
    vector = []
    bands = [(lo, hi) for lo, hi in BANDS if hi <= odr * 0.45]
    for axis in range(3):
        r = float(rms[axis])
        p = float(peak[axis])
        index = int(np.argmax(amplitude[1:, axis])) + 1
        energies = [
            float(power[(freq >= lo) & (freq < hi), axis].sum()) for lo, hi in bands
        ]
        m = {
            "mean": float(means[axis]),
            "rms": r,
            "peak": p,
            "p2p": float(np.ptp(ac[:, axis])),
            "crest": p / r if r > 0.0039 else 0.0,
            "kurtosis": (
                float(np.mean(ac[:, axis] ** 4) / r**4 - 3) if r > 0.0039 else 0.0
            ),
            "dominant_hz": (
                float(freq[index]) if amplitude[index, axis] >= 0.015 else None
            ),
            "bands": energies,
        }
        axes.append(m)
        vector.extend([m[k] for k in KEYS] + energies)
    return {
        "algorithm": VERSION,
        "odr": odr,
        "n": n,
        "axes": axes,
        "vector": vector,
        "bands": bands,
        "amplitude": amplitude.T.tolist(),
        "frequency": freq.tolist(),
        "magnitude": float(np.linalg.norm(a[-1])),
    }


def make_baseline(vectors):
    a = np.asarray(vectors, float)
    median = np.median(a, axis=0)
    stride = a.shape[1] // 3
    floor = np.array(
        ([0.0039, 0.0117, 0.0234, 0.5, 1.0] + [0.00001521] * (stride - 5)) * 3
    )
    scale = np.maximum(np.median(np.abs(a - median), axis=0) * 1.4826, floor)
    return {
        "algorithm": VERSION,
        "center": median.tolist(),
        "scale": scale.tolist(),
        "warning": 6.0,
        "alarm": 10.0,
    }


def classify(vector, baseline):
    if not baseline or len(vector) != len(baseline["center"]):
        return 0.0, []
    z = (np.asarray(vector) - baseline["center"]) / baseline["scale"]
    stride = len(z) // 3
    reasons = []
    levels = max(float(z[i * stride]) for i in range(3))
    shocks = max(float(z[i * stride + j]) for i in range(3) for j in (1, 3, 4))
    spectral = max(
        [abs(float(z[i * stride + j])) for i in range(3) for j in range(5, stride)]
        or [0]
    )
    threshold = baseline["warning"]
    if levels >= threshold:
        reasons.append("Рост уровня вибрации")
    if shocks >= threshold:
        reasons.append("Ударный характер")
    if spectral >= threshold:
        reasons.append("Изменение спектра")
    if len(reasons) > 1:
        reasons.insert(0, "Смешанное отклонение")
    return max(0.0, levels, shocks, spectral), reasons


class Detector:
    def __init__(self):
        self.high = self.critical = self.normal = 0
        self.level = "normal"

    def update(self, score, baseline):
        self.high = self.high + 1 if score >= baseline["warning"] else 0
        self.critical = self.critical + 1 if score >= baseline["alarm"] else 0
        self.normal = self.normal + 1 if score < baseline["warning"] else 0
        if self.critical >= 3:
            self.level = "alarm"
        elif self.high >= 3 and self.level != "alarm":
            self.level = "warning"
        elif self.normal >= 10:
            self.level = "normal"
        return self.level
