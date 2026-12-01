#include "node.h"
#include <math.h>
Features latestFeatures{};
Model model;
SemaphoreHandle_t featureMutex, modelMutex;
static const float bands[][2] = {{1, 10},   {10, 25},   {25, 45},
                                 {45, 100}, {100, 200}, {200, 350}};
static void fft(float *r, float *im, int n) {
  for (int i = 1, j = 0; i < n; i++) {
    int bit = n >> 1;
    for (; j & bit; bit >>= 1)
      j ^= bit;
    j ^= bit;
    if (i < j) {
      std::swap(r[i], r[j]);
      std::swap(im[i], im[j]);
    }
  }
  for (int len = 2; len <= n; len <<= 1) {
    float angle = -2 * PI / len, wr0 = cosf(angle), wi0 = sinf(angle);
    for (int i = 0; i < n; i += len) {
      float wr = 1, wi = 0;
      for (int j = 0; j < len / 2; j++) {
        int a = i + j, b = a + len / 2;
        float vr = r[b] * wr - im[b] * wi, vi = r[b] * wi + im[b] * wr;
        r[b] = r[a] - vr;
        im[b] = im[a] - vi;
        r[a] += vr;
        im[a] += vi;
        float nw = wr * wr0 - wi * wi0;
        wi = wr * wi0 + wi * wr0;
        wr = nw;
      }
    }
  }
}
static void process(void *) {
  const int n = odr == 800 ? 2048 : 256;
  Sample *window = (Sample *)ps_malloc(n * sizeof(Sample));
  if (!window)
    window = (Sample *)malloc(n * sizeof(Sample));
  float *real = (float *)malloc(n * sizeof(float)),
        *imag = (float *)malloc(n * sizeof(float));
  if (!window || !real || !imag) {
    ++readDrops;
    vTaskDelete(nullptr);
    return;
  }
  uint32_t last = 0, previousOverflow = overruns;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(100));
    uint32_t head = latestSeq();
    if (head < n || head - last < odr)
      continue;
    last = head;
    Features f{};
    f.valid = ringRead(head - n, window, n) && overruns == previousOverflow;
    previousOverflow = overruns;
    f.endSeq = head - 1;
    f.ms = window[n - 1].ms;
    f.bands = odr == 800 ? 6 : 3;
    f.count = 3 * (5 + f.bands);
    if (f.valid && window[0].overrun != window[n - 1].overrun)
      f.valid = false;
    if (!f.valid) {
      if (xSemaphoreTake(featureMutex, portMAX_DELAY)) {
        latestFeatures = f;
        xSemaphoreGive(featureMutex);
      }
      continue;
    }
    for (int a = 0; a < 3; a++) {
      double sum = 0;
      for (int i = 0; i < n; i++)
        sum += float((&window[i].x)[a]) * .0039f;
      float mean = sum / n;
      f.mean[a] = mean;
      double sum2 = 0, sum4 = 0, ws = 0, w2 = 0;
      float lo = 1e9f, hi = -1e9f;
      for (int i = 0; i < n; i++) {
        int raw = (&window[i].x)[a];
        if (abs(raw) >= 1020)
          f.valid = false;
        float v = raw * .0039f - mean;
        sum2 += v * v;
        sum4 += v * v * v * v;
        lo = fminf(lo, v);
        hi = fmaxf(hi, v);
        f.peak[a] = fmaxf(f.peak[a], fabsf(v));
        float w = .5f - .5f * cosf(2 * PI * i / (n - 1));
        real[i] = v * w;
        imag[i] = 0;
        ws += w;
        w2 += w * w;
      }
      f.rms[a] = sqrt(sum2 / n);
      f.p2p[a] = hi - lo;
      f.crest[a] = f.rms[a] > .0039f ? f.peak[a] / f.rms[a] : 0;
      f.kurt[a] = f.rms[a] > .0039f ? (sum4 / n) / pow(f.rms[a], 4) - 3 : 0;
      fft(real, imag, n);
      float maxAmp = .015f;
      f.dominant[a] = -1;
      for (int k = 1; k <= n / 2; k++) {
        float hz = float(k) * odr / n,
              p = real[k] * real[k] + imag[k] * imag[k],
              factor = k == n / 2 ? 1 : 2;
        float amp = sqrtf(p) * factor / ws;
        if (amp > maxAmp) {
          maxAmp = amp;
          f.dominant[a] = hz;
        }
        for (int b = 0; b < f.bands; b++)
          if (hz >= bands[b][0] && hz < bands[b][1])
            f.energy[a][b] += p * factor / (n * w2);
      }
      int offset = a * (5 + f.bands);
      f.vector[offset] = f.rms[a];
      f.vector[offset + 1] = f.peak[a];
      f.vector[offset + 2] = f.p2p[a];
      f.vector[offset + 3] = f.crest[a];
      f.vector[offset + 4] = f.kurt[a];
      for (int b = 0; b < f.bands; b++)
        f.vector[offset + 5 + b] = f.energy[a][b];
    }
    xSemaphoreTake(featureMutex, portMAX_DELAY);
    latestFeatures = f;
    xSemaphoreGive(featureMutex);
  }
}
void fillFeatures(JsonObject out, const Features &f) {
  out["algorithm"] = "v1";
  out["odr"] = odr;
  out["n"] = odr == 800 ? 2048 : 256;
  JsonArray axes = out.createNestedArray("axes"),
            v = out.createNestedArray("vector"),
            b = out.createNestedArray("bands");
  for (int i = 0; i < f.count; i++)
    v.add(f.vector[i]);
  for (int i = 0; i < f.bands; i++) {
    auto x = b.createNestedArray();
    x.add(bands[i][0]);
    x.add(bands[i][1]);
  }
  for (int a = 0; a < 3; a++) {
    auto x = axes.createNestedObject();
    x["mean"] = f.mean[a];
    x["rms"] = f.rms[a];
    x["peak"] = f.peak[a];
    x["p2p"] = f.p2p[a];
    x["crest"] = f.crest[a];
    x["kurtosis"] = f.kurt[a];
    if (f.dominant[a] >= 0)
      x["dominant_hz"] = f.dominant[a];
    else
      x["dominant_hz"] = nullptr;
    auto energy = x.createNestedArray("bands");
    for (int j = 0; j < f.bands; j++)
      energy.add(f.energy[a][j]);
  }
}
void processingStart() {
  featureMutex = xSemaphoreCreateMutex();
  modelMutex = xSemaphoreCreateMutex();
  if (sensorOk)
    xTaskCreatePinnedToCore(process, "processing", 6144, nullptr, 2, nullptr,
                            1);
}
