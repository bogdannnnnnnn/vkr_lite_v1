<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, watch } from "vue";
import Chart from "./Chart.vue";
import { makeLoRaSeries, uniqueLoRaPoints, validLoRaRms } from "./loraHistory";
type Obj = Record<string, any>;
const pages = [
  ["overview", "Обзор", "◫"],
  ["assets", "Оборудование", "▣"],
  ["measure", "Измерения", "∿"],
  ["events", "Аномалии", "△"],
  ["baselines", "Эталоны и режимы", "◎"],
  ["devices", "Датчики и связь", "⌁"],
  ["history", "История и экспорт", "↗"],
  ["settings", "Настройки", "⚙"],
];
const page = ref("overview"),
  auth = ref(false),
  setup = ref(false),
  password = ref(""),
  setupCode = ref(""),
  error = ref(""),
  success = ref(""),
  busy = ref(false),
  connected = ref(false);
const fleet = ref<Obj>({ devices: [], assets: [], points: [], events: [] }),
  selected = ref(""),
  filter = ref(""),
  healthFilter = ref("all"),
  groupFilter = ref("all");
const detail = ref<Obj>({ raw: [], features: null }),
  events = ref<Obj[]>([]),
  baselineData = ref<Obj>({ baselines: [], training: [] }),
  settings = ref<Obj>({ settings: {}, runtime: {}, links: [], audit: [] }),
  clips = ref<Obj[]>([]),
  history = ref<Obj>({ points: [] }),
  hours = ref(24),
  joinCode = ref(""),
  showMenu = ref(false);
const loraMinutes = ref(60), historySource = ref("lora");
const loraGraphs = ref<Record<string, Obj>>({
  measure: { data: { points: [], available: null }, loading: false, error: "" },
  history: { data: { points: [], available: null }, loading: false, error: "" },
});
const loraRequests: Record<string, Obj> = {
  measure: { generation: 0, key: "", completed: "", owner: "", attempted: 0, loading: false },
  history: { generation: 0, key: "", completed: "", owner: "", attempted: 0, loading: false },
};
const rangeStart = ref(localInput(Date.now() - 86400000)),
  rangeEnd = ref(localInput(Date.now()));
function localInput(ms: number) {
  return new Date(ms - new Date(ms).getTimezoneOffset() * 60000)
    .toISOString()
    .slice(0, 16);
}
const trails = ref<Record<string, { at: number; rms: number | null }[]>>({});
function remember(data: Obj) {
  for (const d of data.devices) {
    // A sparse radio summary must not become a synthetic one-second trace.
    if (isLoRaOnly(d)) continue;
    const points = trails.value[d.id] || (trails.value[d.id] = []);
    const at = Math.floor(data.server_time);
    if (points.at(-1)?.at === at) continue;
    points.push({
      at,
      rms:
        d.online && d.features
          ? Math.max(...d.features.axes.map((a: Obj) => a.rms))
          : null,
    });
    while (points.length && points[0]!.at < at - 60) points.shift();
  }
}
function spark(id: string) {
  const points = trails.value[id] || [],
    max = Math.max(0.0039, ...points.map((p) => p.rms || 0));
  let last = 0;
  return points
    .map((p) => {
      if (p.rms === null) {
        last = 0;
        return "";
      }
      const command = last && p.at - last <= 4 ? "L" : "M";
      last = p.at;
      return `${command}${(p.at - (points.at(-1)?.at || 0) + 60) * 4},${35 - (p.rms / max) * 30}`;
    })
    .join(" ");
}
function assetState(id: string) {
  const ds = fleet.value.devices.filter(
    (d: Obj) => point(d.point_id)?.asset_id === id,
  );
  return (
    ["alarm", "warning", "invalid", "unknown", "summary", "untrained"].find((s) =>
      ds.some((d: Obj) => (!d.online ? s === "unknown" : d.level === s)),
    ) || (ds.length ? "normal" : "unknown")
  );
}
const editor = ref(""),
  form = ref<Obj>({}),
  clipDetail = ref<Obj | null>(null),
  warning = ref(6),
  alarm = ref(10);
let ws: WebSocket | undefined,
  timer: ReturnType<typeof setInterval>,
  retry: ReturnType<typeof setTimeout>;
let alive = true,
  polling = false;
