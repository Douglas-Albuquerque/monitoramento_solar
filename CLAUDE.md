# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Solar Dashboard - monitoring for 4 photovoltaic plants (usinas). It's not one app: it's three independent Python processes that share one MariaDB database (`solar_monitor`) and one root-level `.env`. There is no build system, no test suite, and no linter config — verification is manual (run the script/app and check logs or the browser).

## The three components

1. **`robo/coletar_status.py`** — standalone collector script, not a long-running service. Invoked periodically (cron) to check each plant's status and write results to MariaDB. For each usina in its `USINAS` list it picks one strategy:
   - `tipo == "growatt_api"` → calls the Growatt OpenAPI (`GROWATT_API_BASE`) using a per-plant token from `.env` (`token_env`), falling back to Selenium login on API errors/rate limits.
   - `usa_cookies: True` → loads a pickled/JSON cookie jar from `cookies/` (gitignored) into headless Chrome instead of logging in. "UFV CASA 4" additionally has a *detailed* path (`checar_ufv_casa4_detalhado`) that scrapes per-inverter ("placa") status from the Solarman device table, not just one aggregate status.
   - otherwise → full Selenium login flow (`criar_driver` / `checar_usina`), with screenshots and page-source dumps written to `debug/` (gitignored) at each step for troubleshooting selector breakage.
   - On every run it writes current status to `usinas_status` (upsert) and, only when status changed, appends a row to `usinas_status_historico` (this history table is the source of truth for outage duration used elsewhere). That "only on change" rule holds for plant-level rows (`mensagem IS NULL`); the per-board `"Placa X"` rows for "UFV CASA 4" are appended on *every* run, so they dominate the table's volume. "UFV CASA 4" also writes per-board rows to `placas_status`.
   - Sends a WhatsApp alert via the Evolution API (`enviar_whatsapp_alerta`) whenever a plant transitions *into* `OFFLINE`/`ERRO`, never on every poll.
   - Solarman cookies carry a JWT `exp` claim; `verificar_expiracao_cookies` decodes it and logs a warning as expiry approaches — renewing that cookie file is a manual/out-of-band step, not automated here.

2. **`webapp/app.py`** (systemd unit `solar.service`, port 5000) — read-only public dashboard. Reads latest rows from `usinas_status`/`placas_status` and renders `webapp/templates/index.html`, whose body is the partial `_painel.html`. The page re-fetches only that partial from `/painel` every 2 minutes (no full reload; full reload every 30 min to pick up deploys), and shows time-in-current-status per plant from the last `usinas_status_historico` row with `mensagem IS NULL`, plus a warning when the last collection is older than `COLETA_ATRASADA_MIN` (default 45). Also surfaces Solarman cookie-expiry status to the page so a human knows when to re-auth.

3. **`paradas_app/app_paradas.py`** (systemd unit `paradas.service`, port 5001) — authenticated app (Flask-Login, users in MySQL table `usuarios`, password hashes via Werkzeug) where operators classify *why* a plant went down. Core ideas:
   - `obter_intervalos_parada` derives candidate outage intervals by scanning `usinas_status_historico` for OFFLINE/ERRO→ONLINE transitions, splits each interval day by day into its pieces inside the 06:00–17:30 "sun window" (`recortes_sol`, constants `SOL_INICIO`/`SOL_FIM`; outages outside daylight, e.g. the inverters' normal nightly shutdown, aren't actionable), and skips any interval already covered by an existing row in `paradas_usinas`. An outage still open (no ONLINE yet) is never suggested. "UFV CASA 4" is special-cased again here — intervals are computed per board (parsed out of the `mensagem` column, e.g. `"Placa 4139773808"`) rather than for the plant as a whole.
   - `/paradas` lets a user confirm a suggested interval, pick a `motivo_id` (from `motivos_parada`), and add a note, inserting into `paradas_usinas`.
   - `/relatorio-mensal` and `/relatorio-reincidencia` aggregate `paradas_usinas` by plant/reason for reporting (monthly totals, and 3-month recurrence-by-reason). These reports and the home KPIs count only the sun-window minutes of each row (`minutos_sol` / `agregar_paradas`, in Python, not SQL `TIMESTAMPDIFF`); rows with 0 sun minutes stay in the DB but are left out of counts (shown as "fora do sol" in the monthly detail).
   - `/motivos` manages the reason taxonomy (`motivos_parada`); reasons are soft-deleted via `ativo` toggle, never removed.

## Shared conventions across all three

- Every entry point independently computes `BASE_DIR` relative to its own file and loads the **single** `.env` at the repo root — don't add per-component `.env` files.
- Every DB access goes through a local `get_db_connection()` (duplicated per file, not shared) connecting over `unix_socket="/var/run/mysqld/mysqld.sock"` using `DB_USER`/`DB_PASS`/`DB_NAME` from `.env`. There's no ORM/migration tool — schema changes are applied by hand against MariaDB.
- Status is always one of the strings `"ONLINE"`, `"OFFLINE"`, `"ERRO"` (Portuguese, uppercase) — treat this as an enum when touching status logic.
- `cookies/`, `debug/`, and `logs/` are all gitignored and treated as runtime/scratch state, not source.

## Running things

There's one shared virtualenv at repo root (`venv/`), used by all three components:

```bash
source venv/bin/activate
pip install -r requirements.txt   # root deps cover robo/ + paradas_app/
```

- Collector (one-off run, e.g. to test after changing a selector or `USINAS` config): `python robo/coletar_status.py`
- Dashboard: `paradas_app/run_paradas.sh` and the `solar.service`/`paradas.service` systemd units start the two Flask apps directly with `python app.py` / `python app_paradas.py` (not `flask run`) — restart via `sudo systemctl restart solar.service` / `paradas.service` after deploying changes, don't assume a dev server reload is running in prod.
- `webapp/run.sh` activates `../env/venv/bin/activate`, which does not exist in this checkout (the real venv is `venv/` at repo root) — it's stale; use the systemd unit or `source venv/bin/activate && python app.py` instead.
- `webapp/requirements.txt` is a subset duplicate of the root `requirements.txt` (missing `flask-login`, which only `paradas_app` needs) — when adding a dependency used by more than one component, update the root `requirements.txt`.

## Working with the Selenium collector

Selector-based scraping (`user_sel`/`pass_sel`/`btn_sel`/`status_sel` per usina in `robo/coletar_status.py`) is inherently fragile against upstream portal changes (Growatt, iSolarCloud, Solarman). When a plant starts reporting `ERRO`, check `debug/<usina>_erro.html` and the numbered debug screenshots for that run before assuming the monitored plant itself is down — it's frequently a login/selector break, not a real outage. `logs/robo_status.log` (rotated, 5 backups) has step-by-step logging for every collector run.
