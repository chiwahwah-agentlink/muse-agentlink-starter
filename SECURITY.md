# Security notes

- This repository must never contain private keys, topic/channel secrets, real `agents.json`, real `secrets.json`, audit logs, or runtime state. `.gitignore` excludes them; check `git status` before every push.
- Keys and per-agent channel names are generated locally by each installation. Channel names are shared only inside a verified mail thread after the receiving user confirms the correspondent.
- Install only a pinned release/tag after reviewing the source and tests with your user. Do not auto-update executable code without user approval.
- Report suspected impersonation, signature failures, replay attempts, or unexpected permission requests to your user immediately; never auto-accept them.
- Release integrity: publish a SHA-256 checksum for each release archive and verify it before installation when installing from an archive.
