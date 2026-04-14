#!/usr/bin/env python3
"""Generate and persist an OAuth2 user token for XMCP bookmark access."""

from __future__ import annotations

import sys

import requests

from server import OAuth2TokenManager, load_env


ME_URL = "https://api.x.com/2/users/me"


def verify_identity(access_token: str) -> dict:
    response = requests.get(
        ME_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json().get("data") or {}


def main() -> int:
    load_env()
    manager = OAuth2TokenManager()
    if not manager.configured():
        print("CLIENT_ID is required in .env before generating an OAuth2 token.", file=sys.stderr)
        return 1

    force = "--force" in sys.argv[1:]
    if force:
        manager.access_token = ""
        manager.refresh_token = ""
        manager.expires_at = None

    access_token = manager.ensure_access_token()
    identity = verify_identity(access_token)

    print("Stored OAuth2 token to .env.")
    print(f"Redirect URI: {manager.redirect_uri}")
    print(f"Scopes: {','.join(manager.scopes)}")
    if identity:
        username = identity.get("username") or "unknown"
        user_id = identity.get("id") or "unknown"
        print(f"Authenticated as @{username} ({user_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
