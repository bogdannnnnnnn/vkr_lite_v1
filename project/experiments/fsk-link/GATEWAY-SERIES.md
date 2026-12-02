# One-way ESP → Pi E106 screening at one base

`tools/gateway_series.py` plans and, only by explicit opt-in, coordinates one ESP sender and one receive-only Pi concentrator at 868.900 MHz. It never flashes, uploads, builds remotely, or manages services. It is not a two-way link, a range test, or a measurement of RF loss. Use a fresh series per location, antenna pair, or separation.

## Окно оператора: `sudo` и живой журнал

Для **следующего** опыта из корня проекта на Mac запустите в своём терминале:

```sh
bash project/experiments/fsk-link/tools/allow_and_watch.sh "$SERIES"
```

`SERIES` — путь к **новой подготовленной папке именно этого опыта** внутри `.local/verification/fsk/`. Оператор получит полный путь перед запуском. Вызов заменяет ручной запуск `allow-radio.py`: не нужно запускать оба. Если Pi попросит пароль, введите его в этом окне как обычно. Монитор запускается уже после `sudo` и не читает пароль; второй терминал или повторный `sudo` для просмотра не нужны.

Одна строка `RX` означает, что **приёмник на Pi** зарегистрировал кадр: `seq` — номер с нуля, «данные» — байты без 12-байтового заголовка; RSSI — некалиброванное показание. Счётчик уникальных кадров не увеличивается при повторе. `CRC Pi: OK` — не то же самое, что совпадение данных датчика: побайтовый результат появляется только после архивирования и сверки. Ошибочные CRC шлюз подсчитывает отдельно, не выдавая для них достоверный `seq`. Нет связи с журналом — нет текущих данных, а не «потеряны все пакеты». Пауза между строками сама по себе **не означает**, что LBT обнаружил занятый канал.

После запуска монитора `Ctrl+C` закрывает только просмотр, а не испытание или автоматическое восстановление. Монитор сам не включает LBT, не перестраивает радио и не обращается к сайту.

Чтобы вернуть просмотр уже разрешённого прогона без повторного `sudo`, используйте `--after-approval`. Посмотреть **завершённый** архив без SSH можно с `--replay`:

```sh
/usr/bin/python3 -I -B project/experiments/fsk-link/tools/operator_live.py --series-dir "$SERIES" --replay
```

## Plan offline first

```sh
python3 -B tools/gateway_series.py \
  --location 'example base' --band-hz 868900000 --eirp-dbm -8.5 \
  --rf-attestation 'example record; replace with actual approval before execution' \
  --profile sx1262-fsk --firmware-sha256 "$(printf '%064d' 0)" \
  --node fsk-001122334455 --antenna 'ESP and Pi fixture antennas' \
  --separation-cm 10 --approve-rate 50000 --approve-rate 75000
```

Run from the experiment directory. The example is a dry run: it prints JSON and does not open serial, run SSH, or create archives. The rate list is both permission and the subset selected for this window. For future execution use the actual fingerprint of the already-flashed ESP binary, exact INFO node, installed antennas, measured separation and a location-specific approval covering the selected rates, occupied emissions, permitted EIRP and duty/scheduling limits. `--eirp-dbm` is the operator's attested bound for this setup, **not** a power control or verification of actual EIRP. Firmware's configured TX power is −9 dBm; antenna gain, feed loss and applicable authorization are external to this tool. Do not execute if any approved condition is uncertain; a different duty constraint may disqualify this fixed-factor-110 series.

The rate grid is **25, 50, …, 250 kbit/s** (10 rates). 275 and 300 are outside the HAL range and are not queued. The first run is one known synthetic 192-byte packet at 50 kbit/s; it must match before any other arm. The screening rows run in order **50, 25, 75, 100, …, 250 kbit/s**, using 30 synthetic 192-byte packets, no ACK and awake ESP. By default the 50 kbit/s follow-ups compare synthetic light sleep against the awake screen and acquire and send real 9,600-byte XYZ windows at 192, 96, and 48 bytes per packet. The 192-byte XYZ case is run once awake and once in light sleep at 50 kbit/s, with all other planned conditions held fixed; the two runs each acquire their own real XYZ window. `--full-matrix` extends the synthetic sleep comparison and awake XYZ follow-ups to all eligible rates. Use `--baseline-only` for a short window; it keeps only the baseline and still requires explicit approval for 50 kbit/s. The Pi never transmits. The fixed 125 kHz IF is distinct from the estimated TX occupied bandwidth (`R + 2 × deviation`); rows exceeding it are explicitly marked exploratory, not declared incompatible. Rates without approval are skipped whether or not they fit the IF.

