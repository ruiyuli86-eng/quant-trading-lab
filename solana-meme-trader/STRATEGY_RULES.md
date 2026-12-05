# PAPER 策略入场与退出规则

全部仅用于模拟账户（初始 1 SOL，单笔 0.1，最多 3 仓，日亏熔断 0.3 SOL）。
不修改实盘资金权限。各策略独立出信号，不强制投票。硬风控一票否决。
入场/退出均使用当时真实 Jupiter 报价；报价失败记为失败，不用未来价格，不虚构成交。

## 统一硬风控（否决即禁止开仓）

- RugCheck fail-closed（接口/字段异常或未通过均拒绝）
- Token-2022 扩展：存在 TransferFeeConfig、TransferHook、PermanentDelegate、NonTransferable、MintCloseAuthority、ConfidentialTransfer、Pausable，或 DefaultAccountState=frozen，或无法解析，均拒绝
- 流动性低于策略门槛，或行情数据超过 90 秒过期
- 模拟账户日亏熔断、满仓、余额不足

## S0 原版基准（exit=ladder）

- 入场：现有 `scanner.score_pair` 评分 ≥ 65（内含流动性 ≥ $20k、市值 $50k–$5M、24h 成交额 ≥ $25k、24h 笔数 ≥ 200、1h 买>卖等硬过滤）
- 退出（原版梯子）：
  - 硬止损 −30%
  - 2x 卖出原仓 50%，此后止损 = max(保本, 峰值 × 0.75)（即峰值回撤 25%）
  - 3x 卖出原仓 25%
  - 5x 卖出原仓 15%
  - 留 10%，25% 移动止损

## S1 新币早期发现（exit=short）

- 入场：dex=pumpswap；池龄 5–180 分钟；流动性 ≥ $15,000；1h 买单 ≥ 30；1h 买/卖比 ≥ 1.2
- 退出（短线）：+40% 卖出剩余 70%；止损 −15%；最长持仓 45 分钟

## S2 市场趋势突破（exit=trail）

- 入场：流动性 ≥ $25,000；GeckoTerminal 5m OHLCV；收盘突破近 20 根最高价，且量能 ≥ 1.5× 均量；突破后涨幅不超过 8%（避免追高）。只用 t ≤ now 的 K 线。
- 退出（移动止盈）：浮盈 +20% 后启动；自峰值回撤 15% 出场，止损不低于保本

## S3 独立钱包资金流（exit=flow）

- 入场：流动性 ≥ $20,000；1h 买单 ≥ 40；买/卖比 ≥ 1.5；若能从 GeckoTerminal 成交拿到地址，则独立买家数 ≥ 15，否则用 `buys_1h × 0.6` 的降级估计并标记 `degraded_dex_txns_no_gmgn`
- 无 GMGN key：钱包聚类、资金来源、真实持有时长不可用，写入 `wallet_clustering=unavailable_no_gmgn`，不伪造
- 退出：买/卖比 < 0.70 视为资金流异常全部退出；另保留 −30% 价格止损

## S4 热点二次启动（exit=time，实验）

- 入场：24h 涨幅 ≥ 50%；近 1h 回撤幅度在 20%–45%；1h 成交额 ≥ 1.3×（6h 成交额/6）；流动性 ≥ $20,000
- 退出（时间止损）：最长持仓 120 分钟；硬止损 −25%

## 独立退出实验（不覆盖 S0 基准）

共享 S0 入场信号，独立虚拟账户：

- `S0.short` / `S0.trail` / `S0.time` / `S0.flow`

参数见 `paper_config.py`。新参数只能以 `S2.v2` 这类独立实验版本运行。
