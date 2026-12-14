#!/usr/bin/env python3
"""OwnTracks server-side geofence service with Bark alerts.

Subscribes to OwnTracks location publishes on an MQTT broker, evaluates
server-side fences from fences.json, and on an enter transition sends a
Bark push (default: horn, critical, volume 8, call mode) plus appends an
event to events.jsonl for an agent or another consumer to pick up.

Why server-side? The phone only has to publish locations. Fences can be
created, changed and expired by software on the server (for example an AI
agent) without touching the phone, and the alerting logic (hysteresis,
cooldown, expiry) lives in one place.

Config (config.json next to this file, or $OWNTRACKS_CONFIG; chmod 600):
  broker_host, broker_port, transport ("tcp" | "websockets"), ws_path,
  username, password, topic, topic_secret, owntracks_user,
  owntracks_device, client_id
See examples/config.example.json. Never commit a filled-in config.

Bark delivery, in order of preference:
  1. $BARK_SEND_CMD — an external command that accepts
     --title/--body/--sound/--sound-url/--level/--volume/--call
     (on Muse this is the custom-connector helper, so the Bark device
     key stays in Muse's Secure Vault and never touches this process).
  2. $BARK_DEVICE_KEY — direct POST to the Bark server ($BARK_SERVER,
     default https://api.day.app).

Set OWNTRACKS_DRY_RUN=1 to log Bark sends instead of sending them.
"""
import json
import math
import os
import shlex
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("OWNTRACKS_DATA_DIR", BASE)
CONFIG_PATH = os.environ.get("OWNTRACKS_CONFIG", os.path.join(DATA_DIR, "config.json"))
FENCES_PATH = os.environ.get("OWNTRACKS_FENCES", os.path.join(DATA_DIR, "fences.json"))
STATE_PATH = os.path.join(DATA_DIR, "state.json")
EVENTS_PATH = os.path.join(DATA_DIR, "events.jsonl")
LOCATIONS_PATH = os.path.join(DATA_DIR, "locations.jsonl")
DRY_RUN = os.environ.get("OWNTRACKS_DRY_RUN") == "1"
TRIGGER_COOLDOWN_S = 30 * 60


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def append_jsonl(path, record):
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def send_bark(title, body, sound_url=None, call=True):
    """Send one Bark push. Speech (sound_url) should not loop: call=False."""
    if DRY_RUN:
        print(f"[dry-run] Bark: {title} / {body} sound_url={bool(sound_url)} call={call}",
              flush=True)
        return {"dry_run": True}
    send_cmd = os.environ.get("BARK_SEND_CMD", "").strip()
    if send_cmd:
        cmd = shlex.split(send_cmd) + [
            "--title", title, "--body", body,
            "--sound", "horn", "--level", "critical", "--volume", "8",
        ]
        if sound_url:
            cmd += ["--sound-url", sound_url]
        if call:
            cmd.append("--call")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        err_last = result.stderr.strip().splitlines()[-1][:200] if result.stderr.strip() else ""
        print(f"Bark send rc={result.returncode}: {result.stdout.strip()[:200]} {err_last}",
              flush=True)
        return {"rc": result.returncode}
    device_key = os.environ.get("BARK_DEVICE_KEY", "")
    if not device_key:
        print("Bark not configured (set BARK_SEND_CMD or BARK_DEVICE_KEY)", flush=True)
        return {"rc": -1}
    payload = {
        "device_key": device_key, "title": title, "body": body,
        "sound": "horn", "level": "critical", "volume": 8,
    }
    if sound_url:
        payload["soundUrl"] = sound_url
    if call:
        payload["call"] = "1"
    server = os.environ.get("BARK_SERVER", "https://api.day.app").rstrip("/")
    request = urllib.request.Request(
        server + "/push", data=json.dumps(payload).encode(), method="POST")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:  # never log the key or the request
        print(f"Bark send failed: {type(exc).__name__}", flush=True)
        return {"rc": -1}
    print(f"Bark send code={result.get('code')}", flush=True)
    return {"rc": 0 if result.get("code") == 200 else -1}


