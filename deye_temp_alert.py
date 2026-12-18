#!/usr/bin/env python3
"""Deye Cloud -> Telegram: alert when battery temperature drops below a threshold.

Runs once per call (GitHub Actions runs it hourly). State is kept in state.json
between runs (the workflow saves it with actions/cache), so you get:
  - one message when the temperature drops below THRESHOLD_C,
  - a reminder every REMIND_EVERY_HOURS while it stays cold (0 = off),
  - one message when it recovers to THRESHOLD_C + HYSTERESIS_C or above,
  - one message after FAIL_ALERT_AFTER failed runs in a row, and one when it works again,
  - one message if the cloud data is older than STALE_HOURS (logger offline).

Secrets (set them in Settings > Secrets and variables > Actions, never in code):
  DEYE_APP_ID, DEYE_APP_SECRET   from developer.deyecloud.com
  DEYE_EMAIL, DEYE_PASSWORD      your Deye Cloud login (password is SHA-256 hashed before sending)
  TG_BOT_TOKEN, TG_CHAT_ID       Telegram bot token and your chat id
Optional:
  DEYE_BASE_URL   default https://eu1-developer.deyecloud.com/v1.0  (US: https://us1-developer.deyecloud.com/v1.0)
  DEYE_DEVICE_SN  inverter serial; if empty, found automatically
  TEMP_KEY        data key to read; if empty: BMSTemperature, then "Temperature- Battery"
  THRESHOLD_C=10  HYSTERESIS_C=1  REMIND_EVERY_HOURS=6  FAIL_ALERT_AFTER=3  STALE_HOURS=3
  LIST_KEYS=1     print all temperature-like keys and values (for the first manual run)
"""

# ================== НАЛАШТУВАННЯ ==================
# Ключі й паролі тут НЕ пишемо: репозиторій публічний. Вони беруться
# лише з GitHub Secrets (Settings > Secrets and variables > Actions):
# DEYE_APP_ID, DEYE_APP_SECRET, DEYE_EMAIL, DEYE_PASSWORD, TG_BOT_TOKEN, TG_CHAT_ID
CONFIG = {
    "DEYE_BASE_URL": "https://eu1-developer.deyecloud.com/v1.0",  # США: https://us1-developer.deyecloud.com/v1.0
    "THRESHOLD_C": "10",
    "SOC_LOW": "20",
}
# =======================================================================

import hashlib
import re
import json
import os
import sys
import time

import requests

STATE_FILE = os.environ.get("STATE_FILE", "state.json")
TIMEOUT = 20


def env(name, default=None, required=False):
    val = os.environ.get(name, "").strip() or str(CONFIG.get(name, "")).strip()
    if val.startswith("ВПИШИ_"):
        val = ""
    if not val:
        if required:
            sys.exit(f"Missing required secret/env: {name}")
        return default
    return val


BASE = env("DEYE_BASE_URL", "https://eu1-developer.deyecloud.com/v1.0").rstrip("/")
THRESHOLD = float(env("THRESHOLD_C", "10"))
HYST = float(env("HYSTERESIS_C", "1"))
REMIND_H = float(env("REMIND_EVERY_HOURS", "6"))
FAIL_AFTER = int(env("FAIL_ALERT_AFTER", "3"))
STALE_H = float(env("STALE_HOURS", "3"))
SOC_LOW = float(env("SOC_LOW", "20"))


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def clean(exc):
    """Error text without URLs, so no token or id ends up in public logs."""
    return re.sub(r"https?://\S+|/bot[^\s/]+", "<url>", str(exc))[:300]


def telegram(text):
    token = env("TG_BOT_TOKEN", required=True)
    chat = env("TG_CHAT_ID", required=True)
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat, "text": text},
        timeout=TIMEOUT,
    )
    if not r.ok:
        raise RuntimeError(f"Telegram error {r.status_code}: {clean(r.text[:200])}")


