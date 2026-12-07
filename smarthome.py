"""Tuya lights (LAN, optional cloud) and Nest / Home Assistant controls.

Devices live in smarthome_devices.json. Missing credentials return setup guidance
instead of raising. Secrets are stripped from anything the model can list.
"""
import hashlib
import hmac
import json
import pathlib
import re
import time

import requests

import config

HELP = ("Smart home isn't configured yet. Copy smarthome_devices.example.json to "
        "smarthome_devices.json, add devices, and set Tuya, Google SDM, or Home Assistant "
        "values in .env. Discovery: python discover-smarthome.py. Steps are in the README.")

_TUYA_HOSTS = {"us": "https://openapi.tuyaus.com", "eu": "https://openapi.tuyaeu.com",
               "cn": "https://openapi.tuyacn.com", "in": "https://openapi.tuyain.com"}
_ttok = {"v": "", "exp": 0, "uid": ""}
_gtok = {"v": "", "t": 0}


def _fail(msg):
    return {"ok": False, "error": msg, "say": msg}


def _devices_path():
    raw = config.env("SMARTHOME_DEVICES", "smarthome_devices.json")
    p = pathlib.Path(raw)
    return p if p.is_absolute() else config.ROOT / p


def load_devices():
    p = _devices_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except ValueError:
        return []
    if isinstance(data, dict):
        data = data.get("devices") or []
    return [d for d in data if isinstance(d, dict)]


def public_devices():
    hide = ("key", "secret", "token", "password")
    return [{k: v for k, v in d.items() if not any(h in k.lower() for h in hide)} for d in load_devices()]


def _norm(s):
    return " ".join(re.findall(r"[a-z0-9]+", str(s).lower()))


def _proto(dev):
    p = (dev.get("protocol") or "").lower()
    if p in ("ha", "home_assistant"):
        return "homeassistant"
    if p in ("sdm", "nest", "google"):
        return "google_sdm"
    if p:
        return p
    if dev.get("entity_id"):
        return "homeassistant"
    if dev.get("device_name") or dev.get("sdm_name"):
        return "google_sdm"
    if dev.get("webhook"):
        return "webhook"
    return "tuya"


def _ha_ready():
    return bool(config.env("HA_URL") and config.env("HA_TOKEN"))


def _sdm_ready():
    return all(config.env(k) for k in (
        "GOOGLE_SDM_PROJECT_ID", "GOOGLE_SDM_CLIENT_ID", "GOOGLE_SDM_CLIENT_SECRET", "GOOGLE_SDM_REFRESH_TOKEN"))


def _tuya_cloud_ready():
    return bool(config.env("TUYA_CLOUD_ACCESS_ID") and config.env("TUYA_CLOUD_ACCESS_SECRET"))


def _celsius(level, unit):
    unit = (unit or "").lower()
    level = float(level)
    if unit.startswith("c"):
        return level
    if unit.startswith("f") or level > 45:
        return (level - 32) * 5 / 9
    return level


def _temp_phrase(level, unit):
    unit = (unit or "").lower()
    if unit.startswith("c") or (not unit.startswith("f") and float(level) <= 45):
        return f"{float(level):g} degrees Celsius"
    return f"{float(level):g} degrees"


def match_direct(text):
    """Return a device command dict when the utterance is only a home command."""
    if not text:
        return None
    t = " ".join(str(text).strip().lower().split()).strip(" .!?")
    t = re.sub(r"^(hey lumi|ok lumi|lumi|please)\s+", "", t)
    t = re.sub(r"\s+please$", "", t)
    if not t or len(t) > 140 or len(t.split()) > 18:
        return None
    if re.search(r"\b(nest|thermostat|temperature|temp)\b", t):
        m = re.fullmatch(r"(?:set|change) (?:the )?(nest|thermostat|temperature|.+? thermostat)(?: temperature)? (?:to|at) (\d{2}(?:\.\d+)?)\s*(f|c|degrees?|fahrenheit|celsius)?", t)
        if m:
            word = (m.group(3) or "").lower()
            unit = "f" if word.startswith("f") else "c" if word.startswith("c") else ""
            return {"action": "set_temperature", "target": m.group(1).strip(), "level": float(m.group(2)), "unit": unit}
        m = re.fullmatch(r"(?:check|what'?s|what is|how'?s|how is) (?:the )?(nest|thermostat|temperature|temp)(?: doing| at| now)?", t)
        if m:
            return {"action": "status", "target": "thermostat", "level": None, "unit": ""}
        return None
    m = re.fullmatch(r"(?:turn|switch|put) (on|off) (?:the |my |all )?(.*)", t)
    if m:
        target = re.sub(r"^(the |my |all )+", "", (m.group(2) or "").strip()).strip() or "lights"
        return {"action": "off" if m.group(1) == "off" else "on", "target": target, "level": None, "unit": ""}
    m = re.fullmatch(r"(?:dim|brighten) (?:the |my )?(.+?) (?:to|at) (\d{1,3})\s*(?:%|percent)?", t)
    if m:
        return {"action": "dim", "target": m.group(1).strip(), "level": int(m.group(2)), "unit": ""}
    m = re.fullmatch(r"set (?:the |my )?(.+?) (?:to|at) (\d{1,3})\s*(?:%|percent)", t)
    if m:
        return {"action": "dim", "target": m.group(1).strip(), "level": int(m.group(2)), "unit": ""}
    return None


