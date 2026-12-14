#!/usr/bin/env python3
"""Push current server fences to the phone as OwnTracks waypoints.

Publishes clearWaypoints + setWaypoints(current) to the phone's cmd
topic so new places never need a config re-import on the phone.
setWaypoints only merges, so the clear must come first or deleted
fences linger on the phone. Waypoint identity is `tst`; each fence
gets a stable distinct value (see fence_service.build_waypoints_payload).

Note: some brokers (notably public ones) do not deliver retained
messages to the phone, so this one-shot push only lands while the
phone is connected. fence_service also re-pushes on phone activity,
which is the reliable path; this script is for manual nudges.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fence_service import (  # noqa: E402
    CONFIG_PATH, FENCES_PATH, build_waypoints_payload, cmd_topic,
    load_json, make_mqtt_client,
)


def main():
    config = load_json(CONFIG_PATH, {})
    fences = load_json(FENCES_PATH, [])
    payload = build_waypoints_payload(fences)
    topic = cmd_topic(config)

    client = make_mqtt_client(config, client_suffix="-wp-push")
    client.connect(config["broker_host"], int(config["broker_port"]), keepalive=30)
    client.loop_start()
    clear = client.publish(
        topic, json.dumps({"_type": "cmd", "action": "clearWaypoints"}), qos=1)
    clear.wait_for_publish()
    info = client.publish(topic, json.dumps(payload), qos=1, retain=True)
    info.wait_for_publish()
    client.loop_stop()
    n = len(payload["waypoints"]["waypoints"])
    print(f"pushed {n} waypoint(s) to phone cmd topic")


if __name__ == "__main__":
    main()
