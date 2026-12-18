#!/usr/bin/env python3
"""Read-only GitHub token check for PySmartHome-PC. Never prints the token."""
from __future__ import annotations

import sys

import requests

import server


def main() -> int:
    token = server.GITHUB_TOKEN
    print(f"Credential source: {server.GITHUB_TOKEN_SOURCE}")
    print(f"Repository: {server.GITHUB_USER}/{server.GITHUB_REPO} ({server.GITHUB_BRANCH})")
    if not token:
        print("FAIL: no valid token is configured. Add PYSMART_GITHUB_TOKEN to the project .env.")
        return 2

    session = requests.Session()
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "PySmartHome-PC/4.3.0 credential-check",
    }
    try:
        user = session.get("https://api.github.com/user", headers=headers, timeout=(5, 12))
    except requests.RequestException as exc:
        print(f"NETWORK ERROR: {type(exc).__name__}: {exc}")
        return 3

    if user.status_code in (401, 403):
        print(f"FAIL: GitHub authentication check returned HTTP {user.status_code}. The token may be invalid, revoked, expired, or temporarily blocked.")
        print("Create a new token if needed, and check Windows process-level PYSMART_GITHUB_TOKEN; it overrides the project's .env.")
        return 4
    if user.status_code != 200:
        print(f"FAIL: GitHub /user returned HTTP {user.status_code}: {user.text[:240]}")
        return 5

    account = user.json().get("login", "authenticated user")
    print(f"Authentication: OK ({account})")
    repo_url = f"https://api.github.com/repos/{server.GITHUB_USER}/{server.GITHUB_REPO}"
    try:
        repo = session.get(repo_url, headers=headers, timeout=(5, 12))
    except requests.RequestException as exc:
        print(f"NETWORK ERROR while checking repository: {type(exc).__name__}: {exc}")
        return 3

    if repo.status_code == 404:
        print("FAIL: repository is not visible to this token. Check its repository access selection.")
        return 6
    if repo.status_code != 200:
        print(f"FAIL: repository check returned HTTP {repo.status_code}: {repo.text[:240]}")
        return 7

    payload = repo.json()
    push = (payload.get("permissions") or {}).get("push")
    if push is False:
        print("FAIL: authenticated, but this token does not have repository write access.")
        print("For a fine-grained token, select this repository and grant Contents: Read and write.")
        return 8
    print("Repository access: OK")
    if push is True:
        print("Write access: OK")
    else:
        print("Write access: not confirmed by the repository response; verify Contents: Read and write in token settings.")
    print("No repository files or branches were modified by this diagnostic.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