const title = computed(() => pages.find((x) => x[0] === page.value)?.[1]);
const device = computed(() =>
  fleet.value.devices.find((d: Obj) => d.id === selected.value),
);
const summaryMode = computed(() => isLoRaOnly(device.value));
const historyUsesLoRa = computed(() => historySource.value === "lora" && !!device.value?.lora);
function isLoRaOnly(d?: Obj) {
  return d?.channel === "lora";
}
function axisRms(d: Obj | undefined, axis: number) {
  if (isLoRaOnly(d)) return loraRms(d, axis);
  return d?.features?.axes?.[axis]?.rms;
}
function loraRms(d: Obj | undefined, axis: number) {
  const summary = d?.lora?.summary;
  return summary?.sensor_ok && summary?.features_valid
    ? summary.rms_g?.[axis]
    : undefined;
}
function radioFrequency(d?: Obj) {
  const frequency = d?.lora?.radio?.frequency_hz;
  return Number.isFinite(frequency) ? `${fmt(frequency / 1e6, 1)} МГц` : "—";
}
function loraQuality(d?: Obj) {
  const summary = d?.lora?.summary;
  if (!summary?.sensor_ok) return "Ошибка датчика";
  return summary.features_valid ? "Корректное окно RMS" : "Недостоверное окно RMS";
}
const online = computed(
  () => fleet.value.devices.filter((d: Obj) => d.online).length,
);
const loraOnline = computed(
  () => fleet.value.devices.filter((d: Obj) => d.lora?.online).length,
);
const alerts = computed(
  () =>
    fleet.value.devices.filter((d: Obj) =>
      ["warning", "alarm"].includes(d.level),
    ).length,
);
const labels: Obj = {
  normal: "В норме",
  untrained: "Нет эталона",
  unknown: "Нет данных",
  invalid: "Качество данных",
  summary: "RMS-сводка",
  warning: "Предупреждение",
  alarm: "Тревога",
  new: "Новое",
  acknowledged: "Подтверждено",
  false_positive: "Ложное срабатывание",
  serviced: "Обслужено",
  collecting: "Записывается",
  complete: "Полный",
  incomplete: "Неполный",
  deleted: "Удалён по сроку / квоте",
  draft: "На проверке",
  approved: "Утверждён",
  recording: "Запись",
  ready: "Готово",
  cancelled: "Отменено",
};
function label(x: string) {
  return labels[x] || x;
}
function fmt(v: any, n = 3) {
  return Number.isFinite(v) ? v.toFixed(n) : "—";
}
function date(t: number) {
  return new Date(t * 1000).toLocaleString("ru-RU");
}
function name(id: string) {
  return fleet.value.devices.find((d: Obj) => d.id === id)?.name || id;
}
function point(id: string) {
  return fleet.value.points.find((p: Obj) => p.id === id);
}
function assetName(d: Obj) {
  const p = point(d.point_id);
  return (
    fleet.value.assets.find((a: Obj) => a.id === p?.asset_id)?.name ||
    "Оборудование не назначено"
  );
}
const filtered = computed(() =>
  fleet.value.devices.filter(
    (d: Obj) =>
      (d.name + " " + d.id + " " + assetName(d))
        .toLowerCase()
        .includes(filter.value.toLowerCase()) &&
      (healthFilter.value === "all" ||
        (healthFilter.value === "offline"
          ? !d.online
          : d.level === healthFilter.value)) &&
      (groupFilter.value === "all" ||
        point(d.point_id)?.asset_id === groupFilter.value),
  ),
);
const rawSeries = computed(() =>
  ["X", "Y", "Z"].map((name, i) => ({
    name,
    data: (detail.value.raw || []).map((r: number[]) => [
      (r[0] - (detail.value.raw.at(-1)?.[0] || 0)) / (detail.value.odr || 800),
      r[i + 1] * 0.0039,
    ]),
  })),
);
const fftSeries = computed(() =>
  ["X", "Y", "Z"].map((name, i) => ({
    name,
    data: (detail.value.features?.frequency || []).map(
      (f: number, j: number) => [f, detail.value.features.amplitude[i][j]],
    ),
  })),
);
const historySeries = computed(() =>
  ["X", "Y", "Z"].map((name, i) => ({
    name,
    data: (history.value.points || []).flatMap(
      (p: Obj, j: number, rows: Obj[]) =>
        j && p.time - rows[j - 1].time > history.value.step_seconds * 2
          ? [
              [p.time * 1000 - 1, null],
              [p.time * 1000, p.rms[i]],
            ]
          : [[p.time * 1000, p.rms[i]]],
    ),
  })),
);
const liveLoRaSeries = computed(() => makeLoRaSeries(loraGraphs.value.measure.data.points || []));
const archiveLoRaSeries = computed(() => makeLoRaSeries(loraGraphs.value.history.data.points || []));
function validLoRaCount(kind: string) {
  return (loraGraphs.value[kind].data.points || []).filter(validLoRaRms).length;
}
function loraRangeKey(kind: string) {
  return kind === "measure" ? String(loraMinutes.value) :
    `${hours.value}|${rangeStart.value}|${rangeEnd.value}`;
}
function loraPacketKey() {
  return `${device.value?.lora?.session || ""}:${device.value?.lora?.seq ?? ""}`;
}
async function loadLoRaHistory(kind: string) {
  const id = selected.value;
  if (!id || !device.value?.lora) return;
  const range = loraRangeKey(kind), packet = loraPacketKey();
  const owner = `${id}|${range}`, key = `${owner}|${packet}`;
  const request = loraRequests[kind], graph = loraGraphs.value[kind];
  const now = Date.now();
  if (request.owner !== owner) {
    graph.data = { points: [], available: null }; graph.error = "";
    request.completed = ""; request.owner = owner;
  }
  if (request.loading && request.key === key) return;
  if (request.key === key && now - request.attempted <
      (request.completed === key ? 60000 : 10000)) return;
  const generation = ++request.generation;
  request.key = key; request.attempted = now; request.loading = true;
  graph.loading = true; graph.error = "";
  const end = Math.max(fleet.value.server_time || Date.now() / 1000,
    device.value?.lora?.received_at || 0);
  const query = kind === "measure" ?
    `start=${end - loraMinutes.value * 60}&end=${end}` : hours.value ?
      `start=${end - hours.value * 3600}&end=${end}` : exportQuery.value;
  const current = () => request.generation === generation && selected.value === id &&
    loraRangeKey(kind) === range && loraPacketKey() === packet;
  try {
    const data = await api(`/devices/${encodeURIComponent(id)}/lora-history?${query}`);
    if (!current()) return;
    graph.data = { ...data, points: uniqueLoRaPoints(Array.isArray(data.points) ? data.points : []) };
    if (data.available) request.completed = key;
    else graph.error = "Архив LoRa временно недоступен. Повторная попытка выполняется автоматически.";
  } catch {
    if (current()) graph.error = "Не удалось загрузить сводки LoRa. Повторная попытка выполняется автоматически.";
  } finally {
    if (request.generation === generation) { request.loading = false; graph.loading = false; }
  }
}
const clipSeries = computed(() =>
  ["X", "Y", "Z"].map((name, i) => ({
    name,
    data: (clipDetail.value?.points || []).map((r: any) => [
      r[0],
      r[1][i] * 0.0039,
    ]),
  })),
);
const exportQuery = computed(() => {
  const end = hours.value
    ? fleet.value.server_time || Date.now() / 1000
    : new Date(rangeEnd.value).getTime() / 1000;
  const start = hours.value
    ? end - hours.value * 3600
    : new Date(rangeStart.value).getTime() / 1000;
  return `start=${start}&end=${end}`;
});
async function api(path: string, body?: any, method?: string) {
  const r = await fetch("/api" + path, {
    method: method || (body === undefined ? "GET" : "POST"),
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!r.ok) {
    let e: any;
    try {
      e = await r.json();
    } catch {
      e = { detail: r.statusText };
    }
    if (r.status === 401) auth.value = false;
    throw Error(
      typeof e.detail === "string" ? e.detail : JSON.stringify(e.detail),
    );
  }
  return r.json();
}
async function action(fn: () => Promise<any>) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  success.value = "";
  try {
    await fn();
    success.value = "Сохранено";
    await refresh();
  } catch (e: any) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}
