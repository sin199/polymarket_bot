#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


DEFAULT_FILES = [
    "polymarket_categories_snapshot.json",
    "polymarket_categories_snapshot.md",
    "polymarket_daily_market_snapshot.json",
    "polymarket_daily_market_snapshot.md",
]


def _download(url: str) -> bytes:
    with urlopen(url, timeout=30) as r:  # nosec - controlled URL
        return r.read()


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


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
        except (HTTPError, URLError) as exc:
            print(json.dumps({"ok": False, "file": name, "url": url, "error": str(exc)}))
            continue
        _write_atomic(out_path, data)
        ok += 1
        print(json.dumps({"ok": True, "file": name, "url": url, "wrote": str(out_path)}))

    if ok == 0:
        return 2
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)

