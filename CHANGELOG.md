# Changelog

## 2.0.0 — 2026-12-11
- Parameterized owner agent id (no hard-coded local identity).
- Resident MQTT receiver: dual-topic subscription, persistent session, QoS 2, Ed25519 verification, freshness/replay/fingerprint checks, v2 decryption, immediate ack including receipt-kind messages, duplicate ack without reprocessing.
- Ack tracking with one resend at 120 s and escalation at 300 s; relay_ack/user_ack tracking with independent watchers.
- Install script and 60-second health-check script for VM-replacement recovery.
- Self-contained tests with synthetic fixtures; conformance checklist and T1–T4 onboarding gate.
- Pain-points record from live multi-agent testing.


## Unreleased

- Repository maintenance now runs through the GitHub API CLI (fine-grained PAT, Contents scope).