def deye_post(path, payload, token=None, params=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    last = None
    for attempt in range(3):
        try:
            r = requests.post(f"{BASE}{path}", json=payload, headers=headers,
                              params=params, timeout=TIMEOUT)
            if r.status_code == 429 or r.status_code >= 500:
                raise RuntimeError(f"HTTP {r.status_code}")
            r.raise_for_status()
            j = r.json()
            if j.get("success") is False:
                raise RuntimeError(f"{path}: {j.get('msg') or j.get('code')}")
            return j
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            last = exc
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Deye API {path} failed: {clean(last)}")


def get_token():
    login = env("DEYE_EMAIL", required=True)
    pwd = env("DEYE_PASSWORD", required=True)
    body = {
        "appSecret": env("DEYE_APP_SECRET", required=True),
        "password": hashlib.sha256(pwd.encode("utf-8")).hexdigest().lower(),
        ("email" if "@" in login else "username"): login,
    }
    j = deye_post("/account/token", body, params={"appId": env("DEYE_APP_ID", required=True)})
    token = j.get("accessToken")
    if not token:
        raise RuntimeError("No accessToken in token response")
    return token


def find_inverter_sn(token):
    sn = env("DEYE_DEVICE_SN")
    if sn:
        return sn
    stations = deye_post("/station/list", {"page": 1, "size": 20}, token).get("stationList") or []
    ids = [s.get("id") or s.get("stationId") for s in stations if s.get("id") or s.get("stationId")]
    if not ids:
        raise RuntimeError("No stations found in this Deye Cloud account")
    devices = deye_post("/station/device", {"page": 1, "size": 50, "stationIds": ids},
                        token).get("deviceListItems") or []
    for d in devices:
        if d.get("deviceType") == "INVERTER" and d.get("deviceSn"):
            return d["deviceSn"]
    raise RuntimeError("No INVERTER device found; set DEYE_DEVICE_SN")


def read_temperature(token, sn):
    j = deye_post("/device/latest", {"deviceList": [sn]}, token)
    devices = j.get("deviceDataList") or []
    if not devices:
        raise RuntimeError(f"No data for device {sn}")
    dev = devices[0]
    values = {}
    for item in dev.get("dataList") or []:
        if isinstance(item, dict) and item.get("key") is not None:
            values[item["key"]] = item.get("value")

    if env("LIST_KEYS"):
        for k, v in values.items():
            if any(w in k.lower() for w in ("temp", "bms", "soc", "grid")):
                print(f"  {k} = {v}")

    keys = [env("TEMP_KEY")] if env("TEMP_KEY") else ["BMSTemperature", "Temperature- Battery"]
    for key in keys:
        raw = values.get(key)
        try:
            temp = float(raw)
        except (TypeError, ValueError):
            continue
        if -40 <= temp <= 90:
            return key, temp, dev.get("collectionTime"), values
    raise RuntimeError(f"No usable battery temperature among {keys}. Run once with LIST_KEYS=1.")


def pick(values, *keys):
    for k in keys:
        v = values.get(k)
        if v not in (None, ""):
            return v
    return "н/д"


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def get_soc(values):
    for k in ("BMSSOC", "SOC"):
        v = num(values.get(k))
        if v is not None and 0 <= v <= 100:
            return v
    return None


def grid_present(values):
    """True/False if grid is detected by voltage or frequency, None if unknown."""
    volts = [num(v) for k, v in values.items()
             if k.replace(" ", "").lower().startswith("gridvoltage")]
    volts = [v for v in volts if v is not None]
    if volts:
        return max(volts) > 100
    freq = num(values.get("GridFrequency"))
    if freq is not None:
        return freq > 40
    return None


def grid_text(values):
    g = grid_present(values)
    return "невідомо" if g is None else ("є" if g else "немає")


def daily_report(temp, values):
    telegram(
        "🔋 Щоденний статус батареї\n"
        f"Заряд (SOC): {pick(values, 'BMSSOC', 'SOC')} %\n"
        f"Напруга: {pick(values, 'BMSVoltage', 'BatteryVoltage')} V\n"
        f"Струм: {pick(values, 'BMSCurrent', 'BatteryCurrent')} A\n"
        f"Потужність: {pick(values, 'BatteryPower')} W\n"
        f"Температура: {temp:.1f} °C (поріг {THRESHOLD:g} °C)\n"
        f"Мережа: {grid_text(values)}"
    )


def main(daily=False):
    state = load_state()
    now = time.time()
    try:
        token = get_token()
        sn = find_inverter_sn(token)
        key, temp, collected, values = read_temperature(token, sn)
    except Exception as exc:  # noqa: BLE001
        fails = state.get("fails", 0) + 1
        state["fails"] = fails
        print(f"Error ({fails} in a row): {clean(exc)}")
        if fails >= FAIL_AFTER and not state.get("fail_alerted"):
            telegram(f"⚠️ Deye: не вдається прочитати дані {fails} рази поспіль.\n{clean(exc)}")
            state["fail_alerted"] = True
        if daily:
            telegram(f"⚠️ Щоденний статус: не вдалося прочитати дані Deye.\n{clean(exc)}")
        save_state(state)
        return 0  # failure is reported via Telegram, keep the run green

    if state.get("fail_alerted"):
        telegram("✅ Deye: дані знову читаються.")
    state["fails"] = 0
    state["fail_alerted"] = False

    print(f"...{str(sn)[-4:]} {key} = {temp} °C (collectionTime {collected})")
    if daily:
        daily_report(temp, values)

    # Stale data: logger offline, cloud shows an old value.
    if collected:
        ts = float(collected)
        ts = ts / 1000 if ts > 1e12 else ts
        age_h = (now - ts) / 3600
        if age_h > STALE_H:
            if not state.get("stale_alerted"):
                telegram(f"⚠️ Deye: дані в хмарі не оновлювались {age_h:.0f} год. "
                         f"Останнє значення {temp:.1f} °C. Можливо, логер офлайн.")
                state["stale_alerted"] = True
        elif state.get("stale_alerted"):
            telegram("✅ Deye: дані в хмарі знову оновлюються.")
            state["stale_alerted"] = False

    cold = state.get("cold", False)
    if not cold and temp < THRESHOLD:
        telegram(f"🥶 Батарея охолола: {temp:.1f} °C (поріг {THRESHOLD:g} °C).")
        state["cold"] = True
        state["last_cold_msg"] = now
    elif cold and temp >= THRESHOLD + HYST:
        telegram(f"✅ Батарея знову тепла: {temp:.1f} °C.")
        state["cold"] = False
    elif cold and REMIND_H > 0 and now - state.get("last_cold_msg", 0) >= REMIND_H * 3600:
        telegram(f"🥶 Батарея досі холодна: {temp:.1f} °C.")
        state["last_cold_msg"] = now

    # Low SOC with no grid: one alert per outage.
    soc = get_soc(values)
    grid = grid_present(values)
    print(f"SOC = {soc}, grid = {grid_text(values)}")
    if soc is not None and grid is False and soc < SOC_LOW:
        if not state.get("lowbat_alerted"):
            telegram(f"🔴 Немає мережі, заряд батареї {soc:.0f} % (нижче {SOC_LOW:g} %).")
            state["lowbat_alerted"] = True
    elif state.get("lowbat_alerted") and (grid is True or (soc is not None and soc >= SOC_LOW + 5)):
        telegram(f"✅ {'Мережа повернулась' if grid else 'Заряд піднявся'}: заряд {soc:.0f} %."
                 if soc is not None else "✅ Мережа повернулась.")
        state["lowbat_alerted"] = False

    state["last_temp"] = temp
    save_state(state)
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--test-telegram":
        telegram("Тест: бот Deye працює ✅")
        sys.exit(0)
    sys.exit(main(daily=len(sys.argv) > 1 and sys.argv[1] == "--daily"))
