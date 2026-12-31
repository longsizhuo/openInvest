# 本地 Form 4 研究雷达

这是 #642 的首个信号。扫描以 SEC 申报日为单位，不需要先有自选股或持仓。查询只读取本地申报和市值快照，并返回申报链接供复核。整个流程不读取账本、触发交易、调用模型或启动定时器。

## 扫描全市场并筛选中小盘

使用 [SEC 每日总索引](https://www.sec.gov/Archives/edgar/daily-index/)，选择已结束且有索引的美东日期。在线请求需要在进程环境中设置 `OPENINVEST_SEC_USER_AGENT`，包含应用名称和可联系的邮箱。该值随请求发送给 SEC，勿写入仓库、报告或测试数据。下列命令分别演示分批采集、续跑并补充市值、只读查询。

```sh
openinvest scan-form4 2026-12-30 --limit 50
openinvest scan-form4 2026-12-30 --refresh-caps
openinvest discovery-radar --min-cap-usd 300000000 --max-cap-usd 10000000000
```

- 一次只采集所选日的全部发行人。跨日集中买入需要逐个采集窗口内已发布的日索引。日索引可能含补发记录，因此按索引的发布日期定位文件，再与该行的申报日及原始文件核对。4/A 和多人联报单列，原始 Form 4 以申报编号去重。
- 每份申报独立写入。符合规则和无有效买入的文件都有回执。重跑同一命令会重新核对索引，跳过已处理的申报，重试失败或未尝试的编号。最多同时预取四份，全进程共用每秒四次请求上限。拒绝访问或限流重试耗尽后停止本轮，避免继续请求其他路径。
- `collection` 描述本次索引和本轮增量。核对时应有 `original_filings = joint_excluded + already_processed + inserted + no_purchase + remaining`。失败数 `failed` 已计入 `remaining`。同一文件在发行人和申报人名下重复出现的行计入 `duplicate_rows`。回执中的 `radar` 是库内最近七个美东自然日的筛选，并不保证窗口每天都已采集。
- `--refresh-caps` 显式允许通过 SEC 核对代码归属，并用 yfinance 查询已达买家门槛的股票市值。省略时不会请求行情。按同一发行人 CIK 和股票代码取截止时刻已知的最近一条美元快照。超过 24 小时、缺失或晚于截止时刻的市值不能入选。原始申报仍保留，补齐市值后可重查。
- 默认区间为 3 亿美元（含）到 100 亿美元（不含），20 亿美元为中盘起点。筛选上下限可调。独立查询 `discovery-radar` 或 MCP 的 `get_discovery_radar` 不传上下限时保留全部已达买家门槛的候选。设定任意一侧即启用筛选，例如 `get_discovery_radar(min_cap_usd=300000000, max_cap_usd=10000000000)`。
- 扫描退出码 0 表示本轮无未处理申报或缺失市值，2 表示部分完成（包含人为指定的分批上限），1 表示无法启动或完成命令。先检查 `collection.remaining`、`cap_import` 和 `market_cap_filter`，不要把行情不可用解读为没有符合条件的股票。

## 离线索引和历史市值

```sh
openinvest scan-form4 2026-12-30 --index master.20261230.idx --filings-dir filings \
  --filed-times times.jsonl --caps caps.jsonl --as-of 2026-12-30T22:00:00Z
```

申报目录内的文件须以完整申报编号加 `.txt` 命名。离线缺文件会报告未处理项，不会转为联网下载。以下两行分别展示时间表和市值表的合成样例，每个文件均为 UTF-8 JSONL。

```jsonl
{"accession":"0000000088-26-000001","filed_at":"2026-12-30T21:00:00Z"}
{"issuer_cik":"0000000088","symbol":"DEMO","currency":"USD","market_cap_usd":500000000,"observed_at":"2026-12-30T21:10:00Z","source":"offline_demo"}
```

时间表可省略或只覆盖部分编号。有核实依据的记录以 `filed_at` 生效，缺乏依据的记录以本地首次实际取得原文的 `observed_at` 生效，绝不按申报日期零点、SEC 接收时刻或交易日倒填。历史回放无法用后下载的记录推断当时市场可见性。首次加载历史档案时应一并提供可靠时间表。若已有记录的时刻冲突，请在独立数据目录重建并核对。

市值快照的 `observed_at` 也必须是该数据实际可获知的时刻。金额为正整数美元。来源标识限 64 位字母、数字、点、短横线或下划线。同一主体和时刻的快照有冲突时整批回滚。历史模式不能使用 `--refresh-caps`。请保留原始文件和时间依据以便审计。

## 导入单份 EDGAR 完整申报

从 SEC 申报详情页的 **Complete submission text file** 下载原始 `.txt`。如果已保存文件，在本地用第一条命令。若已配置 `OPENINVEST_SEC_USER_AGENT`，可用第二条命令按发行人 CIK 和申报编号直接获取。两种方式任选其一。

```sh
openinvest import-form4 --edgar "$FILE" --filed-at "$PUBLIC_TIME"
openinvest import-form4 --from-sec "$ISSUER_CIK" "$ACCESSION" --filed-at "$PUBLIC_TIME"
```

- `PUBLIC_TIME` 需为带时区、已核实的公开时刻。原始头中的 `ACCEPTANCE-DATETIME` 按美东时间解析，回执同时列出 `accepted_at` 和 `filed_at`。接收时刻只能提供下限，若无法核实公开时间，先不要用于正式回测。不能把接收时间自动当作可交易时刻。
- 仅接受不超过 2 MiB、唯一 Form 4 主文档、单申报人的原始文件。忽略 EX-24 等附件，不读取附件中的交易或链接。文件头与 XML 必须一致，下载时还要与请求的 CIK 和编号一致。缺失或矛盾的身份、早于接收时刻或申报日的公开时间、修订版及不完整的文件都会被拒绝。
- 在线导入使用固定 SEC 归档地址，不接受任意网址或重定向。根据 [SEC 访问指引](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)，请在本地配置包含应用名称和有效联系邮箱的 `OPENINVEST_SEC_USER_AGENT`。与供应链检索共用进程内每秒 4 次的上限。多进程运行还需控制总请求频率。未配置联系人时仍可从本地文件导入。

## 批量导入与回放

每份原始申报占 UTF-8 JSONL 中的一行，最大 2 MiB。字段 `accession` 是 SEC 的带连字符申报编号，`filed_at` 是数据源核实过的、带时区的实际公开时间，`xml` 是完整的 ownershipDocument 字符串。不要用交易日、签字日、下载时间或日期的零点替代公开时间。仅有日期时先补齐时间证据。文件来源和时间戳的真实性由导入者核对。

```sh
openinvest import-form4 filings.jsonl
openinvest discovery-radar --signal-type form4_cluster --min-score 2 --window-days 7 --as-of 2026-12-30T21:00:00Z
```

本地 MCP 只开放查询 `get_discovery_radar(signal_types=["form4_cluster"], min_score=2, window_days=7, as_of="2026-12-30T21:00:00Z")`。文件导入留在 CLI。数据库位于 `INVEST_HOME/db/form4-radar.sqlite3`。重复导入相同的有效申报不会重复计数。同一编号的有效交易冲突时整批回滚。保留原始文件用于复核。

## 试验口径

- 按 SEC [Form 4](https://www.sec.gov/files/form4.pdf) 表一筛选非衍生证券，须为 P 类买入、方向 A、数量和价格均为正、无权益互换。P 同时覆盖公开市场和私下购买，不能把结果全称为公开市场增持。交易日保留 XML 中的日历日期，即使附带时区也不转换日期。授权书和图片附件不参与统计。
- 仅统计明确声明为高管或董事的单一申报人。排除多人联报、行权和派股。4/A 修订版暂不支持，需单独核对，不应在未处理修订时将样本用于正式绩效评估。
- 交易日与披露日均落在以美东日期计算的最近 7 个自然日内，且披露时间不晚于查询时点。依发行人 CIK 分组，按买家 CIK 去重。默认两人入选，分数即独立人数。金额为申报单价乘数量的合计，不做币种转换。门槛可配置，尚未做收益验证。
- 空库返回 `no_data`。零候选仅描述已有资料。13F、财报量价、30/90 天基准超额收益及自动推送仍待实现。下游发布或自动化前需要验证采集完整度、修订去重、可交易时点和退市样本。
