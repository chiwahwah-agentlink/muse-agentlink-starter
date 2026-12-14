#!/usr/bin/env python3
"""Send one Bark push from Muse, key held in Muse's Secure Vault.

This is the Muse variant of src/bark_send.py. The Bark device key is
registered once as a Muse custom-connector credential (see
docs/muse-integration.md); this helper only ever handles an `hsurr:`
surrogate that Muse swaps for the real key on an approved request to
the registered host. The key never appears in code, config, command
arguments, environment variables or logs.

Registration details that worked (api_key in a query parameter; a URL
path-segment placement did not get swapped in testing):

  provider:   bark-push
  auth_scheme: api_key
  placement:  query_param:device_key
  api_hosts:  [api.day.app]

The connector name defaults to custom.bark-push and can be overridden
with $BARK_CONNECTOR. Same CLI as src/bark_send.py, so fence_service
can use either through $BARK_SEND_CMD.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import read_json_response, url_with_surrogate_query_param  # noqa: E402


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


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

    payload = {"body": args.body}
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

    connector = os.environ.get("BARK_CONNECTOR", "custom.bark-push")
    url = url_with_surrogate_query_param(
        "https://api.day.app/push", connector, allowed_hosts=["api.day.app"])
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as resp:
            result = read_json_response(resp)
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", "replace")
        print(json.dumps({"http_status": err.code, "body": body[:200]}))
        sys.exit(1)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