def _score(dev, target):
    nt = _norm(target)
    best = 0
    for n in [dev.get("name"), dev.get("room")] + list(dev.get("aliases") or []):
        nn = _norm(n or "")
        if not nn:
            continue
        if nn == nt:
            best = max(best, 3)
        elif nt and (nt in nn or nn in nt):
            best = max(best, 2)
    return best


def _thermo_fallback():
    name = config.env("GOOGLE_SDM_DEVICE_NAME")
    if name and _sdm_ready():
        return [{"name": "nest", "type": "thermostat", "protocol": "google_sdm", "device_name": name,
                 "aliases": ["thermostat", "nest"]}]
    eid = config.env("HA_THERMOSTAT")
    if eid and _ha_ready():
        return [{"name": "thermostat", "type": "thermostat", "protocol": "homeassistant", "entity_id": eid}]
    return []


def _ha(method, path, body=None):
    url = config.env("HA_URL").rstrip("/") + path
    r = requests.request(method, url, headers={"Authorization": "Bearer " + config.env("HA_TOKEN"),
                                               "Content-Type": "application/json"}, json=body, timeout=15)
    if not r.ok:
        raise RuntimeError(f"Home Assistant {r.status_code}: {r.text[:160]}")
    if not r.content:
        return {"ok": True}
    try:
        return r.json()
    except ValueError:
        return {"ok": True}


def _ha_devices_from_states(nt):
    states = _ha("get", "/api/states")
    if not isinstance(states, list):
        return []
    picked = []
    for s in states:
        eid = s.get("entity_id") or ""
        if not eid.startswith(("light.", "switch.", "climate.")):
            continue
        friendly = _norm((s.get("attributes") or {}).get("friendly_name") or eid)
        if nt in {"light", "lights", "all lights"} and eid.startswith("light."):
            take = True
        else:
            take = bool(nt) and (nt in friendly or friendly in nt)
        if take:
            kind = "thermostat" if eid.startswith("climate.") else "light"
            picked.append({"name": (s.get("attributes") or {}).get("friendly_name") or eid, "type": kind,
                           "protocol": "homeassistant", "entity_id": eid})
    return picked


def resolve(target, action):
    devices = load_devices()
    nt = _norm(target or "")
    if nt in {"light", "lights", "all lights", "all the lights"} and action in {"on", "off", "status"}:
        hits = [d for d in devices if (d.get("type") or "light") == "light"]
        if hits:
            return hits
    ranked = [( _score(d, nt), d) for d in devices]
    ranked = [(s, d) for s, d in ranked if s]
    if ranked:
        top = max(s for s, _ in ranked)
        return [d for s, d in ranked if s == top]
    thermoish = action in {"set_temperature", "status"} and (nt in {"thermostat", "nest", "temperature", "temp", ""} or "thermo" in nt or "nest" in nt)
    if thermoish:
        fb = _thermo_fallback()
        if fb:
            return fb
    if not devices and _ha_ready() and action in {"on", "off", "dim", "status"}:
        try:
            return _ha_devices_from_states(nt)
        except Exception:
            return []
    return []


