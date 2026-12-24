"""可调参数 dataclass — 走注入链（default → YAML → CLI → env）

这些参数可以被 sweep runner / CLI / env 自由覆盖。
locked 参数在 locked.py 里，不经过这里。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LanguageConfig:
    """语言偏好配置（v1）"""
    invest_lang: str = "zh"


@dataclass(frozen=True)
class PortfolioConfig:
    """基准币种：总资产 / 可投子弹 / 委员会金额字段与阈值都按它算（2026-10 第 1 步）。
    阈值仍按人民币标定、运行时换算（utils/base_currency）。ISO 三字母码；改它=迁移，历史记录不跟着变。"""
    base_currency: str = "CNY"
    # 账户业绩 vs 基准的标的（yfinance symbol）：status performance.benchmark / 日报"账户业绩"段。
    # 默认沪深 300 ETF（510300.SS）：指数本身 000300.SS 在 Yahoo 只回 1 根 bar（2026-10 实测，
    # core/benchmarks 折线图缓存同样只有 1 个点），ETF 全历史可用。持有跟踪它的 ETF 时自相关，
    # 换一个"不持有的市场"（^GSPC / VAS.AX …）。空串 = 不比。
    benchmark_symbol: str = "510300.SS"


@dataclass(frozen=True)
class RegimeConfig:
    """Regime 分类阈值 — 簇 1-4

    来源: core/regime.py:35-55 THRESHOLDS dict
    """
    # 簇 1: Crash 触发器（紧密耦合，联合 sweep）
    # #113 尺度无关化：波动腿改 spike ratio（当日 ATR% ÷ 自身 1 年中位）
    crash_atr_spike_ratio_min: float = 2.0
    crash_drawdown_30d_pct: float = 20.0
    crash_deep_drawdown_30d_pct: float = 30.0
    # 簇 2: Trend 趋势（半独立）
    # #113：MA spread% ÷ 自身中位 ATR%（"多少个典型日波"）。R=3.6 在 NDQ 校准
    # （新旧一致率 93.4%），恰好等于旧手调值在比值空间的收敛点
    trend_spread_atr_ratio: float = 3.6
    # 簇 3: Recovery 判定（紧密耦合）
    recovery_rebound_pct: float = 10.0
    recovery_quantile_max: float = 0.50
    # 簇 4: 价格分位（弱耦合）
    low_quantile_threshold: float = 0.20
    high_quantile_threshold: float = 0.80


@dataclass(frozen=True)
class VerdictConfig:
    """Verdict sanity check 阈值 — Type B 事后口径

    来源: core/committee.py:206-220 THRESHOLDS dict
    """
    buy_confidence_overdrive: float = 0.95  # legacy audit comparison only; no directional veto
    buy_confidence_downgrade_to: float = 0.6  # legacy audit comparison only
    alloc_cny_ceiling: float = 100_000
    # Explicit resource budget, matching the provider's documented thinking
    # default; this is not a market threshold or a permission to trade.
    reasoning_verifier_max_tokens: int = 65536
    worker_unavailable_confidence_floor: float = 0.4
    # force-HOLD 时统一的 confidence 上限（Sanity 4：集中度 lens 关闭覆盖集中度减仓用）。
    # 与 worker_unavailable_confidence_floor 同默认但语义独立，便于分别 tune。
    forced_hold_confidence_ceiling: float = 0.4
    # 集中度 lens 开关（2026-06 用户裁决；2026-06-25 默认翻 OFF，见 ADR-020）：
    # openInvest 持仓常是「自选 / watchlist」而非用户全部净资产 → 「持仓集中度=风险」这个前提
    # 对默认用户就是错的，反复修它的算法（NaN 价 #89 / solvency #84）只会冒新 bug。集中度改为 opt-in：
    #   False（默认）= 不因持仓集中度建议减仓（无条件 force-HOLD 掉 TRIM_REASON=concentration，
    #     并在 Risk/CIO prompt 压掉超配规则）；仍保留波动/回撤/止损/估值/压力测试风险。
    #   True = 把全部净资产都录进系统、想要「超配减仓」视角的用户显式开启。
    # env: INVEST_VERDICT_CONCENTRATION_LENS_ENABLED=true
    concentration_lens_enabled: bool = False
    # 现金仓位机会成本规则开关（2026-06-30 用户裁决，默认 OFF，见 ADR-024）：
    # 旧硬编码规则「CONCENTRATION_PCT < 20% → 不允许 HOLD，默认至少 ACCUMULATE」是激进部署
    # 杠杆（"持币观望不是免费的"），对默认用户过于强势。改为 opt-in：
    #   False（默认）= 不强制部署：HOLD 在任何仓位/任何现金比例都是合法 default，是否加仓纯按
    #     Quant/Macro/Risk 信号 + 估值/趋势证据决定。
    #   True = 想要"低集中度就至少建试探仓"行为的用户显式开启。
    # env: INVEST_VERDICT_CASH_OPPORTUNITY_COST_RULE_ENABLED=true
    cash_opportunity_cost_rule_enabled: bool = False
    # 零花钱账户 + 强破产兜底时的 TRIM 约束阈值
    # 默认 0 = 禁用（等 sweep ADR-011 出 OOS 验证后再设真实值，遵守 ADR-010 rule 4）
    trim_no_trim_loss_pct: float = 0.0   # legacy audit only; not injected as a market veto
    trim_caution_loss_pct: float = 0.0   # legacy audit only
    # 风险档（2026-06 regime 方向锁消融结论的显式化）：
    # - steady（默认）= 无方向锁（B 链）：Sharpe 最优、回撤最浅、熊市稳
    # - aggressive = uptrend 顺势加仓杠杆：HOLD→ACCUMULATE（消融证明 = 纯杠杆，
    #   牛市 +CR 但 −Sharpe + 深 MaxDD + 熊市更亏；是风险偏好，不是 alpha）
    # env: INVEST_VERDICT_RISK_PROFILE=aggressive
    risk_profile: str = "steady"  # preference only; no deterministic direction rewrite
    # 黄金 VIX/ATR 防御腿"分批 DCA"（2026-06-13 用户裁决，wiki 18 §5）：高 VIX 区不再
    # 全拦黄金买入，改"放行但强制分批"——尊重中位右偏(典型涨,不该禁)，用时间分散吃
    # 厚左尾(挤兑坑真实且 fit 期更深)。两条腿(VIX OR ATR)合成单一分批计划。
    # 参数=机制选定的圆整值（左尾样本 ~6-20 太脆，非数据优化），靠反事实账本将来调。
    # dataclass 默认关=退回全拦旧行为（安全）；defaults.yaml 开=用户裁决的生产值。
    gold_defense_dca_enabled: bool = False
    gold_defense_dca_n_tranches: int = 3          # 最多分几批
    gold_defense_dca_fraction: float = 0.3333     # 每批=意图金额×此比例（≈1/3）
    gold_defense_dca_min_spacing_days: int = 5    # 两批至少隔几个交易日
    gold_defense_dca_window_days: int = 20        # N 批配额的滚动计数窗（交易日，≈3-4周）


@dataclass(frozen=True)
class DreamingTunableConfig:
    """Dreaming 可调参数 — 簇 7-8

    来源: jobs/dreaming.py:64-66
    """
    min_recall: int = 3
    lookback_days: int = 90
    windows: tuple[int, ...] = (7, 30)
    # Deep Sleep 写 insights 前过一次廉价 LLM 验伪（挑 spurious correlation）。默认关=零 LLM 成本。
    # 原 INVEST_DREAMING_LLM_VERIFY 裸 os.getenv 已收进 config（_loader 的 _LEGACY_MAP 向后兼容）。
    llm_verify_enabled: bool = False


@dataclass(frozen=True)
class MacroBucketConfig:
    """VIX/TNX 分桶 — 簇 6

    来源: jobs/dreaming.py:227-238 _classify_regime()
    """
    vix_low: float = 18.0
    vix_high: float = 25.0
    tnx_low: float = 4.0
    tnx_high: float = 4.5


@dataclass(frozen=True)
class SentimentConfig:
    """情绪表盘阈值（VIX 近 2 年分位的恐慌/贪婪分档 + 快崩哨兵线）

    来源: utils/sentiment.py（2026-06-09 加维度时的模块常量，迁入 config 统一维护）
    分位口径: 高 VIX = 恐慌。fear/greed 两侧分档 + defense 哨兵线独立可调。
    """
    vix_extreme_fear_q: float = 0.85
    vix_fear_q: float = 0.65
    vix_greed_q: float = 0.35
    vix_extreme_greed_q: float = 0.15
    # VIX 分位 ≥ 此值 → INDEP_DEFENSE_FLAG=on（独立于 MA regime 的快崩哨兵，
    # 触发 parse_cio_memo 确定性买侧降级）。注意低波动期的"高分位"也会触发
    # （如 VIX=21 站上 2y 87% 分位）——嫌敏感就抬这条线。
    vix_defense_quantile: float = 0.85
    # 独立快崩防御 ATR 腿（资产级，通用口径）：当日 ATR% / 自身近 1 年滚动中位
    # ATR% ≥ 此比值 → 触发。尺度无关（任何资产自校准，无 per-asset magic number），
    # 对历史尖峰稳健（分位制会被窗内旧尖峰脱敏，中位基线不受尾部影响）。
    # 2.0 = 波动较自身常态翻倍。确定性 sweep 依据见 scripts/archive/tune_defense_thresholds.py：
    # OR 组合 capture NDQ 3/3、GC 13/16，ATR 腿独立 on_rate 3.6%/3.7%。
    atr_defense_spike_ratio: float = 2.0
    # EVENT_STANCE 聚合（utils/sentiment.py）：severity 权重 + 时效半衰期。
    # **默认值 = 逐位等价旧纯计数**（等权 + half_life=0 禁用衰减 + band=0）。
    # 2026-06-11 经 scripts/research/eval_event_stance.py 验证判 INSUFFICIENT_DATA
    # （事件史仅 ~25d、信号日 7-17）；2026-10-08 重评结案：加权/衰减未达预注册判据
    # （仅 1/4 格胜出，需 ≥2/3）→ **保持纯计数，默认值不动**。日后若重开
    # 须重新预注册（ADR-010 rule 4 同款纪律，先例 trim_no_trim_loss_pct）；
    # 启用衰减必须同时设 neutral_band>0。
    event_stance_w_low: float = 1.0
    event_stance_w_mid: float = 1.0
    event_stance_w_high: float = 1.0
    event_stance_half_life_hours: float = 0.0   # 0 = 禁用时效衰减
    event_stance_neutral_band: float = 0.0      # |score| ≤ band → neutral


@dataclass(frozen=True)
class PathConfig:
    """路径分布校准层参数（core/regime_probability.calibrate_profile）

    2026-06 walk-forward 时代分桶（n=1579，2007→2026）诊断：带覆盖 7 个时代
    6 个 <80% 目标、小样本 regime 桶（downtrend）最差。两参数经 fit(≤2017)/
    OOS(2018+) 验证后才设非禁用默认值（ADR-010 rule 4，先例 trim_*_pct）。

    **dataclass 默认=禁用(0/1) 是有意的安全模式，不是与 YAML 漂移**：经验证的
    生产值(80/1.1)在 defaults.yaml；dataclass 走"配置缺失→graceful 退化到不校准"
    而非应用未验证参数。改默认值前必须先过 scripts/research/fit_path_calibration.py。
    """
    shrinkage_k: float = 0.0    # 条件→无条件收缩强度；0 = 禁用（生产值见 defaults.yaml）
    band_gamma: float = 1.0     # P10/P90/downside 带宽扩张系数；1 = 禁用（同上）


@dataclass(frozen=True)
class ValuationConfig:
    """估值 brief 阈值（权益类 trailing PE 绝对水平分档）

    来源: utils/valuation.py（2026-06-09 加维度时的模块常量，迁入 config 统一维护）
    """
    pe_expensive: float = 30.0   # trailing PE ≥ 此值判"偏贵"（纳指类成长股经验阈值）
    pe_cheap: float = 18.0       # trailing PE < 此值判"中性偏低"


@dataclass(frozen=True)
class OracleAccuracyConfig:
    """Verdict Oracle Accuracy 阈值 — 簇 9

    来源: core/backtest_reward.py:150-178 verdict_oracle_accuracy()
    """
    buy_positive: float = 5.0
    buy_negative: float = -3.0
    accumulate_positive: float = 3.0
    accumulate_negative: float = -3.0
    hold_neutral: float = 3.0
    hold_wrong: float = 8.0
    trim_positive: float = -3.0
    trim_negative: float = 5.0
    sell_positive: float = -5.0
    sell_negative: float = 3.0


@dataclass(frozen=True)
class RewardConfig:
    """Reward 函数权重

    来源: core/backtest_reward.py:54-58 compute_strategy_reward()
           core/backtest_reward.py:91-92 forward_window_reward()
    """
    weight_annualized_return: float = 1.0
    weight_max_drawdown: float = -0.5
    weight_alpha_vs_yuebao: float = 0.5
    weight_sharpe_bonus: float = 0.2
    sharpe_bonus_threshold: float = 1.0
    lam_mdd: float = 1.0
    lam_return: float = 0.05


@dataclass(frozen=True)
class DCAConfig:
    """自动定投（DCA）参数 — 子弹池模型（见 ADR-018）

    日定投在第三方平台/银行卡侧自动扣款，钱不来自 portfolio 子弹池现金 → 走
    buy(source_type="external_funding") 入账（不扣 cash）。本系统按 amount_cny
    估算每日买入量记账，月度用真实基金余额对账校准。

    dataclass 默认=禁用（安全模式）：fork 用户 / 未配置时绝不自动动账本。
    用户经 /api/config 或 INVEST_DCA_* env 开启。
    """
    auto_dca_enabled: bool = False              # 总开关（默认关）
    auto_dca_amount_cny: float = 100.0          # 每个 symbol 每次定投基准金额（CNY）
    auto_dca_symbols: tuple[str, ...] = ()      # 定投标的 yfinance symbol，如 ("510300.SS",)；仅北京 15:30 前收盘的市场（休市闸按北京日期比 bar，见 ADR-018）


@dataclass(frozen=True)
class AutopilotConfig:
    """全自动模拟账户（paper autopilot，jobs/paper_autopilot.py）

    运行在独立 INVEST_HOME 里的 opt-in 执行层：把当日委员会裁决按确定性规则在本地账本上成交。
    不下真单、不碰真实账户。dataclass 默认=禁用：fork 用户 / 生产 hub 未开启时 job 直接 no-op。
    """
    enabled: bool = False                       # 总开关（默认关）
    commission_bps: float = 3.0                 # 买卖双边手续费（万分之几）
    min_order_cny: float = 500.0                # 折算后小于它的单不下（记 skip too_small）


@dataclass(frozen=True)
class IbkrConfig:
    """盈透实盘 autopilot（jobs/ibkr_autopilot.py：LLM 选标的 + LLM 定当日订单）——**下真单**。

    只应在独立 INVEST_HOME 开（该 home 的 target_assets = 盈透账户里交易的 USD 标的）。
    dataclass 默认=禁用 + 试算：fork 用户 / 生产 hub 零影响；打开后默认也只 whatIfOrder 试算不下单。
    金额上限全按 USD，是硬闸（LLM 给多少都先钳到这里）。
    **故意不进 API_SETTABLE**：MCP / web API / agent 的 config set 改不了它——只能由运营者用
    INVEST_IBKR_* 环境变量（cron 行）或该 home 的 memory/.state/config_overrides.json 设。
    """
    enabled: bool = False                       # 总开关（默认关）
    dry_run: bool = True                        # True=只 whatIfOrder 试算，不下单、不换汇
    account: str = ""                           # 盈透账户号（U… 实盘 / DU… 模拟）；连上的账户不符就不动
    max_order_usd: float = 100.0                # 单笔上限
    max_day_usd: float = 150.0                  # 单日累计上限（含已挂未成交 + 当日已成交）
    min_order_usd: float = 20.0                 # 小于它不下（每单佣金最低 USD 0.35，太小的单佣金占比过高）
    max_batches_per_day: int = 4                # 每天最多几批订单（1 = 第一批，之后盘中追加）：防失控 / 被外部内容诱导反复下单
    port: int = 4001                            # 本机网关 API 端口（实盘 4001；同机再跑一个模拟盘网关时用别的端口）
    notify_cmd: str = ""                        # 通知改走这条命令（标题+正文从 stdin 进，如 `hermes send --to discord:me --quiet`）；空 / 失败 = 发邮件


@dataclass(frozen=True)
class EventConfig:
    """事件感知与向量召回（Event RAG & Event Watcher）参数
    
    默认开启，允许用户在 GUI/API/CLI 中运行时配置。
    """
    enabled: bool = True                        # 是否启用盘中新闻事件向量召回并注入委员会决策
    rag_window_days: int = 7                    # 向量召回新闻事件的最长历史天数
    rag_min_severity: str = "mid"               # 向量召回新闻事件的最低严重度级别
    rag_top_k: int = 8                          # 每个标的召回的新闻事件最大数量
    finbert_enabled: bool = False               # 本地已缓存的可选 FinBERT 权重
    # 同论点（转载/改写稿）在 brief 里最多出几条，超出的折叠，并在保留条 claim 行末标 "(×N 来源)"；
    # EVENT_STANCE 计数随 brief 同步。0 = 不归并。同论点 = 影响标的集合 / stance / severity / 来源身份
    # （agent vs 爬虫）都相同 + 整句 claim 相似度 >= 0.85 + 数字按顺序一致，详见 core/runner/event_format.py。
    max_corroboration: int = 1
    max_per_source: int = 15                    # 每次拉取新闻的最大条数
    # #153②：RSS 泛头条预过滤——标题/摘要含 watched 别名或 macro 关键词才进 LLM
    # 归一化（审计：两个泛头条 feed 占 72% 产出、92% 事件与持仓无关）。
    # env 开关 INVEST_EVENT_RSS_PREFILTER_ENABLED=0 可关。
    rss_prefilter_enabled: bool = True
    min_severity: str = "mid"                   # 触发重跑委员会的最低严重度级别
    max_rounds: int = 2                         # 触发重跑委员会时的最大辩论轮数
    # 事件触发委员会的频控（2026-10，services/event_trigger.py）：爬虫 event_watch 与
    # agent 投喂 ingest_event 两条门共享。agent 投喂门接上触发闸后 Hermes 哨兵每天
    # 喂 20-30 条，不限频会把委员会跑成刷屏。按 symbol 计（多 symbol task 算 N 个）。
    committee_cooldown_hours: int = 12          # 同 symbol 事件触发委员会后的冷却小时数
    committee_daily_cap: int = 4                # 任意滚动 24h 内事件触发委员会上限（0=停触发）
    # 冷却期内新事件 severity 严格高于开冷却那条 → 越级放行（仍受日上限）。回放发现
    # sev-2 前瞻开的 12h 冷却会吞掉随后的 sev-3 实锤（财报前瞻 → 财报结果）。
    committee_escalation_bypass: bool = True
    # event_watch 扫描窗口（5 字段 crontab，按 jobs/event_watch.yml 的 timezone=Asia/Shanghai 解释）。
    # 默认全天每半小时；市场价格扫描不能替代夜间新闻，来源内容复用和调用预算另行约束。
    # 2026-07-03 修正：旧 yml "*/30 0-7 * * 1-5" 实际跑在北京 0-7:30（注释误标成 UTC），
    # 错开美盘上半场 → 黄金 10 分钟垂直拉升无报警。scheduler 每 10 分钟自动拾取此值改动。
    watch_schedule: str = "*/30 * * * *"
    # ---- 价格异动哨兵（ADR-025，jobs/price_sentinel.py）----
    sentinel_enabled: bool = True               # 垂直线哨兵总开关
    risk_alerts_enabled: bool = False            # 用户选择的独立风险提醒；不受泛新闻静默/HOLD影响
    email_enabled: bool = True                  # 邮件通道开关，不停止监控或改写判断
    email_mode: str = "all"                     # all / daily_and_risk / daily_and_signals / daily / off；兼容既有用户
    email_daily_cap: int = 5                    # 滚动24小时发送预算，不是市场判断阈值
    operational_alerts_enabled: bool = True      # 独立维护通知策略；检测与详细审计持续保留
    risk_tail_probability: float = 0.05         # 监测敏感度；不是后续涨跌概率
    risk_reference_sessions: int = 252          # 只用当前交易日前的历史窗口
    risk_min_reference_samples: int = 60        # 数据充分性要求；不足时明确未知
    sentinel_atr_mult: float = 0.8              # 触发倍数：|10min 涨跌| ≥ mult × 日ATR%
    sentinel_cooldown_min: int = 120            # 同 symbol 同方向冷却分钟数
    sentinel_schedule: str = "*/5 * * * *"  # 全市场覆盖；闭市/陈旧行情逐资产标明


@dataclass(frozen=True)
class StalenessConfig:
    """价格数据陈旧判定与硬熔断阈值"""
    price_stale_days: int = 3                   # 超过 N 天显示软警告
    hard_abort_stale_days: int = 7              # 超过 N 天硬熔断跳过运行


@dataclass(frozen=True)
class SchedulerConfig:
    """调度器运维参数（不进 API_SETTABLE：ping URL 本身是凭据，只经 env / yaml 配）"""
    # healthchecks.io 式外部心跳 URL；空 = 不发。调度器每 5 分钟 GET 一次，失败只记日志。
    # env: INVEST_SCHEDULER_HEARTBEAT_URL。用法见 docs/wiki/08-deployment.md。
    heartbeat_url: str = ""
    # Operational review trigger, not a market threshold or trading instruction.
    decision_hold_review_days: int = 20


@dataclass(frozen=True)
class FundConfig:
    """场外公募基金两段式（ADR-027 D5，calc/fund_rules.py）

    ``confirm_lag_days``：下单后第几个交易日确认份额（T = 定价日，确认日 = T + lag），按基金类型取；
    类型从东方财富基金概况推断（QDII / FOF），取不到按 ``default`` 并在记录里标 ``lag_source=default``。
    YAML 里只写想改的键（dict 与默认值深合并）：``fund: {confirm_lag_days: {qdii: 3}}``。
    不进 API_SETTABLE（dict 型）；改 defaults.yaml 的 fund: 段。
    """
    confirm_lag_days: dict = field(default_factory=lambda: {"default": 1, "qdii": 2, "fof": 2})


@dataclass(frozen=True)
class SonnetArmConfig:
    """纸面舰队「Sonnet 模型臂」（scripts/backtest_committee.py --sonnet-arm）的 LLM 覆盖。

    只在该臂作用域内覆盖 utils.llm.get_llm_config*；其余臂 / live 照旧读全局 LLM_*（舰队 cron 钉 DeepSeek）。
    API key 不进配置：只存**环境变量名**（api_key_env），值由 cron 从 .env 注入，别写进仓库。
    """
    model: str = "claude-sonnet-5-5"
    base_url: str = "https://api.anthropic.com/v1"   # Anthropic 的 OpenAI 兼容端点（生产委员会同款）
    api_key_env: str = "FLEET_SONNET_API_KEY"


@dataclass(frozen=True)
class FleetConfig:
    """纸面舰队实验臂配置（不进 API_SETTABLE：嵌套 + 含端点；改 defaults.yaml 的 fleet: 段）"""
    sonnet_arm: SonnetArmConfig = field(default_factory=SonnetArmConfig)


@dataclass(frozen=True)
class MarketRulesConfig:
    """Versioned legacy market heuristics; defaults preserve the prior numeric policy.

    These may be proposed for calibration, never self-relaxed without evaluation.
    They are separate from money caps, source integrity and scoring definitions.
    """
    quantile_low: float = 30.0
    quantile_high: float = 70.0
    rsi_trend_low: float = 50.0
    rsi_high: float = 70.0
    ma_deviation_pct: float = 15.0
    exhaustion_flags: int = 2
    risk_strength_high: float = 7.0
    risk_strength_low: float = 3.0
    macro_neutral_low: float = -2.0
    macro_neutral_high: float = 2.0
    review_loss_pct: float = 5.0
    review_profit_pct: float = 10.0
    vix_rise_from: float = 15.0
    vix_rise_to: float = 18.0
    per_asset: dict = field(default_factory=dict)

    def __post_init__(self):
        import math
        from dataclasses import fields
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name != "per_asset" and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                raise ValueError(f"market_rules.{f.name} must be a finite number")
        if not 0 <= self.quantile_low < self.quantile_high <= 100:
            raise ValueError("market quantile bands must be ordered within 0..100")
        if not 0 <= self.rsi_trend_low <= self.rsi_high <= 100:
            raise ValueError("market RSI bands must be ordered within 0..100")
        if not 0 <= self.risk_strength_low <= self.risk_strength_high <= 10:
            raise ValueError("risk strength must use its declared 0..10 scale")
        if not -5 <= self.macro_neutral_low <= self.macro_neutral_high <= 5:
            raise ValueError("macro boundaries must use the declared -5..5 scale")
        if type(self.exhaustion_flags) is not int or not 1 <= self.exhaustion_flags <= 3:
            raise ValueError("exhaustion_flags must be an integer in 1..3")
        if not 0 <= self.vix_rise_from <= self.vix_rise_to or min(self.ma_deviation_pct, self.review_loss_pct, self.review_profit_pct) < 0:
            raise ValueError("invalid market heuristic bounds")
        if not isinstance(self.per_asset, dict):
            raise ValueError("per_asset must be a mapping")


@dataclass(frozen=True)
class IntelConfig:
    """新一代知识库（qmd + OKF Wiki）与市场热点雷达（TrendRadar）胶水层配置。

    mode 消融开关（A/B 对照用）：
      - legacy       : 沿用现有事件层 + Dreaming insights（默认，迁移期间保持兼容）
      - none         : 干净对照组（关闭 KB 与雷达/事件注入）
      - radar_only   : 仅注入新热点雷达（按四角色隔离切片）
      - kb_only      : 仅注入新 OKF 知识库（按四角色隔离切片）
      - kb_and_radar : 新 KB + 新雷达联合
    """
    mode: str = "kb_and_radar"
    trendradar_path: str = ""
    qmd_bin: str = "qmd"
    qmd_collection: str = "openinvest_kb"
    radar_window_hours: int = 72
    radar_half_life_hours: float = 24.0
    radar_top_k: int = 8
    kb_top_k: int = 5
    kb_max_chars: int = 2400
    backtest_max_cutoff: str = "2024-06-30"

    def __post_init__(self):
        import math
        from datetime import date as _date

        valid_modes = {"legacy", "none", "radar_only", "kb_only", "kb_and_radar"}
        if self.mode not in valid_modes:
            raise ValueError(f"intel.mode must be one of {sorted(valid_modes)}, got {self.mode!r}")
        if (isinstance(self.radar_window_hours, bool) or type(self.radar_window_hours) is not int
                or self.radar_window_hours < 1):
            raise ValueError("intel.radar_window_hours must be an integer >= 1")
        if (isinstance(self.radar_half_life_hours, bool)
                or not isinstance(self.radar_half_life_hours, (int, float))
                or not math.isfinite(self.radar_half_life_hours)
                or self.radar_half_life_hours < 0):
            raise ValueError("intel.radar_half_life_hours must be a finite number >= 0")
        for fld in ("radar_top_k", "kb_top_k", "kb_max_chars"):
            val = getattr(self, fld)
            if isinstance(val, bool) or type(val) is not int or val < 1:
                raise ValueError(f"intel.{fld} must be an integer >= 1")
        if self.backtest_max_cutoff:
            _date.fromisoformat(self.backtest_max_cutoff)


@dataclass(frozen=True)
class TunableConfig:
    """所有可调参数的顶层容器"""
    language: LanguageConfig = field(default_factory=LanguageConfig)
    portfolio: PortfolioConfig = field(default_factory=PortfolioConfig)
    regime: RegimeConfig = field(default_factory=RegimeConfig)
    verdict: VerdictConfig = field(default_factory=VerdictConfig)
    market_rules: MarketRulesConfig = field(default_factory=MarketRulesConfig)
    dreaming: DreamingTunableConfig = field(default_factory=DreamingTunableConfig)
    macro_buckets: MacroBucketConfig = field(default_factory=MacroBucketConfig)
    sentiment: SentimentConfig = field(default_factory=SentimentConfig)
    valuation: ValuationConfig = field(default_factory=ValuationConfig)
    path: PathConfig = field(default_factory=PathConfig)
    oracle_accuracy: OracleAccuracyConfig = field(default_factory=OracleAccuracyConfig)
    reward: RewardConfig = field(default_factory=RewardConfig)
    dca: DCAConfig = field(default_factory=DCAConfig)
    autopilot: AutopilotConfig = field(default_factory=AutopilotConfig)
    ibkr: IbkrConfig = field(default_factory=IbkrConfig)
    event: EventConfig = field(default_factory=EventConfig)
    staleness: StalenessConfig = field(default_factory=StalenessConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    fund: FundConfig = field(default_factory=FundConfig)
    fleet: FleetConfig = field(default_factory=FleetConfig)
    intel: IntelConfig = field(default_factory=IntelConfig)
