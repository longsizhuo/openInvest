# examples/

示例文件，给开源用户参考"产物长什么样"。**不参与运行时**。

## 内容

- `sample_memo.md` — 委员会一次完整 daily_report 的示例输出（macro / quant / risk / cio 四方意见 + 最终 verdict）

## 用途

- README Hero 链接示例
- 新用户判断"这个工具的产出值不值得装"
- LLM agent 看格式预期

## 与其他目录的关系

- 上游：手工从历史 daily_report 选典型样本拷贝过来（脱敏后）
- 下游：被根 README.md 引用

## 给本地委员会附上 Jawz 宏观状态

在包含目标资产的本地 openInvest 配置下运行以下命令，将 `AAPL` 换成已跟踪的标的。

```sh
uv run openinvest prepare_committee AAPL --jawz-as-of 2026-11-20
```

该选项只为本次 Coordinator 准备材料。Jawz 的匿名接口只收到工具名和公开日期。Macro 和 CIO 收到指定日的宏观卡片，委员会的资产价格和分析时间仍按本次准备时的 openInvest 行情路径计算。`prepare_committee` 正常保存本地上下文，同时把两次读取封存在 `inputs.jawz`。

如只需查看这两份公开输入，可直接运行：

```sh
uv run python -c 'import json; from openinvest.services.jawz import read_macro_context; print(json.dumps(read_macro_context("2026-11-20"), ensure_ascii=False, indent=2))'
```

- `dashboard` 是日频状态。`as_of` 是读取针对的日期，`generated_at` 是 Jawz 生成这份响应的时间，`retrieved_at_utc` 是本机取到响应的时间。历史卡片使用当前规则，`rules_note` 保留 Jawz 对当日已发布状态及快照时间的说明。有修订历史输入的卡片整卡列入 `excluded_non_pit_cards`。`held_since_is_floor=true` 表示能回溯到的下界。
- 每周三采样的 `get_indicator_history(card="regime")` 是独立序列。2026-11-20 的日频 regime 转 RED，周序列于 11-25 首次采到 RED。这两个日期可分别用作日频变动日和周频观测日。
- `data_health` 只反映本次抓取时的健康状态。`sources` 和 `curated_sources` 各自保留 Jawz 标注的发布或更新日 `last_updated`、观测日 `latest_observation` 和频次 `expected_cadence`。Jawz 采集器的刷新时间在 `collector.last_refresh`，本机收取时间在 `retrieved_at_utc`。历史上游首发时刻须以对应日期的记录为准。[Jawz Dashboard](https://jawz.ai/dashboard)