def execute(cmd):
    action = (cmd.get("action") or "status").lower()
    if action == "list":
        devs = public_devices()
        if not devs:
            return _fail(HELP)
        names = ", ".join(d.get("name") or d.get("entity_id") or "device" for d in devs)
        return {"ok": True, "say": "Configured devices: " + names + ".", "devices": devs}
    if action == "discover":
        info = discover(include_secrets=False)
        return {"ok": True, "say": " ".join(info["notes"])[:500], **info}
    target = cmd.get("target") or ("thermostat" if action == "set_temperature" else "lights")
    level = cmd.get("level")
    if action == "dim" and level is not None:
        level = max(0, min(100, int(float(level))))
        cmd = dict(cmd, level=level)
    hits = resolve(target, action)
    if not hits:
        known = ", ".join(d.get("name") or "?" for d in load_devices()) or "none"
        tail = "" if load_devices() else " " + HELP
        return _fail(f"I don't have a device matching {target}. Configured: {known}.{tail}")
    says, ok = [], True
    for d in hits:
        res = _apply(d, cmd)
        says.append(res.get("say") or res.get("error") or "Done.")
        ok = ok and bool(res.get("ok"))
    return {"ok": ok, "say": " ".join(says)}


def _apply(dev, cmd):
    try:
        proto = _proto(dev)
        if proto == "tuya":
            return _tuya(dev, cmd)
        if proto == "homeassistant":
            if not _ha_ready():
                return _fail("Set HA_URL and HA_TOKEN in .env. In Home Assistant: Profile, Security, long-lived access tokens.")
            eid = dev.get("entity_id") or ""
            if dev.get("type") == "thermostat" or eid.startswith("climate."):
                return _ha_climate(dev, cmd)
            return _ha_light(dev, cmd)
        if proto == "google_sdm":
            return _sdm_apply(dev, cmd)
        if proto == "webhook":
            return _webhook(dev, cmd)
        return _fail(f"Unknown smart-home protocol '{proto}'.")
    except Exception as e:
        return _fail(f"{dev.get('name') or 'Device'} failed: {e}"[:300])


def _open_tuya(mod, dev):
    ctor = getattr(mod, "Device", None) or mod.OutletDevice
    d = ctor(dev["id"], dev.get("ip") or "Auto", dev["local_key"])
    if hasattr(d, "set_version"):
        d.set_version(float(dev.get("version") or 3.3))
    if hasattr(d, "set_socketTimeout"):
        d.set_socketTimeout(4)
    return d


def _set_dps(d, mapping):
    if hasattr(d, "set_multiple_values"):
        try:
            return d.set_multiple_values(mapping, nowait=False)
        except TypeError:
            return d.set_multiple_values(mapping)
    last = None
    for k, v in mapping.items():
        if isinstance(v, bool):
            last = d.set_status(v, int(k))
        else:
            last = d.set_value(int(k), v)
    return last


def _tuya_error(r):
    if isinstance(r, dict) and (r.get("Error") or r.get("Err")):
        return str(r.get("Error") or r.get("Err"))[:180]
    return ""


def _tuya_local(dev, cmd):
    import tinytuya
    d = _open_tuya(tinytuya, dev)
    sw = int(dev.get("switch_dps") or 1)
    action = cmd.get("action")
    name = dev.get("name") or "light"
    if action == "status":
        st = d.status() if hasattr(d, "status") else {}
        err = _tuya_error(st)
        if err:
            raise RuntimeError(err)
        return {"ok": True, "say": f"{name} is reachable on the local network."}
    if action == "off":
        r = d.turn_off(sw)
        say = f"Turned off {name}."
    elif action == "dim":
        val = max(10, min(1000, int(float(cmd["level"]) * 10)))
        r = _set_dps(d, {str(sw): True, str(int(dev.get("bright_dps") or 22)): val})
        say = f"Set {name} to {int(cmd['level'])} percent."
    else:
        r = d.turn_on(sw)
        say = f"Turned on {name}."
    err = _tuya_error(r)
    if err:
        raise RuntimeError(err)
    return {"ok": True, "say": say}


def _tuya(dev, cmd):
    if not dev.get("id"):
        return _fail(f"{dev.get('name') or 'That light'} needs an id in smarthome_devices.json.")
    try:
        return _tuya_local(dev, cmd)
    except ImportError:
        if _tuya_cloud_ready():
            return _tuya_cloud(dev, cmd)
        return _fail("Local Tuya control needs tinytuya (`pip install tinytuya`) or Tuya Cloud keys "
                     "(TUYA_CLOUD_ACCESS_ID and TUYA_CLOUD_ACCESS_SECRET) in .env.")
    except Exception as e:
        if _tuya_cloud_ready():
            cloud = _tuya_cloud(dev, cmd)
            if cloud.get("ok"):
                return cloud
        return _fail(f"Couldn't reach {dev.get('name') or 'that light'} ({e}). Check ip, local_key, and version.")


