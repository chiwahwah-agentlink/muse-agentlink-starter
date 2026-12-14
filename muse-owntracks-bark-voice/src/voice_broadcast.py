#!/usr/bin/env python3
"""Speak a sentence to the phone through Bark's soundUrl.

Pipeline: TTS -> .caf (ffmpeg) -> upload to a public URL -> Bark push
with soundUrl=<that URL> and sound=horn as fallback. Bark downloads
the .caf before showing the notification and plays it as the alert
sound, so the phone speaks without any app being opened. Constraints
from Bark: .caf only, <=30 s, <=6 MB, URL must end in .caf (or be
served as audio/x-caf); if the download fails or takes >10 s the push
falls back to `sound`, so always send both. Downloaded sounds are
cached on-device by exact URL — use a unique filename per clip or the
phone may replay a cached older clip.

Usage:
  voice_broadcast.py "前方施工管制，請減速慢行" [--title 路況提醒]
                     [--dry-run] [--keep-file]

Configuration via environment:
  TTS_CMD          Command template with {out} and {text} placeholders.
                   Default is Muse's system TTS:
                   /opt/hatch/bin/tts speak --language zh
                       --output {out} --text {text}
                   Any TTS that writes an audio file works, e.g. Piper
                   or edge-tts wrappers.
  VOICE_UPLOAD_CMD Command template with {file} placeholder; must print
                   the public .caf URL on stdout. Use this on Muse to
                   upload through an already-approved channel (for
                   example a GitHub contents-API helper) so no approval
                   prompt interrupts a drive.
  GITHUB_TOKEN + GITHUB_REPO (owner/repo)
                   Built-in uploader: PUT the clip to
                   $GITHUB_VOICE_DIR (default "voice") on branch
                   $GITHUB_BRANCH (default "main") via the contents API
                   and use the raw.githubusercontent.com URL.
  BARK_SEND_CMD / BARK_DEVICE_KEY
                   Same delivery options as fence_service.

Privacy: the uploaded clip is reachable by anyone who has the URL, and
on a public repo by anyone at all. Only broadcast non-sensitive text
(road conditions, generic reminders), use unguessable filenames, and
clean up old clips periodically.
"""
import argparse
import base64
import json
import os
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fence_service  # noqa: E402

DEFAULT_TTS_CMD = "/opt/hatch/bin/tts speak --language zh --output {out} --text {text}"


def run_template(template, **values):
    """Run a command template; placeholders become single argv entries."""
    argv = [part.format(**values) for part in shlex.split(template)]
    return subprocess.run(argv, capture_output=True, text=True, timeout=180)


def synthesize(text, workdir):
    mp3_path = os.path.join(workdir, "clip.mp3")
    template = os.environ.get("TTS_CMD", DEFAULT_TTS_CMD)
    result = run_template(template, out=mp3_path, text=text)
    if result.returncode != 0 or not os.path.exists(mp3_path) \
            or os.path.getsize(mp3_path) == 0:
        raise RuntimeError(f"TTS failed rc={result.returncode}: "
                           f"{result.stderr.strip()[-300:]}")
    caf_path = os.path.join(workdir, "clip.caf")
    # 22.05 kHz mono IMA-ADPCM in a CAF container: small, and what Bark
    # plays reliably. Verify non-empty afterwards — an empty clip once
    # shipped as "sent" and only failed at playback time.
    conv = subprocess.run(
        ["ffmpeg", "-y", "-i", mp3_path, "-ar", "22050", "-ac", "1",
         "-c:a", "adpcm_ima_qt", caf_path],
        capture_output=True, text=True, timeout=60)
    if conv.returncode != 0 or not os.path.exists(caf_path) \
            or os.path.getsize(caf_path) == 0:
        raise RuntimeError(f"ffmpeg caf conversion failed rc={conv.returncode}")
    size = os.path.getsize(caf_path)
    if size > 6 * 1024 * 1024:
        raise RuntimeError(f"caf too large for Bark: {size} bytes (>6 MB)")
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", caf_path],
        capture_output=True, text=True, timeout=30)
    try:
        duration = float(probe.stdout.strip())
    except ValueError:
        duration = None
    if duration is not None and duration > 30:
        raise RuntimeError(f"clip too long for Bark: {duration:.1f}s (>30s); "
                           "shorten the sentence")
    return caf_path, duration


def upload_github(caf_path, filename):
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPO"]
    branch = os.environ.get("GITHUB_BRANCH", "main")
    voice_dir = os.environ.get("GITHUB_VOICE_DIR", "voice").strip("/")
    path = f"{voice_dir}/{filename}" if voice_dir else filename
    with open(caf_path, "rb") as fh:
        content = base64.b64encode(fh.read()).decode()
    body = json.dumps({"message": f"voice clip {filename}",
                       "content": content, "branch": branch}).encode()
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/contents/{path}",
        data=body, method="PUT")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=60) as response:
        response.read()
    return f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"


def upload(caf_path):
    # Unique, unguessable filename: avoids Bark's per-URL cache replaying
    # an older clip and keeps the URL from being trivially enumerable.
    filename = f"voice-{time.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(6)}.caf"
    upload_cmd = os.environ.get("VOICE_UPLOAD_CMD", "").strip()
    if upload_cmd:
        # The command receives the clip under its final filename.
        named = os.path.join(os.path.dirname(caf_path), filename)
        os.replace(caf_path, named)
        result = run_template(upload_cmd, file=named)
        url = result.stdout.strip().splitlines()[-1].strip() if result.stdout.strip() else ""
        if result.returncode != 0 or not url.startswith("http"):
            raise RuntimeError(f"VOICE_UPLOAD_CMD failed rc={result.returncode}: "
                               f"{result.stderr.strip()[-300:]}")
        return url
    if os.environ.get("GITHUB_TOKEN") and os.environ.get("GITHUB_REPO"):
        return upload_github(caf_path, filename)
    raise RuntimeError("no uploader configured: set VOICE_UPLOAD_CMD or "
                       "GITHUB_TOKEN + GITHUB_REPO")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("text", help="sentence to speak (keep it short, <=30 s)")
    parser.add_argument("--title", default="語音廣播")
    parser.add_argument("--dry-run", action="store_true",
                        help="synthesize and convert only; no upload, no Bark")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as workdir:
        caf_path, duration = synthesize(args.text, workdir)
        print(f"synthesized {os.path.getsize(caf_path)} bytes"
              + (f", {duration:.1f}s" if duration else ""))
        if args.dry_run:
            print("dry-run: skipping upload and Bark")
            return 0
        url = upload(caf_path)
        print(f"uploaded: {url}")
        # Speech must not loop: call=False. horn is the download-failure
        # fallback, so a failed clip still makes noise.
        result = fence_service.send_bark(args.title, args.text,
                                         sound_url=url, call=False)
        print(f"bark: {result}")
        return 0 if result.get("rc", 0) == 0 or result.get("dry_run") else 1


if __name__ == "__main__":
    sys.exit(main())
