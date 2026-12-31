# 本地 Form 4 研究雷达

这是 #642 的首个信号。查询只查本地显式导入的 Form 4，并返回申报链接供复核。只有用户指定 `--from-sec` 时导入命令才会联网。整个流程不读取账本、触发交易、调用模型或启动定时器。

## 导入单份 EDGAR 完整申报

从 SEC 申报详情页的 **Complete submission text file** 下载原始 `.txt`。如果已保存文件，在本地用第一条命令。若已配置 `OPENINVEST_SEC_USER_AGENT`，可用第二条命令按发行人 CIK 和申报编号直接获取。两种方式任选其一。

```sh
openinvest import-form4 --edgar "$FILE" --filed-at "$PUBLIC_TIME"
openinvest import-form4 --from-sec "$ISSUER_CIK" "$ACCESSION" --filed-at "$PUBLIC_TIME"
```

- `PUBLIC_TIME` 需为带时区、已核实的公开时刻。原始头中的 `ACCEPTANCE-DATETIME` 按美东时间解析，回执同时列出 `accepted_at` 和 `filed_at`。接收时刻只能提供下限，若无法核实公开时间，先不要用于正式回测。不能把接收时间自动当作可交易时刻。
- 仅接受不超过 2 MiB、单文档、单申报人的原始 Form 4。文件头与 XML 必须一致，下载时还要与请求的 CIK 和编号一致。缺失或矛盾的身份、早于接收时刻或申报日的公开时间、修订版及不完整的文件都会被拒绝。
- 在线导入使用固定 SEC 归档地址，不接受任意网址或重定向。根据 [SEC 访问指引](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)，请在本地配置包含应用名称和有效联系邮箱的 `OPENINVEST_SEC_USER_AGENT`。与供应链检索共用进程内每秒 4 次的上限。多进程运行还需控制总请求频率。未配置联系人时仍可从本地文件导入。

## 批量导入与回放

每份原始申报占 UTF-8 JSONL 中的一行，最大 2 MiB。字段 `accession` 是 SEC 的带连字符申报编号，`filed_at` 是数据源核实过的、带时区的实际公开时间，`xml` 是完整的 ownershipDocument 字符串。不要用交易日、签字日、下载时间或日期的零点替代公开时间。仅有日期时先补齐时间证据。文件来源和时间戳的真实性由导入者核对。

```sh
openinvest import-form4 filings.jsonl
openinvest discovery-radar --signal-type form4_cluster --min-score 2 --window-days 7 --as-of 2026-12-30T21:00:00Z
```

本地 MCP 只开放查询 `get_discovery_radar(signal_types=["form4_cluster"], min_score=2, window_days=7, as_of="2026-12-30T21:00:00Z")`。文件导入留在 CLI。数据库位于 `INVEST_HOME/db/form4-radar.sqlite3`。重复导入相同的有效申报不会重复计数。同一编号的有效交易冲突时整批回滚。保留原始文件用于复核。

## 试验口径

- 按 SEC [Form 4](https://www.sec.gov/files/form4.pdf) 表一筛选非衍生证券，须为 P 类买入、方向 A、数量和价格均为正、无权益互换。P 同时覆盖公开市场和私下购买，不能把结果全称为公开市场增持。
- 仅统计明确声明为高管或董事的单一申报人。排除多人联报、行权和派股。4/A 修订版暂不支持，需单独核对，不应在未处理修订时将样本用于正式绩效评估。
- 交易日与披露日均落在以美东日期计算的最近 7 个自然日内，且披露时间不晚于查询时点。依发行人 CIK 分组，按买家 CIK 去重。默认两人入选，分数即独立人数。金额为申报单价乘数量的合计，不做币种转换。门槛可配置，尚未做收益验证。
- 空库返回 `no_data`。零候选只描述导入资料。完整市场覆盖、规模过滤、13F、财报量价、30/90 天基准超额收益及自动推送仍待实现。下游发布或自动化前需要验证采集完整度、修订去重、可交易时点和退市样本。