def _tuya_host():
    return _TUYA_HOSTS.get(config.env("TUYA_CLOUD_REGION", "us").lower(), _TUYA_HOSTS["us"])


def _tuya_sign(method, path, body, token, t):
    client, secret = config.env("TUYA_CLOUD_ACCESS_ID"), config.env("TUYA_CLOUD_ACCESS_SECRET")
    payload = body if isinstance(body, str) else (json.dumps(body, separators=(",", ":")) if body else "")
    sha = hashlib.sha256(payload.encode()).hexdigest()
    sts = f"{method.upper()}\n{sha}\n\n{path}"
    msg = client + (token or "") + str(t) + sts
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest().upper()


def _tuya_request(method, path, body=None, token=None):
    t = str(int(time.time() * 1000))
    raw = "" if body is None else json.dumps(body, separators=(",", ":"))
    headers = {"client_id": config.env("TUYA_CLOUD_ACCESS_ID"), "sign": _tuya_sign(method, path, raw, token, t),
               "t": t, "sign_method": "HMAC-SHA256", "Content-Type": "application/json"}
    if token:
        headers["access_token"] = token
    r = requests.request(method, _tuya_host() + path, headers=headers, data=raw or None, timeout=20)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"Tuya cloud returned {r.status_code}") from None
    if not data.get("success", False):
        raise RuntimeError(str(data.get("msg") or data)[:200])
    return data.get("result") if data.get("result") is not None else data


def _tuya_token():
    if _ttok["v"] and time.time() < _ttok["exp"]:
        return _ttok["v"], _ttok["uid"]
    result = _tuya_request("GET", "/v1.0/token?grant_type=1")
    _ttok["v"] = result.get("access_token", "")
    _ttok["uid"] = result.get("uid", "")
    _ttok["exp"] = time.time() + max(60, min(int(result.get("expire_time") or 3600), 3600) - 30)
    if not _ttok["v"]:
        raise RuntimeError("Tuya cloud did not return an access token.")
    return _ttok["v"], _ttok["uid"]


def _tuya_cloud(dev, cmd):
    if not _tuya_cloud_ready():
        return _fail("Tuya Cloud is not configured.")
    token, _uid = _tuya_token()
    action, name = cmd.get("action"), dev.get("name") or "light"
    dev_id = dev["id"]
    if action == "status":
        _tuya_request("GET", f"/v1.0/devices/{dev_id}/status", token=token)
        return {"ok": True, "say": f"{name} is reachable through Tuya Cloud."}
    codes = [dev["switch_code"]] if dev.get("switch_code") else ["switch_led", "switch_1", "switch"]
    last = "Tuya cloud command failed."
    for code in codes:
        commands = [{"code": code, "value": action != "off"}]
        if action == "dim":
            commands.append({"code": dev.get("bright_code") or "bright_value_v2",
                             "value": max(10, min(1000, int(float(cmd["level"]) * 10)))})
        try:
            _tuya_request("POST", f"/v1.0/devices/{dev_id}/commands", {"commands": commands}, token=token)
        except RuntimeError as e:
            last = str(e)
            if dev.get("switch_code"):
                break
            continue
        if action == "dim":
            say = f"Set {name} to {int(cmd['level'])} percent."
        elif action == "off":
            say = f"Turned off {name}."
        else:
            say = f"Turned on {name}."
        return {"ok": True, "say": say}
    return _fail(last)


def _ha_light(dev, cmd):
    eid, name, action = dev["entity_id"], dev.get("name") or dev["entity_id"], cmd.get("action")
    if action == "status":
        st = _ha("get", "/api/states/" + eid)
        return {"ok": True, "say": f"{name} is {st.get('state', 'unknown')}."}
    if action == "off":
        _ha("post", "/api/services/light/turn_off", {"entity_id": eid})
        return {"ok": True, "say": f"Turned off {name}."}
    body = {"entity_id": eid}
    if action == "dim":
        body["brightness_pct"] = int(cmd["level"])
    _ha("post", "/api/services/light/turn_on", body)
    if action == "dim":
        return {"ok": True, "say": f"Set {name} to {int(cmd['level'])} percent."}
    return {"ok": True, "say": f"Turned on {name}."}


