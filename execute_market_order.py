#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

import requests
from dotenv import load_dotenv

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import (
    AssetType,
    BalanceAllowanceParams,
    MarketOrderArgs,
    OrderArgs,
    OrderType,
)
from py_clob_client.order_builder.constants import BUY, SELL


def _extract_last_json(text: str) -> Optional[object]:
    decoder = json.JSONDecoder()
    last = None
    i = 0
    while i < len(text):
        if text[i] not in "{[":
            i += 1
            continue
        try:
            obj, n = decoder.raw_decode(text[i:])
            last = obj
            i += n
        except json.JSONDecodeError:
            i += 1
    return last


def _env(project_root: Path) -> Dict[str, str]:
    load_dotenv(project_root / ".env")
    import os

    out: Dict[str, str] = {}
    for k in [
        "POLYMARKET_HOST",
        "POLYMARKET_CHAIN_ID",
        "POLYMARKET_PRIVATE_KEY",
        "POLYMARKET_SIGNATURE_TYPE",
        "POLYMARKET_FUNDER",
    ]:
        out[k] = (os.getenv(k) or "").strip()
    return out


def _client(project_root: Path) -> ClobClient:
    env = _env(project_root)
    host = env["POLYMARKET_HOST"] or "https://clob.polymarket.com"
    chain_id = int(env["POLYMARKET_CHAIN_ID"] or "137")
    key = env["POLYMARKET_PRIVATE_KEY"]
    if not key:
        raise ValueError("POLYMARKET_PRIVATE_KEY missing in .env")

    signature_type = int(env["POLYMARKET_SIGNATURE_TYPE"] or "0")
    funder = env["POLYMARKET_FUNDER"] or None

    c = ClobClient(
        host=host,
        chain_id=chain_id,
        key=key,
        signature_type=signature_type,
        funder=funder,
    )
    creds = c.create_or_derive_api_creds()
    c.set_api_creds(creds)
    return c


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def _load_claim_state(project_root: Path) -> Dict[str, Any]:
    """
    Prefer rust_state.json (used by the Rust bot) but also ingest legacy state.json slugs.
    Only rust_state.json is updated by claim logic.
    """
    rust_path = project_root / "rust_state.json"
    rust_state = _read_json(rust_path) if rust_path.exists() else {}
    traded = list(rust_state.get("traded_slugs", []) or [])
    claimed = list(rust_state.get("claimed_slugs", []) or [])

    legacy_path = project_root / "state.json"
    if legacy_path.exists():
        legacy = _read_json(legacy_path)
        traded += list(legacy.get("traded_slugs", []) or [])

    # Stable de-dup preserving order.
    seen: set[str] = set()
    traded_dedup: list[str] = []
    for s in traded:
        s = str(s).strip()
        if not s or s in seen:
            continue
        seen.add(s)
        traded_dedup.append(s)

    claimed_set = {str(s).strip() for s in claimed if str(s).strip()}
    return {
        "path": str(rust_path),
        "rust_path": rust_path,
        "updated_at": rust_state.get("updated_at"),
        "traded_slugs": traded_dedup,
        "claimed_slugs": sorted(list(claimed_set)),
    }


def _save_claim_state(project_root: Path, traded_slugs: list[str], claimed_slugs: set[str]) -> None:
    rust_path = project_root / "rust_state.json"
    payload = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "traded_slugs": traded_slugs,
        "claimed_slugs": sorted(list(claimed_slugs)),
    }
    _write_json_atomic(rust_path, payload)


def _rpc_call(rpc_url: str, method: str, params: list[Any]) -> Any:
    r = requests.post(
        rpc_url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=20,
    )
    r.raise_for_status()
    j = r.json()
    if isinstance(j, dict) and j.get("error"):
        raise RuntimeError(f"rpc {method} error: {j['error']}")
    return j.get("result")


def _hex_to_int(x: str) -> int:
    return int(x, 16) if isinstance(x, str) and x.startswith("0x") else int(x)