For an FSK-only speed screen, use **`--speed-only`** instead of `--baseline-only` or `--full-matrix`. It runs the one-packet baseline, the 30-packet 50 kbit/s screen on the same ESP boot, then the remaining approved screens in grid order. The runner keeps the port open and checks ESP clock progress against host elapsed time between `INFO` samples; a suspected reboot stops the series. No XYZ, light-sleep, or 300-packet confirmation trials are scheduled. Only the closed 30-packet screen rows contribute to the speed result; the baseline does not count as a 50 kbit/s speed measurement.

The pinned TX diagnostic binary is SHA-256 `5f450fbdf28eac9f479c8c712d32d4ee0b3b43c33fb78fcb85ff2cd28409d7f1`. If you supply that SHA, every ESP `INFO` must show `version=fsk-link-1` and `implementation=fsk-link-txdiag-1`. Other supplied SHAs are accepted only with the legacy `INFO` schema (no `implementation` field). A mismatch blocks warmup or arm. `INFO` does not expose a binary hash: record the actual flashed binary's SHA; the runner only verifies that `INFO` agrees with the expected firmware variant.

Each row shows a conservative listen duration covering paced packet timings, XYZ acquisition where applicable, USB/logger drain, Pi ready coordination and a 30-second margin. The cold boot hold is not booked into the outage: the runner requires the hold and duty gate to be open before launching the Pi on the baseline, rechecks both immediately before each arm, and aborts a TX overrun rather than relying on the bench collector's longer cold-start timeout. Follow-ups still allow a short residual pacing wait before starting the Pi. Rows exceeding the 900-second worker limit are listed but skipped; do not lower pacing to fit.

The baseline-only dry run budgets **37 s TX, 111 s listening, 178 s for the row, and 242 s minimum release**, including the initial SSH check and 60 s operator restoration reserve. With only 50 and 75 kbit/s approved, the default example above plans eight runs and reports `minimum_release_s=3101`. These are conservative reservations, not durations to keep the service down if the series ends early.

## Execute only in an authorized, operator-controlled window

For USB ports that restart the ESP on open, use `--await-release` rather than `--released`. With the environment variables below set to the actual authorized setup, the baseline-only invocation is:

```sh
python3 -B tools/gateway_series.py --execute --allow-tx --baseline-only \
  --location "$LOCATION" --band-hz 868900000 --eirp-dbm "$EIRP_DBM" \
  --rf-attestation "$RF_ATTESTATION" --profile "$PROFILE" --firmware-sha256 "$FIRMWARE_SHA256" \
  --node "$NODE" --antenna "$ANTENNA" --separation-cm "$SEPARATION_CM" --approve-rate 50000 \
  --port "$ESP_PORT" --out "$OUT" --pi-host "$PI_HOST" --control-path "$CONTROL_SOCKET" \
  --remote-dir /home/pi4/fsk-link-bench/gateway-SlOX9Pwx --await-release "$RELEASE_JSON"
```

`OUT` must be a new directory with an existing parent. `RELEASE_JSON` must be an absolute, nonexistent path in an existing operator-owned directory (prefer mode 0700), outside production data. Do **not** precreate the release file or pass `--released`, `--restore-owner`, or `--maintenance-seconds` with this mode. The runner opens the exclusive USB port once, tolerates initial non-JSON ROM output without storing or printing it, and requests read-only `INFO` while waiting up to 100 s for an advancing clock to pass both gates. It writes `OUT/warm.json` and emits `WARM_READY` on stderr. It keeps the same port open and checks `INFO` while waiting up to 15 minutes; it does not contact the Pi, take SPI, or try `RUN` before the local release file arrives. Per-row bench wrappers do not close or reopen that handle.

After `WARM_READY` only, have the maintainer start the existing bounded Pi supervisor and confirm its `--status` in the Pi console. Then atomically publish a mode-0600 release JSON under the same local account as the runner, for example:

```sh
# Replace the example operator and use the actual seconds still remaining, not the initial window.
(umask 077; tmp=$(mktemp "${RELEASE_JSON}.XXXXXXXX") &&
  printf '%s\n' '{"operator":"operator A","remaining_seconds":300}' >"$tmp" &&
  mv -n "$tmp" "$RELEASE_JSON")
```

The runner independently checks `maintenance.sh --status` through the trusted SSH master before launching a receiver, and again before each `RUN`. It requires the same original state and supervisor deadline and uses the smaller of the operator and supervisor bounds. A missing, changed, or insufficient window prevents arm. Await-release baseline budgets **37 s TX, 115 s listening, 182 s for the row, and 250 s minimum release**; allow extra time for the manual handoff and status rounding. Remove `--baseline-only` and add approved rates for the regular matrix.

