#!/usr/bin/env python3
"""Read-only Chinese FastAPI console. No LIVE switch, no one-click trade, no secrets."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

import db as dbmod
import exposure
import market_regime
import metrics
import modes
import paper_config as pcfg
import paper_db
import risk
import trader
from amounts import raw_to_ui
from wallet_io import WALLET_PATH, public_key_str, wallet_perms

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8787

app = FastAPI(title="Meme Trader 控制台", docs_url=None, redoc_url=None)


def _cfg() -> dict:
    return trader.load_config()


def _console_bind(cfg: dict | None = None) -> tuple[str, int]:
    cfg = cfg or _cfg()
    c = cfg.get("console") or {}
    return str(c.get("host") or HOST), int(c.get("port") or PORT)


def _safe_pubkey() -> str | None:
    try:
        if WALLET_PATH.exists():
            return public_key_str()
    except Exception:
        return None
    return None


def _db(cfg: dict | None = None):
    return dbmod.init_db(dbmod.db_path_from_config(cfg or _cfg()), cfg or _cfg())


def _overview() -> dict:
    cfg = _cfg()
    mode, mode_reason = modes.effective_mode(cfg)
    limits = modes.locked_limits(cfg)
    pubkey = _safe_pubkey()
    sol_lamports = None
    sol_balance = None
    rpc_error = None
    if pubkey:
        try:
            import rpc
            sol_lamports, sol_balance = rpc.get_sol_balance(pubkey)
        except Exception as e:
            rpc_error = f"{type(e).__name__}: {e}"
    try:
        pos_data = trader.load_positions(False)
        opens = trader.open_positions(pos_data)
        pos_error = None
    except Exception as e:
        pos_data, opens, pos_error = {"open": {}, "closed": []}, {}, f"{type(e).__name__}: {e}"
    try:
        daily = trader.load_daily(False)
    except Exception:
        daily = {}
    pending = 0.0
    conn = None
    try:
        conn = _db(cfg)
        pending = dbmod.pending_reserved_sol(conn)
        db_mode = dbmod.get_mode(conn)
        mode, mode_reason = modes.effective_mode(cfg, db_mode)
    except Exception:
        pass
    snap = exposure.evaluate(
        sol_balance=float(sol_balance or 0),
        open_positions=opens,
        pending_reserved_sol=pending,
        realized_pnl_sol=float((daily or {}).get("realized_pnl_sol") or 0),
        cfg=cfg,
    )
    positions = []
    for mint, pos in opens.items():
        dec = pos.get("decimals")
        rem = int(pos.get("remaining_amount") or 0)
        try:
            ui = float(raw_to_ui(rem, int(dec))) if dec is not None else None
        except Exception:
            ui = None
        rem_cost = risk.allocated_cost_sol(float(pos.get("cost_sol") or 0), int(pos.get("original_amount") or 0), rem)
        positions.append(
            {
                "symbol": pos.get("symbol"),
                "mint": mint,
                "decimals": dec,
                "remaining_raw": rem,
                "remaining_ui": ui,
                "cost_sol": pos.get("cost_sol"),
                "remaining_cost_sol": rem_cost,
                "avg_price_sol": pos.get("avg_price_sol"),
                "last_price_sol": pos.get("last_price_sol"),
                "last_multiple": pos.get("last_multiple"),
                "tp2_done": bool(pos.get("tp2_done")),
                "tp3_done": bool(pos.get("tp3_done")),
                "tp5_done": bool(pos.get("tp5_done")),
                "trailing_active": bool(pos.get("trailing_active")),
                "status": pos.get("status"),
                "locked": bool(pos.get("locked")),
            }
        )
    payload = {
        "generated_at": datetime.now(TZ).isoformat(),
        "timezone": "Asia/Shanghai",
        "run_mode": mode,
        "mode_reason": mode_reason,
        "pause_new_buys": bool(cfg.get("pause_new_buys")),
        "pause_new_sells": bool(cfg.get("pause_new_sells")),
        "limits": limits,
        "wallet": {
            "public_key": pubkey,
            "sol_balance": sol_balance,
            "sol_lamports": sol_lamports,
            "file_perms": wallet_perms(),
            "rpc_error": rpc_error,
            "note": "控制台不展示私钥或助记词",
        },
        "daily": daily,
        "exposure": snap.as_dict(),
        "positions": positions,
        "position_error": pos_error,
        "open_count": len(positions),
    }
    if conn is not None:
        try:
            payload["orders"] = dbmod.rows(conn, "SELECT intent_id, status, signature, side, mint, error, locked, updated_at, broadcast_attempted FROM orders ORDER BY updated_at DESC LIMIT 50")
            payload["risk_events"] = dbmod.rows(conn, "SELECT id, kind, detail, at FROM risk_events ORDER BY id DESC LIMIT 50")
            payload["strategies"] = dbmod.rows(conn, "SELECT name, enabled, run_scope, last_signal, updated_at, payload_json FROM strategy_state ORDER BY name")
            payload["datasource_health"] = dbmod.rows(conn, "SELECT name, ok, last_ok_at, last_error, latency_ms, updated_at FROM datasource_health")
            payload["mode_audit"] = dbmod.rows(conn, "SELECT id, from_mode, to_mode, reason, at FROM mode_audit ORDER BY id DESC LIMIT 20")
        finally:
            conn.close()
    else:
        payload["orders"] = []
        payload["risk_events"] = []
        payload["strategies"] = []
        payload["datasource_health"] = []
        payload["mode_audit"] = []
    return payload


def _ensure_db_seeded() -> None:
    cfg = _cfg()
    conn = _db(cfg)
    try:
        if dbmod.get_mode(conn) is None or True:
            # keep OBSERVE unless already set; never auto-promote
            current = dbmod.get_mode(conn)
            if current not in modes.ALL_MODES:
                dbmod.set_mode(conn, modes.OBSERVE, "console start")
        # import a copy of live JSON into the DB (does not modify JSON)
        dbmod.import_json_history(conn, ROOT / "positions.json", ROOT / "trades.jsonl")
    finally:
        conn.close()


@app.on_event("startup")
def _startup():
    _ensure_db_seeded()


@app.get("/api/overview")
def api_overview():
    return JSONResponse(_overview())


@app.get("/api/positions")
def api_positions():
    data = _overview()
    return JSONResponse({"positions": data["positions"], "exposure": data["exposure"], "run_mode": data["run_mode"]})


@app.get("/api/orders")
def api_orders():
    return JSONResponse({"orders": _overview().get("orders") or []})


@app.get("/api/pnl")
def api_pnl():
    data = _overview()
    return JSONResponse({"daily": data.get("daily"), "exposure": data.get("exposure")})


@app.get("/api/strategies")
def api_strategies():
    return JSONResponse({"strategies": _overview().get("strategies") or []})


@app.get("/api/health")
def api_health():
    data = _overview()
    return JSONResponse({"datasource_health": data.get("datasource_health") or [], "run_mode": data["run_mode"]})


@app.get("/api/risk-events")
def api_risk_events():
    return JSONResponse({"risk_events": _overview().get("risk_events") or []})


def _paper_overview() -> dict:
    path = pcfg.PAPER_DB
    if not path.exists():
        return {"available": False, "leaderboard": [], "regime": None, "signals": [], "health": []}
    conn = paper_db.init_db(path)
    try:
        board = metrics.leaderboard(conn)
        regime = market_regime.latest(conn)
        sigs = paper_db.rows(conn, "SELECT id, strategy_id, mint, symbol, side, status, reason, reject_stage, signal_ts FROM paper_signals ORDER BY id DESC LIMIT 40")
        health = paper_db.rows(conn, "SELECT * FROM datasource_health")
        counts = paper_db.rows(
            conn,
            "SELECT "
            "(SELECT COUNT(*) FROM paper_signals) AS signals, "
            "(SELECT COUNT(*) FROM paper_signals WHERE status='rejected') AS rejected, "
            "(SELECT COUNT(*) FROM paper_signals WHERE status='failed') AS failed, "
            "(SELECT COUNT(*) FROM paper_fills) AS fills, "
            "(SELECT COUNT(*) FROM paper_fills WHERE side='sell') AS sell_fills",
        )
        started = conn.execute("SELECT value FROM meta WHERE key='sim_started_at'").fetchone()
        return {
            "available": True,
            "leaderboard": board,
            "regime": regime,
            "signals": sigs,
            "health": health,
            "counts": counts[0] if counts else {},
            "sim_started_at": started["value"] if started else None,
        }
    finally:
        conn.close()


@app.get("/api/leaderboard")
def api_leaderboard():
    return JSONResponse(_paper_overview())


@app.get("/api/regime")
def api_regime():
    data = _paper_overview()
    return JSONResponse({"regime": data.get("regime"), "sim_started_at": data.get("sim_started_at")})


@app.get("/api/paper/signals")
def api_paper_signals():
    data = _paper_overview()
    return JSONResponse({"signals": data.get("signals") or [], "counts": data.get("counts") or {}})


@app.get("/api/mode")
def api_mode():
    data = _overview()
    return JSONResponse(
        {
            "run_mode": data["run_mode"],
            "mode_reason": data["mode_reason"],
            "pause_new_buys": data["pause_new_buys"],
            "pause_new_sells": data["pause_new_sells"],
            "mode_audit": data.get("mode_audit") or [],
            "note": "本控制台只读，不能切换到 LIVE 或下单",
        }
    )


def _html(data: dict) -> str:
    def fmt(v, n=6):
        if v is None:
            return "—"
        try:
            return f"{float(v):.{n}f}"
        except (TypeError, ValueError):
            return str(v)

    rows = []
    for p in data.get("positions") or []:
        rows.append(
            "<tr>"
            f"<td>{p.get('symbol')}</td>"
            f"<td class='mono'>{p.get('mint')}</td>"
            f"<td>{p.get('remaining_ui')}</td>"
            f"<td>{fmt(p.get('remaining_cost_sol'))}</td>"
            f"<td>{p.get('avg_price_sol')}</td>"
            f"<td>{p.get('last_multiple') or '—'}</td>"
            f"<td>{p.get('tp2_done')}/{p.get('tp3_done')}/{p.get('tp5_done')}</td>"
            f"<td>{'锁定' if p.get('locked') else '未锁定'}</td>"
            "</tr>"
        )
    pos_table = "".join(rows) or "<tr><td colspan='8'>当前没有持仓</td></tr>"
    ev = "".join(
        f"<li>{e.get('at')} · {e.get('kind')} · {e.get('detail')}</li>"
        for e in (data.get("risk_events") or [])[:15]
    ) or "<li>暂无风控事件</li>"
    st = "".join(
        f"<li>{s.get('name')}　scope={s.get('run_scope')}　enabled={s.get('enabled')}</li>"
        for s in (data.get("strategies") or [])
    ) or "<li>策略尚未初始化</li>"
    health = "".join(
        f"<li>{h.get('name')}　{'正常' if h.get('ok') else '异常'}　{h.get('last_error') or ''}</li>"
        for h in (data.get("datasource_health") or [])
    ) or "<li>暂无数据源心跳</li>"
    orders = "".join(
        f"<li class='mono'>{o.get('updated_at')} {o.get('side')} {o.get('mint')} {o.get('status')} sig={(o.get('signature') or '')[:16]} locked={o.get('locked')}</li>"
        for o in (data.get("orders") or [])[:20]
    ) or "<li>暂无订单记录</li>"
    w = data.get("wallet") or {}
    exp = data.get("exposure") or {}
    daily = data.get("daily") or {}
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8"/>
  <title>Meme Trader 控制台</title>
  <meta http-equiv="refresh" content="30"/>
  <style>
    body {{ font-family: "Source Han Sans SC", "Noto Sans CJK SC", "PingFang SC", sans-serif; margin: 24px; background: #0f1419; color: #e6edf3; }}
    h1,h2 {{ font-weight: 600; }}
    .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 16px 20px; margin-bottom: 16px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }}
    .kpi {{ background: #0d1117; padding: 12px; border-radius: 8px; }}
    .kpi .label {{ color: #8b949e; font-size: 12px; }}
    .kpi .value {{ font-size: 20px; margin-top: 4px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #30363d; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; word-break: break-all; }}
    .warn {{ color: #f0883e; }}
    a {{ color: #58a6ff; }}
    .note {{ color: #8b949e; font-size: 13px; }}
  </style>
</head>
<body>
  <h1>Meme Trader 控制台</h1>
  <p class="note">只读面板 · 时区 Asia/Shanghai · 生成于 {data.get('generated_at')} · 不会展示私钥 · 没有切换 LIVE 或一键下单的按钮</p>
  <div class="card grid">
    <div class="kpi"><div class="label">运行模式</div><div class="value">{data.get('run_mode')}</div></div>
    <div class="kpi"><div class="label">暂停开仓 / 暂停卖出</div><div class="value">{'是' if data.get('pause_new_buys') else '否'} / {'是' if data.get('pause_new_sells') else '否'}</div></div>
    <div class="kpi"><div class="label">SOL 余额</div><div class="value">{fmt(w.get('sol_balance'), 9)}</div></div>
    <div class="kpi"><div class="label">今日已实现盈亏</div><div class="value">{fmt(daily.get('realized_pnl_sol'))} SOL</div></div>
    <div class="kpi"><div class="label">风险敞口 / 上限</div><div class="value">{fmt(exp.get('exposure_sol'))} / {fmt(exp.get('max_exposure_sol'))}</div></div>
    <div class="kpi"><div class="label">持仓数</div><div class="value">{data.get('open_count')} / {(_cfg() or {}).get('max_open_positions', 3)}</div></div>
  </div>
  <div class="card">
    <h2>钱包</h2>
    <p class="mono">公钥 {w.get('public_key') or '—'}</p>
    <p>权限 {w.get('file_perms')}　RPC {w.get('rpc_error') or '正常'}　{w.get('note')}</p>
  </div>
  <div class="card">
    <h2>持仓</h2>
    <table>
      <thead><tr><th>代币</th><th>Mint</th><th>剩余(UI)</th><th>剩余成本</th><th>均价 SOL</th><th>倍数</th><th>TP 2/3/5</th><th>锁仓</th></tr></thead>
      <tbody>{pos_table}</tbody>
    </table>
  </div>
  <div class="card"><h2>交易状态</h2><ul>{orders}</ul></div>
  <div class="card"><h2>策略状态</h2><ul>{st}</ul><p class="note">原版阶梯止盈止损为基准组。A/B/C/D 独立模拟，不强制投票。策略 D 仅模拟。</p></div>
  <div class="card"><h2>数据源健康</h2><ul>{health}</ul></div>
  <div class="card"><h2>风控事件</h2><ul>{ev}</ul></div>
  <div class="card">
    <h2>五策略模拟排行榜（PAPER，与实盘隔离）</h2>
    __LEADERBOARD__
  </div>
  <div class="card"><h2>市场状态（仅记录，不改实盘参数）</h2>__REGIME__</div>
  <div class="card"><h2>模拟数据源健康</h2>__PAPER_HEALTH__</div>
  <p class="note">资金权限锁定：单笔 0.1 SOL，预留 0.02 SOL，最多 3 仓，日亏熔断 0.3 SOL。API：<a href="/api/overview">/api/overview</a> · <a href="/api/leaderboard">/api/leaderboard</a></p>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def home():
    data = _overview()
    paper = _paper_overview()
    html = _html(data)
    board = paper.get("leaderboard") or []
    rows = []
    def fmt(v, n=4):
        if v is None:
            return "—"
        try:
            return f"{float(v):.{n}f}"
        except (TypeError, ValueError):
            return str(v)
    for r in board:
        wr = "—" if r.get("win_rate") is None else f"{r['win_rate']*100:.1f}%"
        pf = "∞" if r.get("profit_factor_infinite") else fmt(r.get("profit_factor"))
        rows.append(
            "<tr>"
            f"<td>{r.get('strategy_id')}</td><td>{r.get('name')}</td><td>{r.get('lifecycle')}</td>"
            f"<td>{fmt(r.get('initial_sol'))}</td><td>{fmt(r.get('available_sol'))}</td><td>{fmt(r.get('equity_sol'))}</td>"
            f"<td>{fmt(r.get('realized_pnl_sol'))}</td><td>{fmt(r.get('unrealized_pnl_sol'))}</td>"
            f"<td>{wr}</td><td>{pf}</td><td>{fmt(r.get('max_drawdown_sol'))}</td>"
            f"<td>{fmt(r.get('avg_hold_minutes'),1)}</td><td>{fmt(r.get('fees_sol'))}</td>"
            f"<td>{r.get('signals')}</td><td>{fmt(r.get('fail_rate'),2)}</td>"
            f"<td>{r.get('reject_reasons')}</td></tr>"
        )
    table = (
        "<table><thead><tr>"
        "<th>策略</th><th>名称</th><th>生命周期</th><th>虚拟本金</th><th>可用</th><th>总资产</th>"
        "<th>已实现</th><th>未实现</th><th>胜率</th><th>PF</th><th>最大回撤</th>"
        "<th>平均持仓(分)</th><th>交易成本</th><th>信号</th><th>失败率</th><th>拒绝原因</th>"
        "</tr></thead><tbody>"
        + ("".join(rows) or "<tr><td colspan='16'>模拟尚未启动或暂无账户</td></tr>")
        + "</tbody></table>"
        + (f"<p class='note'>模拟启动于 {paper.get('sim_started_at') or '—'}  信号 { (paper.get('counts') or {}).get('signals',0) }  拒绝 {(paper.get('counts') or {}).get('rejected',0)}  失败 {(paper.get('counts') or {}).get('failed',0)}  成交 {(paper.get('counts') or {}).get('fills',0)}</p>")
    )
    rg = paper.get("regime") or {}
    regime_html = f"<p>状态：{rg.get('regime') or '—'}　置信度 {rg.get('confidence')}　{rg.get('reason') or ''}　{rg.get('ts') or ''}</p>"
    health = "".join(
        f"<li>{h.get('name')}　{'正常' if h.get('ok') else '异常'}　延迟 {h.get('latency_ms')} ms　成功 {h.get('success_count')} / 失败 {h.get('fail_count')}　{h.get('last_error') or ''}</li>"
        for h in (paper.get("health") or [])
    ) or "<li>暂无模拟数据源心跳（启动 ./start_paper.sh 后写入）</li>"
    html = html.replace("__LEADERBOARD__", table).replace("__REGIME__", regime_html).replace("__PAPER_HEALTH__", f"<ul>{health}</ul>")
    return HTMLResponse(html)


def main() -> None:
    import uvicorn
    host, port = _console_bind()
    print(f"控制台只读服务: http://{host}:{port}/  （不会下单，不会切换 LIVE）")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
