#!/usr/bin/env python3
"""Read-only Jupiter 0.1 SOL -> USDC quote connectivity test. No secrets printed."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import jupiter

USDC_DECIMALS = 6


def main() -> int:
    print("Jupiter 只读报价测试: 0.1 SOL -> USDC")
    q = jupiter.quote_sol_to_usdc(0.1, 500)
    out = int(q.get("outAmount") or 0)
    if out <= 0:
        print("失败: 没有有效 outAmount", file=sys.stderr)
        return 1
    usdc = out / 10**USDC_DECIMALS
    implied = usdc / 0.1
    print(f"API          : {q.get('_api')}")
    print(f"端点         : {q.get('_endpoint')}")
    print(f"耗时         : {float(q.get('_elapsed') or 0):.3f}s")
    print(f"inAmount     : {q.get('inAmount')}")
    print(f"outAmount    : {out}  ({usdc:.6f} USDC)")
    print(f"slippageBps  : {q.get('slippageBps')}")
    print(f"router       : {q.get('router')}")
    print(f"隐含 SOL 价格 : about ${implied:.4f}")
    if q.get("otherAmountThreshold"):
        print(f"minOut       : {q.get('otherAmountThreshold')}")
    # do not dump full route / requestId body at length; short confirm only
    print("报价 JSON 关键字段有效。")
    # also probe v1 explicitly
    from jupiter import _get, _jup

    params = {
        "inputMint": jupiter.SOL_MINT,
        "outputMint": jupiter.USDC_MINT,
        "amount": 100000000,
        "slippageBps": 500,
    }
    data, url, elapsed = _get(list(_jup().get("quote_urls") or []), params)
    print(f"备用 v1 报价  : {url}  耗时 {elapsed:.3f}s  outAmount={data.get('outAmount')} slippageBps={data.get('slippageBps')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
