# solana-meme-trader

Solana 链上交易引擎（Jupiter 报价/下单 + 硬风控 + 阶梯止盈止损 + 5 策略纸面模拟 + 只读中文控制台）。
An on-chain trading engine for Solana: Jupiter execution, hard risk layer, laddered exits, five-strategy paper simulation and a read-only console.

> 默认运行模式 **OBSERVE**（只观察，不买卖），`pause_new_buys` 与 `pause_new_sells` 均为 `true`。
> 私钥只存在于本地 `wallet.json`（权限 600，已被 `.gitignore` 屏蔽，也可通过 `WALLET_PATH` 指向仓库外），任何日志、控制台、测试输出都不会打印私钥。
> `positions.json` / `trades.jsonl` / `daily_stats.json` / `alerted.json` 是**合成示例数据**，仅供测试使用。

## 资金权限（默认值，写在 `config.json`）

- 单笔买入 0.1 SOL，钱包至少留 0.02 SOL 做燃气
- 最多同时持仓 3 个；未平仓成本 + 待确认订单 ≤ 0.3 SOL
- 按 Asia/Shanghai 自然日统计已实现净亏损，达到 0.3 SOL 当日熔断

## 运行模式

| 模式 | 含义 |
| --- | --- |
| OBSERVE | 只观察，不买不卖（默认） |
| PAPER | 模拟交易，只写入 `paper/`，绝不碰实盘持仓与钱包 |
| EXIT_ONLY | 只允许管理已有实盘持仓，需授权文件 |
| LIVE | 允许实盘交易，需单独授权文件；启动脚本拒绝直接启动 |

切换模式写入数据库审计表。控制台只读，没有切换 LIVE 或一键下单的入口。

## 模块导览

| 模块 | 作用 |
| --- | --- |
| `trader.py` | 主引擎：扫描 → 风控 → 买入 / 管理持仓 |
| `jupiter.py` · `rpc.py` · `tx_safety.py` · `tx_journal.py` | 下单与链上确认；先落盘签名再提交，未知状态不重试，交易白名单校验 |
| `hard_risk.py` · `token2022.py` · `exposure.py` · `risk.py` · `modes.py` | 一票否决风控、Token‑2022 危险扩展、敞口、熔断、模式 |
| `exits.py` · `lifecycle.py` · `position_monitor.py` | 阶梯止盈 / 硬止损 / 移动止损 |
| `scanner.py` · `universe.py` · `datasources.py` · `market_regime.py` | 候选发现与评分 |
| `strategies/` · `paper_*.py` · `paper_sim.py` | S0–S4 策略与纸面账户 / 引擎 / 24h 模拟 |
| `db.py` · `schema.sql` · `paper_schema.sql` | SQLite（WAL）审计库 |
| `console_app.py` | 只读 FastAPI 中文控制台（持仓、盈亏、策略排行榜、风控事件） |
| `night_ops.py` · `exit_only_preflight.py` | 夜间运维告警与 EXIT_ONLY 启动前检查 |
| `wallet_lease.py` · `heartbeat.py` · `reconcile.py` | 双机租约、心跳、链上对账 |
| `test_*.py` | 146+ 个单元 / 状态机 / 安全测试 |

策略规则见 [`STRATEGY_RULES.md`](STRATEGY_RULES.md)。

## 运行

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest -q          # 143 passed

./start_paper.sh             # 24h 纸面模拟，日志 paper_sim.log，数据 paper/paper.db
./start.sh                   # 只读控制台 http://127.0.0.1:8787/
python status.py             # 命令行状态
```

要初始化实盘钱包（可选，且不建议在未充分纸面验证前使用）：`python init_wallet.py` 只会打印**公钥**，私钥写入本地 `wallet.json`（600）。

## 免责声明

高风险，可能损失全部资金。按“现状”提供，使用风险自负，不构成投资建议。Built with Grok / AI-assisted coding.
