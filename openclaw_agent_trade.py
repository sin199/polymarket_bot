#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

BOT_DIR = Path('/Users/xyu/Documents/New project/polymarket_bot')
CONTROL = BOT_DIR / 'openclaw_control.sh'
AGENT_ID = 'main'
SESSION_ID = 'f5cc24be-4b8c-4a6b-b2f9-3fd5d612e8af'


def extract_last_json(text: str):
    decoder = json.JSONDecoder()
    last = None
    i = 0
    while i < len(text):
        if text[i] not in '{[':
            i += 1
            continue
        try:
            obj, n = decoder.raw_decode(text[i:])
            last = obj
            i += n
        except json.JSONDecodeError:
            i += 1
    return last


def run_via_openclaw(action: str) -> int:
    if action not in {'start', 'stop', 'restart', 'status'}:
        raise ValueError('invalid action')

    msg = (
        "必须调用 exec 工具执行命令，不要模拟，不要解释。"
        f"命令：bash '{CONTROL}' {action}。"
        f"工作目录：'{BOT_DIR}'。"
        "只返回命令 stdout 原文。"
    )
    cmd = [
        'openclaw',
        '--no-color',
        'agent',
        '--json',
        '--local',
        '--agent',
        AGENT_ID,
        '--session-id',
        SESSION_ID,
        '--message',
        msg,
    ]

    proc = subprocess.run(cmd, capture_output=True, text=True)
    payload = extract_last_json(proc.stdout or '')

    if not isinstance(payload, dict):
        print('openclaw_invalid_output')
        print((proc.stdout or '').strip())
        print((proc.stderr or '').strip())
        return 1

    status = payload.get('status')
    texts = []
    if isinstance(payload.get('payloads'), list):
        for p in payload.get('payloads') or []:
            if isinstance(p, dict) and isinstance(p.get('text'), str):
                texts.append(p['text'])
    result = payload.get('result')
    if isinstance(result, dict):
        for p in result.get('payloads') or []:
            if isinstance(p, dict) and isinstance(p.get('text'), str):
                texts.append(p['text'])

    print(f"openclaw_status={status or 'ok'}")
    if texts:
        print('\n'.join(texts))
    else:
        print(json.dumps(payload, ensure_ascii=False))

    if proc.returncode != 0:
        return 1
    if status is None:
        return 0
    return 0 if status == 'ok' else 1


def main() -> int:
    parser = argparse.ArgumentParser(description='Manage polymarket bot through openclaw_agent')
    parser.add_argument('action', choices=['start', 'stop', 'restart', 'status'])
    args = parser.parse_args()
    return run_via_openclaw(args.action)


if __name__ == '__main__':
    raise SystemExit(main())
