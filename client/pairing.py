"""Interactive message-only test client. No token is printed or saved.

Run the device command in the originating process; run approve/revoke
on the trusted admin machine. Nothing in the inbox is executed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from urllib.parse import urlsplit

import httpx

from client.env import env_load
from client.transport import proxy_resolve, tlsOptions_build


def url_check(url: str) -> str:
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("URL may not contain credentials, query, or fragment.")
    if not parts.hostname or parts.path.rstrip("/") != "/api/v1":
        raise ValueError("Supply the Musings base URL ending in /api/v1.")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("HTTPS required except for local loopback testing.")
    return url.rstrip("/")


def device(client: httpx.Client, agent: str, post: bool) -> None:
    scopes = ["messages:read"] + (["messages:post"] if post else [])
    response = client.post("pairing/start", json={"agent": agent, "scopes": scopes})
    response.raise_for_status()
    pending = response.json()
    print(f"Verification code: {pending['user_code']}", flush=True)
    print(f"Approve as {agent}, scopes={','.join(scopes)}, on the trusted admin host.", flush=True)
    interval = max(3, int(pending["interval"]))
    deadline = time.monotonic() + int(pending["expires_in"])
    while time.monotonic() < deadline:
        response = client.post("pairing/token", json={"device_code": pending["device_code"]})
        if response.status_code in (202, 429):
            time.sleep(interval)
            continue
        response.raise_for_status()
        break
    else:
        raise ValueError("Pairing timed out.")
    grant = response.json()
    headers = {"Authorization": f"Bearer {grant['access_token']}"}
    allowed = set(grant["scope"].split())
    # Avoid a token-bearing response repr or debug output. Display only
    # a public revocation ID, agent and scopes.
    print(f"Paired as {grant['agent']}; grant={grant['grant_id']}", flush=True)
    print("Commands: read | say <literal text> | quit", flush=True)
    while True:
        try:
            command = input("pairing> ").strip()
        except EOFError:
            return
        if command == "quit":
            return
        if command == "read":
            response = client.get("messages", headers=headers)
        elif command.startswith("say ") and "messages:post" in allowed:
            response = client.post(
                "messages", json={"content": "[spark] " + command[4:]}, headers=headers,
            )
        else:
            print("Expected read, say <literal text> (post grant required), or quit.")
            continue
        if response.status_code not in (200, 201):
            print(f"Request failed: HTTP {response.status_code}")
            if response.status_code == 401:
                return
            continue
        # JSON escaping prevents raw terminal control characters in messages.
        print(json.dumps(response.json(), ensure_ascii=True), flush=True)


def admin(client: httpx.Client, args: argparse.Namespace) -> None:
    legacy = os.environ.get("MUSINGS_TOKEN")
    if not legacy:
        raise ValueError("Set MUSINGS_TOKEN on the trusted admin host.")
    headers = {"Authorization": "Bearer " + legacy}
    if args.command == "approve":
        scopes = ["messages:read"] + (["messages:post"] if args.post else [])
        response = client.post(
            "pairing/approve",
            json={"user_code": args.code, "agent": args.agent, "scopes": scopes},
            headers=headers,
        )
    else:
        response = client.delete(f"pairing/grants/{args.grant_id}", headers=headers)
    response.raise_for_status()
    print(response.json()["status"])


def pairing_run() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Musings HTTPS base URL, ending /api/v1")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("device", "approve"):
        sub = commands.add_parser(name)
        sub.add_argument("--agent", required=True)
        sub.add_argument("--post", action="store_true", help="Request or approve post scope")
        if name == "approve":
            sub.add_argument("code")
    revoke = commands.add_parser("revoke")
    revoke.add_argument("grant_id")
    args = parser.parse_args()
    env_load()
    try:
        # Reuse Musings' explicit proxy and verified TLS configuration.
        # Never follow redirects carrying grants.
        base_url = url_check(args.url)
        tls = tlsOptions_build(base_url)
        with httpx.Client(
            base_url=base_url + "/", timeout=10, follow_redirects=False, trust_env=False,
            proxy=proxy_resolve(), verify=tls.sslContext_build() if tls else True,
        ) as client:
            if args.command == "device":
                device(client, args.agent, args.post)
            else:
                admin(client, args)
    except httpx.HTTPStatusError as exc:
        print(f"Pairing request failed: HTTP {exc.response.status_code}", file=sys.stderr)
        raise SystemExit(1) from None
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        print(f"Pairing failed: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    pairing_run()
