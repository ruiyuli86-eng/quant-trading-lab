# quant-trading-lab

**[中文](#中文) · [English](#english)**

> 用 Grok / AI 辅助编程搭建的个人量化交易实验室：预测市场（Polymarket）与链上（Solana）自动交易系统，核心思想是 **“先做风控与安全，再谈策略”**。
> A personal quant-trading lab built with Grok / AI-assisted coding: automated trading systems for prediction markets (Polymarket) and on-chain (Solana), with **safety and risk first, strategy second**.

| 子项目 / Project | 说明 / What | 语言 / Stack | 测试 / Tests |
| --- | --- | --- | --- |
| [`polymarket-btc5m/`](polymarket-btc5m) | Polymarket「BTC 5 分钟涨跌」市场发现、受保护的下单传输层（Type 3 / POLY_1271）、干跑工具 | Python, py-clob-client-v2 | 11 |
| [`solana-meme-trader/`](solana-meme-trader) | Solana 链上交易引擎：Jupiter 报价/下单、分级止盈止损、硬风控、5 策略纸面模拟、只读中文控制台 | Python, FastAPI, solders | 143 |

---

## 中文

### 这是什么

两个互相独立、但共享同一套工程理念的量化交易子项目：

1. **polymarket-btc5m**：Polymarket 每 5 分钟滚动一个「BTC 涨 / 跌」二元市场。该项目负责
   - 通过 Gamma / CLOB 公共接口发现当前窗口、读取 tick size、费率、盘口、`neg_risk`、市场协议版本；
   - 构造并（可选）签名 **Type 3（POLY_1271，存款钱包）** 限价单，自己实现 EIP-712 / Solady 包装摘要；
   - 一个 **带多重闸门的下单传输层**：没有显式开关就绝不会 POST/撤单；
   - `python -m polymarket_btc5m.dry_run` 一键干跑：只构造**未签名**订单并证明发布被拦截，永远以 `NO TRADE` 结束。
2. **solana-meme-trader**：一个完整的链上交易引擎
   - Jupiter v2 order/execute 与 v1 quote/swap 端点、RPC 多节点容错、交易日志（先落盘签名再提交，崩溃重启不重复下单）；
   - 阶梯止盈 + 硬止损 + 移动止损，日亏熔断，敞口上限；
   - RugCheck fail-closed、Token‑2022 危险扩展一票否决；
   - `OBSERVE / PAPER / EXIT_ONLY / LIVE` 四种运行模式，LIVE 需要独立授权文件；
   - 5 套独立策略的 24h 纸面模拟（与实盘数据完全隔离）和只读中文控制台。

### 架构

```
                 ┌────────────────────────── polymarket-btc5m ──────────────────────────┐
 Gamma API ───▶  market.py ──▶ dry_run.py ──▶ transport.prepare_limit_order (unsigned)   │
 CLOB /book  ───▶ (窗口/tick/费率/盘口)               │                                   │
                                                      ▼                                   │
                                   safety.launch_readiness  ◀── STOP 文件 / ENABLE 环境变量 │
                                                      │ (全部放行才允许)                    │
                                                      ▼                                   │
                                   transport.post_signed_order / cancel_order             │
                 └───────────────────────────────────────────────────────────────────────┘

                 ┌────────────────────────── solana-meme-trader ────────────────────────┐
 DexScreener / GeckoTerminal ─▶ scanner/universe ─▶ strategies S0‑S4 ─▶ hard_risk(否决权)  │
                                                      │                                   │
                              PAPER: paper_engine ◀───┤───▶ LIVE: trader → jupiter → rpc   │
                              (paper/*.db 隔离)        │        tx_journal / tx_safety     │
                                                      ▼                                   │
                                  exits(止盈止损) · exposure(敞口) · modes(模式/熔断)       │
                                                      ▼                                   │
                                          console_app (只读 FastAPI 控制台)                │
                 └───────────────────────────────────────────────────────────────────────┘
```

### 策略概览（高层）

- **Polymarket BTC 5 分钟**：每个 5 分钟窗口内，只挂**低于卖一**的小额被动限价单（干跑默认 ≤0.40），每笔受 `POLY_MARKET_CAP_USDC`（默认 2 USDC，含手续费）硬上限约束。本仓库只公开**市场发现、订单构造与安全闸门**，不含信号/alpha 参数。
- **Solana meme**：S0 原版评分基线；S1 新币早期；S2 趋势突破；S3 资金流；S4 热点二次启动，另有 S0 的短线/移动止盈/时间/资金流四种退出实验。详见 [`solana-meme-trader/STRATEGY_RULES.md`](solana-meme-trader/STRATEGY_RULES.md)。所有策略默认只在**纸面**运行，硬风控一票否决。

### 快速开始（干跑 / 纸面模式，不动真钱）

```bash
git clone <this-repo> && cd quant-trading-lab

# 1) Polymarket：只读干跑 + 测试（不需要任何密钥）
cd polymarket-btc5m
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q
python -m polymarket_btc5m.dry_run        # 结尾一定是 NO TRADE

# 2) Solana：测试 + 纸面模拟 + 只读控制台
cd ../solana-meme-trader
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest -q
./start_paper.sh                          # 24h 纸面模拟（不签名、不碰钱包）
./start.sh                                # http://127.0.0.1:8787/ 只读控制台
```

### 安全说明

- **仓库中没有任何私钥、API Key、助记词、钱包地址、Cookie、日志或运行数据**。所有敏感配置只通过环境变量读取，见 [`.env.example`](.env.example)（全是占位符）。`.gitignore` 默认屏蔽 `.env`、`wallet.json`、数据库、日志、`*.zip` 等。
- 实盘默认**关闭**：Polymarket 需要同时满足「无 STOP 文件 + `POLY_ENABLE_LIVE=I_UNDERSTAND_THE_RISK` + 钱包地址已配置 + 调用方传入 `confirm_live=True`」；Solana 默认 `OBSERVE` 且 `pause_new_buys/sells=true`。
- `tests/` 与 `positions.json` 等样例数据均为**合成数据**。
- **风险提示**：量化交易与加密资产高风险，可能损失全部本金。代码按“现状”提供，**使用风险自负，不构成任何投资建议**。

### 关于 AI 辅助

本项目由 **Grok / AI 辅助编程**（Grok Bot）参与设计、实现、评审与测试，人类负责需求、风控规则与最终决策。

### License

MIT，见 [LICENSE](LICENSE)。

---

## English

### What is this?

Two independent projects sharing one engineering philosophy — **gate every irreversible action, test the risk code first**:

1. **polymarket-btc5m** — Polymarket lists a rolling "BTC Up / Down" binary market every 5 minutes. This package
   - discovers the current window through public Gamma/CLOB endpoints (tick size, fee, order book, `neg_risk`, market protocol version);
   - builds and optionally signs **Type 3 (POLY_1271 deposit-wallet)** limit orders, including its own EIP-712 / Solady wrapped digest;
   - provides a **multi-gate order transport**: nothing is POSTed or cancelled without explicit opt-in;
   - `python -m polymarket_btc5m.dry_run` builds an **unsigned** order and proves the post is blocked; it always ends in `NO TRADE`.
2. **solana-meme-trader** — a complete on-chain trading engine
   - Jupiter v2 order/execute and v1 quote/swap endpoints, multi-endpoint RPC, and a **write-ahead transaction journal** (signature persisted before submit; crash-restart never double-spends);
   - laddered take-profit, hard stop, trailing stop, daily-loss circuit breaker and exposure caps;
   - fail-closed RugCheck and Token-2022 extension vetoes;
   - `OBSERVE / PAPER / EXIT_ONLY / LIVE` modes, LIVE gated by a separate authorization file;
   - 24h paper simulation of five independent strategies (fully isolated from live state) and a read-only console.

### Strategy overview (high level)

- **Polymarket BTC 5m:** per window, only a small passive limit bid *below* the best ask (dry-run default ≤ 0.40); each order is hard-capped by `POLY_MARKET_CAP_USDC` (default 2 USDC incl. fees). This repo publishes market discovery, order construction and safety gates only — no signal/alpha parameters.
- **Solana meme:** S0 baseline scoring, S1 early pools, S2 breakout, S3 flow, S4 second-wave, plus four exit experiments. See [`solana-meme-trader/STRATEGY_RULES.md`](solana-meme-trader/STRATEGY_RULES.md). Everything runs on paper by default and the hard-risk layer has veto power.

### Quick start (dry-run / paper — no real money)

See the commands in the Chinese section above; everything under `polymarket-btc5m` and `solana-meme-trader` runs without any secrets.

### Safety notes

- **No private keys, API keys, seed phrases, wallet addresses, cookies, logs or runtime data are committed.** Secrets are read from environment variables only — see [`.env.example`](.env.example) (placeholders). `.gitignore` blocks `.env`, `wallet.json`, databases, logs, archives.
- Live trading is **off by default**: Polymarket requires *no STOP file* + `POLY_ENABLE_LIVE=I_UNDERSTAND_THE_RISK` + configured wallet addresses + `confirm_live=True`; Solana defaults to `OBSERVE` with `pause_new_buys/sells=true`.
- Fixture/state data in tests is **synthetic**.
- **Risk disclaimer:** trading and crypto assets are highly risky and you can lose everything. Software is provided "as is", **use at your own risk — not financial advice**.

### Built with Grok / AI-assisted coding

Designed, implemented, reviewed and tested with **Grok / AI-assisted coding** (Grok Bot). Humans own the requirements, risk rules and final decisions.

### License

MIT — see [LICENSE](LICENSE).
