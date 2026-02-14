#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


DEFAULT_FILES = [
    "polymarket_categories_snapshot.json",
    "polymarket_categories_snapshot.md",
    "polymarket_daily_market_snapshot.json",
    "polymarket_daily_market_snapshot.md",
    "polymarket_filtered_markets.json",
    "polymarket_filtered_markets.md",
    "polymarket_signals.json",
    "polymarket_signals.md",
    "polymarket_backtest_stats.json",
    "polymarket_backtest_stats.md",
    "history/prices_latest.json",
]


def _download(url: str, *, headers: dict[str, str] | None = None) -> bytes:
    req = Request(url, headers=headers or {"User-Agent": "polymarket-bot-sync/1.0"})
    with urlopen(req, timeout=30) as r:  # nosec - controlled URL
        return r.read()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _get_github_token(explicit: str | None) -> str | None:
    if explicit:
        tok = str(explicit).strip()
        if tok:
            return tok

    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        v = os.environ.get(k)
        if v and v.strip():
            return v.strip()

    # Local convenience: if `gh auth login` was done, this returns a PAT/token.
    try:
        out = subprocess.check_output(["gh", "auth", "token", "-h", "github.com"], text=True)  # nosec - local tool
        tok = out.strip().splitlines()[0] if out else ""
        if tok:
            return tok
    except Exception:
        pass

    return None


def _github_api_download_file(repo: str, branch: str, remote_path: str, token: str) -> bytes:
    owner, name = repo.split("/", 1)
    url = f"https://api.github.com/repos/{owner}/{name}/contents/{remote_path}?ref={branch}"
    body = _download(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "polymarket-bot-sync/1.0",
        },
    )
    meta = json.loads(body)

    if not isinstance(meta, dict) or meta.get("type") != "file":
        raise RuntimeError("GitHub API did not return a file object.")

    content = meta.get("content")
    encoding = meta.get("encoding")
    if isinstance(content, str) and encoding == "base64":
        b64 = "".join(content.splitlines())
        return base64.b64decode(b64)

    sha = meta.get("sha")
    if isinstance(sha, str) and sha:
        blob_url = f"https://api.github.com/repos/{owner}/{name}/git/blobs/{sha}"
        blob_body = _download(
            blob_url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "polymarket-bot-sync/1.0",
            },
        )
        blob = json.loads(blob_body)
        if isinstance(blob, dict) and blob.get("encoding") == "base64" and isinstance(blob.get("content"), str):
            b64 = "".join(str(blob["content"]).splitlines())
            return base64.b64decode(b64)

    download_url = meta.get("download_url")
    if isinstance(download_url, str) and download_url:
        return _download(
            download_url,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": "polymarket-bot-sync/1.0",
            },
        )

    raise RuntimeError("GitHub API response did not contain downloadable content.")


def main() -> int:
    p = argparse.ArgumentParser(description="Sync Polymarket learning artifacts from a GitHub repo to local disk.")
    p.add_argument("--repo", required=True, help="GitHub repo, e.g. owner/repo")
    p.add_argument("--branch", default="main")
    p.add_argument(
        "--path-prefix",
        default="learning",
        help="Path in the repo where artifacts live (e.g. learning or polymarket_bot/learning)",
    )
    p.add_argument(
        "--dest",
        default="learning",
        help="Local destination directory (default: ./learning relative to this script)",
    )
    p.add_argument("--files", default=",".join(DEFAULT_FILES))
    p.add_argument(
        "--token",
        default="",
        help="Optional GitHub token (only needed for private repos). Prefer leaving empty and using `gh auth login`.",
    )
    args = p.parse_args()

    repo = str(args.repo).strip()
    if "/" not in repo:
        raise SystemExit("--repo must be like owner/repo")
    branch = str(args.branch).strip() or "main"
    path_prefix = str(args.path_prefix).strip().strip("/")
    dest_dir = Path(args.dest).expanduser()
    if not dest_dir.is_absolute():
        dest_dir = Path(__file__).resolve().parent / dest_dir
    dest_dir.mkdir(parents=True, exist_ok=True)

    files: List[str] = [x.strip() for x in str(args.files).split(",") if x.strip()]
    ok = 0
    for name in files:
        remote_path = f"{path_prefix}/{name}" if path_prefix else name
        url = f"https://raw.githubusercontent.com/{repo}/{branch}/{remote_path}"
        out_path = dest_dir / name
        try:
            data = _download(url)
            via = "raw"
        except HTTPError as exc:
            # Private repos return 404 from raw.githubusercontent.com without auth; fall back to GitHub API.
            tok = _get_github_token(str(args.token).strip() or None)
            if tok:
                try:
                    data = _github_api_download_file(repo, branch, remote_path, tok)
                    via = "api"
                except Exception as exc2:
                    print(json.dumps({"ok": False, "file": name, "url": url, "error": str(exc2)}))
                    continue
            else:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "file": name,
                            "url": url,
                            "error": f"{exc} (repo may be private; run `gh auth login` or pass --token)",
                        }
                    )
                )
                continue
        except URLError as exc:
            print(json.dumps({"ok": False, "file": name, "url": url, "error": str(exc)}))
            continue
        _write_atomic(out_path, data)
        ok += 1
        print(json.dumps({"ok": True, "file": name, "url": url, "via": via, "wrote": str(out_path)}))

    if ok == 0:
        return 2
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