def evaluate(lat, lon, fences, state, bark_sender=send_bark, event_sink=None,
             now_ts=None):
    """Evaluate one location against fences. Returns list of trigger events.

    Boundary jitter (GPS noise straddling the radius, firing enter/exit
    repeatedly within minutes) is absorbed two ways: hysteresis (once
    inside, only leaving beyond radius + max(100 m, 25%) counts as an
    exit) and a per-fence cooldown (a re-enter within 30 minutes of the
    last trigger is recorded as inside but does not alert again). A
    genuine later re-entry still fires.
    """
    if event_sink is None:
        event_sink = lambda rec: append_jsonl(EVENTS_PATH, rec)  # noqa: E731
    if now_ts is None:
        now_ts = time.time()
    triggers = []
    for fence in fences:
        if not fence.get("enabled", True):
            continue
        expires_at = fence.get("expires_at")
        if expires_at:
            try:
                if datetime.fromisoformat(expires_at).timestamp() <= now_ts:
                    continue
            except ValueError:
                pass
        fid = fence["id"]
        fstate = state.setdefault(fid, {"inside": False, "done": False})
        if fstate.get("done"):
            continue
        dist = haversine_m(lat, lon, fence["lat"], fence["lon"])
        was_inside = fstate.get("inside", False)
        exit_radius = fence["radius_m"] + max(100.0, fence["radius_m"] * 0.25)
        inside = dist <= (exit_radius if was_inside else fence["radius_m"])
        last_trigger = fstate.get("last_trigger_at")
        cooling_down = (last_trigger is not None
                        and now_ts - last_trigger < TRIGGER_COOLDOWN_S)
        if inside and not was_inside and not cooling_down:
            event = {
                "ts": now_iso(),
                "fence_id": fid,
                "label": fence["label"],
                "event": "enter",
                "lat": lat,
                "lon": lon,
                "distance_m": round(dist, 1),
                "action_note": fence.get("action_note", ""),
            }
            bark_sender(
                fence.get("bark_title", "地理通知"),
                fence["bark_body"],
                sound_url=fence.get("bark_sound_url"),
                call=fence.get("bark_call", True),
            )
            event_sink(event)
            triggers.append(event)
            fstate["last_trigger_at"] = now_ts
            if not fence.get("persistent", False):
                fstate["done"] = True
        fstate["inside"] = inside
    return triggers


def cmd_topic(config):
    """The phone's remote-command topic.

    Layout: owntracks/<topic_secret>/<user>/<device>/cmd. The secret
    segment keeps strangers on a shared/public broker from guessing the
    topic; on a private broker with ACLs it is defence in depth.
    """
    secret = config.get("topic_secret", "")
    user = config.get("owntracks_user", "user")
    device = config.get("owntracks_device", "phone")
    parts = ["owntracks"] + ([secret] if secret else []) + [user, device, "cmd"]
    return "/".join(parts)


# A stable, distinct waypoint identity per fence. OwnTracks keys waypoints
# by `tst`, so each fence needs its own; the base value itself is arbitrary.
WP_TST_BASE = 1700000000


def build_waypoints_payload(fences):
    waypoints = []
    for i, f in enumerate(fences):
        if not f.get("enabled", True):
            continue
        waypoints.append({
            "_type": "waypoint", "desc": f["label"], "lat": f["lat"],
            "lon": f["lon"], "rad": f["radius_m"], "rid": f["id"],
            "tst": WP_TST_BASE + i * 1000,
        })
    return {"_type": "cmd", "action": "setWaypoints",
            "waypoints": {"_type": "waypoints", "waypoints": waypoints}}


def publish_waypoint_sync(client, topic, fences):
    """Make the phone's regions match the server fences exactly.

    setWaypoints alone only merges (an empty set deletes nothing), so a
    clearWaypoints must precede it; otherwise deleted fences linger on
    the phone and keep firing OwnTracks' own enter/leave notifications.
    """
    client.publish(topic, json.dumps({"_type": "cmd", "action": "clearWaypoints"}), qos=1)
    client.publish(topic, json.dumps(build_waypoints_payload(fences)), qos=1)
    # Ask the phone to report its region list so sync can be verified.
    client.publish(topic, json.dumps({"_type": "cmd", "action": "waypoints"}), qos=1)


def desired_descs(fences=None):
    if fences is None:
        fences = load_json(FENCES_PATH, [])
    return {f["label"] for f in fences if f.get("enabled", True)}


def phone_mismatch(payload, fences=None):
    """True when the phone still holds regions the server no longer has.

    Brief background connections can miss a push, so any sign of a stale
    region (location inregions, a transition, or the phone's own waypoint
    list) re-triggers an immediate sync instead of waiting out the throttle.
    """
    desired = desired_descs(fences)
    t = payload.get("_type")
    if t == "location":
        return bool(set(payload.get("inregions") or []) - desired)
    if t == "transition":
        return payload.get("desc") not in desired
    if t == "waypoints":
        phone = {w.get("desc") for w in payload.get("waypoints", [])}
        return phone != desired
    return False


def handle_transition(payload):
    """Phone-side region enter (waypoint transition) -> trigger matching fence."""
    if payload.get("event") != "enter":
        return []
    fences = load_json(FENCES_PATH, [])
    rid = payload.get("rid", "")
    desc = payload.get("desc", "")
    fence = next((f for f in fences if f["id"] == rid), None)
    if fence is None:
        fence = next((f for f in fences if f["label"] == desc), None)
    if fence is None:
        return []
    state = load_json(STATE_PATH, {})
    state.setdefault(fence["id"], {"inside": False, "done": False})
    # Evaluate at the device's transition coordinates (fall back to the fence
    # center) and keep the inside flag: resetting it here re-triggered
    # persistent fences on every phone transition (duplicate Bark alerts).
    lat = payload.get("lat", fence["lat"])
    lon = payload.get("lon", fence["lon"])
    triggers = evaluate(lat, lon, fences, state)
    save_json(STATE_PATH, state)
    for t in triggers:
        print(f"TRIGGER {t['fence_id']} enter (transition) dist={t['distance_m']}m", flush=True)
    return triggers