def _ha_temp_value(level, unit):
    want = config.env("HA_TEMP_UNIT", "c").lower()
    if want.startswith("f"):
        if (unit or "").lower().startswith("f") or float(level) > 45:
            return round(float(level), 1)
        return round(float(level) * 9 / 5 + 32, 1)
    return round(_celsius(level, unit), 1)


def _ha_climate(dev, cmd):
    eid = dev.get("entity_id") or config.env("HA_THERMOSTAT")
    if not eid:
        return _fail("Set entity_id on the thermostat, or HA_THERMOSTAT in .env.")
    if cmd.get("action") == "status" or cmd.get("level") is None:
        st = _ha("get", "/api/states/" + eid)
        cur = (st.get("attributes") or {}).get("current_temperature", st.get("state"))
        return {"ok": True, "say": f"The thermostat reads {cur} degrees."}
    _ha("post", "/api/services/climate/set_temperature",
        {"entity_id": eid, "temperature": _ha_temp_value(cmd["level"], cmd.get("unit"))})
    return {"ok": True, "say": f"I set the thermostat to {_temp_phrase(cmd['level'], cmd.get('unit'))}."}


def _google_token():
    if _gtok["v"] and time.time() - _gtok["t"] < 2400:
        return _gtok["v"]
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": config.env("GOOGLE_SDM_CLIENT_ID"),
        "client_secret": config.env("GOOGLE_SDM_CLIENT_SECRET"),
        "refresh_token": config.env("GOOGLE_SDM_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }, timeout=20)
    if not r.ok:
        raise RuntimeError("Google token refresh failed. Check the GOOGLE_SDM_* values in .env. " + r.text[:140])
    _gtok["v"] = r.json().get("access_token", "")
    _gtok["t"] = time.time()
    if not _gtok["v"]:
        raise RuntimeError("Google did not return an access token.")
    return _gtok["v"]


def _sdm_device(device_name):
    r = requests.get("https://smartdevicemanagement.googleapis.com/v1/" + device_name.lstrip("/"),
                     headers={"Authorization": "Bearer " + _google_token()}, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Nest read failed ({r.status_code}). Check GOOGLE_SDM_DEVICE_NAME.")
    return r.json()


def _sdm_cmd(device_name, command, params):
    r = requests.post("https://smartdevicemanagement.googleapis.com/v1/" + device_name.lstrip("/") + ":executeCommand",
                      headers={"Authorization": "Bearer " + _google_token(), "Content-Type": "application/json"},
                      json={"command": command, "params": params}, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Nest command failed ({r.status_code}): {r.text[:160]}")
    return r.json() if r.content else {}


def _sdm_apply(dev, cmd):
    name = dev.get("device_name") or dev.get("sdm_name") or config.env("GOOGLE_SDM_DEVICE_NAME")
    if not name:
        return _fail("Nest needs device_name (enterprises/PROJECT/devices/ID) in smarthome_devices.json or GOOGLE_SDM_DEVICE_NAME.")
    if not _sdm_ready():
        return _fail("Google Nest is not configured. Set GOOGLE_SDM_PROJECT_ID, GOOGLE_SDM_CLIENT_ID, "
                     "GOOGLE_SDM_CLIENT_SECRET, and GOOGLE_SDM_REFRESH_TOKEN. Steps are in the README.")
    if (dev.get("type") or "") == "camera" or "CAMERA" in (dev.get("sdm_type") or ""):
        return {"ok": True, "say": f"{dev.get('name') or 'The Nest camera'} is linked. I don't open a live video feed."}
    action = cmd.get("action")
    if action in {"on", "off", "dim"}:
        return _fail("That Nest device isn't a light. I can check it or set the temperature.")
    if action != "set_temperature" or cmd.get("level") is None:
        data = _sdm_device(name)
        temp = ((data.get("traits") or {}).get("sdm.devices.traits.Temperature") or {}).get("ambientTemperatureCelsius")
        if temp is None:
            return _fail("I couldn't read a temperature from that Nest device.")
        return {"ok": True, "say": f"The thermostat is {float(temp):.1f} degrees Celsius, about {round(float(temp) * 9 / 5 + 32)} Fahrenheit."}
    data = _sdm_device(name)
    mode = ((data.get("traits") or {}).get("sdm.devices.traits.ThermostatMode") or {}).get("mode") or "HEAT"
    c = round(_celsius(cmd["level"], cmd.get("unit")), 1)
    if mode == "COOL":
        _sdm_cmd(name, "sdm.devices.commands.ThermostatTemperatureSetpoint.SetCool", {"coolCelsius": c})
    elif mode == "HEATCOOL":
        _sdm_cmd(name, "sdm.devices.commands.ThermostatTemperatureSetpoint.SetRange",
                 {"heatCelsius": c, "coolCelsius": round(min(32, c + 1.5), 1)})
    else:
        _sdm_cmd(name, "sdm.devices.commands.ThermostatTemperatureSetpoint.SetHeat", {"heatCelsius": c})
    return {"ok": True, "say": f"I set the thermostat to {_temp_phrase(cmd['level'], cmd.get('unit'))}."}


def _webhook(dev, cmd):
    url = dev.get("webhook") or config.env("HA_WEBHOOK_URL")
    if not url and config.env("HA_URL") and config.env("HA_WEBHOOK_ID"):
        url = config.env("HA_URL").rstrip("/") + "/api/webhook/" + config.env("HA_WEBHOOK_ID")
    if not url:
        return _fail("Set HA_WEBHOOK_URL, or HA_URL and HA_WEBHOOK_ID, for webhook devices.")
    r = requests.post(url, json={"action": cmd.get("action"), "target": dev.get("name"), "level": cmd.get("level"),
                                 "entity_id": dev.get("entity_id")}, timeout=15)
    if not r.ok:
        return _fail(f"Webhook returned {r.status_code}.")
    return {"ok": True, "say": f"Sent {cmd.get('action')} for {dev.get('name') or 'home'}."}


def _lan_scan():
    import tinytuya
    found = tinytuya.deviceScan(verbose=False)
    rows = []
    if isinstance(found, dict):
        for ip, info in found.items():
            if isinstance(info, dict):
                rows.append({"ip": info.get("ip") or ip, "id": info.get("gwId") or info.get("id"),
                             "version": info.get("version")})
    return rows


def discover(include_secrets=False):
    """LAN scan plus optional cloud/Nest/HA listings. local_key is never included."""
    notes = ["Tuya LAN scan does not include local keys. Use the Tuya IoT portal or `python -m tinytuya wizard`, then paste id, ip, and local_key into smarthome_devices.json."]
    tuya = []
    try:
        import tinytuya  # noqa: F401
    except ImportError:
        notes.append("Optional: pip install tinytuya  for local LAN control and discovery. Tuya Cloud fallback works without it.")
    else:
        try:
            tuya = _lan_scan()
        except Exception as e:
            notes.append(f"Tuya LAN scan failed: {e}")
    cloud = []
    if _tuya_cloud_ready():
        try:
            token, uid = _tuya_token()
            res = _tuya_request("GET", f"/v1.0/users/{uid}/devices", token=token) if uid else []
            rows = res if isinstance(res, list) else (res.get("devices") or [] if isinstance(res, dict) else [])
            for d in rows:
                if not isinstance(d, dict):
                    continue
                item = {"id": d.get("id"), "name": d.get("name"), "category": d.get("category"), "ip": d.get("ip")}
                if include_secrets and d.get("local_key"):
                    item["local_key"] = d["local_key"]
                cloud.append({k: v for k, v in item.items() if v})
        except Exception as e:
            notes.append(f"Tuya cloud list failed: {e}")
    google, ha = [], []
    if _sdm_ready():
        try:
            proj = config.env("GOOGLE_SDM_PROJECT_ID")
            r = requests.get(f"https://smartdevicemanagement.googleapis.com/v1/enterprises/{proj}/devices",
                             headers={"Authorization": "Bearer " + _google_token()}, timeout=20)
            r.raise_for_status()
            for d in r.json().get("devices") or []:
                google.append({"device_name": d.get("name"), "type": d.get("type")})
        except Exception as e:
            notes.append(f"Google SDM list failed: {e}")
    if _ha_ready():
        try:
            for s in _ha("get", "/api/states") or []:
                eid = (s or {}).get("entity_id") or ""
                if eid.startswith(("light.", "switch.", "climate.", "camera.")):
                    ha.append({"entity_id": eid, "name": (s.get("attributes") or {}).get("friendly_name"), "state": s.get("state")})
        except Exception as e:
            notes.append(f"Home Assistant list failed: {e}")
    if not tuya and not cloud and not google and not ha:
        notes.append(HELP)
    return {"ok": True, "tuya_lan": tuya, "tuya_cloud": cloud, "google": google, "home_assistant": ha, "notes": notes}