async function login() {
  await action(async () => {
    await api(setup.value ? "/auth/setup" : "/auth/login", {
      password: password.value,
      setup_code: setupCode.value,
    });
    auth.value = true;
    password.value = "";
    connect();
  });
}
async function refresh() {
  if (!auth.value || polling) return;
  polling = true;
  try {
    fleet.value = await api("/fleet");
    remember(fleet.value);
    connected.value = true;
    if (!selected.value && fleet.value.devices.length)
      selected.value = (fleet.value.devices.find((d: Obj) => d.online) || fleet.value.devices[0]).id;
    await loadPage();
  } catch (e: any) {
    connected.value = false;
    error.value = e.message;
  } finally {
    polling = false;
  }
}
async function loadPage() {
  if (!auth.value) return;
  if (page.value === "measure" && selected.value) {
    void loadLoRaHistory("measure");
    const id = selected.value;
    const signal = await api(`/devices/${id}/signal`);
    if (selected.value === id) detail.value = signal;
  }
  if (page.value === "events") events.value = await api("/events");
  if (page.value === "baselines") baselineData.value = await api("/baselines");
  if (page.value === "history") {
    if (historyUsesLoRa.value) void loadLoRaHistory("history");
    else if (selected.value) {
      const id = selected.value, range = loraRangeKey("history"), source = historySource.value;
      const data = await api(`/history/${id}?${exportQuery.value}`);
      if (selected.value === id && loraRangeKey("history") === range &&
          historySource.value === source && !historyUsesLoRa.value) history.value = data;
    }
    clips.value = await api("/clips");
  }
  if (page.value === "settings" || page.value === "devices")
    settings.value = await api("/settings");
}
function connect() {
  ws?.close();
  ws = new WebSocket(
    `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/live`,
  );
  ws.onmessage = (e) => {
    fleet.value = JSON.parse(e.data);
    remember(fleet.value);
    connected.value = true;
  };
  ws.onclose = () => {
    if (alive && auth.value) retry = setTimeout(connect, 3000);
  };
}
function edit(kind: string, value: Obj = {}) {
  editor.value = kind;
  form.value = { ...value };
}
async function save() {
  await action(async () => {
    if (editor.value === "asset") await api("/assets", form.value);
    if (editor.value === "point") await api("/points", form.value);
    if (editor.value === "device")
      await api(
        `/devices/${form.value.id}`,
        {
          name: form.value.name,
          point_id: form.value.point_id || null,
          enabled: form.value.enabled,
        },
        "PATCH",
      );
    if (editor.value === "event")
      await api(
        `/events/${form.value.id}`,
        { state: form.value.state, comment: form.value.comment },
        "PATCH",
      );
    editor.value = "";
  });
}
async function approve(id: string) {
  await action(() =>
    api(`/baselines/${id}/approve`, {
      warning: warning.value,
      alarm: alarm.value,
    }),
  );
}
watch(selected, () => {
  detail.value = { raw: [], features: null, live: false };
  history.value = { points: [] };
});
watch([page, selected, hours, rangeStart, rangeEnd, loraMinutes, historySource], () => {
  showMenu.value = false;
  loadPage().catch((e) => (error.value = e.message));
});
watch([() => device.value?.lora?.session, () => device.value?.lora?.seq], () => {
  if (!auth.value) return;
  if (page.value === "measure") void loadLoRaHistory("measure");
  if (page.value === "history" && historyUsesLoRa.value) void loadLoRaHistory("history");
});
onMounted(async () => {
  try {
    const a = await api("/auth");
    auth.value = a.authenticated;
    setup.value = a.setup_required;
    if (auth.value) {
      await refresh();
      connect();
    }
  } catch (e: any) {
    error.value = e.message;
  }
  timer = setInterval(refresh, 2000);
});
onBeforeUnmount(() => {
  alive = false;
  clearInterval(timer);
  clearTimeout(retry);
  ws?.close();
});
</script>
<template>
  <div v-if="!auth" class="login-wrap">
    <div class="login-art">
      <div class="wordmark">∿ VIBRATION LAB</div>
      <h1>Слышать изменения.<br />Видеть состояние.</h1>
      <p>Мониторинг оборудования • локальный сбор данных</p>
      <div class="wave">∿ ∿ ∿ ∿ ∿</div>
      <small>ESP32-S3 → Raspberry Pi 4</small>
    </div>
    <form class="login" @submit.prevent="login">
      <span class="eyebrow">ВАШ ЦЕНТР МОНИТОРИНГА</span>
      <h2>{{ setup ? "Настроить владельца" : "Вход в систему" }}</h2>
      <p>
        {{
          setup
            ? "Код настройки находится в отчёте установки на Pi. Задайте отдельный пароль сайта."
            : "Данные оборудования хранятся на вашей Raspberry Pi."
        }}
      </p>
      <label v-if="setup"
        >Код первоначальной настройки<input
          v-model="setupCode"
          required
          autocomplete="off" /></label
      ><label
        >Пароль<input
          v-model="password"
          type="password"
          :minlength="setup ? 10 : 1"
          required
          :autocomplete="setup ? 'new-password' : 'current-password'"
      /></label>
      <div v-if="error" class="notice error">{{ error }}</div>
      <button class="primary" :disabled="busy">
        {{ setup ? "Создать владельца" : "Открыть мониторинг" }} →</button
      ><small>Через Ethernet: 192.168.1.20 · Через Wi-Fi Pi: 10.42.0.1</small>
    </form>
  </div>
  <div v-else class="shell">
    <aside :class="{ visible: showMenu }">
      <a class="wordmark" @click="page = 'overview'"
        >∿ <span>VIBRATION<small>LAB / МОНИТОРИНГ</small></span></a
      >
      <div class="workspace">
        <i></i> Локальная станция<small>Raspberry Pi 4 · до 10 датчиков</small>
      </div>
      <nav>
        <button
          v-for="[id, text, icon] in pages"
          :key="id"
          :class="{ active: page === id }"
          @click="page = id"
        >
          <span>{{ icon }}</span
          >{{ text }}<b v-if="id === 'events' && alerts">{{ alerts }}</b>
        </button>
      </nav>
      <div class="side-bottom">
        <span :class="['dot', connected ? 'green' : 'red']"></span
        >{{ connected ? "Сервер доступен" : "Нет связи с Pi"
        }}<small>Данные остаются в вашей сети</small
        ><button
          @click="
            action(async () => {
              await api('/auth/logout', {});
              auth = false;
              ws?.close();
            })
          "
        >
          Выйти ↗
        </button>
      </div>
    </aside>
    <div class="content">
      <header>
        <button class="mobile-menu" @click="showMenu = !showMenu">☰</button
        ><span
          >РАБОЧЕЕ ПРОСТРАНСТВО <span class="slash">/</span> {{ title }}</span
        >
        <div>
          <span class="dot" :class="connected ? 'green' : 'red'"></span
          >{{ connected ? "В реальном времени" : "Подключение…" }}
        </div>
      </header>
      <main>
        <div class="page-head">
          <div>
            <span class="eyebrow">СОСТОЯНИЕ · СВЯЗЬ · ИСТОРИЯ</span>
            <h1>{{ title }}</h1>
            <p>
              {{
                page === "overview"
                  ? "Всё оборудование — в одном поле зрения."
                  : page === "devices"
                    ? "Каждая точка измерения имеет собственную историю."
                    : page === "baselines"
                      ? "Норма задаётся для конкретного крепления, профиля и режима."
                      : "Непрерывные измерения. Объяснимые изменения."
              }}
            </p>
          </div>
          <span class="date">{{
            date(fleet.server_time || Date.now() / 1000)
          }}</span>
        </div>
        <div v-if="fleet.demo" class="notice warning">
          ДЕМОНСТРАЦИЯ · Синтетические сигналы, не показания оборудования.
        </div>
        <div v-if="!connected" class="notice error">
          Нет связи с Pi. Проверьте питание и Ethernet. Повторное подключение
          выполняется автоматически.
        </div>
        <div
          v-if="
            Math.abs(
              (fleet.server_time || Date.now() / 1000) - Date.now() / 1000,
            ) > 120
          "
          class="notice warning"
        >
          Часы Pi отличаются от часов браузера. Проверьте даты истории.
        </div>
        <div v-if="error" class="notice error" role="alert">
          {{ error }}<button @click="error = ''">×</button>
        </div>
        <div v-if="success" class="notice" role="status">
          {{ success }}<button @click="success = ''">×</button>
        </div>
        <template v-if="page === 'overview'"
          ><div class="kpis">
            <article>
              <span>ОБОРУДОВАНИЕ</span><strong>{{ fleet.assets.length }}</strong
              ><small>машин под наблюдением</small>
            </article>
            <article>
              <span>ДАТЧИКИ В СЕТИ</span
              ><strong
                >{{ online }}<em>/ {{ fleet.devices.length }}</em></strong
              ><small>Wi-Fi / Bluetooth LE / LoRa</small>
            </article>
            <article :class="{ alert: alerts }">
              <span>ТРЕБУЮТ ВНИМАНИЯ</span><strong>{{ alerts }}</strong
              ><small>отклонения от эталона</small>
            </article>
            <article>
              <span>СВОБОДНО НА PI</span
              ><strong
                >{{ fmt(fleet.disk_free_bytes / 1024 ** 3, 1)
                }}<em> ГБ</em></strong
              ><small>архив с ограничением объёма</small>
            </article>
          </div>
          <div class="section-title">
            <h2>Точки наблюдения</h2>
            <button @click="page = 'devices'">Управление датчиками ↗</button>
          </div>
          <div class="filters">
            <input
              v-model="filter"
              placeholder="Найти датчик или оборудование"
            /><select v-model="healthFilter">
              <option value="all">Все состояния</option>
              <option value="normal">В норме</option>
              <option value="warning">Предупреждение</option>
              <option value="alarm">Тревога</option>
              <option value="offline">Не в сети</option>
              <option value="untrained">Нет эталона</option>
              <option value="summary">RMS-сводка LoRa</option></select
            ><select v-model="groupFilter">
              <option value="all">Всё оборудование</option>
              <option v-for="a in fleet.assets" :value="a.id">
                {{ a.name }}
              </option>
            </select>
          </div>
          <div class="device-grid">
            <article
              v-for="d in filtered"
              :key="d.id"
              class="device-card"
              @click="
                selected = d.id;
                page = 'measure';
              "
            >
              <div class="card-top">
                <span class="machine-icon">▣</span
                ><span class="badge" :class="d.level">{{
                  label(d.level)
                }}</span>
              </div>
              <h3>{{ assetName(d) }}</h3>
              <p>
                {{ d.name }} ·
                {{ point(d.point_id)?.name || "Точка не назначена" }}
              </p>
              <div class="axis-mini">
                <div v-for="(axis, i) in ['X', 'Y', 'Z']">
                  <small>RMS {{ axis }}</small
                  ><strong>{{
                    d.online ? fmt(axisRms(d, i)) : "—"
                  }}</strong
                  ><span>g</span>
                </div>
              </div>
              <svg
                v-if="!isLoRaOnly(d)"
                class="sparkline"
                viewBox="0 0 240 40"
                role="img"
                aria-label="Максимальный RMS XYZ за последнюю минуту в этой вкладке"
              >
                <path
                  :d="spark(d.id)"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.5"
                />
              </svg>
              <p v-else class="lora-card-note">
                {{ radioFrequency(d) }} · SF{{ d.lora?.radio?.sf ?? "—" }}
                · SNR {{ fmt(d.lora?.radio?.snr_db, 1) }} dB<br />
                Пакет №{{ d.lora?.seq ?? "—" }} · {{ fmt(d.lora?.age, 0) }} с назад
              </p>
              <p v-if="d.lora && !isLoRaOnly(d)" class="lora-card-note">
                LoRa · {{ radioFrequency(d) }} · SF{{ d.lora.radio?.sf ?? "—" }}<br />
                Пакет №{{ d.lora.seq }} · {{ fmt(d.lora.age, 0) }} с назад
              </p>
              <div class="card-foot">
                <span
                  ><i class="dot" :class="d.online ? 'green' : 'red'"></i
                  >{{ d.online ? (isLoRaOnly(d) ? "LoRa" : d.channel.toUpperCase()) : "Нет связи" }}</span
                ><span>{{ isLoRaOnly(d) ? d.lora?.summary?.odr : d.profile.split("-")[0] }} Гц ↗</span>
              </div>
            </article>
          </div>
          <div v-if="!filtered.length" class="empty">
            <span>⌁</span>
            <h3>Начните с оборудования и датчика</h3>
            <p>
              Добавьте станок, создайте точку измерения и назначьте ей датчик.
            </p>
            <button class="primary" @click="page = 'assets'">
              Добавить оборудование
            </button>
          </div>
          <section class="panel">
            <div class="section-title">
              <h2>Последние события</h2>
              <button @click="page = 'events'">Весь журнал ↗</button>
            </div>
            <div v-if="!fleet.events.length" class="quiet-empty">
              Пока нет событий. Наличие эталона проверяется отдельно для каждой
              точки.
            </div>
            <div v-for="e in fleet.events.slice(0, 5)" class="event-row">
              <span class="badge" :class="e.level">{{ label(e.level) }}</span
              ><b>{{ name(e.device) }}</b
              ><span>{{ e.reasons.join(" · ") }}</span
              ><small>{{ date(e.created) }}</small>
            </div>
          </section></template
        >
        <template v-if="page === 'assets'"
          ><div class="section-title">
            <h2>Реестр оборудования</h2>
            <button
              class="primary"
              @click="
                edit('asset', {
                  name: '',
                  type: 'Двигатель',
                  location: '',
                  description: '',
                  mode: 'default',
                })
              "
            >
              + Оборудование
            </button>
          </div>
          <section class="panel" v-for="a in fleet.assets">
            <div class="section-title">
              <div>
                <h2>
                  {{ a.name }}
                  <span class="badge" :class="assetState(a.id)">{{
                    label(assetState(a.id))
                  }}</span>
                </h2>
                <p>
                  {{ a.type }} · {{ a.location || "Расположение не задано" }} ·
                  Режим: {{ a.mode }}
                </p>
              </div>
              <button @click="edit('asset', a)">Изменить</button>
            </div>
            <p>{{ a.description }}</p>
            <div
              class="point-row"
              v-for="p in fleet.points.filter((p: Obj) => p.asset_id === a.id)"
            >
              <b>{{ p.name }}</b
              ><span>Крепление: версия {{ p.mount_revision }}</span
              ><span>{{
                fleet.devices
                  .filter((d: Obj) => d.point_id === p.id)
                  .map((d: Obj) => d.name)
                  .join(", ") || "Нет датчика"
              }}</span
              ><button
                @click="
                  action(() =>
                    api('/points', {
                      id: p.id,
                      asset_id: a.id,
                      remounted: true,
                    }),
                  )
                "
              >
                Крепление изменилось
              </button>
            </div>
            <button @click="edit('point', { asset_id: a.id, name: '' })">
              + Точка измерения
            </button>
          </section>
          <div v-if="!fleet.assets.length" class="empty">
            <h3>Реестр пока пуст</h3>
            <p>
              Название и место крепления помогут связать каждое событие с
              реальным оборудованием.
            </p>
          </div></template
        >
        <template v-if="page === 'measure'"
          ><div class="filters">
            <select v-model="selected">
              <option v-for="d in fleet.devices" :value="d.id">
                {{ d.name }} · {{ assetName(d) }}
              </option></select
            ><span class="badge" :class="device?.level">{{
              label(device?.level || "unknown")
            }}</span
            ><button
              :disabled="busy || !detail.live || summaryMode"
              :title="summaryMode ? 'Для записи фрагмента требуется полный сигнал по Wi-Fi' : ''"
              @click="action(() => api(`/devices/${selected}/capture`, {}))"
            >
              ● Записать фрагмент 10 + 20 с
            </button>
          </div>
          <div v-if="device?.online && device?.channel === 'ble'" class="notice warning">
            Резерв BLE: метрики и тревоги доступны. Подробный сигнал будет
            дослан после возврата Wi-Fi.
          </div>
          <div v-if="summaryMode" class="notice">
            LoRa передаёт RMS по трём осям отдельными пакетами. Частота
            {{ device?.lora?.summary?.odr ?? "—" }} Гц относится к измерениям
            акселерометра; новая сводка поступает примерно раз в минуту.
          </div>
          <div v-if="device && !device.online" class="notice warning">
            Датчик недоступен. В таблицах показаны последние полученные данные;
            текущее состояние оборудования неизвестно.
          </div>
          <div v-if="device?.quality?.length" class="notice warning">
            Качество данных: {{ device.quality.join(", ") }}
          </div>
          <div class="kpis axes">
            <article v-for="(axis, i) in ['X', 'Y', 'Z']">
              <span>RMS AC · {{ axis }}</span
              ><strong
                >{{ (device?.online || summaryMode) ? fmt(axisRms(device, i)) : "—"
                }}<em> g</em></strong
              ><small v-if="summaryMode">Последняя сводка · шаг 0,001 g</small>
              <small v-else>Пик {{ fmt(device?.features?.axes[i]?.peak) }} g</small>
            </article>
            <article v-if="summaryMode">
              <span>ПАКЕТ LORA</span>
              <strong>№{{ device?.lora?.seq ?? "—" }}</strong>
              <small>{{ radioFrequency(device) }} · SF{{ device?.lora?.radio?.sf ?? "—" }}</small>
            </article>
            <article v-else>
              <span>ОЦЕНКА ОТКЛОНЕНИЯ</span
              ><strong>{{
                device?.online && ['normal', 'warning', 'alarm'].includes(device.level)
                  ? fmt(device.score, 1)
                  : "—"
              }}</strong
              ><small>{{
                device?.reasons.join(" · ") || label(device?.level || "unknown")
              }}</small>
            </article>
          </div>
          <section v-if="device?.lora" class="panel lora-panel">
            <div class="section-title lora-chart-heading">
              <div>
                <h2>RMS XYZ по LoRa</h2>
                <p>Точки — реальные пакеты. Время — первый приём на Pi.</p>
              </div>
              <label class="lora-range">Период
                <select v-model.number="loraMinutes">
                  <option :value="15">15 минут</option>
                  <option :value="60">1 час</option>
                  <option :value="360">6 часов</option>
                  <option :value="1440">24 часа</option>
                </select>
              </label>
            </div>
            <div class="lora-graph-status" aria-live="polite">
              <span>Пакетов на графике: <b>{{ loraGraphs.measure.data.points.length }}</b></span>
              <span>Последний №<b>{{ loraGraphs.measure.data.points.at(-1)?.seq ?? "—" }}</b></span>
              <span v-if="loraGraphs.measure.loading">Обновление…</span>
            </div>
            <Chart v-if="loraGraphs.measure.data.points.length" :series="liveLoRaSeries" time points />
            <p v-if="loraGraphs.measure.error" class="notice warning">{{ loraGraphs.measure.error }}</p>
            <p v-if="!loraGraphs.measure.loading && !loraGraphs.measure.error && !loraGraphs.measure.data.points.length" class="quiet-empty">
              За выбранный период сводок LoRa пока нет. Новые пакеты появятся автоматически.
            </p>
            <p v-if="loraGraphs.measure.data.points.length && !validLoRaCount('measure')" class="notice warning">
              Полученные пакеты содержат недостоверные окна RMS; числовые значения не показаны.
            </p>
            <p v-if="loraGraphs.measure.data.truncated" class="notice warning">
              Показаны последние {{ loraGraphs.measure.data.points.length }} из {{ loraGraphs.measure.data.total_points }} пакетов. Уменьшите период для просмотра всех точек.
            </p>
            <p class="lora-explanation">
              X, Y, Z — RMS ускорения в g за окно около 2,56 с. Новая точка
              поступает примерно раз в минуту. Пропуски, недостоверные окна и
              перезапуски датчика отмечены разрывами линии.
            </p>
          </section>
          <section v-if="device?.lora" class="panel lora-panel">
            <div class="section-title">
              <div>
                <h2>Последняя RMS-сводка LoRa</h2>
                <p>Принята {{ device?.lora?.received_at ? date(device.lora.received_at) : "—" }}</p>
              </div>
              <span class="badge" :class="device?.lora?.online ? 'summary' : 'unknown'">
                {{ device?.lora?.online ? 'Связь LoRa' : 'Ожидание нового пакета' }}
              </span>
            </div>
            <div class="diagnostics">
              <div v-for="(axis, i) in ['X', 'Y', 'Z']"><small>RMS LoRa · {{ axis }}</small><b>{{ fmt(loraRms(device, i)) }} g</b></div>
              <div><small>Возраст сводки</small><b>{{ fmt(device?.lora?.age, 1) }} с</b></div>
              <div><small>Частота</small><b>{{ radioFrequency(device) }}</b></div>
              <div><small>Радиорежим</small><b>SF{{ device?.lora?.radio?.sf ?? "—" }} · BW125</b></div>
              <div><small>SNR</small><b>{{ fmt(device?.lora?.radio?.snr_db, 1) }} dB</b></div>
              <div><small>Качество</small><b>{{ loraQuality(device) }}</b></div>
              <div><small>FIFO</small><b>{{ device?.lora?.summary?.overrun_events ?? "—" }}</b></div>
              <div><small>Пакет</small><b>№{{ device?.lora?.seq ?? "—" }}</b></div>
              <div><small>Акселерометр</small><b>{{ device?.lora?.summary?.odr ?? "—" }} Гц · ±4 g</b></div>
            </div>
            <p class="lora-explanation">
              По LoRa доступны RMS XYZ и статус датчика. Полный сигнал, спектр
              и запись фрагмента доступны по Wi-Fi; расширенные признаки и
              обучение эталона — по Wi-Fi или BLE.
            </p>
          </section>
          <section v-if="!summaryMode" class="panel">
            <div class="section-title">
              <h2>Ускорение · последние 10 секунд</h2>
              <span>{{ detail.odr || "—" }} Гц · g</span>
            </div>
            <Chart :series="rawSeries" />
            <p v-if="!detail.live" class="quiet-empty">
              Нет текущего полного сигнала по Wi-Fi
            </p>
          </section>
          <div v-if="!summaryMode" class="two-col">
            <section class="panel">
              <h2>Спектр вибрации</h2>
              <p>Окно Ханна · 2,56 с · пиковая амплитуда</p>
              <Chart :series="fftSeries" />
            </section>
            <section class="panel">
              <h2>Характеристики сигнала</h2>
              <div class="table-scroll">
                <table>
                  <thead>
                    <tr>
                      <th>Ось</th>
                      <th>Среднее, g</th>
                      <th>Размах, g</th>
                      <th>Crest</th>
                      <th>Эксцесс</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="(a, i) in device?.features?.axes">
                      <td>{{ "XYZ"[Number(i)] }}</td>
                      <td>{{ fmt(a.mean) }}</td>
                      <td>{{ fmt(a.p2p) }}</td>
                      <td>{{ fmt(a.crest, 2) }}</td>
                      <td>{{ fmt(a.kurtosis, 2) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <h3>Сравнение с эталоном</h3>
              <p v-if="!detail.baseline">
                Для этого профиля и режима нет утверждённого эталона.
              </p>
              <table v-else>
                <thead>
                  <tr>
                    <th>Ось</th>
                    <th>RMS эталона, g</th>
                    <th>Сейчас, g</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(a, i) in ['X', 'Y', 'Z']">
                    <td>{{ a }}</td>
                    <td>
                      {{
                        fmt(
                          detail.baseline.center[
                            i * (detail.baseline.center.length / 3)
                          ],
                        )
                      }}
                    </td>
                    <td>{{ fmt(device?.features?.axes[i]?.rms) }}</td>
                  </tr>
                </tbody>
              </table>
            </section>
          </div>
          <section class="panel" v-if="!summaryMode && device?.features?.bands">
            <h2>Энергия частотных полос · g²</h2>
            <table>
              <thead>
                <tr>
                  <th>Полоса</th>
                  <th>X</th>
                  <th>Y</th>
                  <th>Z</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(b, j) in device.features.bands">
                  <td>{{ b[0] }}–{{ b[1] }} Гц</td>
                  <td v-for="i in [0, 1, 2]">
                    {{ fmt(device.features.axes[i].bands[j], 6) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </section></template
        >
        <template v-if="page === 'events'"
          ><div class="section-title">
            <h2>Журнал отклонений</h2>
            <a class="button" href="/api/export/events">Экспорт CSV ↗</a>
          </div>
          <section v-for="e in events" class="panel">
            <div class="section-title">
              <div>
                <span class="badge" :class="e.level">{{ label(e.level) }}</span>
                <h2>{{ name(e.device) }}</h2>
                <p>
                  {{ date(e.created) }} · Оценка {{ fmt(e.score, 1) }} ·
                  {{ label(e.state) }}
                </p>
              </div>
              <button @click="edit('event', e)">Разобрать событие</button>
            </div>
            <h3>{{ e.reasons.join(" · ") }}</h3>
            <p>{{ e.comment || "Комментарий пока не добавлен" }}</p>
            <div class="filters">
              <span>Сигнал: {{ label(e.clip_state) }}</span
              ><button
                @click="
                  action(async () => {
                    clipDetail = await api(`/clips/${e.clip}`);
                  })
                "
              >
                Посмотреть фрагмент</button
              ><a :href="`/api/export/clip/${e.clip}`">CSV сигнала ↗</a>
            </div>
          </section>
          <div v-if="!events.length" class="empty">
            <span>◎</span>
            <h3>Событий пока нет</h3>
            <p>
              После утверждения эталона здесь будут появляться объяснения
              обнаруженных изменений.
            </p>
          </div></template
        >
        <template v-if="page === 'baselines'"
          ><section class="panel">
            <h2>Записать нормальную работу</h2>
            <p>
              Выберите вручную режим оборудования и убедитесь, что оно исправно.
              Требуется не менее 10 минут и 600 корректных окон. Смена крепления
              делает старый эталон неприменимым.
            </p>
            <div class="filters">
              <select v-model="selected">
                <option v-for="d in fleet.devices" :value="d.id">
                  {{ d.name }}
                </option></select
              ><button
                class="primary"
                :disabled="busy || !selected || summaryMode"
                :title="summaryMode ? 'Обучение требует полного набора признаков по Wi-Fi/BLE' : ''"
                @click="action(() => api(`/devices/${selected}/train`, {}))"
              >
                Начать запись нормы
              </button>
            </div>
            <p v-if="summaryMode" class="lora-explanation">
              Для обучения эталона требуется полный набор признаков по Wi-Fi
              или BLE. По LoRa доступна RMS-сводка.
            </p>
            <div v-for="t in baselineData.training" class="point-row">
              <b>{{ name(t.device) }}</b
              ><span>{{ label(t.state) }} · {{ t.windows }} / 600 окон</span
              ><progress :value="t.windows" max="600"></progress>
            </div>
          </section>
          <section class="panel" v-for="b in baselineData.baselines">
            <div class="section-title">
              <div>
                <h2>{{ name(b.device) }} · {{ b.mode }}</h2>
                <p>
                  {{ date(b.created) }} · {{ b.profile }} · крепление
                  {{ b.mount_revision }} · {{ b.windows }} окон
                </p>
              </div>
              <span class="badge">{{ label(b.state) }}</span>
            </div>
            <p>
              Медианы RMS:
              {{
                [0, 1, 2]
                  .map((i) =>
                    fmt(b.data.center[(i * b.data.center.length) / 3]),
                  )
                  .join(" / ")
              }}
              g
            </p>
            <div class="filters">
              <label
                >Предупреждение<input
                  type="number"
                  v-model.number="warning"
                  min="1"
                  max="99" /></label
              ><label
                >Тревога<input
                  type="number"
                  v-model.number="alarm"
                  min="2"
                  max="100" /></label
              ><button :disabled="busy" @click="approve(b.id)">
                {{
                  b.state === "draft" ? "Утвердить эталон" : "Обновить пороги"
                }}
              </button>
            </div>
          </section></template
        >
        <template v-if="page === 'devices'"
          ><div class="section-title">
            <h2>Подключённые устройства</h2>
            <button
              class="primary"
              :disabled="busy"
              @click="
                action(async () => {
                  joinCode = (await api('/enrollment', {})).code;
                })
              "
            >
              + Добавить датчик
            </button>
          </div>
          <section v-if="joinCode" class="panel setup-guide">
            <h2>Подключение без USB</h2>
            <ol>
              <li>
                Подключитесь к защищённой сети ESP <b>VibrationSetup-XXXX</b>,
                используя пароль с карточки подготовки платы.
              </li>
              <li>
                Откройте <b>http://192.168.4.1</b>. Укажите сеть Pi и адрес
                <b>http://10.42.0.1:8765</b>.
              </li>
              <li>
                Введите код подключения: <code>{{ joinCode }}</code
                >. Он действует 15 минут для одного датчика.
              </li>
              <li>
                Вернитесь на сайт и назначьте оборудование и точку крепления.
              </li>
            </ol>
          </section>
          <section class="panel" v-for="d in fleet.devices">
            <div class="section-title">
              <div>
                <h2>{{ d.name }}</h2>
                <p>
                  {{ d.id }} · {{ assetName(d) }} ·
                  {{ point(d.point_id)?.name || "Без точки измерения" }}
                </p>
              </div>
              <button @click="edit('device', d)">Настроить</button>
            </div>
            <h3 v-if="d.lora" class="lora-section-title">Радиоканал LoRa</h3>
            <div v-if="d.lora" class="diagnostics">
              <div><small>Канал</small><b>{{ d.lora.online ? "LoRa · RMS-сводка" : "LoRa · нет свежих данных" }}</b></div>
              <div v-for="(axis, i) in ['X', 'Y', 'Z']"><small>RMS LoRa · {{ axis }}</small><b>{{ fmt(loraRms(d, i)) }} g</b></div>
              <div><small>Частота</small><b>{{ radioFrequency(d) }}</b></div>
              <div><small>Радиорежим</small><b>SF{{ d.lora?.radio?.sf ?? "—" }} · BW125</b></div>
              <div><small>SNR</small><b>{{ fmt(d.lora?.radio?.snr_db, 1) }} dB</b></div>
              <div><small>Пакет</small><b>№{{ d.lora?.seq ?? "—" }}</b></div>
              <div><small>Возраст сводки</small><b>{{ fmt(d.lora?.age, 1) }} с</b></div>
              <div><small>Качество</small><b>{{ loraQuality(d) }}</b></div>
              <div><small>FIFO</small><b>{{ d.lora?.summary?.overrun_events ?? "—" }}</b></div>
              <div><small>Акселерометр</small><b>{{ d.lora?.summary?.odr ?? "—" }} Гц · ±4 g</b></div>
            </div>
            <p v-if="d.lora" class="lora-explanation">
              Последняя сводка: {{ d.lora.received_at ? date(d.lora.received_at) : "—" }}.
              Радиоканал передаёт RMS XYZ и статус датчика.
            </p>
            <h3 v-if="d.lora && !isLoRaOnly(d)" class="lora-section-title">Основной канал</h3>
            <div v-if="!isLoRaOnly(d)" class="diagnostics">
              <div>
                <small>Канал</small
                ><b>{{ d.online ? d.channel.toUpperCase() : "Нет связи" }}</b>
              </div>
              <div>
                <small>RSSI</small><b>{{ d.status.rssi ?? "—" }} dBm</b>
              </div>
              <div>
                <small>Возраст данных</small><b>{{ fmt(d.age, 1) }} с</b>
              </div>
              <div>
                <small>Пропуски seq</small><b>{{ d.gaps }}</b>
              </div>
              <div>
                <small>FIFO</small><b>{{ d.status.overrun_events ?? "—" }}</b>
              </div>
              <div>
                <small>Буфер ESP</small
                ><b>{{ fmt(d.status.buffer_seconds, 1) }} с</b>
              </div>
              <div>
                <small>Потери очереди</small
                ><b>{{ d.status.queue_drops ?? "—" }}</b>
              </div>
              <div>
                <small>Вытеснено из буфера</small
                ><b>{{ d.status.buffer_drops ?? "—" }} отсчётов</b>
              </div>
              <div>
                <small>Ошибки отправки</small
                ><b>{{ d.status.net_errors ?? "—" }}</b>
              </div>
              <div>
                <small>PSRAM</small
                ><b>{{
                  d.status.psram_ok ? "Доступна" : "Уменьшенный буфер"
                }}</b>
              </div>
              <div>
                <small>Профиль</small><b>{{ d.profile }}</b>
              </div>
              <div>
                <small>Прошивка</small
                ><b>{{ d.status.firmware || "legacy" }}</b>
              </div>
            </div>
          </section>
          <section class="panel">
            <h2>Повторное подключение</h2>
            <p>
              После переноса в другую сеть удерживайте BOOT на ESP пять секунд.
              Выберите датчик и создайте новый код: старый ключ сразу перестанет
              действовать, а история сохранится.
            </p>
            <div class="filters">
              <select v-model="selected">
                <option v-for="d in fleet.devices" :value="d.id">
                  {{ d.name }}
                </option></select
              ><button
                :disabled="busy || !selected"
                @click="
                  action(async () => {
                    joinCode = (await api(`/devices/${selected}/reconnect`, {}))
                      .code;
                  })
                "
              >
                Заменить ключ и получить код
              </button>
            </div>
          </section>
          <section class="panel">
            <h2>Переключения каналов</h2>
            <div v-for="l in settings.links.slice(0, 20)" class="point-row">
              <span>{{ date(l.at) }}</span
              ><b>{{ name(l.device) }}</b
              ><span>→ {{ l.channel.toUpperCase() }}</span>
            </div>
            <p v-if="!settings.links.length">Переключений ещё не было.</p>
          </section></template
        >
        <template v-if="page === 'history'"
          ><div class="filters">
            <select v-model="selected">
              <option v-for="d in fleet.devices" :value="d.id">
                {{ d.name }}
              </option></select
            ><select v-if="device?.lora" v-model="historySource" aria-label="Источник истории">
              <option value="lora">RMS по LoRa</option>
              <option value="full">Признаки Wi-Fi / BLE</option>
            </select><select v-model.number="hours">
              <option :value="1">Час</option>
              <option :value="24">Сутки</option>
              <option :value="168">7 дней</option>
              <option :value="2160">90 дней</option>
              <option :value="0">Свой период</option></select
            ><template v-if="!hours"
              ><label
                >С<input type="datetime-local" v-model="rangeStart" /></label
              ><label
                >По<input
                  type="datetime-local"
                  v-model="rangeEnd" /></label></template
            ><a
              v-if="selected && !historyUsesLoRa"
              class="button"
              :href="`/api/export/features/${selected}?${exportQuery}`"
              >CSV секундных метрик ↗</a
            >
          </div>
          <section v-if="historyUsesLoRa" class="panel lora-panel">
            <h2>История RMS XYZ по LoRa</h2>
            <p>Каждая точка — отдельная полученная сводка. Время на оси — первый приём пакета на Pi.</p>
            <div class="lora-graph-status" aria-live="polite">
              <span>Пакетов на графике: <b>{{ loraGraphs.history.data.points.length }}</b></span>
              <span>Последний №<b>{{ loraGraphs.history.data.points.at(-1)?.seq ?? "—" }}</b></span>
              <span v-if="loraGraphs.history.loading">Обновление…</span>
            </div>
            <Chart v-if="loraGraphs.history.data.points.length" :series="archiveLoRaSeries" time points />
            <p v-if="loraGraphs.history.error" class="notice warning">{{ loraGraphs.history.error }}</p>
            <p v-if="!loraGraphs.history.loading && !loraGraphs.history.error && !loraGraphs.history.data.points.length" class="quiet-empty">
              За выбранный период сводок LoRa нет.
            </p>
            <p v-if="loraGraphs.history.data.points.length && !validLoRaCount('history')" class="notice warning">
              Полученные пакеты содержат недостоверные окна RMS; числовые значения не показаны.
            </p>
            <p v-if="loraGraphs.history.data.truncated" class="notice warning">
              Показаны последние {{ loraGraphs.history.data.points.length }} из {{ loraGraphs.history.data.total_points }} пакетов. Уменьшите период для просмотра всех точек.
            </p>
            <p class="lora-explanation">Пропуски, недостоверные окна и перезапуски датчика разрывают линию. Повторно доставленный пакет не добавляет точку.</p>
          </section>
          <section v-else class="panel">
            <h2>История RMS AC</h2>
            <p>
              До 7 дней — секундные метрики; далее — минутные сводки. Пустые
              интервалы не означают нулевую вибрацию.
            </p>
            <Chart :series="historySeries" time />
            <p v-if="!history.points.length" class="quiet-empty">
              За выбранный период данных нет.
            </p>
          </section>
          <section class="panel">
            <h2>Сохранённые фрагменты</h2>
            <div
              v-for="c in clips.filter(
                (c) => !selected || c.device === selected,
              )"
              class="point-row"
            >
              <span>{{ date(c.created) }}</span
              ><b>{{ name(c.device) }}</b
              ><span
                >{{ label(c.state) }} ·
                {{ c.reason === "manual" ? "По запросу" : "Аномалия" }}</span
              ><button
                @click="
                  action(async () => {
                    clipDetail = await api(`/clips/${c.id}`);
                  })
                "
              >
                График</button
              ><a
                v-if="c.state !== 'deleted'"
                :href="`/api/export/clip/${c.id}`"
                >CSV ↗</a
              >
            </div>
          </section></template
        >
        <template v-if="page === 'settings'"
          ><div class="two-col">
            <section class="panel">
              <h2>Хранение и резервная копия</h2>
              <form
                @submit.prevent="
                  action(() =>
                    api(
                      '/settings',
                      {
                        raw_days: settings.settings.raw_days,
                        feature_days: settings.settings.feature_days,
                        summary_days: settings.settings.summary_days,
                      },
                      'PATCH',
                    ),
                  )
                "
              >
                <label
                  >Фрагменты, дней<input
                    type="number"
                    min="1"
                    max="7"
                    v-model.number="settings.settings.raw_days" /></label
                ><label
                  >Секундные метрики, дней<input
                    type="number"
                    min="1"
                    max="7"
                    v-model.number="settings.settings.feature_days" /></label
                ><label
                  >Сводки и события, дней<input
                    type="number"
                    min="7"
                    max="90"
                    v-model.number="settings.settings.summary_days"
                /></label>
                <p>
                  Квота {{ settings.settings.quota_bytes / 1024 ** 3 }} ГБ ·
                  резерв {{ settings.settings.reserve_bytes / 1024 ** 3 }} ГБ
                </p>
                <button :disabled="busy">Сохранить сроки</button>
                <a class="button" href="/api/backup"
                  >Скачать резервную копию ↗</a
                >
              </form>
              <p class="warning">{{ settings.settings.storage_warning }}</p>
            </section>
            <section class="panel">
              <h2>Состояние приёмников</h2>
              <div class="point-row">
                <b>Wi-Fi</b><span>HTTP · индивидуальные ключи</span>
              </div>
              <div class="point-row">
                <b>Bluetooth LE</b><span>{{ settings.runtime.ble }}</span>
              </div>
              <div class="point-row">
                <b>LoRa · RMS</b><span>{{ loraOnline ? `Свежие сводки: ${loraOnline}` : "Нет свежих сводок" }}</span>
              </div>
              <div class="point-row">
                <b>LoRaWAN</b><span class="badge">Заготовка</span>
              </div>
              <p>
                Сводки LoRa доступны в карточке датчика. Для LoRaWAN
                сетевой сервер пока не настроен.
              </p>
              <p v-if="settings.runtime.error" class="error">
                {{ settings.runtime.error }}
              </p>
              <button @click="edit('password', { old: '', password: '' })">
                Изменить пароль владельца
              </button>
            </section>
          </div>
          <section class="panel">
            <h2>Журнал изменений</h2>
            <div class="point-row" v-for="a in settings.audit">
              <span>{{ date(a.at) }}</span
              ><b>{{ a.action }}</b>
            </div>
          </section></template
        >
        <footer>
          <span>VIBRATION LAB / LOCAL MONITORING</span
          ><span
            >1 g = 9,80665 м/с² · Отклонение от нормы ≠ диагноз
            неисправности</span
          >
        </footer>
      </main>
    </div>
    <div v-if="editor" class="modal-backdrop" @click.self="editor = ''">
      <form
        class="modal"
        @submit.prevent="
          editor === 'password'
            ? action(async () => {
                await api('/auth/password', form);
                auth = false;
                editor = '';
              })
            : save()
        "
      >
        <div class="section-title">
          <h2>
            {{
              {
                asset: "Оборудование",
                point: "Точка измерения",
                device: "Настройка датчика",
                event: "Разбор события",
                password: "Пароль владельца",
              }[editor]
            }}
          </h2>
          <button type="button" @click="editor = ''">×</button>
        </div>
        <template v-if="editor === 'asset'"
          ><label
            >Название<input
              v-model="form.name"
              required
              maxlength="100" /></label
          ><label>Тип<input v-model="form.type" /></label
          ><label>Расположение<input v-model="form.location" /></label
          ><label
            >Описание<textarea v-model="form.description"></textarea></label
          ><label
            >Код режима<input
              v-model="form.mode"
              required
              pattern="[a-zA-Z0-9_-]{1,64}" /></label
          ><small
            >Например: idle, load, default. Для нового режима нужен отдельный
            эталон.</small
          ></template
        ><label v-if="editor === 'point'"
          >Место крепления<input v-model="form.name" required /></label
        ><template v-if="editor === 'device'"
          ><label>Название<input v-model="form.name" required /></label
          ><label
            >Точка измерения<select v-model="form.point_id">
              <option :value="null">Не назначена</option>
              <option v-for="p in fleet.points" :value="p.id">
                {{ fleet.assets.find((a: Obj) => a.id === p.asset_id)?.name }} /
                {{ p.name }}
              </option>
            </select></label
          ><label
            >Приём данных<select v-model="form.enabled">
              <option :value="1">Включён</option>
              <option :value="0">Отключён</option>
            </select></label
          ></template
        ><template v-if="editor === 'event'"
          ><label
            >Результат разбора<select v-model="form.state">
              <option
                v-for="s in [
                  'new',
                  'acknowledged',
                  'false_positive',
                  'serviced',
                ]"
                :value="s"
              >
                {{ label(s) }}
              </option>
            </select></label
          ><label
            >Комментарий<textarea
              v-model="form.comment"
            ></textarea></label></template
        ><template v-if="editor === 'password'"
          ><label
            >Текущий пароль<input
              type="password"
              v-model="form.old"
              required
              autocomplete="current-password" /></label
          ><label
            >Новый пароль<input
              type="password"
              v-model="form.password"
              minlength="10"
              required
              autocomplete="new-password" /></label></template
        ><button class="primary" :disabled="busy">Сохранить</button>
      </form>
    </div>
    <div
      v-if="clipDetail"
      class="modal-backdrop"
      @click.self="clipDetail = null"
    >
      <section class="modal wide">
        <div class="section-title">
          <h2>Фрагмент события</h2>
          <button @click="clipDetail = null">×</button>
        </div>
        <p>
          Состояние: {{ label(clipDetail.clip?.[0]?.state) }} · по горизонтали —
          номер отсчёта
        </p>
        <Chart :series="clipSeries" />
      </section>
    </div>
  </div>
</template>
