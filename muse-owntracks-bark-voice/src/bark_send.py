#!/usr/bin/env python3
"""Send one Bark push notification (standalone, device key from env).

Usage:
  BARK_DEVICE_KEY=<key> bark_send.py --body TEXT [--title TEXT]
      [--sound NAME] [--sound-url URL.caf]
      [--level active|timeSensitive|passive|critical]
      [--volume 0-10] [--call] [--group NAME]

The device key is read from $BARK_DEVICE_KEY only — never pass it as a
command-line argument (it would show up in process lists and shell
history). $BARK_SERVER overrides the default https://api.day.app, for
example for a self-hosted Bark server.

On Muse, prefer muse/bark_send_muse.py instead: the key then stays in
Muse's Secure Vault and this process never sees it.

--sound-url is Bark's `soundUrl`: a public .caf URL (<=30 s, <=6 MB)
played as the notification sound, e.g. a TTS clip so the push speaks.
Pass --sound horn as the fallback if the download fails, and omit
--call for speech so it does not loop.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def build_payload(args, device_key):
    payload = {"device_key": device_key, "body": args.body}
    if args.title:
        payload["title"] = args.title
    if args.subtitle:
        payload["subtitle"] = args.subtitle
    if args.sound:
        payload["sound"] = args.sound
    if args.sound_url:
        payload["soundUrl"] = args.sound_url
    if args.level:
        payload["level"] = args.level
    if args.volume is not None:
        payload["volume"] = args.volume
    if args.call:
        payload["call"] = "1"
    if args.group:
        payload["group"] = args.group
    return payload


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--body", required=True)
    parser.add_argument("--title")
    parser.add_argument("--subtitle")
    parser.add_argument("--sound")
    parser.add_argument("--sound-url")
    parser.add_argument("--level",
                        choices=["active", "timeSensitive", "passive", "critical"])
    parser.add_argument("--volume", type=int)
    parser.add_argument("--call", action="store_true")
    parser.add_argument("--group")
    args = parser.parse_args()

    device_key = os.environ.get("BARK_DEVICE_KEY", "")
    if not device_key:
        print("BARK_DEVICE_KEY is not set", file=sys.stderr)
        sys.exit(2)
    server = os.environ.get("BARK_SERVER", "https://api.day.app").rstrip("/")
    request = urllib.request.Request(
        server + "/push",
        data=json.dumps(build_payload(args, device_key)).encode(),
        method="POST")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as err:
        # Do not echo the request; the response body has no key in it.
        print(json.dumps({"http_status": err.code,
                          "body": err.read().decode("utf-8", "replace")[:200]}))
        sys.exit(1)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