def _claim_resolved(project_root: Path, max_claim: int, rpc_url: str) -> Dict[str, Any]:
    # Imports here to keep non-claim actions lightweight.
    from eth_abi import encode
    from eth_account import Account
    from eth_utils import keccak, to_bytes, to_checksum_address
    from hexbytes import HexBytes
    from py_clob_client.config import get_contract_config

    env = _env(project_root)
    chain_id = int(env["POLYMARKET_CHAIN_ID"] or "137")
    key = env["POLYMARKET_PRIVATE_KEY"]
    if not key:
        raise ValueError("POLYMARKET_PRIVATE_KEY missing in .env")
    if not key.startswith("0x"):
        key = "0x" + key

    safe = (env["POLYMARKET_FUNDER"] or "").strip()
    if not safe:
        raise ValueError("POLYMARKET_FUNDER missing in .env (required for claim via Safe)")
    safe = to_checksum_address(safe)

    owner = Account.from_key(key).address

    cfg = get_contract_config(chain_id)
    collateral = to_checksum_address(cfg.collateral)
    conditional_tokens = to_checksum_address(cfg.conditional_tokens)

    st = _load_claim_state(project_root)
    traded_slugs: list[str] = list(st.get("traded_slugs", []) or [])
    claimed_slugs: set[str] = set(st.get("claimed_slugs", []) or [])

    attempted = 0
    claimed = 0
    claimed_slugs_out: list[str] = []
    tx_hashes: list[str] = []

    if max_claim <= 0:
        return {
            "ok": True,
            "attempted": 0,
            "claimed": 0,
            "claimed_slugs": [],
            "tx_hashes": [],
        }

    import os

    scan_limit = int(os.getenv("CLAIM_SCAN_LIMIT") or "60")
    scan_limit = max(10, min(scan_limit, 500))

    balof_sel = keccak(text="balanceOf(address,uint256)")[:4]
    redeem_sel = keccak(text="redeemPositions(address,bytes32,bytes32,uint256[])")[:4]
    safe_nonce_sel = keccak(text="nonce()")[:4]
    safe_gethash_sel = keccak(
        text="getTransactionHash(address,uint256,bytes,uint8,uint256,uint256,uint256,address,address,uint256)"
    )[:4]
    safe_exec_sel = keccak(
        text="execTransaction(address,uint256,bytes,uint8,uint256,uint256,uint256,address,address,bytes)"
    )[:4]

    zero32 = b"\x00" * 32
    zero_addr = "0x0000000000000000000000000000000000000000"

    def erc1155_balance(token_id: int) -> int:
        data = balof_sel + encode(["address", "uint256"], [safe, token_id])
        res = _rpc_call(rpc_url, "eth_call", [{"to": conditional_tokens, "data": "0x" + data.hex()}, "latest"])
        return _hex_to_int(res)

    def safe_nonce() -> int:
        res = _rpc_call(rpc_url, "eth_call", [{"to": safe, "data": "0x" + safe_nonce_sel.hex()}, "latest"])
        return _hex_to_int(res)

    def safe_get_tx_hash(to: str, value: int, data_bytes: bytes, nonce: int) -> bytes:
        payload = safe_gethash_sel + encode(
            [
                "address",
                "uint256",
                "bytes",
                "uint8",
                "uint256",
                "uint256",
                "uint256",
                "address",
                "address",
                "uint256",
            ],
            [
                to,
                value,
                data_bytes,
                0,  # operation CALL
                0,  # safeTxGas
                0,  # baseGas
                0,  # gasPrice
                zero_addr,  # gasToken
                zero_addr,  # refundReceiver
                nonce,
            ],
        )
        res = _rpc_call(rpc_url, "eth_call", [{"to": safe, "data": "0x" + payload.hex()}, "latest"])
        return bytes(HexBytes(res))

    def safe_exec_calldata(to: str, value: int, data_bytes: bytes, sigs: bytes) -> bytes:
        payload = safe_exec_sel + encode(
            [
                "address",
                "uint256",
                "bytes",
                "uint8",
                "uint256",
                "uint256",
                "uint256",
                "address",
                "address",
                "bytes",
            ],
            [
                to,
                value,
                data_bytes,
                0,  # operation CALL
                0,  # safeTxGas
                0,  # baseGas
                0,  # gasPrice
                zero_addr,  # gasToken
                zero_addr,  # refundReceiver
                sigs,
            ],
        )
        return payload

    def safe_exec_simulate(exec_data: bytes) -> bool:
        res = _rpc_call(
            rpc_url,
            "eth_call",
            [{"from": owner, "to": safe, "data": "0x" + exec_data.hex()}, "latest"],
        )
        return _hex_to_int(res) != 0

    def send_tx(exec_data: bytes) -> str:
        # EOA tx nonce
        n = _rpc_call(rpc_url, "eth_getTransactionCount", [owner, "pending"])
        eoa_nonce = _hex_to_int(n)

        gas_price_hex = _rpc_call(rpc_url, "eth_gasPrice", [])
        gas_price = _hex_to_int(gas_price_hex)

        est_hex = _rpc_call(
            rpc_url,
            "eth_estimateGas",
            [
                {
                    "from": owner,
                    "to": safe,
                    "value": "0x0",
                    "data": "0x" + exec_data.hex(),
                },
                "latest",
            ],
        )
        est = _hex_to_int(est_hex)
        gas_limit = int(est * 12 / 10) + 50_000

        tx = {
            "chainId": chain_id,
            "nonce": eoa_nonce,
            "to": safe,
            "value": 0,
            "data": "0x" + exec_data.hex(),
            "gas": gas_limit,
            "gasPrice": gas_price,
        }
        signed = Account.sign_transaction(tx, private_key=key)
        raw = signed.raw_transaction.hex()
        if not raw.startswith("0x"):
            raw = "0x" + raw
        txh = _rpc_call(rpc_url, "eth_sendRawTransaction", [raw])
        return str(txh)

    def wait_receipt(tx_hash: str, timeout_s: int = 45) -> Optional[Dict[str, Any]]:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            rec = _rpc_call(rpc_url, "eth_getTransactionReceipt", [tx_hash])
            if rec:
                return rec
            time.sleep(1)
        return None

    now_ts = time.time()
    scanned = 0
    for slug in reversed(traded_slugs):
        if claimed >= max_claim:
            break
        if slug in claimed_slugs:
            continue
        scanned += 1
        if scanned > scan_limit:
            break

        attempted += 1

        # Gamma market lookup
        try:
            mlist = requests.get(
                "https://gamma-api.polymarket.com/markets",
                params={"slug": slug},
                timeout=20,
            ).json()
        except Exception:
            continue
        if not isinstance(mlist, list) or not mlist:
            continue
        m = mlist[0] if isinstance(mlist[0], dict) else None
        if not isinstance(m, dict):
            continue

        end_date = str(m.get("endDate") or "")
        accepting = m.get("acceptingOrders")
        closed = m.get("closed")
        uma_status = m.get("umaResolutionStatus")
        # Only attempt claims for markets that appear ended/closed.
        ended_hint = bool(closed) or (accepting is False) or (isinstance(uma_status, str) and uma_status)
        if not ended_hint:
            # If endDate is in the past, still consider it ended.
            try:
                import calendar

                if end_date.endswith("Z") and len(end_date) >= 20:
                    # YYYY-MM-DDTHH:MM:SSZ
                    dt = time.strptime(end_date, "%Y-%m-%dT%H:%M:%SZ")
                    if calendar.timegm(dt) <= now_ts:
                        ended_hint = True
            except Exception:
                pass
        if not ended_hint:
            continue

        cond = (m.get("conditionId") or "").strip()
        if not (isinstance(cond, str) and cond.startswith("0x") and len(cond) == 66):
            continue

        try:
            outcomes = m.get("outcomes") or "[]"
            if isinstance(outcomes, str):
                outcomes = json.loads(outcomes)
            token_ids = m.get("clobTokenIds") or "[]"
            if isinstance(token_ids, str):
                token_ids = json.loads(token_ids)
            if not isinstance(outcomes, list) or not outcomes:
                continue
            if not isinstance(token_ids, list) or not token_ids:
                continue
        except Exception:
            continue

        try:
            token_ints = [int(str(t)) for t in token_ids]
        except Exception:
            continue

        # Check if Safe holds any position tokens for this condition.
        pre_balances = [erc1155_balance(tid) for tid in token_ints]
        if sum(pre_balances) == 0:
            # Nothing to redeem; mark as claimed to avoid repeated work.
            claimed_slugs.add(slug)
            claimed += 1
            claimed_slugs_out.append(slug)
            continue

        # Build redeemPositions calldata
        try:
            cond_bytes = to_bytes(hexstr=cond)
            index_sets = [1 << i for i in range(len(outcomes))]
            redeem_data = redeem_sel + encode(
                ["address", "bytes32", "bytes32", "uint256[]"],
                [collateral, zero32, cond_bytes, index_sets],
            )
        except Exception:
            continue

        # Safe tx hash + signature
        try:
            sn = safe_nonce()
            tx_hash = safe_get_tx_hash(conditional_tokens, 0, redeem_data, sn)
            sig = Account.unsafe_sign_hash(tx_hash, private_key=key)
            sigs = bytes(sig.signature)
            exec_data = safe_exec_calldata(conditional_tokens, 0, redeem_data, sigs)
        except Exception:
            continue

        # Simulate execTransaction to avoid burning Safe nonce on a failing redeem.
        try:
            if not safe_exec_simulate(exec_data):
                continue
        except Exception:
            continue

        # Send tx and wait briefly.
        txh = send_tx(exec_data)
        tx_hashes.append(txh)
        wait_receipt(txh, timeout_s=60)

        post_balances = [erc1155_balance(tid) for tid in token_ints]
        if sum(post_balances) == 0:
            claimed_slugs.add(slug)
            claimed += 1
            claimed_slugs_out.append(slug)

    _save_claim_state(project_root, traded_slugs, claimed_slugs)
    return {
        "ok": True,
        "attempted": attempted,
        "claimed": claimed,
        "claimed_slugs": claimed_slugs_out,
        "tx_hashes": tx_hashes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute a Polymarket CLOB market-order style trade (no strategy).")
    parser.add_argument(
        "action",
        choices=["buy", "buy_maker", "buy_limit", "sell", "balance", "cancel_all", "claim_resolved"],
    )
    parser.add_argument("--token-id")
    parser.add_argument("--amount-usd", type=float, default=0.0, help="BUY: USDC amount")
    parser.add_argument("--shares", type=float, default=0.0, help="SELL: shares to sell")
    parser.add_argument("--max-price", type=float, help="Limit price (max for BUY, min for SELL)")
    parser.add_argument("--max", type=int, default=1, help="CLAIM: max markets to attempt per run")
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parent

    try:
        if args.action == "claim_resolved":
            import os

            load_dotenv(project_root / ".env")
            rpc_url = (os.getenv("POLYGON_RPC_URL") or os.getenv("EVM_RPC_URL") or "https://polygon-rpc.com").strip()
            out = _claim_resolved(project_root, max_claim=int(args.max), rpc_url=rpc_url)
            print(json.dumps(out, ensure_ascii=False))
            return 0

        c = _client(project_root)
        if args.action == "balance":
            data = c.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
            bal_raw = data.get("balance", "0")
            balance = float(bal_raw) / 1_000_000.0 if str(bal_raw).isdigit() else float(bal_raw)
            allowances = data.get("allowances", {}) or {}
            allowance = 0.0
            for raw in allowances.values():
                v = float(raw) / 1_000_000.0 if str(raw).isdigit() else float(raw)
                allowance = max(allowance, v)
            print(json.dumps({"ok": True, "balance_usd": balance, "allowance_usd": allowance}, ensure_ascii=False))
            return 0

        if args.action == "cancel_all":
            orders = c.get_orders()
            order_ids = [o.get("id") for o in orders if isinstance(o, dict) and o.get("id")]
            if not order_ids:
                print(json.dumps({"ok": True, "cancelled": 0}, ensure_ascii=False))
                return 0
            resp = c.cancel_orders(order_ids)
            print(json.dumps({"ok": True, "cancelled": len(order_ids), "response": resp}, ensure_ascii=False))
            return 0

        if not args.token_id:
            raise ValueError("--token-id is required for buy/sell")
        if args.max_price is None:
            raise ValueError("--max-price is required for buy/sell")

        if args.action == "buy":
            if args.amount_usd < 1.0:
                raise ValueError("amount-usd must be >= 1.0")
            order_args = MarketOrderArgs(
                token_id=args.token_id,
                amount=float(f"{args.amount_usd:.2f}"),
                side=BUY,
                price=args.max_price,
                order_type=OrderType.FAK,
            )
        elif args.action in ("buy_maker", "buy_limit"):
            if args.amount_usd < 1.0:
                raise ValueError("amount-usd must be >= 1.0")
            if args.max_price <= 0 or args.max_price >= 1:
                raise ValueError("max-price must be in (0, 1) for buy_maker")
            shares = float(f"{(args.amount_usd / args.max_price):.6f}")
            order_args = OrderArgs(
                token_id=args.token_id,
                price=args.max_price,
                size=shares,
                side=BUY,
            )
        else:
            if args.shares <= 0:
                raise ValueError("shares must be > 0 for sell")
            order_args = MarketOrderArgs(
                token_id=args.token_id,
                amount=args.shares,
                side=SELL,
                price=args.max_price,
                order_type=OrderType.FAK,
            )

        if args.action in ("buy_maker", "buy_limit"):
            signed = c.create_order(order_args)
            posted = c.post_order(signed, orderType=OrderType.GTC, post_only=(args.action == "buy_maker"))
        else:
            signed = c.create_market_order(order_args)
            posted = c.post_order(signed, orderType=OrderType.FAK)

        # SignedOrder.dict() returns nested order data (maker/taker amounts etc.)
        od = signed.dict().get("order", {}) if hasattr(signed, "dict") else {}
        maker_amount = od.get("makerAmount")
        taker_amount = od.get("takerAmount")

        out: Dict[str, Any] = {
            "ok": True,
            "posted": posted,
            "maker_amount": str(maker_amount) if maker_amount is not None else None,
            "taker_amount": str(taker_amount) if taker_amount is not None else None,
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception as exc:
        out = {"ok": False, "error": str(exc)}
        print(json.dumps(out, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
