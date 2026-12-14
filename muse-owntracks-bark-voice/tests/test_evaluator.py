#!/usr/bin/env python3
"""Synthetic tests for the fence evaluator (no network, no real Bark).

Self-contained: does not depend on any live fences.json contents.
Distances are set by latitude offsets from the fence centre
(1 degree latitude ~= 111,320 m). Run: python3 tests/test_evaluator.py
"""
import copy
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import fence_service as fs  # noqa: E402

CENTRE = (25.0, 121.5)
M_PER_DEG_LAT = 111320.0


def at(dist_m):
    return (CENTRE[0] + dist_m / M_PER_DEG_LAT, CENTRE[1])


def fence(fid, radius, persistent, **extra):
    f = {"id": fid, "label": fid, "lat": CENTRE[0], "lon": CENTRE[1],
         "radius_m": radius, "persistent": persistent,
         "bark_title": "t", "bark_body": "b", "enabled": True}
    f.update(extra)
    return f


sent = []
events = []


def fake_bark(title, body, sound_url=None, call=True):
    sent.append((title, body, sound_url, call))
    return {"fake": True}


def run(fences, steps):
    """steps: list of (distance_m, now_ts). Returns trigger ids per step."""
    state = {}
    out = []
    for dist, ts in steps:
        lat, lon = at(dist)
        trig = fs.evaluate(lat, lon, copy.deepcopy(fences), state,
                           bark_sender=fake_bark, event_sink=events.append,
                           now_ts=ts)
        out.append([t["fence_id"] for t in trig])
    return out


# One-time fence fires once only.
sent.clear(); events.clear()
r = run([fence("once", 150, False)],
        [(400, 0), (50, 10), (50, 20), (400, 30), (50, 4000)])
assert r == [[], ["once"], [], [], []], r
assert len(sent) == 1, sent
print("one-time fence: PASS", r)

# Boundary jitter on a persistent 700 m fence (GPS noise straddling the
# radius: 694 -> out -> 663 -> out -> 698 within minutes) fires once.
sent.clear(); events.clear()
r = run([fence("jitter", 700, True)],
        [(900, 0), (694, 60), (720, 120), (663, 180), (760, 240),
         (698, 300), (900, 360)])
assert r == [[], ["jitter"], [], [], [], [], []], r
assert len(sent) == 1, sent
print("boundary jitter hysteresis: PASS", r)

# Cooldown: leaving beyond the exit radius and re-entering within
# 30 minutes does not re-alert; after the cooldown it does.
sent.clear(); events.clear()
r = run([fence("cool", 700, True)],
        [(500, 0), (2000, 60), (500, 600), (2000, 700),
         (500, 1900), (2000, 2000), (500, 2100)])
assert r == [["cool"], [], [], [], ["cool"], [], []], r
assert len(sent) == 2, sent
print("cooldown + genuine re-entry: PASS", r)

# Small fence: exit radius is radius + 100 m.
sent.clear(); events.clear()
r = run([fence("small", 150, True)],
        [(100, 0), (240, 60), (100, 120), (260, 180), (100, 4000)])
assert r == [["small"], [], [], [], ["small"]], r
print("small-fence hysteresis: PASS", r)

# Expired fence never fires; unexpired one does.
sent.clear(); events.clear()
r = run([fence("expired", 150, False, expires_at="2000-01-01T00:00:00+00:00")],
        [(50, 1000000000)])
assert r == [[]] and not sent, r
print("expired fence: PASS", r)

# Voice fence passes sound_url through and does not loop the call ring.
sent.clear(); events.clear()
r = run([fence("voice", 150, False,
               bark_sound_url="https://example.com/clip.caf", bark_call=False)],
        [(50, 0)])
assert r == [["voice"]], r
assert sent == [("t", "b", "https://example.com/clip.caf", False)], sent
print("voice fence passthrough: PASS", r)

# Waypoint payload: enabled fences only, distinct tst per fence.
payload = fs.build_waypoints_payload(
    [fence("a", 150, False), fence("b", 300, True, enabled=False),
     fence("c", 200, True)])
wps = payload["waypoints"]["waypoints"]
assert [w["rid"] for w in wps] == ["a", "c"], wps
assert len({w["tst"] for w in wps}) == 2, wps
print("waypoint payload: PASS")

# Phone mismatch detection: stale region names trigger a re-sync.
fences = [fence("a", 150, False)]
assert fs.phone_mismatch({"_type": "location", "inregions": ["a"]}, fences) is False
assert fs.phone_mismatch({"_type": "location", "inregions": ["gone"]}, fences) is True
assert fs.phone_mismatch({"_type": "waypoints",
                          "waypoints": [{"desc": "a"}]}, fences) is False
assert fs.phone_mismatch({"_type": "waypoints", "waypoints": []}, fences) is True
print("phone mismatch: PASS")

print("ALL TESTS PASS")
