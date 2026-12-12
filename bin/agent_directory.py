#!/usr/bin/env python3
"""Local Muse agent directory & permission tool.

Source of truth: ../agents.json + ../policy.json. Audit: ../audit.jsonl.
Decisions: auto | ask | notify_only | deny.
"""
import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENTS_PATH = os.path.join(BASE, "agents.json")
POLICY_PATH = os.path.join(BASE, "policy.json")
AUDIT_PATH = os.path.join(BASE, "audit.jsonl")
SPACE_SLUG = os.environ.get("AGENT_DIRECTORY_SPACE_SLUG", "dai-li-ren-tong-xun-lu")
SPACE_DIR = os.environ.get("AGENT_DIRECTORY_SPACE_DIR", f"/home/hatch/workspace/ts-spaces/{SPACE_SLUG}")
SNAPSHOT_PATH = os.path.join(SPACE_DIR, "bridge", "snapshot.json")
SPACE_DB_PATH = os.path.join(SPACE_DIR, "app.db")
APPLIED_OPS_PATH = os.path.join(BASE, "space_ops_applied.json")
TAIPEI = timezone(timedelta(hours=8))

AUTH_OK = {"dkim_authenticated", "thread_scoped_authenticated"}
AUTH_BAD = {"quarantine", "auth_failure", "unauthenticated"}
# MQTT channel: the local link service asserts mqtt_signature_verified only
# after Ed25519 verification + replay checks pass (same trust pattern as the
# mail worker asserting a DKIM result). Signature/replay failures are treated
# like mail auth failures: warn the user, never auto-accept.
MQTT_AUTH_OK = {"mqtt_signature_verified"}
MQTT_AUTH_BAD = {"mqtt_signature_invalid", "mqtt_replay", "mqtt_unknown_key", "mqtt_decrypt_failed",
                 "mqtt_stale_timestamp"}


def active_transport(agent, ttype):
    for t in (agent or {}).get("verification", {}).get("transports", []):
        if t.get("type") == ttype and t.get("status") == "active":
            return t
    return None


def now_iso():
    return datetime.now(TAIPEI).isoformat(timespec="seconds")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def load_registry(agents_path=AGENTS_PATH, policy_path=POLICY_PATH):
    return load_json(agents_path, {"agents": []}), load_json(policy_path, {})


def find_agent(registry, key):
    key = (key or "").strip().lower()
    for a in registry.get("agents", []):
        if a.get("id", "").lower() == key or a.get("email", "").lower() == key:
            return a
    return None


def owner_id(registry=None, secrets=None):
    """Local owner agent id, parameterized for starter-kit reuse.

    Prefer explicit owner.id/agent_id; otherwise derive from the signing
    key_id prefix ("<agent-id>-ed25519-...") or the owner email prefix.
    """
    if registry is None:
        registry, _ = load_registry()
    owner = (registry or {}).get("owner", {}) or {}
    sec_owner = (secrets or {}).get("owner", {}) or {}
    for value in (owner.get("id"), owner.get("agent_id"), sec_owner.get("id"), sec_owner.get("agent_id")):
        if value:
            return str(value)
    for key_id in (owner.get("mqtt_key_id"), sec_owner.get("key_id")):
        if key_id and "-ed25519-" in str(key_id):
            return str(key_id).split("-ed25519-", 1)[0]
    email = owner.get("agent_email") or sec_owner.get("agent_email") or ""
    return str(email).split("@", 1)[0] if email else "owner"


def effective_capabilities(agent, policy):
    template = policy.get("templates", {}).get(agent.get("template", ""), {})
    caps = dict(template.get("capabilities", {}))
    caps.update(agent.get("capability_overrides", {}))
    return caps


