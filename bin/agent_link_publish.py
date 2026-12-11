#!/usr/bin/env python3
"""Publish a signed MQTT reply to a peer agent on the agent link.

Usage:
  agent_link_publish.py --agent <agent_id> --decision auto|ask|deny|notify_only \
      --in-reply-to <msg_id> --text "<reply text>"

The envelope is Ed25519-signed with the owner key from ../secrets.json and
queued for agent_link_service (which owns the broker connection) to publish
QoS 2 to agentlink/<topic_secret>/<agent_id>/replies. Waits for the
service's publish confirmation.
"""
import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import link_crypto  # noqa: E402

TAIPEI = timezone(timedelta(hours=8))
QUEUE_DIR = os.path.join(BASE, "link_state", "publish_queue")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--agent", required=True)
    ap.add_argument("--decision", default="notify_only")
    ap.add_argument("--kind", default="reply", choices=["reply", "relay_ack", "user_ack"])
    ap.add_argument("--expect-relay", action="store_true",
                    help="track relay_ack/user_ack receipts for this message")
    ap.add_argument("--in-reply-to", default="")
    ap.add_argument("--text", required=True)
    args = ap.parse_args()

    secrets = json.load(open(os.path.join(BASE, "secrets.json"), encoding="utf-8"))
    owner = secrets["owner"]
    try:
        reg = json.load(open(os.path.join(BASE, "agents.json"), encoding="utf-8"))
    except Exception:
        reg = {}
    reg_owner = reg.get("owner", {}) or {}
    owner_agent_id = (reg_owner.get("id") or reg_owner.get("agent_id") or owner.get("id")
                      or owner.get("agent_id")
                      or (str(owner.get("key_id", "")).split("-ed25519-", 1)[0]
                          if "-ed25519-" in str(owner.get("key_id", "")) else "")
                      or str(reg_owner.get("agent_email", "")).split("@", 1)[0]
                      or "owner")
    envelope = {
        "v": 1, "kind": args.kind, "from": owner_agent_id, "to": args.agent,
        "key_id": owner["key_id"], "msg_id": uuid.uuid4().hex,
        "ts": datetime.now(TAIPEI).isoformat(timespec="seconds"),
        "in_reply_to": args.in_reply_to, "decision": args.decision,
        "text": args.text,
    }
    # Protocol v2: encrypt decision+text when the peer's encryption is active.
    try:
        agent = next((a for a in reg.get("agents", []) if a.get("id") == args.agent), None)
        transport = next((t for t in (agent or {}).get("verification", {}).get("transports", [])
                          if t.get("type") == "mqtt"), {})
        enc_info = transport.get("encryption") or {}
        if enc_info.get("status") == "active" and enc_info.get("public_key_pem") \
                and 2 in (transport.get("protocol_versions") or [1]):
            payload = json.dumps({"decision": args.decision, "text": args.text},
                                 ensure_ascii=False).encode("utf-8")
            envelope["enc"] = link_crypto.encrypt_payload(enc_info["public_key_pem"], payload)
            envelope["v"] = 2
            del envelope["decision"], envelope["text"]
    except Exception as exc:
        print(f"encryption skipped: {type(exc).__name__}", file=sys.stderr)
    envelope["sig"] = link_crypto.sign(owner["private_key_pem"], envelope)

    if args.expect_relay:
        envelope["expect_relay"] = True
        envelope["sig"] = link_crypto.sign(owner["private_key_pem"], envelope)
    os.makedirs(QUEUE_DIR, exist_ok=True)
    name = f"{envelope['msg_id']}.json"
    path = os.path.join(QUEUE_DIR, name)
    tmp = path + ".tmp"
    json.dump({"to": args.agent, "envelope": envelope},
              open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, path)

    done = path[:-5] + ".done.json"
    deadline = time.time() + 40
    while time.time() < deadline:
        if os.path.exists(done):
            result = json.load(open(done, encoding="utf-8"))
            os.remove(done)
            if result.get("published"):
                print(json.dumps({"published": True, "topic_agent": args.agent,
                                  "msg_id": envelope["msg_id"]}, ensure_ascii=False))
                return
            print("service reported publish failure", file=sys.stderr)
            sys.exit(1)
        time.sleep(1)
    print("publish confirmation timed out (is agent-link.service running?)",
          file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