The legacy already-released mode remains available using `--released --restore-owner NAME --maintenance-seconds SECONDS` instead. `DEPLOYMENT` must be the previously deployed `/home/pi4/fsk-link-bench/gateway-XXXXXXXX` (eight ASCII alphanumeric characters, case-sensitive) containing `capture.py` and its prebuilt diagnostic, and `maintenance.sh` for await-release. The prebuilt patched HAL is expected at `/home/pi4/lora-diagnostics/vkr-sx1302-hal`. Confirm these artifacts and dependencies, including local `pyserial`, before releasing the unit. This runner does not verify that the directory suffix authenticates its contents. Use only a trusted deployment and an already verified, established SSH master for `pi4@HOST` and the supplied literal control socket. Status, worker, readiness probe, and copies reuse that master in batch/strict-host-key mode; no new SSH connection is attempted if the master is missing.

Keep the ESP in the same boot, idle with `INFO.t_us >= INFO.next_tx_us` and the cold boot hold expired before releasing the LoRa unit. Arrange a maintainer in a separate Pi console to record the original `vibration-lora.service` state, release the unit and SPI, verify there is no other owner, and restore service according to the agreed deadline. See [the gateway maintenance procedure](gateway/README.md) for the maintainer's responsibilities. Do not start the manual capture there in parallel. `capture.py` itself checks that the unit is already inactive and gets the existing shared nonblocking lock; this runner does not stop or start the unit or create the lock. `--released` attests that the operator has done the release, and `--maintenance-seconds` is the remaining release time when execution starts. If the run finishes early, restore early; do not wait for the full allocation.

The optional [`gateway/maintenance.sh`](gateway/maintenance.sh) holds a **bounded** operator-approved maintenance window independently of SSH. Use the reviewed, hash-matched copy in the same deployment. Read `bash "$DEPLOYMENT/maintenance.sh" --help` first. Only after the ESP is ready, run `bash "$DEPLOYMENT/maintenance.sh" "$SECONDS_APPROVED"` in a Pi terminal as `pi4`; type the password there, not into a dataset or chat. Save the `MAINTENANCE_READY` line. The runner must fit in the **remaining** seconds (`--status`), not the window originally requested. A baseline alone requires 242 seconds remaining; the default all-rates matrix requires 5,166. Split larger matrices rather than exceeding the supervisor's two-hour cap. After the capture worker closes, send `--finish`; verify the production radio's actual state and the analytics health endpoint. `FINISH_ACCEPTED` alone does not establish restoration.

The runner takes no Pi lock if the ESP is cold. For each row it sees a matching Pi ready record from the running capture process, saves that record locally, and rechecks the ESP guard on the same exclusive serial connection before allowing `bench.collect` to send `RUN`. The run waits for Pi capture/reset to close and archives the original Pi bytes before proceeding to another row. The original Pi dataset is not deleted. If a row aborts after Pi startup, the tool lets the bounded worker finish so it can write closing metadata and release the lock. A timeout, SSH loss or interruption is not proof of cleanup; the maintainer should check SPI ownership and capture state before restoration. Avoid hard kills; a second interrupt or host failure may require manual recovery of Pi evidence.

## Read the evidence

`series.json` contains the plan, location/RF attestation, and attempted runs. Each attempt has `capture.json` with the row, flags, pre-arm evidence and outcome, the original bench `tx/<run_id>/manifest.json` and TX log when created, and the original Pi `run.json`, `rx.jsonl` and `hal.log` when available. Diagnostics and any unverified copy bytes (`*.partial`) are kept; absence of Pi closing metadata is not a successful capture. `analysis.json` is derived using `gateway/analyze_oneway.py`, not `bench.py merge`.

- `closed_all_matched`: every validated unique `TxDone` sequence has a matching received payload; a complete XYZ case also requires verified reconstruction.
- `closed_some_matches` / `closed_no_matches`: closed, validated archives, but some or all unique deliveries were unobserved. Even zero matches in an exploratory row does not establish incompatibility; it can continue after a verified baseline.
- `partial`: host, transfer, coverage, or archive integrity is uncertain. No delivery fraction is assigned. A partial row stops the series, and any unverified baseline prevents further arms.

Fractions are per-run unique validated matches divided by validated unique transmissions. Counts are not pooled across rows, and neither failures nor unobserved sequences are reported as measured RF loss.

For `--speed-only`, `series.json` reports the highest rate with all 30 validated payloads matched and the highest rate with any validated match as separate observations. It lists each rate as measured, not approved, not run, or partial. An interrupted or uncertain series can still report earlier validated observations, but it does not establish a maximum across untested rates. Neither result is a guaranteed RF limit, a sustained-throughput measurement, or an outcome of a 3×300 confirmation; those trials remain untested.