def handle_location(payload):
    if payload.get("_type") == "transition":
        return handle_transition(payload)
    if payload.get("_type") != "location":
        return []
    lat, lon = payload.get("lat"), payload.get("lon")
    if lat is None or lon is None:
        return []
    append_jsonl(LOCATIONS_PATH, {
        "ts": now_iso(), "lat": lat, "lon": lon,
        "acc": payload.get("acc"), "tst": payload.get("tst"),
    })
    fences = load_json(FENCES_PATH, [])
    state = load_json(STATE_PATH, {})
    triggers = evaluate(lat, lon, fences, state)
    save_json(STATE_PATH, state)
    for t in triggers:
        print(f"TRIGGER {t['fence_id']} enter dist={t['distance_m']}m", flush=True)
    return triggers


def prune_expired_fences():
    """Remove fences past expires_at so expired one-off fences (for example
    today's road-work points) disappear instead of lingering as enabled.
    Evaluation already skips them; this cleans the file. Returns True if
    anything was removed."""
    fences = load_json(FENCES_PATH, [])
    now = datetime.now(timezone.utc)
    keep = []
    for fence in fences:
        expires_at = fence.get("expires_at")
        if expires_at:
            try:
                if datetime.fromisoformat(expires_at) <= now:
                    continue
            except ValueError:
                pass
        keep.append(fence)
    if len(keep) == len(fences):
        return False
    state = load_json(STATE_PATH, {})
    keep_ids = {f["id"] for f in keep}
    state = {k: v for k, v in state.items() if k in keep_ids}
    save_json(FENCES_PATH, keep)
    save_json(STATE_PATH, state)
    print(f"pruned {len(fences) - len(keep)} expired fence(s)", flush=True)
    return True


def make_mqtt_client(config, client_suffix=""):
    """Build a paho MQTT client from config, honouring an HTTP proxy.

    On Muse the VM egress goes through an HTTP CONNECT proxy, so MQTT
    runs over WSS (transport="websockets", ws_path="/mqtt") with the
    proxy taken from $all_proxy/$ALL_PROXY. On a plain server, use
    transport="tcp" and no proxy env.
    """
    import paho.mqtt.client as mqtt

    transport = config.get("transport", "tcp")
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=config.get("client_id", "owntracks-fence") + client_suffix,
        transport=transport,
    )
    username = config.get("username", "")
    if username:
        client.username_pw_set(username, config.get("password", ""))
    proxy_url = os.environ.get("all_proxy") or os.environ.get("ALL_PROXY")
    if proxy_url:
        import socks
        from urllib.parse import urlparse
        parsed = urlparse(proxy_url)
        client.proxy_set(
            proxy_type=socks.HTTP,
            proxy_addr=parsed.hostname,
            proxy_port=parsed.port or 3128,
            proxy_rdns=True,
            proxy_username=parsed.username,
            proxy_password=parsed.password,
        )
    client.tls_set(ca_certs=os.environ.get("SSL_CERT_FILE") or None)
    if transport == "websockets":
        client.ws_set_options(path=config.get("ws_path", "/mqtt"))
    return client


def maintenance_loop():
    while True:
        try:
            prune_expired_fences()
        except Exception as exc:  # keep the loop alive
            print(f"maintenance error: {type(exc).__name__}", flush=True)
        time.sleep(60)


def main():
    config = load_json(CONFIG_PATH, {})
    host = config.get("broker_host", "")
    if not host or host.startswith("REPLACE"):
        print("config.json not filled in yet; exiting.", flush=True)
        return 2

    def on_connect(client, userdata, flags, reason_code, properties=None):
        print(f"connected rc={reason_code}", flush=True)
        client.subscribe(config.get("topic", "owntracks/#"), qos=1)

    last_wp_push = [0.0]
    threading.Thread(target=maintenance_loop, daemon=True).start()

    def on_message(client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return
        handle_location(payload)
        # Some brokers (notably public ones) do not deliver retained cmd
        # messages, so (re)push waypoints while the phone is demonstrably
        # connected: immediately on a stale-region sign, else every 10 min.
        now = time.time()
        if payload.get("_type") in ("location", "transition", "waypoints") and (
                phone_mismatch(payload) or now - last_wp_push[0] > 600):
            last_wp_push[0] = now
            publish_waypoint_sync(client, cmd_topic(config), load_json(FENCES_PATH, []))
            print("pushed waypoints to phone (activity-triggered)", flush=True)

    while True:
        client = make_mqtt_client(config)
        client.on_connect = on_connect
        client.on_message = on_message
        try:
            client.connect(host, int(config.get("broker_port", 8883)), keepalive=60)
            client.loop_forever()
        except Exception as exc:  # reconnect with backoff; never log credentials
            print(f"mqtt error: {type(exc).__name__}; retrying in 15s", flush=True)
            time.sleep(15)


if __name__ == "__main__":
    sys.exit(main())
