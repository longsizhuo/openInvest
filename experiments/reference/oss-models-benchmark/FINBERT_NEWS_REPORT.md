# FinBERT 双语快讯二阶回放

2026-12-04 · 基线 `ece50d62` · Linux ARM64 CPU

## 实测结论

**这批数据里，二阶错杀信号改善过短窗表现，但留出样本的长窗收益和 C3-v2 效用均落后。** 10 月收录留出共 73 条成熟事件 × 标的。二阶长窗扣费超额为 **−248.61 bp**，一阶为 **+90.38 bp**，旧规则为 **+180.16 bp**。二阶 C3-v2 效用为 **−9.06 pp**，一阶为 **−5.95 pp**，旧规则为 **−5.14 pp**。

事件门旧窗的 51 条反向做多候选揭示了期限差异。一阶做空在短窗为 −65.10 bp，反向做多为 +25.00 bp。到内生长窗，一阶做空为 +318.03 bp，反向做多为 −357.69 bp。10 月留出的 7 条反向候选在短窗和长窗都落后于一阶。11 月精确发布时间留出只有 14 条成熟行、3 个决策日，且未触发反向做多。

## 权重和输入

| 路由 | 模型和固定 revision | 训练年代说明 |
|---|---|---|
| 英文 | [ProsusAI/finbert](https://huggingface.co/ProsusAI/finbert/tree/0bc2ac10dda6929bcb1f77ccc43c7ec5c424f031) `0bc2ac10dda6929bcb1f77ccc43c7ec5c424f031` | 论文发表于 2019 年。金融续预训练使用 2008–2010 年 Reuters TRC2，情感微调使用 2014 年公布的 Financial PhraseBank。完整语料的精确截止日未披露。 |
| 中文 | [bardsai/finance-sentiment-zh-base](https://huggingface.co/bardsai/finance-sentiment-zh-base/tree/33595d152578da080c6e5c94b60eba15a769107f) `33595d152578da080c6e5c94b60eba15a769107f` | 基于 `bert-base-chinese`，使用 Financial PhraseBank 的中文译本微调，2023-07-12 首发。底座和译本的精确训练截止日未披露。 |

两份运行时 safetensors 都在 2026 年入库。逐项与历史 PyTorch 文件比对，每套 202 项张量均完全相等，分别对应 [英文历史 revision](https://huggingface.co/ProsusAI/finbert/tree/4556d13015211d73dccd3fdd39d39232506f3e43) 和 [中文历史 revision](https://huggingface.co/bardsai/finance-sentiment-zh-base/tree/dea555a19def5d13a06413969388102af62ff491)。训练语料依据见 [Prosus 论文 §4.2](https://arxiv.org/html/1908.10063#S4.SS2) 和 [bards.ai 模型卡](https://huggingface.co/bardsai/finance-sentiment-zh-base)。两套模型的权重许可分别为 CC BY-NC-SA 4.0 和 Apache 2.0。

服务对标题和摘要去除多余空白并去掉完全重复的摘要，按是否含汉字选择权重，截断到 192 tokens。原始 logits 经 softmax 按 `(positive, negative, neutral)` 输出。极性为 `P(positive) − P(negative)`，置信度为最大类概率。概率描述新闻文本的语气，市场方向和交易胜率分别由回放衡量。英文回放实际含 FT 原始 RSS 和 Yahoo Finance 转载的 Reuters，中文含新浪财经、东方财富等直采快讯。

独立中文验收使用 FinEntCN 测试集。将同一原文的实体标注合并，保留标签一致的 2,155 篇，对全文推理后取概率最高的类别。中文权重在这批真实新闻上的准确率为 **44.27%**，低于多数类基线的 **56.75%**。Macro-F1 为 **0.441**，多数类基线为 **0.241**。中性召回率高、精度低，表明模型在这批中文实体级标注文本中常把有方向的报道归为中性。[COLING 2025 论文](https://aclanthology.org/2025.coling-main.333/) · [固定测试集](https://github.com/NLP-Bin/SILC-EFSA/blob/0c3b42713579df4431b3aa838193a6917919a99d/Data/FinEntCN/test_org.json) · [独立验收结果](local/finentcn-metrics.json)

| 中文标签 | 样本 | 精度 | 召回 | F1 |
|---|---:|---:|---:|---:|
| 正面 | 1,223 | 0.890 | 0.363 | 0.516 |
| 负面 | 680 | 0.608 | 0.426 | 0.501 |
| 中性 | 252 | 0.187 | 0.873 | 0.307 |

## 样本和时间口径

| 窗口 | 新闻及行情输入 | 选入新闻 | 成熟行 / 事件 / 决策日 | 标的日 / 标的数 | 英文 / 中文行 | `H_long` 最小 / 中位 / 最大 |
|---|---|---:|---:|---:|---:|---:|
| 半年冻结归档 | `halfyear-20260506-20261106` 的新闻和冻结 OHLC，收录早于 10-08 13:00Z | 1,803 | 112 / 111 / 57 | 62 / 3 | 98 / 14 | 18 / 27 / 67 |
| 事件门旧窗 | `event-gate-replay-2026-10` 的 08-20 至 10-07 11:00Z 入库边界，旧库快照与公开 OHLC | 1,982 | 503 / 427 / 47 | 277 / 13 | 283 / 220 | 2 / 27 / 69 |
| 10 月收录留出 | 10-08 13:00Z 后半年归档与旧事件库并集，按 `event_id` 去重。成熟决策日为 10-08 至 10-19 | 231 | 73 / 60 / 8 | 46 / 11 | 21 / 52 | 6 / 30 / 38 |
| 11 月发布留出 | 11-07 至 11-13 版本库与公开 OHLC。成熟决策日为 11-09 至 11-11 | 432 | 14 / 14 / 3 | 8 / 4 | 5 / 9 | 6 / 10 / 23 |

- 旧库和半年 JSON 中的直采标题、摘要以抓取时间作为已公开的保守上界，决策还要等事件入库。基线复用 [event_stance_baseline_study.py](../../event_stance_baseline_study.py) 的入库可知原则。旧快照的 `stance`、`severity` 与标的归属可能含后续合并，历史组和 10 月收录留出均是回顾性近似。半年组与事件门旧窗存在重叠，逐窗读数。
- 11 月组使用带来源时钟、采集凭据和 `observed_at` 的最早合格事件版本。快讯须落在相邻两根收盘之间，版本和文本均在决策前取得。检索摘要、纯价格告警和超过 4 个日历日的收盘间距被排除。旧归档亦只纳入直接采集的公开新闻流。
- 每组先以来源 URL 对同标的去重，再按信息可得时间保留每标的每反应收盘的前两条新闻。使用既有 D20 公共标的范围及少量宽基参照，按原始事件标的匹配。样本选择和 0.80 概率阈值在本次收益读数前确定，未做搜参。10 月的时间切分沿用 D20 的 10-08 13:00Z 截止，指标与 D20 原预注册不同。
- 公开行情使用 12 月 4 日取得的 Yahoo Finance 复权日线，最多到 12 月 3 日。半年组使用原冻结 OHLC。按当地市场时钟确定收盘，期货新闻截止设在结算时段开始前并等待当日 session 完成。跨日实际交易以该标的的收盘序列为准。日线数据缺少逐笔执行、发行人基本面事件全集与完整历史报价版本，旧窗和两个留出均按历史观察分析。[NYSE](https://www.nyse.com/publicdocs/nyse/ICE_NYSE_2026_Yearly_Trading_Calendar.pdf) · [ASX](https://www.asx.com.au/markets/market-resources/trading-hours-calendar/cash-market-trading-hours) · [上交所](https://english.sse.com.cn/start/trading/schedule/) · [CME 黄金](https://www.cmegroup.com/content/dam/cmegroup/notices/ser/2025/12/ser-9637.pdf) · [CME 原油](https://cmegroupclientsite.atlassian.net/wiki/spaces/EPICSANDBOX/pages/457218849)
- 共同样本要求短路径、内生长窗终点及入场收盘都存在。四组分别有 95、114、32、38 条通过时间和封顶筛选的行因长窗未成熟被排除，另有各自的行情覆盖及收盘边界缺口。短窗指标也使用这批共同成熟行。

## 信号与计分

1. **旧规则**调用 `calc.sentiment._stance_score`。输入为已归档的 `opportunity`、`risk` 和 `neutral`，使用默认等权、无衰减。它是仓库实际使用的事件标签基线。
2. **FinBERT 一阶**以文本极性作连续得分。正面占优做多，负面占优做空，中性占优空仓。
3. **FinBERT 二阶**保留正面占优信号。负面占优遇到下跌破位继续做空，已核验的发行人下调指引也保留风险方向。反向做多要求 `P(negative) ≥ 0.80`、现价与 MA20 均在 MA120 上方或相等，并且价格抗跌（当日收益 ≥ 0）或单日跌幅至少 3% 且低于 MA20。其余负面信号空仓。两套信号都调用 [同一数值核](../../../src/openinvest/calc/news_reaction.py)，`contrarian_candidate` 表示待复核的量价背离。

**收益。** 反应收盘后形成信号，下一个交易日收盘入场，分别在入场后的 `H_short` 和 `H_long` 收盘退出。超额基准是决策时已经成熟的最近 252 条同资产、同期限收益均值。每次实际开关方向扣双边各 10 bp，按入场和退出各自名义金额计。表中收益按全部共同成熟行平均，空仓记 0。期货展期、指数复制、融资和融券费用未建模。

**IC。** 对连续方向分与未扣费前的超额收益计算 pooled Spearman。秩乘积按反应收盘的 UTC 日历日聚类，再以 Newey–West HAC 估计零秩协方差的 t 值，保留无新闻日期间隔。同一窗口各方案的短／长带宽分别为 5／94、5／49、4／11、2／2 个日历日。两个留出的独立日期少，长窗持有期高度重叠，t 值用于描述。

**C3-v2。** 直接调用 `calc.user_alpha.score_trajectory`。决策时用历史波动和双边摩擦推导 `H_short`，样本中均为 1 个交易日。`H_long` 使用当前 regime 已完整结束的历史段长度中位数，窗口在入场前固定。假设初始持有 1 手，`+1/0/−1` 对应 `ADD/HOLD/TRIM`，反事实采用同一手数和费用模型。效用为短窗避损加长窗机会，减全持仓短窗峰谷损失、减长窗相对最优可行行动的后悔。两项惩罚权重均为 1。账面单位为相对一手初始名义金额的百分点，正向越大越好。

## 三组策略的同样本对决

| 窗口 | 方案 | 多 / 空仓 / 空 | 短 IC（HAC t） | 长 IC（HAC t） | 短窗净超额 bp | 长窗净超额 bp |
|---|---|---:|---:|---:|---:|---:|
| 半年冻结归档 | 旧规则 | 29 / 30 / 53 | −0.192 (−1.64) | +0.065 (+1.77) | −41.09 | +31.49 |
| 半年冻结归档 | FinBERT 一阶 | 38 / 18 / 56 | −0.113 (−0.90) | +0.194 (+1.93) | −31.39 | +156.45 |
| 半年冻结归档 | FinBERT 二阶 | 40 / 45 / 27 | −0.185 (−1.31) | +0.172 (+2.05) | −36.37 | +76.60 |
| 事件门旧窗 | 旧规则 | 146 / 136 / 221 | −0.089 (−2.03) | −0.103 (−3.27) | −25.33 | −9.05 |
| 事件门旧窗 | FinBERT 一阶 | 177 / 114 / 212 | −0.071 (−1.38) | −0.017 (−0.56) | −22.07 | −11.96 |
| 事件门旧窗 | FinBERT 二阶 | 228 / 254 / 21 | −0.018 (−0.39) | −0.037 (−1.70) | −12.33 | −228.19 |
| 10 月收录留出 | 旧规则 | 10 / 28 / 35 | +0.010 (+0.09) | −0.110 (−1.13) | −2.37 | +180.16 |
| 10 月收录留出 | FinBERT 一阶 | 22 / 18 / 33 | +0.076 (+0.79) | +0.036 (+0.44) | −10.18 | +90.38 |
| 10 月收录留出 | FinBERT 二阶 | 29 / 40 / 4 | −0.101 (−1.20) | +0.037 (+0.34) | −16.65 | −248.61 |
| 11 月发布留出 | 旧规则 | 2 / 3 / 9 | +0.204 (+2.49) | +0.326 (+1.66) | +46.73 | +603.09 |
| 11 月发布留出 | FinBERT 一阶 | 1 / 7 / 6 | +0.118 (+0.89) | −0.142 (−1.00) | +37.75 | +256.83 |
| 11 月发布留出 | FinBERT 二阶 | 1 / 10 / 3 | +0.006 (+0.02) | +0.072 (+0.37) | +19.01 | +150.82 |

| 窗口 | 方案 | 短窗损失 pp | 长窗后悔 pp | 相对 HOLD 短／长 pp | C3-v2 效用 pp |
|---|---|---:|---:|---:|---:|
| 半年冻结归档 | 旧规则 | 0.62 | 6.55 | −0.34 / −0.43 | −5.81 |
| 半年冻结归档 | FinBERT 一阶 | 0.63 | 5.58 | −0.23 / +0.54 | −4.04 |
| 半年冻结归档 | FinBERT 二阶 | 0.77 | 5.31 | −0.31 / +0.81 | −3.99 |
| 事件门旧窗 | 旧规则 | 0.55 | 5.84 | −0.18 / −0.32 | −5.89 |
| 事件门旧窗 | FinBERT 一阶 | 0.58 | 5.73 | −0.15 / −0.20 | −5.71 |
| 事件门旧窗 | FinBERT 二阶 | 0.83 | 6.98 | −0.08 / −1.45 | −7.29 |
| 10 月收录留出 | 旧规则 | 0.29 | 5.16 | +0.04 / +1.40 | −5.14 |
| 10 月收录留出 | FinBERT 一阶 | 0.39 | 5.89 | −0.04 / +0.67 | −5.95 |
| 10 月收录留出 | FinBERT 二阶 | 0.70 | 8.50 | −0.13 / −1.94 | −9.06 |
| 11 月发布留出 | 旧规则 | 0.31 | 2.19 | +0.54 / +5.63 | −1.58 |
| 11 月发布留出 | FinBERT 一阶 | 0.62 | 5.27 | +0.45 / +2.56 | −5.36 |
| 11 月发布留出 | FinBERT 二阶 | 0.84 | 6.31 | +0.23 / +1.52 | −6.84 |

## 二阶动作的影响

| 窗口 | 二阶分类 | 成熟行 | 一阶短／长 bp | 二阶短／长 bp | 一阶 → 二阶 C3-v2 pp |
|---|---|---:|---:|---:|---:|
| 半年冻结归档 | 反向候选 | 2 | −11.97 / +61.15 | −28.03 / −101.84 | −6.61 → +2.86 |
| 半年冻结归档 | 破位 | 27 | −45.18 / +327.58 | −45.18 / +327.58 | −7.31 → −7.31 |
| 半年冻结归档 | 未确认利空 | 27 | +19.45 / +319.16 | 0 / 0 | −4.71 → −5.24 |
| 事件门旧窗 | 反向候选 | 51 | −65.10 / +318.03 | +25.00 / −357.69 | −2.03 → −5.60 |
| 事件门旧窗 | 破位 | 21 | −8.49 / +339.87 | −8.49 / +339.87 | −6.75 → −6.75 |
| 事件门旧窗 | 未确认利空 | 140 | −2.17 / +530.71 | 0 / 0 | −1.78 → −6.16 |
| 10 月收录留出 | 反向候选 | 7 | −3.37 / +655.86 | −36.63 / −694.90 | −0.37 → −11.51 |
| 10 月收录留出 | 破位 | 4 | +28.57 / +1,044.45 | +28.57 / +1,044.45 | +0.42 → +0.42 |
| 10 月收录留出 | 未确认利空 | 22 | +10.87 / +695.02 | 0 / 0 | −0.36 → −7.15 |
| 11 月发布留出 | 反向候选 | 0 | — | — | — |
| 11 月发布留出 | 破位 | 3 | +17.31 / +882.98 | +17.31 / +882.98 | +1.45 → +1.45 |
| 11 月发布留出 | 未确认利空 | 3 | +87.46 / +494.72 | 0 / 0 | +0.95 → −5.96 |

事件门旧窗二阶策略把活跃样本从 389 行降到 249 行。按活跃行平均，短窗从 −28.54 bp 改善到 −24.91 bp，长窗从 −15.47 bp 降到 −460.95 bp。反向开多和取消未确认的空单都损失了长窗收益。按模型切分，事件门旧窗二阶长窗英文为 −197.89 bp，中文为 −267.15 bp，弱势同时出现在两种文本里。

标题可能描述政策、市场或其他公司，映射到相关资产时存在方向歧义。表中的破位由均线和价格确认。本次样本未见独立的、可从原文复算的指引下调触发，代码路径由测试覆盖。识别散户订单流或确认发行人基本面需要额外证据。

## 复现

CPU 环境安装使用 `uv sync --locked --extra finbert`。本机测试版本为 PyTorch `2.15.0+cpu`、Transformers `4.57.6`。运行时默认读本地缓存。首次下载可在联网环境执行下方命令，省略 `HF_HUB_OFFLINE=1`，并向回放参数加入 `--download-models`。缓存就绪后设置 `INVEST_EVENT_FINBERT_ENABLED=true`，共享事件简报和已完成收盘的二阶分析会使用双语特征。

只准备运行时权重时，也可直接填充 Hugging Face 缓存。

```bash
uv run --locked --extra finbert hf download ProsusAI/finbert \
  --revision 0bc2ac10dda6929bcb1f77ccc43c7ec5c424f031 --include '*.json' vocab.txt model.safetensors
uv run --locked --extra finbert hf download bardsai/finance-sentiment-zh-base \
  --revision 33595d152578da080c6e5c94b60eba15a769107f --include '*.json' vocab.txt model.safetensors
```

```bash
export HF_HUB_OFFLINE=1 OMP_NUM_THREADS=2 TOKENIZERS_PARALLELISM=false
export PYTHON_DOTENV_DISABLED=1
work="experiments/reference/oss-models-benchmark/local"
export INVEST_HOME="$PWD/$work/isolated-home"
uv run --locked --extra finbert python -m scripts.research.finbert_news_replay \
  --halfyear /home/ubuntu/openinvest-research-runs/halfyear-20260506-20261106 \
  --gate-db /home/ubuntu/openinvest-research-runs/recovery-runtime-recheck-20261107/primary-raw/db/events.db \
  --vintage-db /home/ubuntu/projects-review/invest/db/events.db \
  --quotes "$work/yahoo-ohlc-20261204.json" \
  --output "$work/replayed-results.json"
```

本次回放保存了 [完整聚合结果](local/results.json) 和 [权重等值校验](local/weight-comparison.json)。原始快讯与逐事件收益未写入受版本控制的报告。

| 输入 | SHA-256 |
|---|---|
| 半年 `news-events.json` | `37c850c59822b7a5039f945d9c759f1c5c84d8209f7cfd9d14cd8f0716e1cf1d` |
| 半年 `frozen-price-history-full.json` | `82d8904305440a1a3a8fd433a1470b43805e7372e0d34a81b6a992f735fcc78d` |
| 旧事件库快照 | `05e8144c99c67699bc7696394135dbb9a0a9c3006f67edb1d8cd2d1556b22c62` |
| 带 `event_versions` 的事件库 | `59feec70ee5bd46393ab156b7ce1fa13abd54f3ef63591319b0c5839f0b2c4b7` |
| 补齐留出样本的公开 OHLC | `ebe72c99cea626f2f2876f4c02d5702b0039ed8477ad657680f7b12edea058f1` |
| FinEntCN 测试集 | `3a71594cfc8d125eca2f85a8f9f74514a3a2719007fc14c4a74c1af96d8083c0` |
| 英文 `model.safetensors` | `e5897858ff819aad7629b96ce521ae5477952d03634ef5dd30ed2d76357a9f00` |
| 中文 `model.safetensors` | `a4229edc6cd654ef52f41340466ce3dbdfea92b47df1ea22e0e299d2546f9abb` |

## 工程验收

`lint-imports --no-cache` 的 3 条契约通过，AST 守卫覆盖 45 个纯模块。默认依赖导出和实际导入检查确认核心客户端可在不加载模型依赖的情况下运行。

Docker 用 `--network none` 挂载只读工作树、锁定依赖及两套权重。开启 `OPENINVEST_FINBERT_TEST_WEIGHTS=1`，覆盖真实双语模型推理、未来来源过滤和收盘后发布的快讯。`tests` 与 `experiments/signal-eval` 全量测试 **5,204 通过，13 跳过**。[断网测试日志](local/docker-pytest.log)
