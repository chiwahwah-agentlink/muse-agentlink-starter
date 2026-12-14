#!/usr/bin/env python3
"""Drive phone regions to match server fences and verify convergence.

Listens up to 5 minutes. Whenever the phone publishes (so it is
connected right now), re-sends clearWaypoints + setWaypoints(current)
+ a waypoints query. Exits early once the phone's own waypoint list
matches the server fences. Prints only message types and region names
(no coordinates).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fence_service import (  # noqa: E402
    CONFIG_PATH, FENCES_PATH, build_waypoints_payload, cmd_topic,
    desired_descs, load_json, make_mqtt_client,
)

LISTEN_SECONDS = 300


def main():
    config = load_json(CONFIG_PATH, {})
    fences = load_json(FENCES_PATH, [])
    desired = desired_descs(fences)
    topic = cmd_topic(config)
    sub_topic = config.get("topic", "owntracks/#")

    state = {"verified": False, "last_send": 0.0, "locations": 0,
             "last_inregions": None}

    def send_sync(client):
        client.publish(topic, json.dumps(
            {"_type": "cmd", "action": "clearWaypoints"}), qos=1)
        client.publish(topic, json.dumps(build_waypoints_payload(fences)), qos=1)
        client.publish(topic, json.dumps(
            {"_type": "cmd", "action": "waypoints"}), qos=1)
        state["last_send"] = time.time()
        print(f"sent clear+set({len(desired)})+query", flush=True)

    def on_connect(client, userdata, flags, reason_code, properties=None):
        print(f"connected rc={reason_code}; desired regions={sorted(desired)}",
              flush=True)
        client.subscribe(sub_topic, qos=1)
        send_sync(client)

    def on_message(client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return
        t = payload.get("_type", "?")
        if t == "waypoints":
            descs = {w.get("desc", "?") for w in payload.get("waypoints", [])}
            print(f"PHONE WAYPOINTS: {sorted(descs)}", flush=True)
            if descs == desired:
                state["verified"] = True
                print("VERIFIED: phone regions match server fences", flush=True)
            elif time.time() - state["last_send"] > 10:
                send_sync(client)
        elif t == "transition":
            print(f"PHONE TRANSITION: {payload.get('desc', '?')} "
                  f"{payload.get('event', '?')}", flush=True)
            if time.time() - state["last_send"] > 10:
                send_sync(client)
        elif t == "location":
            state["locations"] += 1
            state["last_inregions"] = payload.get("inregions", [])
            print(f"PHONE LOCATION inregions={state['last_inregions']}", flush=True)
            if time.time() - state["last_send"] > 10:
                send_sync(client)

    client = make_mqtt_client(config, client_suffix="-wp-check")
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(config["broker_host"], int(config["broker_port"]), keepalive=30)
    client.loop_start()
    deadline = time.time() + LISTEN_SECONDS
    while time.time() < deadline and not state["verified"]:
        time.sleep(2)
    client.loop_stop()
    if state["verified"]:
        print("RESULT: VERIFIED phone regions match server fences")
    else:
        print(f"RESULT: NOT VERIFIED locations_seen={state['locations']} "
              f"last_inregions={state['last_inregions']}")


if __name__ == "__main__":
    main()