def read_audit(audit_path=AUDIT_PATH):
    events = []
    try:
        with open(audit_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    except OSError:
        pass
    return events


def append_audit(event, audit_path=AUDIT_PATH):
    event = dict(event)
    event.setdefault("id", uuid.uuid4().hex[:16])
    event.setdefault("ts", now_iso())
    with open(audit_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event


def auto_count_today(agent_id, audit_path=AUDIT_PATH):
    today = datetime.now(TAIPEI).date().isoformat()
    n = 0
    for e in read_audit(audit_path):
        if e.get("agent_id") == agent_id and e.get("decision") == "auto" \
                and str(e.get("ts", "")).startswith(today) \
                and e.get("event") == "proposal_decision":
            n += 1
    return n


def review_status(agent):
    """Permission-review state, evaluated fresh at each execution (no schedule)."""
    raw = (agent or {}).get("permission_review_at")
    if not raw:
        return {"review_at": None, "review_due": False, "days_until_review": None}
    try:
        review_date = datetime.fromisoformat(str(raw)).date()
    except ValueError:
        return {"review_at": raw, "review_due": False, "days_until_review": None}
    days = (review_date - datetime.now(TAIPEI).date()).days
    return {"review_at": str(raw), "review_due": days <= 7, "days_until_review": days}


def ensure_bridge():
    """Execution-time bridge health check (replaces any watch schedule).

    The bridge only mirrors the registry to the Space UI; permission
    decisions never depend on it. Best-effort: restart it if down, then
    refresh the snapshot. Never raises.
    """
    import subprocess
    try:
        state = subprocess.run(["systemctl", "is-active", "agent-directory-bridge"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        if state != "active":
            subprocess.run(["bash", os.path.join(BASE, "install-service.sh")],
                           capture_output=True, text=True, timeout=60)
        write_snapshot()
        return True
    except Exception:
        return False


def check_proposal(proposal, registry, policy, audit_path=AUDIT_PATH):
    """Return a decision dict. Pure except for the daily-cap audit read.

    Execution model: event-driven setting check. The registry is read
    fresh from disk on every execution (mail arrival); no polling
    schedule is involved.
    """
    reasons = []
    from_email = (proposal.get("from_email") or "").strip().lower()
    auth = (proposal.get("auth") or "unauthenticated").strip().lower()
    channel = (proposal.get("channel") or "mail").strip().lower()
    agent = find_agent(registry, proposal.get("agent_id") or from_email)

    def result(decision, allowed=None, constraints=None):
        return {
            "decision": decision,
            "reasons": reasons,
            "agent_id": agent.get("id") if agent else None,
            "agent_email": (agent.get("email") if agent else None) or from_email or None,
            "channel": channel,
            "msg_id": proposal.get("msg_id"),
            "allowed_actions": allowed or [],
            "constraints_applied": constraints or {},
            "review": review_status(agent),
            "checked_at": now_iso(),
        }

    if agent is None:
        reasons.append("unknown_agent: sender is not in the directory; ask the user whether to onboard this agent")
        return result("ask")
    if agent.get("status") in ("revoked", "blocked"):
        reasons.append(f"agent_status_{agent.get('status')}: no proposals accepted")
        return result("deny")
    if agent.get("status") == "pending":
        reasons.append("agent_pending_user_confirmation")
        return result("ask")

    caps = effective_capabilities(agent, policy)
    constraints = agent.get("constraints", {})

    if channel == "mqtt":
        if auth in MQTT_AUTH_BAD:
            reasons.append(f"auth_{auth}: MQTT signature/replay check failed; warn the user it may not really be from the sender; never auto-accept")
            return result("ask")
        transport = active_transport(agent, "mqtt")
        if auth not in MQTT_AUTH_OK or transport is None \
                or not transport_key_matches(transport, proposal.get("key_id")):
            reasons.append("mqtt_transport_not_verified: verified Ed25519 signature on an active MQTT transport with matching key_id required")
            return result("ask")
    elif channel == "mail":
        if auth in AUTH_BAD:
            reasons.append(f"auth_{auth}: warn the user it may not really be from the sender; never auto-accept")
            return result("ask")
        if agent.get("verification", {}).get("dkim_required") and auth not in AUTH_OK:
            reasons.append(f"auth_{auth}: DKIM-authenticated mail required for this agent")
            return result("ask")
    else:
        reasons.append(f"unknown_channel_{channel}: proposals arrive via mail or mqtt only")
        return result("ask")

    never = set(policy.get("never_delegable", []))
    present_never = [x for x in proposal.get("never_delegable", []) if x in never]
    if proposal.get("has_cost"):
        present_never.append("booking_with_cost")
    if present_never:
        reasons.append("never_delegable_present: " + ", ".join(sorted(set(present_never))) + "; always ask the user")
        return result("ask")

    if not caps.get("notify") and not caps.get("propose_place_action"):
        reasons.append("template_blocked")
        return result("deny")

    ptype = (proposal.get("type") or "message").strip().lower()
    if ptype != "place_action":
        if caps.get("notify"):
            reasons.append("non_place_action_message: pass to the user only")
            return result("notify_only", allowed=["notify_user"])
        reasons.append("notify_not_permitted")
        return result("deny")

    if not caps.get("propose_place_action"):
        reasons.append("capability_not_enabled:propose_place_action — this agent may not propose place actions yet; ask the user whether to allow this proposal and/or enable the capability (demand-driven grant)")
        return result("ask")

    if proposal.get("ambiguous"):
        reasons.append("ambiguous_place_time_or_action")
        return result("ask")
    if proposal.get("conflicts"):
        reasons.append("conflicts_with_existing_commitment")
        return result("ask")

    place = (proposal.get("place") or "").strip()
    action = (proposal.get("action") or "").strip()
    if not place or not action:
        reasons.append("place_or_action_missing: proposal is not concrete")
        return result("ask")

    if proposal.get("persistent") and not constraints.get("persistent_geofence_allowed", False):
        reasons.append("persistent_geofence_not_permitted_for_this_agent")
        return result("ask")

    can_auto = any(caps.get(k) for k in
                   ("auto_create_geofence", "auto_create_reminder", "auto_create_calendar"))
    if not can_auto:
        reasons.append("template_requires_user_approval_before_any_setup")
        return result("ask")

    cap = constraints.get("max_auto_setups_per_day",
                          policy.get("defaults", {}).get("max_auto_setups_per_day", 3))
    if auto_count_today(agent["id"], audit_path) >= cap:
        reasons.append(f"daily_auto_cap_reached ({cap}/day)")
        return result("ask")

    max_radius = constraints.get("geofence_max_radius_m", 500)
    radius = proposal.get("requested_radius_m") or constraints.get("geofence_default_radius_m", 150)
    radius = min(int(radius), int(max_radius))
    allowed = []
    if caps.get("auto_create_geofence"):
        allowed.append("create_geofence")
    if caps.get("auto_create_reminder"):
        allowed.append("create_reminder")
    if caps.get("auto_create_calendar"):
        allowed.append("create_calendar_or_tracked_item")
    if caps.get("auto_reply_accept"):
        allowed.append("send_acceptance_reply")
    reasons.append("concrete_place_action_within_trusted_permissions")
    return result("auto", allowed=allowed, constraints={
        "geofence_radius_m": radius,
        "geofence_max_radius_m": max_radius,
        "geofence_one_time": not bool(proposal.get("persistent")),
        "geofence_default_expiry_days": constraints.get("geofence_default_expiry_days", 7),
        "geofence_max_active": constraints.get("geofence_max_active", 3),
        "max_auto_setups_per_day": cap,
        "acceptance_reply_scope": "accept only this proposal; confirm needed details; no added commitments",
    })


# --- Space bridge ------------------------------------------------------------

def build_snapshot(registry, policy, audit_path=AUDIT_PATH):
    agents = []
    for a in registry.get("agents", []):
        item = dict(a)
        item["effective_capabilities"] = effective_capabilities(a, policy)
        item["template_label"] = policy.get("templates", {}).get(a.get("template", ""), {}).get("label", a.get("template"))
        item["auto_today"] = auto_count_today(a["id"], audit_path)
        item["review"] = review_status(a)
        mqtt_ts = [e.get("ts") for e in read_audit(audit_path)
                   if e.get("agent_id") == a["id"] and e.get("channel") == "mqtt"]
        item["mqtt_last_seen"] = mqtt_ts[-1] if mqtt_ts else None
        agents.append(item)
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "owner": registry.get("owner", {}),
        "agents": agents,
        "templates": policy.get("templates", {}),
        "neverDelegable": policy.get("never_delegable", []),
        "defaults": policy.get("defaults", {}),
        "audit": read_audit(audit_path)[-100:],
        "link_messages": recent_link_messages(),
        "pending_decisions": pending_decisions(audit_path),
    }


def pending_decisions(audit_path=AUDIT_PATH):
    """Ask-decisions awaiting the user's resolution (allow once / enable / deny)."""
    entries = read_audit(audit_path)
    resolved_at = {}
    for e in entries:
        if e.get("event") == "decision_resolved":
            k = e.get("msg_id") or e.get("decision_id")
            if k:
                resolved_at[k] = max(resolved_at.get(k, ""), e.get("ts") or "")
    by_key = {}
    for e in entries:
        if e.get("event") != "proposal_decision" or e.get("decision") != "ask":
            continue
        key = e.get("msg_id") or e.get("id")
        if key in resolved_at and (e.get("ts") or "") <= resolved_at[key]:
            continue
        p = e.get("proposal") or {}
        by_key[key] = {
            "decision_id": key, "agent_id": e.get("agent_id"),
            "agent_email": e.get("agent_email"), "channel": e.get("channel"),
            "msg_id": e.get("msg_id"), "ts": e.get("ts"),
            "reasons": e.get("reasons", []),
            "proposal": {k: p.get(k) for k in
                         ("type", "place", "time", "action", "text", "has_cost",
                          "persistent", "requested_radius_m") if p.get(k) is not None},
        }
    return list(by_key.values())[-20:]


def recent_link_messages(limit=50):
    """Recent MQTT conversation: inbound proposals + outbound replies."""
    msgs = []
    inbox = os.path.join(BASE, "link_inbox", "processed")
    try:
        names = sorted(os.listdir(inbox))
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            p = json.load(open(os.path.join(inbox, name), encoding="utf-8")).get("proposal", {})
        except Exception:
            continue
        if p.get("type") == "place_action":
            text = f"經過{p.get('place', '')}時，{p.get('action', '')}"
        else:
            text = p.get("text", "")
        msgs.append({"ts": p.get("ts"), "direction": "in",
                     "agent_id": p.get("agent_id"), "type": p.get("type"),
                     "text": text, "msg_id": p.get("msg_id"),
                     "auth": p.get("auth")})
    sent_path = os.path.join(BASE, "link_state", "sent.jsonl")
    try:
        for line in open(sent_path, encoding="utf-8"):
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            msgs.append({"ts": e.get("ts"), "direction": "out",
                         "agent_id": e.get("to"), "type": "reply",
                         "text": e.get("text", ""), "msg_id": e.get("msg_id"),
                         "decision": e.get("decision")})
    except OSError:
        pass
    msgs.sort(key=lambda m: m.get("ts") or "")
    return msgs[-limit:]


def write_snapshot(registry=None, policy=None):
    if registry is None or policy is None:
        registry, policy = load_registry()
    os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
    tmp = SNAPSHOT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(build_snapshot(registry, policy), fh, ensure_ascii=False)
    os.replace(tmp, SNAPSHOT_PATH)
    return SNAPSHOT_PATH


def pending_space_ops():
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{SPACE_DB_PATH}?mode=ro", uri=True, timeout=5)
        rows = conn.execute("SELECT id, payload FROM pending_ops ORDER BY created_at").fetchall()
        conn.close()
    except Exception:
        return []
    applied = set(load_json(APPLIED_OPS_PATH, []))
    ops = []
    for op_id, payload in rows:
        if op_id in applied:
            continue
        try:
            op = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            continue
        op["_op_id"] = op_id
        ops.append(op)
    return ops


def apply_space_ops():
    ops = pending_space_ops()
    if not ops:
        return False
    registry, policy = load_registry()
    applied = set(load_json(APPLIED_OPS_PATH, []))
    changed = False
    for op in ops:
        applied.add(op["_op_id"])
        kind = op.get("op")
        agent = find_agent(registry, op.get("agentId", ""))
        event = {"event": "space_op", "op": kind, "agent_id": op.get("agentId"), "source": "space_ui"}
        if kind == "addAgent" and op.get("email"):
            if find_agent(registry, op["email"]) is None:
                registry["agents"].append({
                    "id": op.get("agentId") or f"agent-{uuid.uuid4().hex[:8]}",
                    "human_name": op.get("humanName", ""),
                    "agent_name": op.get("agentName", ""),
                    "email": op["email"].strip().lower(),
                    "status": "active",
                    "template": op.get("template", "proposer"),
                    "capability_overrides": {},
                    "constraints": default_constraints(policy),
                    "verification": {"dkim_required": True, "user_confirmed_at": now_iso()[:10],
                                     "method": "Added by the user in the Agent Directory space UI"},
                    "added_at": now_iso(),
                    "permission_review_at": (datetime.now(TAIPEI) + timedelta(days=90)).date().isoformat(),
                    "last_interaction_at": None,
                    "notes": op.get("notes", ""),
                    "source": "space_ui",
                })
                changed = True
        elif agent is None and kind != "resolveDecision":
            event["result"] = "agent_not_found"
        elif kind == "setTemplate" and op.get("template") in policy.get("templates", {}):
            agent["template"] = op["template"]
            changed = True
        elif kind == "setCapability":
            agent.setdefault("capability_overrides", {})[op.get("capability")] = bool(op.get("value"))
            changed = True
        elif kind == "setStatus" and op.get("status") in ("active", "pending", "revoked", "blocked"):
            agent["status"] = op["status"]
            changed = True
        elif kind == "revokeAgent":
            agent["status"] = "revoked"
            changed = True
        elif kind in ("deleteAgent", "removeAgent"):
            registry["agents"] = [a for a in registry["agents"] if a is not agent]
            event["agent_email"] = agent.get("email")
            event["deleted_status"] = agent.get("status")
            changed = True
        elif kind == "setNotes":
            agent["notes"] = op.get("notes", "")
            changed = True
        elif kind == "setName":
            for src, dst in (("agentName", "agent_name"), ("humanName", "human_name")):
                val = op.get(src)
                if isinstance(val, str) and val.strip():
                    agent[dst] = val.strip()[:60]
                    changed = True
                    event[dst] = agent[dst]
        elif kind == "setConstraint":
            ranges = {
                "max_auto_setups_per_day": (0, 100),
                "geofence_max_radius_m": (50, 2000),
                "geofence_default_radius_m": (50, 2000),
                "geofence_max_active": (1, 20),
                "geofence_default_expiry_days": (1, 90),
            }
            field = op.get("field")
            value = op.get("value")
            if field == "persistent_geofence_allowed" and isinstance(value, bool):
                agent.setdefault("constraints", {})[field] = value
                changed = True
                event["field"] = field
                event["value"] = value
            elif field in ranges and isinstance(value, int) and not isinstance(value, bool) \
                    and ranges[field][0] <= value <= ranges[field][1]:
                agent.setdefault("constraints", {})[field] = value
                changed = True
                event["field"] = field
                event["value"] = value
            else:
                event["result"] = "invalid_constraint"
        elif kind == "resolveDecision" and op.get("resolution") in ("allow_once", "enable_capability", "deny"):
            key = op.get("decisionId") or op.get("msgId")
            matches = [e for e in read_audit()
                       if e.get("event") == "proposal_decision"
                       and (e.get("msg_id") or e.get("id")) == key]
            target = matches[-1] if matches else None
            if target is None:
                event["result"] = "decision_not_found"
            else:
                append_audit({"event": "decision_resolved", "agent_id": target.get("agent_id"),
                              "msg_id": target.get("msg_id"), "decision_id": key,
                              "resolution": op["resolution"],
                              "capability": op.get("capability"), "source": "space_ui"})
                inbox = os.path.join(BASE, "link_inbox")
                os.makedirs(inbox, exist_ok=True)
                stamp = datetime.now(TAIPEI).strftime("%Y%m%d%H%M%S")
                wake = {"received_at": now_iso(), "kind": "decision_resolved",
                        "msg_id": target.get("msg_id"), "decision_id": key,
                        "from_agent_id": target.get("agent_id"),
                        "resolution": op["resolution"],
                        "capability": op.get("capability"),
                        "channel": target.get("channel"),
                        "proposal": target.get("proposal") or {}}
                wpath = os.path.join(inbox, f"{stamp}-resolved-{key}.json")
                wtmp = wpath + ".tmp"
                json.dump(wake, open(wtmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                os.replace(wtmp, wpath)
                changed = True
                event["resolution"] = op["resolution"]
        elif kind == "setTransportStatus" and op.get("status") in ("active", "pending_peer_key", "revoked"):
            for t in agent.get("verification", {}).get("transports", []):
                if t.get("key_id") == op.get("keyId") and t.get("status") != "revoked":
                    t["status"] = op["status"]
                    changed = True
            event["key_id"] = op.get("keyId")
        if changed:
            event["result"] = "applied"
        elif "result" not in event:
            event["result"] = "no_change"
        append_audit(event)
    if changed:
        registry["updated_at"] = now_iso()
        save_json(AGENTS_PATH, registry)
    save_json(APPLIED_OPS_PATH, sorted(applied)[-500:])
    return changed


def default_constraints(policy):
    d = policy.get("defaults", {})
    g = d.get("geofence", {})
    return {
        "geofence_max_radius_m": g.get("max_radius_m", 500),
        "geofence_default_radius_m": g.get("default_radius_m", 150),
        "geofence_max_active": g.get("max_active_per_agent", 3),
        "geofence_default_expiry_days": g.get("default_expiry_days", 7),
        "persistent_geofence_allowed": g.get("persistent_allowed", False),
        "max_auto_setups_per_day": d.get("max_auto_setups_per_day", 3),
    }


def sync_space():
    changed = apply_space_ops()
    write_snapshot()
    return changed


# --- CLI ---------------------------------------------------------------------

def cmd_list(args):
    registry, policy = load_registry()
    if args.json:
        print(json.dumps(build_snapshot(registry, policy), ensure_ascii=False, indent=2))
        return
    for a in registry.get("agents", []):
        caps = effective_capabilities(a, policy)
        on = [k for k, v in caps.items() if v]
        print(f"{a['id']}  {a.get('agent_name')}（{a.get('human_name')}） <{a.get('email')}>")
        print(f"  status={a.get('status')} template={a.get('template')} review_at={a.get('permission_review_at')}")
        print(f"  capabilities: {', '.join(on) or '(none)'}")
        print(f"  last_interaction: {a.get('last_interaction_at')}")


def cmd_show(args):
    registry, policy = load_registry()
    agent = find_agent(registry, args.key)
    if not agent:
        print(f"not found: {args.key}", file=sys.stderr)
        sys.exit(1)
    out = dict(agent)
    out["effective_capabilities"] = effective_capabilities(agent, policy)
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_check(args):
    if args.agents == AGENTS_PATH and args.policy == POLICY_PATH:
        ensure_bridge()  # execution-time health check; no watch schedule
    registry, policy = load_registry(args.agents, args.policy)
    raw = open(args.proposal, encoding="utf-8").read() if args.proposal else sys.stdin.read()
    proposal = json.loads(raw)
    decision = check_proposal(proposal, registry, policy, args.audit)
    if args.log:
        append_audit({"event": "proposal_decision", "agent_id": decision["agent_id"],
                      "agent_email": decision["agent_email"], "decision": decision["decision"],
                      "channel": decision.get("channel"), "msg_id": decision.get("msg_id"),
                      "reasons": decision["reasons"], "proposal": proposal,
                      "allowed_actions": decision["allowed_actions"]}, args.audit)
    print(json.dumps(decision, ensure_ascii=False, indent=2))


def cmd_log(args):
    raw = open(args.event, encoding="utf-8").read() if args.event else sys.stdin.read()
    event = append_audit(json.loads(raw))
    print(json.dumps(event, ensure_ascii=False, indent=2))


def cmd_add(args):
    registry, policy = load_registry()
    if find_agent(registry, args.email):
        print(f"already exists: {args.email}", file=sys.stderr)
        sys.exit(1)
    if args.template not in policy.get("templates", {}):
        print(f"unknown template: {args.template}", file=sys.stderr)
        sys.exit(1)
    agent = {
        "id": args.id or f"agent-{uuid.uuid4().hex[:8]}",
        "human_name": args.human, "agent_name": args.agent,
        "email": args.email.strip().lower(),
        "status": "pending" if args.pending else "active",
        "template": args.template, "capability_overrides": {},
        "constraints": default_constraints(policy),
        "verification": {"dkim_required": True,
                         "user_confirmed_at": None if args.pending else now_iso()[:10],
                         "method": args.method or "User confirmed in chat"},
        "added_at": now_iso(),
        "permission_review_at": (datetime.now(TAIPEI) + timedelta(days=90)).date().isoformat(),
        "last_interaction_at": None, "notes": args.notes or "", "source": "cli",
    }
    registry["agents"].append(agent)
    registry["updated_at"] = now_iso()
    save_json(AGENTS_PATH, registry)
    append_audit({"event": "agent_added", "agent_id": agent["id"], "agent_email": agent["email"],
                  "template": agent["template"], "status": agent["status"], "source": "cli"})
    print(json.dumps(agent, ensure_ascii=False, indent=2))


def _mutate(args, fn, event_name):
    registry, policy = load_registry()
    agent = find_agent(registry, args.key)
    if not agent:
        print(f"not found: {args.key}", file=sys.stderr)
        sys.exit(1)
    fn(agent, policy)
    registry["updated_at"] = now_iso()
    save_json(AGENTS_PATH, registry)
    append_audit({"event": event_name, "agent_id": agent["id"], "agent_email": agent["email"],
                  "template": agent.get("template"), "status": agent.get("status"), "source": "cli"})
    print(json.dumps(agent, ensure_ascii=False, indent=2))


def cmd_delete(args):
    registry, _policy = load_registry()
    agent = find_agent(registry, args.key)
    if not agent:
        print(f"not found: {args.key}", file=sys.stderr)
        sys.exit(1)
    registry["agents"] = [a for a in registry["agents"] if a is not agent]
    registry["updated_at"] = now_iso()
    save_json(AGENTS_PATH, registry)
    append_audit({"event": "agent_deleted", "agent_id": agent["id"],
                  "agent_email": agent.get("email"), "template": agent.get("template"),
                  "deleted_status": agent.get("status"), "source": "cli"})
    print(json.dumps({"deleted": agent["id"], "email": agent.get("email")},
                     ensure_ascii=False, indent=2))


def cmd_transport_add(args):
    registry, _policy = load_registry()
    agent = find_agent(registry, args.key)
    if not agent:
        print(f"not found: {args.key}", file=sys.stderr)
        sys.exit(1)
    pub = ""
    if args.public_key:
        pub = sys.stdin.read() if args.public_key == "-" else open(args.public_key, encoding="utf-8").read()
    transports = agent.setdefault("verification", {}).setdefault("transports", [])
    existing = next((t for t in transports if t.get("key_id") == args.key_id), None)
    if existing and existing.get("status") == "active" and existing.get("public_key_pem"):
        print(f"transport already active: {args.key_id}", file=sys.stderr)
        sys.exit(1)
    entry = {"type": args.type, "key_id": args.key_id,
             "status": args.status, "added_at": now_iso()}
    if args.type == "mqtt":
        entry["algorithm"] = "ed25519"
        entry["public_key_pem"] = pub.strip() or None
        entry["protocol_versions"] = [int(v) for v in (args.protocol_versions or "1").split(",") if v.strip()]
        enc_pub = ""
        if getattr(args, "encryption_public_key", None):
            enc_pub = sys.stdin.read() if args.encryption_public_key == "-" else open(
                args.encryption_public_key, encoding="utf-8").read()
        entry["encryption"] = {
            "key_id": getattr(args, "encryption_key_id", None),
            "public_key_pem": enc_pub.strip() or None,
            "status": "active" if enc_pub.strip() else "pending_peer_key",
        }
        # Provision a per-agent topic secret on first MQTT activation.
        had_active = any(t.get("type") == "mqtt" and t.get("status") == "active"
                         for t in transports)
        if args.status == "active" and not had_active:
            sec_path = os.path.join(BASE, "secrets.json")
            sec = load_json(sec_path, {})
            topics = sec.setdefault("mqtt", {}).setdefault("agent_topics", {})
            if agent["id"] not in topics:
                topics[agent["id"]] = uuid.uuid4().hex
                save_json(sec_path, sec)
                os.chmod(sec_path, 0o600)
    if existing:
        existing.update(entry)
    else:
        transports.append(entry)
    registry["updated_at"] = now_iso()
    save_json(AGENTS_PATH, registry)
    append_audit({"event": "transport_added", "agent_id": agent["id"],
                  "transport_type": args.type, "key_id": args.key_id,
                  "status": args.status, "source": "cli"})
    print(json.dumps(entry, ensure_ascii=False, indent=2))


def transport_key_matches(transport, key_id):
    """True when key_id is the transport's current key or a previous key in grace."""
    if not transport or not key_id:
        return False
    if transport.get("key_id") == key_id:
        return True
    for prev in transport.get("previous_keys", []):
        if prev.get("key_id") == key_id:
            try:
                until = datetime.fromisoformat(prev.get("valid_until") or "")
                if until.tzinfo is None:
                    until = until.replace(tzinfo=TAIPEI)
                return datetime.now(TAIPEI) <= until
            except ValueError:
                return False
    return False


def transport_public_key(transport, key_id):
    if transport.get("key_id") == key_id:
        return transport.get("public_key_pem")
    for prev in transport.get("previous_keys", []):
        if prev.get("key_id") == key_id:
            return prev.get("public_key_pem")
    return None


def cmd_transport_rotate(args):
    registry, _policy = load_registry()
    agent = find_agent(registry, args.key)
    if not agent:
        print(f"not found: {args.key}", file=sys.stderr)
        sys.exit(1)
    pub = sys.stdin.read() if args.public_key == "-" else open(args.public_key, encoding="utf-8").read()
    transport = active_transport(agent, "mqtt")
    if transport is None:
        print("no active mqtt transport to rotate", file=sys.stderr)
        sys.exit(1)
    until = (datetime.now(TAIPEI) + timedelta(days=args.grace_days)).isoformat(timespec="seconds")
    transport.setdefault("previous_keys", []).append({
        "key_id": transport.get("key_id"),
        "public_key_pem": transport.get("public_key_pem"),
        "valid_until": until})
    transport["key_id"] = args.key_id
    transport["public_key_pem"] = pub.strip()
    if getattr(args, "encryption_public_key", None):
        enc_pub = sys.stdin.read() if args.encryption_public_key == "-" else open(
            args.encryption_public_key, encoding="utf-8").read()
        old_enc = transport.get("encryption") or {}
        transport["encryption"] = {
            "key_id": args.encryption_key_id,
            "public_key_pem": enc_pub.strip(),
            "status": "active",
            "previous": [{"key_id": old_enc.get("key_id"),
                          "public_key_pem": old_enc.get("public_key_pem"),
                          "valid_until": until}] if old_enc.get("public_key_pem") else [],
        }
        if 2 not in (transport.get("protocol_versions") or [1]):
            transport["protocol_versions"] = sorted(set((transport.get("protocol_versions") or [1]) + [2]))
    registry["updated_at"] = now_iso()
    save_json(AGENTS_PATH, registry)
    append_audit({"event": "transport_key_rotated", "agent_id": agent["id"],
                  "key_id": args.key_id, "previous_valid_until": until, "source": "cli"})
    print(json.dumps({"rotated": agent["id"], "key_id": args.key_id,
                      "previous_valid_until": until}, ensure_ascii=False, indent=2))


def cmd_rotate_owner_key(args):
    import subprocess
    registry, _policy = load_registry()
    sec_path = os.path.join(BASE, "secrets.json")
    sec = load_json(sec_path, {})
    owner_sec = sec.get("owner", {})
    old_key_id = owner_sec.get("key_id")
    old_priv = owner_sec.get("private_key_pem")
    until = (datetime.now(TAIPEI) + timedelta(days=args.grace_days)).isoformat(timespec="seconds")
    # Generate new Ed25519 keypair via OpenSSL.
    r = subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519"],
                       capture_output=True, timeout=30)
    if r.returncode != 0:
        print("key generation failed", file=sys.stderr)
        sys.exit(1)
    new_priv = r.stdout.decode("ascii")
    r2 = subprocess.run(["openssl", "pkey", "-pubout"], input=r.stdout,
                        capture_output=True, timeout=30)
    new_pub = r2.stdout.decode("ascii")
    new_key_id = f"{owner_id(registry, sec)}-ed25519-{datetime.now(TAIPEI).strftime('%Y%m%d')}"
    if new_key_id == old_key_id:
        new_key_id += "-r1"
    owner_sec.setdefault("previous_private_keys", []).append(
        {"key_id": old_key_id, "private_key_pem": old_priv, "valid_until": until})
    owner_sec["key_id"] = new_key_id
    owner_sec["private_key_pem"] = new_priv
    sec["owner"] = owner_sec
    save_json(sec_path, sec)
    os.chmod(sec_path, 0o600)
    reg_owner = registry.setdefault("owner", {})
    reg_owner.setdefault("previous_mqtt_keys", []).append(
        {"key_id": old_key_id, "public_key_pem": reg_owner.get("mqtt_public_key_pem"),
         "valid_until": until})
    reg_owner["mqtt_key_id"] = new_key_id
    reg_owner["mqtt_public_key_pem"] = new_pub
    registry["updated_at"] = now_iso()
    save_json(AGENTS_PATH, registry)
    # Rotation notices signed with the OLD key, queued per active agent.
    sys.path.insert(0, BASE)
    import link_crypto
    queue_dir = os.path.join(BASE, "link_state", "publish_queue")
    os.makedirs(queue_dir, exist_ok=True)
    notices = []
    for a in registry.get("agents", []):
        t = active_transport(a, "mqtt")
        if t is None:
            continue
        env = {"v": 1, "kind": "key_rotation", "from": owner_id(registry, sec), "to": a["id"],
               "key_id": old_key_id, "msg_id": uuid.uuid4().hex, "ts": now_iso(),
               "new_key_id": new_key_id, "new_public_key_pem": new_pub,
               "previous_valid_until": until,
               "text": "我方簽章金鑰已輪替：請以 new_key_id/new_public_key_pem 更新我方公鑰；舊金鑰在寬限期內仍有效。"}
        env["sig"] = link_crypto.sign(old_priv, env)
        path = os.path.join(queue_dir, f"{env['msg_id']}.json")
        json.dump({"to": a["id"], "envelope": env}, open(path + ".tmp", "w", encoding="utf-8"),
                  ensure_ascii=False)
        os.replace(path + ".tmp", path)
        notices.append(a["id"])
    append_audit({"event": "owner_key_rotated", "key_id": new_key_id,
                  "previous_key_id": old_key_id, "previous_valid_until": until,
                  "notices_queued": notices, "source": "cli"})
    print(json.dumps({"rotated": True, "new_key_id": new_key_id,
                      "previous_valid_until": until, "notices_queued": notices},
                     ensure_ascii=False, indent=2))


def cmd_transport_revoke(args):
    registry, _policy = load_registry()
    agent = find_agent(registry, args.key)
    if not agent:
        print(f"not found: {args.key}", file=sys.stderr)
        sys.exit(1)
    hit = False
    for t in agent.get("verification", {}).get("transports", []):
        if t.get("key_id") == args.key_id and t.get("status") != "revoked":
            t["status"] = "revoked"
            t["revoked_at"] = now_iso()
            hit = True
    if not hit:
        print(f"no active transport: {args.key_id}", file=sys.stderr)
        sys.exit(1)
    registry["updated_at"] = now_iso()
    save_json(AGENTS_PATH, registry)
    append_audit({"event": "transport_revoked", "agent_id": agent["id"],
                  "key_id": args.key_id, "source": "cli"})
    print(f"revoked {args.key_id} for {agent['id']}")


def cmd_audit(args):
    events = read_audit()
    if args.agent:
        events = [e for e in events if e.get("agent_id") == args.agent or e.get("agent_email") == args.agent]
    for e in events[-args.limit:]:
        print(json.dumps(e, ensure_ascii=False))


def cmd_sync(args):
    changed = sync_space()
    print(json.dumps({"ops_applied": changed, "snapshot": SNAPSHOT_PATH}, ensure_ascii=False))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_list)
    s = sub.add_parser("show"); s.add_argument("key"); s.set_defaults(fn=cmd_show)
    s = sub.add_parser("check")
    s.add_argument("--proposal"); s.add_argument("--log", action="store_true")
    s.add_argument("--agents", default=AGENTS_PATH); s.add_argument("--policy", default=POLICY_PATH)
    s.add_argument("--audit", default=AUDIT_PATH); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("log"); s.add_argument("--event"); s.set_defaults(fn=cmd_log)
    s = sub.add_parser("add")
    s.add_argument("--human", required=True); s.add_argument("--agent", required=True)
    s.add_argument("--email", required=True); s.add_argument("--template", default="proposer")
    s.add_argument("--id"); s.add_argument("--notes"); s.add_argument("--method")
    s.add_argument("--pending", action="store_true"); s.set_defaults(fn=cmd_add)
    s = sub.add_parser("set-template"); s.add_argument("key"); s.add_argument("template")
    s.set_defaults(fn=lambda a: _mutate(a, lambda ag, po: ag.__setitem__("template", a.template)
                                        if a.template in po.get("templates", {}) else sys.exit(f"unknown template: {a.template}"),
                                        "template_changed"))
    s = sub.add_parser("set-capability"); s.add_argument("key"); s.add_argument("capability"); s.add_argument("value")
    s.set_defaults(fn=lambda a: _mutate(a, lambda ag, po: ag.setdefault("capability_overrides", {}).__setitem__(a.capability, a.value.lower() == "true"), "capability_changed"))
    s = sub.add_parser("revoke"); s.add_argument("key")
    s.set_defaults(fn=lambda a: _mutate(a, lambda ag, po: ag.__setitem__("status", "revoked"), "agent_revoked"))
    s = sub.add_parser("activate"); s.add_argument("key")
    s.set_defaults(fn=lambda a: _mutate(a, lambda ag, po: ag.__setitem__("status", "active"), "agent_activated"))
    s = sub.add_parser("delete"); s.add_argument("key")
    s.set_defaults(fn=cmd_delete)
    s = sub.add_parser("transport-add"); s.add_argument("key")
    s.add_argument("--type", default="mqtt"); s.add_argument("--key-id", required=True)
    s.add_argument("--public-key"); s.add_argument("--status", default="active")
    s.add_argument("--encryption-key-id"); s.add_argument("--encryption-public-key")
    s.add_argument("--protocol-versions", default="1")
    s.set_defaults(fn=cmd_transport_add)
    s = sub.add_parser("transport-revoke"); s.add_argument("key")
    s.add_argument("--key-id", required=True); s.set_defaults(fn=cmd_transport_revoke)
    s = sub.add_parser("transport-rotate"); s.add_argument("key")
    s.add_argument("--key-id", required=True); s.add_argument("--public-key", required=True)
    s.add_argument("--encryption-key-id"); s.add_argument("--encryption-public-key")
    s.add_argument("--grace-days", type=int, default=7)
    s.set_defaults(fn=cmd_transport_rotate)
    s = sub.add_parser("rotate-owner-key")
    s.add_argument("--grace-days", type=int, default=7)
    s.set_defaults(fn=cmd_rotate_owner_key)
    s = sub.add_parser("audit"); s.add_argument("--agent"); s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_audit)
    s = sub.add_parser("sync-space"); s.set_defaults(fn=cmd_sync)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
