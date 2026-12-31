"""注入优先级链实现（只对 tunable 生效）

优先级: default(dataclass) → YAML → CLI → env
locked 参数不经过这里。
"""
from __future__ import annotations

import math
import os
from copy import deepcopy
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

import yaml

from .tunable import (
    AutopilotConfig,
    DCAConfig,
    DreamingTunableConfig,
    EventConfig,
    FleetConfig,
    FundConfig,
    IbkrConfig,
    IntelConfig,
    LanguageConfig,
    MacroBucketConfig,
    MarketRulesConfig,
    OracleAccuracyConfig,
    RegimeConfig,
    PathConfig,
    PortfolioConfig,
    RewardConfig,
    SchedulerConfig,
    SentimentConfig,
    SonnetArmConfig,
    StalenessConfig,
    TunableConfig,
    ValuationConfig,
    VerdictConfig,
)

_DEFAULTS_YAML = Path(__file__).parent / "defaults.yaml"

# module-level 缓存
_config_cache: TunableConfig | None = None
_yaml_path_used: Path | None = None
_overrides_used: dict | None = None

# set_config_override() 存的持久 override（reset_config 时清空）
# load_config() 每次都会合入这个 override，不需要 _force_reload
_persistent_overrides: dict | None = None


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并 override 到 base（override 优先）。"""
    result = base.copy()
    for key, val in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = val
    return result


def _deep_set(d: dict, dotted_key: str, value: Any) -> None:
    """用点分路径设置嵌套 dict 值。'regime.trend_spread_atr_ratio' → d['regime']['trend_spread_atr_ratio']"""
    parts = dotted_key.split(".")
    cur = d
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def _read_env_overrides() -> dict[str, Any]:
    """读 INVEST_* 环境变量，映射到 config 结构。

    命名规则: INVEST_<SECTION>_<KEY> → section.key
    特殊处理:
    - INVEST_DREAMING_LOOKBACK_DAYS → dreaming.lookback_days
    - INVEST_DREAMING_WINDOWS → dreaming.windows (逗号分隔)
    """
    prefix = "INVEST_"
    overrides: dict[str, Any] = {}

    # 已知的多词 section 名（按长度降序排列，确保最长前缀优先匹配）
    _KNOWN_SECTIONS = sorted(
        ["oracle_accuracy", "macro_buckets", "staleness", "language", "portfolio",
         "regime", "verdict", "dreaming", "reward", "sentiment", "valuation", "path", "dca", "autopilot", "ibkr", "event",
         "scheduler", "fund", "market_rules", "intel"],
        key=len,
        reverse=True,
    )

    # 已知的 env → config 映射（处理不符合命名规则的旧变量）
    _LEGACY_MAP = {
        "INVEST_DREAMING_LOOKBACK_DAYS": "dreaming.lookback_days",
        # 旧裸 os.getenv 收进 config 后保留向后兼容（dreaming.llm_verify_enabled）
        "INVEST_DREAMING_LLM_VERIFY": "dreaming.llm_verify_enabled",
        # 新增 event 映射
        "INVEST_EVENT_RAG_ENABLED": "event.enabled",
        "INVEST_EVENT_RAG_WINDOW_DAYS": "event.rag_window_days",
        "INVEST_EVENT_RAG_MIN_SEVERITY": "event.rag_min_severity",
        "INVEST_EVENT_RAG_TOP_K": "event.rag_top_k",
        "INVEST_EVENT_FINBERT_ENABLED": "event.finbert_enabled",
        "INVEST_EVENT_MAX_PER_SOURCE": "event.max_per_source",
        "INVEST_EVENT_MIN_SEVERITY": "event.min_severity",
        "INVEST_EVENT_MAX_ROUNDS": "event.max_rounds",
        # 新增 staleness 映射
        "INVEST_PRICE_STALE_DAYS": "staleness.price_stale_days",
        "INVEST_HARD_ABORT_STALE_DAYS": "staleness.hard_abort_stale_days",
        # 委员会产物语言（v1：zh/en）
        "INVEST_LANG": "language.invest_lang",
    }

    for key, val in os.environ.items():
        if not key.startswith(prefix):
            continue

        # 先查 legacy map
        if key in _LEGACY_MAP:
            dotted = _LEGACY_MAP[key]
        else:
            suffix = key[len(prefix):].lower()

            # 匹配最长已知 section 前缀（#113 起 regime_per_asset 已删）
            if True:
                matched = False
                for section in _KNOWN_SECTIONS:
                    if suffix.startswith(section + "_"):
                        field_name = suffix[len(section) + 1:]
                        dotted = f"{section}.{field_name}"
                        matched = True
                        break
                if not matched:
                    continue

        # 类型转换
        try:
            converted: Any = float(val)
            if converted == int(converted):
                converted = int(converted)
        except (ValueError, OverflowError):   # "nan" / "inf"：int() 抛错 → 当字符串，下游类型校验拦
            if val.lower() in ("true", "false"):
                converted = val.lower() == "true"
            elif "," in val:
                # 逗号分隔 → list（如 windows）
                converted = [v.strip() for v in val.split(",")]
            else:
                converted = val

        _deep_set(overrides, dotted, converted)

    return overrides


def _build_tunable_from_dict(data: dict[str, Any]) -> TunableConfig:
    """从 flat dict 构建 TunableConfig（处理嵌套结构）。"""
    # #113：regime per_asset 已删；老标量键（trend_ma_spread_pct/crash_atr_pct_min）
    # 不再生效——静默回落默认会让用户的调参无声失效，必须给一行 warning
    regime_data = data.get("regime", {})
    regime_data.pop("per_asset", None)
    data.pop("regime_per_asset", None)
    _legacy = [k for k in ("trend_ma_spread_pct", "crash_atr_pct_min") if regime_data.pop(k, None) is not None]
    if _legacy:
        import logging
        logging.getLogger("config").warning(
            "regime 配置键 %s 已随 #113 尺度无关化删除，本次忽略（阈值用新默认）。"
            "新键：trend_spread_atr_ratio / crash_atr_spike_ratio_min（比值口径，非绝对%%）",
            _legacy,
        )

    # 构建各子 config
    language = LanguageConfig(**{k: v for k, v in data.get("language", {}).items() if k in {f.name for f in fields(LanguageConfig)}})
    portfolio = PortfolioConfig(**{k: v for k, v in data.get("portfolio", {}).items() if k in {f.name for f in fields(PortfolioConfig)}})
    regime = RegimeConfig(**{k: v for k, v in regime_data.items() if k in {f.name for f in fields(RegimeConfig)}})
    verdict = VerdictConfig(**{k: v for k, v in data.get("verdict", {}).items() if k in {f.name for f in fields(VerdictConfig)}})
    unknown_market_keys = set(data.get("market_rules", {})) - {f.name for f in fields(MarketRulesConfig)}
    if unknown_market_keys:
        raise ValueError(f"unknown market rule keys: {sorted(unknown_market_keys)}")
    market_rules = MarketRulesConfig(**{k: v for k, v in data.get("market_rules", {}).items() if k in {f.name for f in fields(MarketRulesConfig)}})

    dreaming_data = data.get("dreaming", {})
    # windows: list → tuple
    if "windows" in dreaming_data and isinstance(dreaming_data["windows"], list):
        dreaming_data = {**dreaming_data, "windows": tuple(dreaming_data["windows"])}
    dreaming = DreamingTunableConfig(**{k: v for k, v in dreaming_data.items() if k in {f.name for f in fields(DreamingTunableConfig)}})

    macro = MacroBucketConfig(**{k: v for k, v in data.get("macro_buckets", {}).items() if k in {f.name for f in fields(MacroBucketConfig)}})
    sentiment = SentimentConfig(**{k: v for k, v in data.get("sentiment", {}).items() if k in {f.name for f in fields(SentimentConfig)}})
    valuation = ValuationConfig(**{k: v for k, v in data.get("valuation", {}).items() if k in {f.name for f in fields(ValuationConfig)}})
    path = PathConfig(**{k: v for k, v in data.get("path", {}).items() if k in {f.name for f in fields(PathConfig)}})
    oracle = OracleAccuracyConfig(**{k: v for k, v in data.get("oracle_accuracy", {}).items() if k in {f.name for f in fields(OracleAccuracyConfig)}})
    reward = RewardConfig(**{k: v for k, v in data.get("reward", {}).items() if k in {f.name for f in fields(RewardConfig)}})

    dca_data = dict(data.get("dca", {}))
    # auto_dca_symbols: 单 str / 逗号 str / list → tuple（frozen dataclass 字段需不可变）
    if "auto_dca_symbols" in dca_data:
        v = dca_data["auto_dca_symbols"]
        if isinstance(v, str):
            v = [s.strip() for s in v.split(",") if s.strip()]
        dca_data["auto_dca_symbols"] = tuple(v)
    dca = DCAConfig(**{k: v for k, v in dca_data.items() if k in {f.name for f in fields(DCAConfig)}})

    autopilot = AutopilotConfig(**{k: v for k, v in data.get("autopilot", {}).items() if k in {f.name for f in fields(AutopilotConfig)}})
    ibkr = IbkrConfig(**{k: v for k, v in data.get("ibkr", {}).items() if k in {f.name for f in fields(IbkrConfig)}})

    event_data = dict(data.get("event", {}))
    # watch_schedule / sentinel_schedule 都是含逗号的 cron 串（如 "*/30 0-2,8-23 * * *"）
    # ——env 层通用强转会把逗号值拆成 list，这里拼回字符串（split(",") 的精确逆操作）。
    # 之前只还原 watch_schedule，漏了 sentinel_schedule：设 env override（哪怕照抄默认
    # 值本身就含逗号）会得到拆碎的 list，_resolve_schedule 对 list .strip() 抛异常静默
    # 回落 yml 默认，env override 永不生效（CR 命中）。
    for _sched_key in ("watch_schedule", "sentinel_schedule"):
        if isinstance(event_data.get(_sched_key), list):
            event_data[_sched_key] = ",".join(event_data[_sched_key])
    event = EventConfig(**{k: v for k, v in event_data.items() if k in {f.name for f in fields(EventConfig)}})
    staleness = StalenessConfig(**{k: v for k, v in data.get("staleness", {}).items() if k in {f.name for f in fields(StalenessConfig)}})

    sched_data = dict(data.get("scheduler", {}))
    # env 层通用强转：URL 里带逗号会被拆成 list，拼回字符串（同 event 的 cron 串）
    if isinstance(sched_data.get("heartbeat_url"), list):
        sched_data["heartbeat_url"] = ",".join(sched_data["heartbeat_url"])
    scheduler = SchedulerConfig(**{k: v for k, v in sched_data.items() if k in {f.name for f in fields(SchedulerConfig)}})

    fund = FundConfig(**{k: v for k, v in data.get("fund", {}).items() if k in {f.name for f in fields(FundConfig)}})

    sonnet_data = (data.get("fleet") or {}).get("sonnet_arm") or {}
    fleet = FleetConfig(sonnet_arm=SonnetArmConfig(
        **{k: v for k, v in sonnet_data.items() if k in {f.name for f in fields(SonnetArmConfig)}}))
    intel = IntelConfig(**{k: v for k, v in data.get("intel", {}).items() if k in {f.name for f in fields(IntelConfig)}})

    return TunableConfig(
        language=language,
        portfolio=portfolio,
        regime=regime,
        verdict=verdict,
        market_rules=market_rules,
        dreaming=dreaming,
        macro_buckets=macro,
        sentiment=sentiment,
        valuation=valuation,
        path=path,
        oracle_accuracy=oracle,
        reward=reward,
        dca=dca,
        autopilot=autopilot,
        ibkr=ibkr,
        event=event,
        staleness=staleness,
        scheduler=scheduler,
        fund=fund,
        fleet=fleet,
        intel=intel,
    )


def load_config(
    yaml_path: Path | None = None,
    cli_overrides: dict | None = None,
    *,
    _force_reload: bool = False,
) -> TunableConfig:
    """加载 tunable config，带 module-level 缓存。

    缓存策略：
    - 首次调用：构建 config，缓存到 module-level 变量
    - 后续调用：返回缓存（参数相同则直接返回，不重新解析）
    - 参数变化（yaml_path 或 cli_overrides 不同）：重新构建并更新缓存
    - sweep runner 需要重置时：调用 reset_config()
    - set_config_override() 存的 override 每次都合入（持久生效直到 reset）
    """
    global _config_cache, _yaml_path_used, _overrides_used

    # 合入持久 override（set_config_override 存的）+ 调用方传的 cli_overrides
    merged_cli = _merge_overrides(_persistent_overrides, cli_overrides)

    # 缓存命中：参数完全相同
    if (
        not _force_reload
        and _config_cache is not None
        and _yaml_path_used == yaml_path
        and _overrides_used == merged_cli
    ):
        return _config_cache

    # 1. dataclass defaults
    base = asdict(TunableConfig())

    # 2. YAML（默认 defaults.yaml，可被 custom 覆盖）
    effective_yaml = yaml_path if yaml_path is not None else _DEFAULTS_YAML
    if effective_yaml.exists():
        yaml_data = yaml.safe_load(effective_yaml.read_text(encoding="utf-8")) or {}
        base = _deep_merge(base, yaml_data)

    # 3. CLI overrides（含持久 override）
    if merged_cli:
        base = _deep_merge(base, merged_cli)

    # 4. env overrides
    env_overrides = _read_env_overrides()
    if env_overrides:
        base = _deep_merge(base, env_overrides)

    # 5. 持久化 API override（GET/PUT /api/config 落盘，跨 cron/web/skill 三进程共读）。
    #    最高优先级——"配置走 API，env 退为 bootstrap 默认"（ADR-017）。白名单见 API_SETTABLE。
    persisted = _read_persisted_overrides()
    if persisted:
        base = _deep_merge(base, persisted)

    config = _build_tunable_from_dict(base)

    # 更新缓存
    _config_cache = config
    _yaml_path_used = yaml_path
    _overrides_used = merged_cli

    return config


def _merge_overrides(a: dict | None, b: dict | None) -> dict | None:
    """合并两层 override（a 是持久层，b 是调用层）。"""
    if a and b:
        return _deep_merge(a, b)
    return a or b


def reset_config() -> None:
    """清除缓存 + 持久 override，下次 load_config() 回到默认。

    使用场景：
    - sweep runner 每个 trial 开始前调用，注入新参数
    - 测试 fixture teardown 时调用，隔离不同 test 的 config 状态
    """
    global _config_cache, _yaml_path_used, _overrides_used, _persistent_overrides
    _config_cache = None
    _yaml_path_used = None
    _overrides_used = None
    _persistent_overrides = None


def set_config_override(overrides: dict) -> TunableConfig:
    """注入持久 override 并返回新 config。

    override 存在 module-level 变量里，后续所有 load_config() 调用都会合入，
    直到 reset_config() 清除。

    使用场景：
    - sweep runner 每个 trial 注入参数：set_config_override({"regime": {"trend_spread_atr_ratio": 4.0}})
    - scripts/rl_train.py 替代旧的 monkey-patch
    - 测试注入特定值

    override dict 的结构与 defaults.yaml 一致（嵌套 dict，key 是 section.field）。
    """
    global _persistent_overrides
    _persistent_overrides = overrides
    # 清缓存，下次 load_config() 用新 override 重建
    return load_config(_force_reload=True)


# ============================================================================
# 持久化 API 配置层（ADR-017）：用户可经 GET/PUT /api/config 改的白名单 tunable，
# 落盘 memory/.state/config_overrides.json（MemoryStore 原子写 + fcntl），load_config
# 在 env 之上合入 → web/cron/skill 三进程共读一致；env 退为 bootstrap 默认。
# locked.py 永不在此暴露；内部 sweep 阈值也不进白名单（守 ADR-010）。
# ============================================================================

_PERSIST_STATE_NAME = "config_overrides"

# 白名单：dotted key → 元信息。只放"用户安全"的行为开关（GUI/agent 都经 /api/config 改）。
API_SETTABLE: Dict[str, Dict[str, Any]] = {
    "language.invest_lang": {
        "type": "enum",
        # zh-CN 是 zh 的别名（get_invest_lang() 会归一化），两条配置路径（env /
        # 持久化 API）必须接受同一组值，否则同一别名一条路径能用一条报错。
        "choices": ["zh", "en", "zh-CN"],
        "label": "委员会产物语言",
        "help": "控制 committee memo / transcript 的自然语言输出；结构化 section headers 与枚举值始终保持英文",
    },
    "verdict.concentration_lens_enabled": {
        "type": "bool",
        "label": "集中度 lens",
        "help": "关闭=单资产/刻意集中策略不再因持仓集中度被建议减仓（仍保留波动/回撤/止损/估值风险）",
    },
    "verdict.cash_opportunity_cost_rule_enabled": {
        "type": "bool",
        "label": "现金机会成本规则",
        "help": "开启=低集中度时不许 HOLD、默认至少建试探仓（激进部署）；关闭（默认）=HOLD 任何仓位都合法，纯按信号/估值决定（ADR-024）",
    },
    "verdict.risk_profile": {
        "type": "enum",
        "choices": ["steady", "aggressive"],
        "label": "风险档",
        "help": "steady=无方向锁（Sharpe/回撤最优，默认）；aggressive=uptrend 顺势加仓杠杆（高风险）",
    },
    "verdict.gold_defense_dca_enabled": {
        "type": "bool",
        "label": "黄金防御分批 DCA",
        "help": "高 VIX/ATR 区不全拦黄金买入，改分批放行；关闭=退回旧'全拦'行为",
    },
    "dreaming.llm_verify_enabled": {
        "type": "bool",
        "label": "Dreaming LLM 验伪",
        "help": "Deep Sleep 写 insights 前过一次廉价 LLM 挑伪相关（默认关=零 LLM 成本）",
    },
    "dca.auto_dca_enabled": {
        "type": "bool",
        "label": "自动定投",
        "help": "开启=jobs/dca_daily 每个交易日给配置的 symbols 记一笔 external_funding 买入（不扣子弹池现金）；仅适用北京 15:30 前收盘的市场（A 股/亚太），休市日不记；默认关",
    },
    "dca.auto_dca_amount_cny": {
        "type": "float",
        "label": "定投金额(CNY)",
        "help": "每个标的每次定投基准金额；智慧定投实际浮动，本系统按此估算记账、月度对账校准",
    },
    "autopilot.enabled": {
        "type": "bool",
        "label": "全自动模拟账户",
        "help": "开启=jobs/paper_autopilot 把当日委员会裁决在本 INVEST_HOME 的本地账本上按收盘价自动记账成交（不下真单、不碰真实账户）；只应在独立的模拟 INVEST_HOME 开；默认关",
    },
    "autopilot.commission_bps": {
        "type": "float",
        "label": "模拟手续费(bps)",
        "help": "autopilot 买卖双边手续费，万分之几（默认 3）",
    },
    "autopilot.min_order_cny": {
        "type": "float",
        "label": "模拟最小单(CNY)",
        "help": "autopilot 折算后小于该金额的单不下，记 skip too_small（默认 500）",
    },
    "event.enabled": {
        "type": "bool",
        "label": "事件感知层 (Event RAG)",
        "help": "是否启用盘中新闻事件向量召回并注入委员会决策（默认开）",
    },
    "event.rag_window_days": {
        "type": "int",
        "label": "事件召回时间窗(天)",
        "help": "向量召回新闻事件的最长历史天数（默认 7 天）",
    },
    "event.rag_min_severity": {
        "type": "enum",
        "choices": ["low", "mid", "high"],
        "label": "事件召回最低严重度",
        "help": "向量召回新闻事件的最低严重度级别（默认 mid）",
    },
    "event.rag_top_k": {
        "type": "int",
        "label": "事件召回 Top-K",
        "help": "每个标的召回的新闻事件最大数量（默认 8 条）",
    },
    "event.max_per_source": {
        "type": "int",
        "label": "单源抓取最大条数",
        "help": "event_watch 每次拉取 RSS 等新闻源的最大条数（默认 15 条）",
    },
    "event.min_severity": {
        "type": "enum",
        "choices": ["low", "mid", "high"],
        "label": "触发重跑最低严重度",
        "help": "新增新闻事件触发委员会重跑的最低严重度级别（默认 mid）",
    },
    "event.max_rounds": {
        "type": "int",
        "label": "重跑最大辩论轮数",
        "help": "触发重跑委员会时的最大辩论轮数（默认 2 轮）",
    },
    "event.committee_cooldown_hours": {
        "type": "int",
        "label": "事件触发委员会冷却(小时)",
        "help": "同 symbol 被事件触发委员会后，此小时数内不再重跑（爬虫与 agent 投喂两条门共享；默认 12）",
    },
    "event.committee_daily_cap": {
        "type": "int",
        "label": "事件触发委员会日上限",
        "help": "任意滚动 24 小时内事件触发的委员会次数上限，按 symbol 计（默认 4；0=停用事件触发）",
    },
    "event.committee_escalation_bypass": {
        "type": "bool",
        "label": "事件委员会冷却越级",
        "help": "冷却期内新事件严重度严格高于开冷却那条时仍放行（仍受日上限；默认开）",
    },
    "event.watch_schedule": {
        "type": "cron",
        "label": "event_watch 扫描窗口",
        "help": "5 字段 crontab，按 Asia/Shanghai 解释。默认 */30 * * * * = 全天每半小时；scheduler 每 10 分钟自动拾取改动，无需重启",
    },
    "event.sentinel_enabled": {
        "type": "bool",
        "label": "价格异动哨兵",
        "help": "垂直线检测：10 分钟涨跌超过日 ATR% 阈值 → 先发报警邮件（含最近 verdict 锚点）再触发委员会重跑（ADR-025，默认开）",
    },
    "event.risk_alerts_enabled": {
        "type": "bool",
        "label": "独立风险提醒",
        "help": "价格异常与下行风险提醒独立于 HOLD 和泛新闻静默；仅通知，不授权交易。默认关闭，用户选择后开启",
    },
    "event.email_enabled": {"type":"bool", "label":"投资邮件", "help":"只控制邮件发送；保留监控、记录与分析，不代表已送达"},
    "event.operational_alerts_enabled": {"type":"bool", "label":"监控状态汇总", "help":"维护类信息最多每24小时一份简明汇总；详细诊断仍保留"},
    "event.email_mode": {"type":"enum", "choices":["all","daily_and_risk","daily_and_signals","daily","off"], "label":"投资邮件频率", "help":"每日摘要及新风险 / 每日摘要、风险与机会 / 仅每日摘要 / 关闭；all为兼容模式，仍受总预算约束"},
    "event.email_daily_cap": {"type":"int", "label":"邮件24小时总预算", "help":"所有投资邮件入口共享发送预算；0暂停邮件，未投递记录保留，不改市场判断"},
    "event.risk_tail_probability": {"type":"float", "label":"风险观察尾部分位", "help":"告警敏感度；实际价格阈值由资产此前历史分布计算，不代表未来下跌概率"},
    "event.risk_reference_sessions": {"type":"int", "label":"风险观察历史窗口", "help":"参考的已完成交易日数，不包含当前交易日"},
    "event.risk_min_reference_samples": {"type":"int", "label":"风险观察最少样本", "help":"样本不足时报告参考不可用，不套统一固定跌幅"},
    "event.sentinel_atr_mult": {
        "type": "float",
        "label": "哨兵触发倍数(×日ATR)",
        "help": "|10 分钟涨跌| ≥ 此倍数 × 日 ATR% 才报警。越小越敏感；0.8 ≈ 10 分钟走完日常波动的八成（默认 0.8）",
    },
    "event.sentinel_cooldown_min": {
        "type": "int",
        "label": "哨兵冷却(分钟)",
        "help": "同 symbol 同方向报警后的静默期，防报警疲劳（默认 120 分钟；急涨后急跌属不同方向不受此限）",
    },
    "event.sentinel_schedule": {
        "type": "cron",
        "label": "哨兵扫描窗口",
        "help": "5 字段 crontab，按 Asia/Shanghai 解释。默认全天每5分钟扫描，各资产行情新鲜度独立核验；扫描本身不调用LLM",
    },
    "staleness.price_stale_days": {
        "type": "int",
        "label": "价格陈旧警告天数",
        "help": "价格数据超过此天数时，在日报中显示软警告（默认 3 天）",
    },
    "staleness.hard_abort_stale_days": {
        "type": "int",
        "label": "价格陈旧熔断天数",
        "help": "所有价格数据均超过此天数时，硬熔断跳过日报运行（默认 7 天）",
    },
    "intel.mode": {
        "type": "enum",
        "choices": ["kb_and_radar", "kb_only", "radar_only", "none", "legacy"],
        "label": "情报与知识库模式",
        "help": "默认 kb_and_radar（OKF 知识库 Wiki + TrendRadar 热点雷达四角色隔离）；可切回 legacy/none/单腿做消融",
    },
}


def _coerce_and_validate(key: str, value: Any) -> Any:
    """按白名单 spec 校验 + 归一化 value；非法 → ValueError。"""
    if key not in API_SETTABLE:
        raise ValueError(f"config key 不可经 API 配置（不在白名单）: {key}")
    spec = API_SETTABLE[key]
    t = spec["type"]
    if t == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ValueError(f"{key} 需 bool，得到 {value!r}")
    if t == "enum":
        if value in spec["choices"]:
            return value
        raise ValueError(f"{key} 需 ∈ {spec['choices']}，得到 {value!r}")
    if t == "float":
        try:
            f = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 需 float，得到 {value!r}")
        if not math.isfinite(f) or f < 0:   # NaN 过得了 f < 0 的比较，得单独拦
            raise ValueError(f"{key} 需非负有限数，得到 {f}")
        return f
    if t == "int":
        try:
            val_int = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 需 int，得到 {value!r}")
        if val_int < 0:
            raise ValueError(f"{key} 不能为负，得到 {val_int}")
        return val_int
    if t == "cron":
        # crontab 字符串（如 event.watch_schedule）。用 scheduler 注册时同一个解析入口
        # （scheduler/cron.py，标准 crontab 星期编号）校验，保证"能写进 config 的一定能被
        # scheduler 注册"，不自造二套 cron 语法。
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 需非空 crontab 字符串，得到 {value!r}")
        v = value.strip()
        try:
            # 惰性 import：apscheduler 是本仓依赖（scheduler 用），但 core.config 不常驻加载它
            from openinvest.scheduler.cron import crontab_trigger
            crontab_trigger(v)
        except ImportError:  # pragma: no cover - 生产 venv 必有 apscheduler
            if len(v.split()) != 5:
                raise ValueError(f"{key} 需 5 字段 crontab，得到 {value!r}")
        except ValueError as e:
            raise ValueError(f"{key} 非法 crontab 表达式: {e}")
        return v
    raise ValueError(f"未知白名单 type: {t}")  # pragma: no cover


def _read_persisted_overrides() -> dict:
    """读落盘 API override（memory/.state/config_overrides.json）。缺失/异常 → {}（优雅退化）。"""
    try:
        from openinvest.core.memory_store import MemoryStore
        return MemoryStore().state_get(_PERSIST_STATE_NAME, {}) or {}
    except Exception:  # noqa: BLE001 — 配置读取永不应让调用方崩
        return {}


def _get_dotted(cfg: TunableConfig, dotted: str) -> Any:
    cur: Any = cfg
    for part in dotted.split("."):
        cur = getattr(cur, part)
    return cur


def effective_api_config() -> List[Dict[str, Any]]:
    """GET /api/config 视图：白名单每项的当前生效值 + 是否被持久 override + 元信息。"""
    cfg = load_config()
    persisted = _read_persisted_overrides()
    out: List[Dict[str, Any]] = []
    for key, spec in API_SETTABLE.items():
        section, fld = key.split(".", 1)
        overridden = isinstance(persisted.get(section), dict) and fld in persisted[section]
        item: Dict[str, Any] = {
            "key": key,
            "value": _get_dotted(cfg, key),
            "overridden": overridden,
            "type": spec["type"],
            "label": spec["label"],
            "help": spec["help"],
        }
        if spec["type"] == "enum":
            item["choices"] = spec["choices"]
        out.append(item)
    return out


def set_persisted_override(key: str, value: Any) -> TunableConfig:
    """白名单校验后落盘一条 API override + 失效缓存。返回新 config。"""
    coerced = _coerce_and_validate(key, value)
    from openinvest.core.memory_store import MemoryStore

    def _apply(cur: Any) -> tuple:
        cur = cur or {}
        _deep_set(cur, key, coerced)
        return cur, None

    MemoryStore().state_update(_PERSIST_STATE_NAME, _apply)  # 单锁 RMW，并发不同 key 不丢
    reset_config()
    return load_config()


def clear_persisted_override(key: str) -> TunableConfig:
    """删除一条持久 override（回退 env/yaml/默认）+ 失效缓存。返回新 config。"""
    if key not in API_SETTABLE:
        raise ValueError(f"config key 不在白名单: {key}")
    from openinvest.core.memory_store import MemoryStore
    section, fld = key.split(".", 1)

    def _apply(cur: Any) -> tuple:
        cur = cur or {}
        if isinstance(cur.get(section), dict):
            cur[section].pop(fld, None)
            if not cur[section]:
                cur.pop(section, None)
        return cur, None

    MemoryStore().state_update(_PERSIST_STATE_NAME, _apply)  # 单锁 RMW
    reset_config()
    return load_config()
