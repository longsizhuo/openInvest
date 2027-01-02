# 本地 Form 4 研究雷达

这是 #642 的首个信号。扫描以 SEC 申报日为单位，不需要先有自选股或持仓。查询只读取本地申报和市值快照，并返回申报链接供复核。整个流程不读取账本、触发交易、调用模型或启动定时器。

申报 JSONL、公开时间表、市值快照和日索引元数据中的每个 JSON 对象都要求字段名唯一。解码后重名的字段即使值相同也会拒绝，避免同一份记录出现两种公开时刻或金额。不同记录可以使用相同的字段名。

读取 Form 4 原件或 JSONL 内的 XML 时，逐层核对用于判断买入的单值字段。比如同一笔交易出现两个交易代码或两组金额，即使第一个值符合条件也会拒绝该份申报。日采集把这类原件留待重试，批量导入遇到冲突则回滚。不同交易各自的数值和同一字段的多个脚注引用仍可共存。字段定义见 [SEC 的 Ownership 技术规范](https://www.sec.gov/submit-filings/technical-specifications)。

## 扫描全市场并筛选中小盘

使用 [SEC 每日总索引](https://www.sec.gov/Archives/edgar/daily-index/)，选择已结束且有索引的美东日期。在线请求需要在进程环境中设置 `OPENINVEST_SEC_USER_AGENT`，包含应用名称和可联系的邮箱。该值随请求发送给 SEC，勿写入仓库、报告或测试数据。下列命令分别演示分批采集、续跑并补充市值、只读查询。

```sh
openinvest scan-form4 2026-12-30 --limit 50
openinvest scan-form4 2026-12-30 --refresh-caps
openinvest discovery-radar --min-cap-usd 300000000 --max-cap-usd 10000000000
```

- 一次只采集所选日的全部发行人。跨日集中买入需要逐个采集窗口内已发布的日索引。日索引可能含补发记录，因此按索引的发布日期定位文件，再与该行的申报日及原始文件核对。4/A 和多人联报单列，原始 Form 4 以申报编号去重。
- 每份申报独立写入。符合规则和无有效买入的文件都有回执。重跑同一命令会重新核对索引，跳过已处理的申报，重试失败或未尝试的编号。最多同时预取四份，全进程共用每秒四次请求上限。主索引或原件收到 HTTP 403、429 时立即停止发起新请求，保留服务端指定的退避时间，取消排队中的下载和备用路径，仍处理已经发出的请求。未发出的编号保留在 `remaining`，不记为下载失败。只有本轮未停止时才允许实时补价。
- 若原文有买入交易日晚于 SEC 接收日，整份排除并保留回执。`collection.excluded_future` 是本轮 `no_purchase` 中因此排除的份数，`excluded_future_examples` 最多列出十个编号。无法解析的日期、主体或申报编号冲突仍须复查，仍计入未完成数。
- 续采时核对已有申报日、主体、时间和回执结论，冲突时在导入配套市值之前终止。先手工导入再提供同编号原件时，只有已知字段、时间依据和买入明细一致，才允许补齐缺失的申报日或接收时刻。补录不会提升时间依据。
- `collection` 描述本次索引和本轮增量。核对时应有 `original_filings = joint_excluded + already_processed + inserted + no_purchase + remaining`。失败数 `failed` 已计入 `remaining`。同一文件在发行人和申报人名下重复出现的行计入 `duplicate_rows`。回执中的 `radar` 是库内最近七个美东自然日的筛选，并不保证窗口每天都已采集。
- `--refresh-caps` 显式允许通过 SEC 核对代码归属，并用 yfinance 查询已达买家门槛的股票市值。省略时不会请求行情。按同一发行人 CIK 和股票代码取截止时刻已知的最近一条美元快照。超过 24 小时、缺失或晚于截止时刻的市值不能入选。原始申报仍保留，补齐市值后可重查。
- 刷新时，SEC 当前目录中的代码必须唯一指向申报主体。多个主体共用代码计入 `unverified`，不查价。行情未返回匹配代码计入 `unavailable`。雷达的报价缓存区分 CIK 和股票代码，首次更新会重新核验旧缓存中只有代码的报价。历史库中的已有快照不会自动改写。
- 行情源限流或拒绝访问时，本轮停止后续报价并保留已取得的快照，返回 `partial`。查看 `cap_import.stopped_on` 中的 `rate_limited` 或 `access_denied`。`skipped_after_stop` 只计因此未查询的已核对代码，已含在 `unavailable` 内。未通过代码归属核对的仍记为 `unverified`。个别股票缺价不会阻止查询下一个代码。待行情访问恢复后可再显式刷新，或提供有时间依据的离线市值快照。
- 默认区间为 3 亿美元（含）到 100 亿美元（不含），20 亿美元为中盘起点。筛选上下限可调。独立查询 `discovery-radar` 或 MCP 的 `get_discovery_radar` 不传上下限时保留全部已达买家门槛的候选。设定任意一侧即启用筛选，例如 `get_discovery_radar(min_cap_usd=300000000, max_cap_usd=10000000000)`。
- 扫描退出码 0 表示本轮无未处理申报或缺失市值，2 表示部分完成（包含人为指定的分批上限），1 表示无法启动或完成命令。先检查 `collection.remaining`、`cap_import` 和 `market_cap_filter`，不要把行情不可用解读为没有符合条件的股票。

## 离线索引和历史市值

```sh
openinvest scan-form4 2026-12-30 --index master.20261230.idx --filings-dir filings \
  --filed-times times.jsonl --caps caps.jsonl --as-of 2026-12-30T22:00:00Z
```

申报目录内的文件须以完整申报编号加 `.txt` 或 `.txt.gz` 命名。同一编号同时有两份文件、压缩文件损坏或缺件，都会报告未处理项。离线模式不会转为联网下载。以下两行分别展示时间表和市值表的合成样例，每个文件均为 UTF-8 JSONL。

```jsonl
{"accession":"0000000088-26-000001","filed_at":"2026-12-30T21:00:00Z"}
{"issuer_cik":"0000000088","symbol":"DEMO","currency":"USD","market_cap_usd":500000000,"observed_at":"2026-12-30T21:10:00Z","source":"offline_demo"}
```

时间表可省略或只覆盖部分编号。若附带 `accepted_at`，须与原件或已有接收证据指向同一时刻。时间表内的时序错误或与已有回执冲突会在导入配套市值前中止。新下载原件与声明不符时，该编号计为失败，修正后可续采。有核实依据的记录以 `filed_at` 生效，缺乏依据的记录以本地首次实际取得原文的 `observed_at` 生效，绝不按申报日期零点、SEC 接收时刻或交易日倒填。历史回放无法用后下载的记录推断当时市场可见性。首次加载历史档案时应一并提供可靠时间表。若已有记录的时刻冲突，请在独立数据目录重建并核对。

市值快照的 `observed_at` 也必须是该数据实际可获知的时刻。金额为正整数美元。来源标识限 64 位字母、数字、点、短横线或下划线。同一主体和时刻的快照有冲突时整批回滚。历史模式不能使用 `--refresh-caps`。请保留原始文件和时间依据以便审计。

## 导入单份 EDGAR 完整申报

从 SEC 申报详情页的 **Complete submission text file** 下载原始 `.txt`。如果已保存文件，在本地用第一条命令。若已配置 `OPENINVEST_SEC_USER_AGENT`，可用第二条命令按发行人 CIK 和申报编号直接获取。两种方式任选其一。

```sh
openinvest import-form4 --edgar "$FILE" --filed-at "$PUBLIC_TIME"
openinvest import-form4 --from-sec "$ISSUER_CIK" "$ACCESSION" --filed-at "$PUBLIC_TIME"
```

- `PUBLIC_TIME` 需为带时区、已核实的公开时刻。原始头中的 `ACCEPTANCE-DATETIME` 按美东时间解析，回执同时列出 `accepted_at` 和 `filed_at`。接收时刻只能提供下限，若无法核实公开时间，先不要用于正式回测。不能把接收时间自动当作可交易时刻。
- 仅接受单申报人、唯一 Form 4 主文档的原始文件。含附件的完整申报最多 4 MiB，压缩文件按解压后大小检查。主文档 XML 仍限 2 MiB。忽略 EX-24 等附件，不读取附件中的交易或链接。文件头与 XML 必须一致，下载时还要与请求的 CIK 和编号一致。缺失或矛盾的身份、早于接收时刻或申报日的公开时间、修订版及不完整的文件都会被拒绝。
- 在线导入使用固定 SEC 归档地址，不接受任意网址或重定向。根据 [SEC 访问指引](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)，请在本地配置包含应用名称和有效联系邮箱的 `OPENINVEST_SEC_USER_AGENT`。与供应链检索共用进程内每秒 4 次的上限。多进程运行还需控制总请求频率。未配置联系人时仍可从本地文件导入。

## 批量导入与回放

每份原始申报占 UTF-8 JSONL 中的一行，最大 2 MiB。字段 `accession` 是 SEC 的带连字符申报编号，`filed_at` 是数据源核实过的、带时区的实际公开时间，`xml` 是完整的 ownershipDocument 字符串。不要用交易日、签字日、下载时间或日期的零点替代公开时间。仅有日期时先补齐时间证据。文件来源和时间戳的真实性由导入者核对。

可另附带时区的 `accepted_at`，表示 SEC 接收时刻。它不能晚于 `filed_at`，买入日期不能晚于接收时的美东日期。没有此字段时不会补造。外部接收声明单独保存，不作为已核过原件的证据。同一编号后续导入的声明、原件文件头和普通股名称对照中的原件必须与已有接收证据一致。不同的时区写法可表示同一时刻。

```sh
openinvest import-form4 filings.jsonl
openinvest discovery-radar --signal-type form4_cluster --min-score 2 --window-days 7 --as-of 2026-12-30T21:00:00Z
```

本地 MCP 只开放查询 `get_discovery_radar(signal_types=["form4_cluster"], min_score=2, window_days=7, as_of="2026-12-30T21:00:00Z")`。文件导入留在 CLI。数据库位于 `INVEST_HOME/db/form4-radar.sqlite3`。重复导入相同的有效申报不会重复计数。同一编号的有效交易冲突时整批回滚。保留原始文件用于复核。

## 季度包尚未发布时按日回填

在独立的 `INVEST_HOME` 中按日期顺序逐日运行，默认窗口需从起始日前七个自然日开始预热。准备完整日索引归档 `YYYY-MM-DD.idx.gz`、同目录的 `YYYY-MM-DD.idx.json` 和完整申报原件。元数据格式与下方季度回填的 `--index-dir` 相同。必须自行核对来源，摘要只能检查本地文件是否与记录相符。

```sh
openinvest scan-form4 2026-09-30 --index-archive daily/2026-09-30.idx.gz \
  --filings-dir filings --as-of 2026-10-01T03:59:59.999999Z --caps caps.jsonl
```

- `--index-archive` 与 `--index` 二选一，归档模式不允许 `--refresh-caps`。缺少历史市值时可省略 `--caps`。返回 `partial` 时分别检查 `collection.remaining` 和 `radar.market_cap_filter`，避免把筛选缺价误报为申报缺件。
- `collection.indexed` 只统计本轮采用归档时间的申报。归档时间来自核验后的 HTTP 修改时间，证据字段为 `indexed_at`。仅在回测时明确传入 `--allow-index-times` 才纳入日索引记录。严格模式仍只统计 `filed_at`。
- `--filed-times` 可以只覆盖部分编号，已核实的公开时间优先。它不能早于申报日或晚于日索引时刻。重跑可跳过有完整原件回执的编号。已有的本地观测、仅含季度表的数据或时间冲突的记录需在单独目录重新处理。原件缺失时不会使用当前下载时间替代。

## 按季度回填历史

请使用独立的 `INVEST_HOME` 研究目录。两个历史命令均只读本地输入，不会请求当前市值。回填只写入有时间依据的申报。重复运行按申报编号去重，有冲突则整批回滚。原始文件、时间依据、股本和行情保存在研究者指定的位置。

原件核验后，即使因无有效买入或交易日期异常而排除，也会保存该编号的回执。`skipped_filings` 统计这些排除项，`eligible_filings` 等于本轮新增与重复的有效申报数之和。缺原件或时间依据的编号留待后续补齐。单份 EDGAR 文件和 JSONL 导入也会为确认无买入的记录留回执。同一编号不能换入口追加交易、改写时间依据或悄悄改变筛选结论。需要换口径时请另用空研究目录。

从 [SEC 季度内部人交易数据](https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets) 取得覆盖申报日范围的原始 ZIP。程序直接读 `SUBMISSION.tsv`、`REPORTINGOWNER.tsv` 和 `NONDERIV_TRANS.tsv`。季度末最后一个工作日有部分记录会在下一包发布，应一并提供相邻季度。最好从首个信号日前至少一个完整窗口开始，并把延迟公开的申报也纳入检查。日期参数均为美东日期，两端包含。

可先运行清单模式。JSON 中的 `filings` 给出需要核查的原件地址，包括季度金额为零的候选。加上 `--filings-dir` 可只列本地尚缺的文件。清单步骤仅核对文件名，不写库、不下载、不检查公开时间。下载原文时应遵守 [SEC 自动访问指引](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)。

```sh
openinvest backfill-form4 2024q4.zip 2025q1.zip 2025q2.zip \
  --start 2024-12-25 --end 2025-03-31 --plan-originals
```

准备好本地原文和公开时间依据，再执行回填。

```sh
openinvest backfill-form4 2024q4.zip 2025q1.zip 2025q2.zip \
  --start 2024-12-25 --end 2025-03-31 --filed-times public.jsonl --filings-dir filings
```

- 建议传入 `--filings-dir`，每份完整原文以申报编号加 `.txt` 或 `.txt.gz` 命名，二者只提供一种。季度表的单价与数量可能已经舍入，低价买入甚至可能被记为零。原件模式先按主体和交易类型找出待核实的申报，再用原始 XML 判定是否买入及准确金额。原文含未来交易日时整份排除，见 `excluded_future_filings`。缺原件时单列 `missing_originals` 并返回 2，不用季度金额替补。原件损坏或主体冲突会中止整批。省略该选项仅按季度表回填，适合初筛。更换口径请在新目录重建。
- `--filed-times` 接受每行一项的 JSONL。每份申报必须有唯一的 `accession` 和带时区的 `filed_at`，表示已核实的首次公开时刻。可附带时区的 `accepted_at` 校验公开时刻的下限。来源的真实性需由使用者核实。提供原件时必须与文件头中的接收时刻一致，包括因未来交易而排除的原件。仅使用季度表时，若有买入晚于所提供的接收日（美东），则中止该批回填。接收时间不能代替公开时间。
- 若只有 [SEC 日索引](https://www.sec.gov/Archives/edgar/daily-index/)，可单独使用 `--index-dir DIR`。每个日期需有 `YYYY-MM-DD.idx.gz`（原始 master 索引的 gzip 文件）及同名 `.idx.json`，包含 `date`、`url`、`sha256`（解压后原始字节）和 `last_modified`（HTTP Last-Modified 转为带时区的 ISO 时间）。程序核对编号、申报日、发行人和买家。日索引可能迟发或重写，采用其时间作为保守的日频代理，证据字段为 `indexed_at`。它不能证明首次公开的秒级时间。
- 如同时保存 SEC 目录中的 `listing_time`，格式为 `MM/DD/YYYY hh:mm:ss AM/PM`，默认按 UTC 核对。确认目录使用美东时间时，在同一 JSON 中写入 `"listing_timezone": "America/New_York"`。例如目录显示 `10/30/2026 10:01:48 PM`，对应 HTTP 时刻 `2026-10-31T02:01:48Z`。程序按日期处理夏令时，只用目录值校验，无法核对时停止导入。
- 两者并用时，已核实的 `filed_at` 优先。没有任何可匹配的时间时不写入该份申报，返回 `missing_time` 和部分缺失编号，退出码为 2。此数只覆盖输入季度表中符合条件的买入，不能证明输入包覆盖全市场。日索引与季度表之间可能因事后订正而有差异，见 [SEC 索引说明](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)。

## 核对 30 天和 90 天超额收益

```sh
openinvest backtest-form4 --start 2025-01-01 --end 2025-03-31 --as-of 2025-07-01 \
  --sessions sessions.txt --prices prices.csv --caps caps.jsonl --benchmark IWM --details
```

默认仅统计含已核实首次公开时刻的申报。本地下载时刻始终排除。选择用日索引回放时需显式传入 `--allow-index-times`。没有符合时间要求的申报时返回 `no_eligible_timestamps`。本地导入的 JSONL 和单份申报沿用调用者声明的时间依据。旧库中没有回执的记录在查询时显示为 `unverified_at`，两种回测均排除。核实来源后用对应的原始输入重新导入可补全回执。

- `sessions.txt` 每行一个交易日，格式为 `YYYY-MM-DD`。使用独立、完整、排序且去重的交易日历，覆盖整个信号和结算区间。需自行核对节假日和临时休市，不能用个股有报价的日期代替。
- `prices.csv` 需提供同一复权口径的美元收盘价，含拆股及现金分红调整，首行为 `date,issuer_cik,symbol,adj_close_usd`。基准行的发行人编号留空，个股行按 CIK 和信号时的股票代码匹配。提供完整历史价格便于改变窗口。应预先核对更名、证券类别、退市及公司行动。
- 不同日期允许复用股票代码。一个交易日内，若同一代码对应多个发行人，回测会拒绝该价格表。检查时按照美股 A、B 股类的点号和连字符规则归一，基准行除外。此检查无法发现整列都误标成同一 CIK 的错误。请用当期申报和证券标识核实归属，不要用今天的股票目录反推历史。
- 市值用当时每股名义价格乘以同一单位的流通在外股数。遇到拆并股，先用同期成交和发行人公告核对行情是否已重列，避免重复换算。收益两端须使用一致的复权口径。只看到一个端点与另一来源不符时，不要单独改变该端点的倍数。依据不足时将对应的市值或价格留缺。
- `--caps` 的格式与上面的历史市值文件相同。只取信号日末已知且不超过 24 小时的最近快照。估算股本时须同时检查其参考日和公开时间，不得使用后来的财报或当前股数。用 `--all-caps` 替换 `--caps FILE` 可以计算不限市值的对照。默认基准 IWM，可用 `--benchmark SPY` 等复核。
- 按美东日末回放，买入日与公开日均在窗口内才计数。按发行人从未达标变为达标的首日记一次，连续达标不会每天重复计数。先确定信号，再按当天市值筛选。市值缺失不把入场日推迟到补价日。相同发行人再次达到门槛后可能有持有期重叠。
- 同一发行人在一个窗口内出现多种股票代码时，保留人数、金额和申报链接。未筛选的雷达及回测明细将 `symbol` 置空，并在 `reported_symbols` 列出各代码。市值筛选和回测将该事件单列为 `ambiguous_symbol`，日采集报告为 `partial`。即使使用 `--all-caps` 也不会为代码冲突的事件匹配行情或计算收益。
- 入场使用信号日**之后**首个交易日收盘。分别取入场后满 30 或 90 个日历日当日或其后第一个交易日收盘。两侧使用完全相同的交易日期。收益为复权收盘价之比减一，超额为个股收益减基准收益，单位为百分点。费用和滑点未计入。统计为每次信号等权的事件分布，不能当作可投入组合的累计收益。
- `--as-of` 必须是已结束的美东日期。缺价、停牌和未到期分别在 `status_counts` 反映，均不补零、不改用其他交易日。先核对 `cap_status_counts`、两个窗口的有效数及缺失原因，再解释均值和分位数。`--details` 保留申报链接、选股依据和收益端点。两个窗口独立统计，少于 30 个有效事件时不展示跑赢比例。
- 返回 `calendar_validation=supplied_sessions_structural_only` 表示程序仅检查输入日历的结构，未独立验证每个休市或交易日。收益为 `event_weighted_complete_cases`：同时披露已到期事件、缺价事件、可计算比例和有效发行人数量；退市或更名导致的缺价可能使结果有幸存者偏差。同一发行人的重叠事件不视为独立样本，不能据有效事件数推断显著性。

### 只计入明确写有普通股名称的交易

默认按发行人汇总表一中所有合格买入。同一家公司可能同时申报普通股、优先股或存托股。下列离线对照先按原件逐笔筛选，再重算独立买家、申报金额和首次达标日。它不改动研究库或默认结果。

```sh
openinvest backtest-form4 --start 2025-01-01 --end 2025-03-31 --as-of 2025-07-01 \
  --sessions sessions.txt --prices prices.csv --caps caps.jsonl --benchmark IWM --details \
  --allow-index-times --common-stock-originals filings
```

- `filings` 目录需为每份可用的买入申报提供唯一的 `编号.txt` 或 `编号.txt.gz`，包括预热期。程序只读本地原件，核对文件头、主体、申报编号、已有回执中的日期和接收时间，并依原顺序核对交易日、代码、买家和金额。缺件、重件或不一致会中止。严格模式请去掉 `--allow-index-times`，不会读取仅有索引时间的原件。
- 导入完整 EDGAR 原件时，研究库会在同一事务中保存回执和原件的 SHA-256 摘要。对解压后的整份文件仅去掉开头的 UTF-8 字节顺序标记并把 CRLF 换成 LF，重新压缩或在 Windows 上保存不影响核验。即使申报编号和买入总额不变，替换证券名称、附件或交易数量也会导致摘要不符。再次导入完整原件时会回滚该批，按普通股名称回测时会中止。
- `original_checks.sha256_matched` 统计已匹配摘要的原件数，`fields_only` 统计只能核对字段的数量。旧库、仅导入季度表或 JSONL 的记录可能没有完整原件摘要。只读回测不会补写，之后首次成功导入完整原件才会记录摘要。断点续采跳过已处理的编号，不会重新下载或核验它们。摘要用于发现文件变动，不能证明首次来源、首次公开时刻或旧库中原件的真实性。
- 整段匹配表一的 `securityTitle/value`，接受 Common、Common Stock、Common Share(s) 和 Ordinary Share(s)，以及部分股类、投票权和美元面值写法。优先股、存托股、可换股工具和名称不清的记录不计票。其他写法也可能漏记。名称无法唯一确定交易标的，不同股类仍按发行人分组。
- `common_stock_filter` 列出核对的申报份数和交易笔数，以及入围、未匹配和名称缺失或有歧义的笔数。计数含预热期，发生在去重、修订暂停和市值过滤之前。可以同时传入下方的修订参数。比较时保留相同时间口径，并为新出现的触发日另外核对当天市值及收益端点。

### 用申报修订做对照

[SEC Form 4 第 9 条说明](https://www.sec.gov/files/form4.pdf)允许修订只补报或改动部分交易。默认结果只计算原始申报。另跑以下命令可测算从修订可见起暂时不采用相关原件的影响，研究库和原先的结果均不改变。

```sh
openinvest backtest-form4 --start 2025-01-01 --end 2025-03-31 --as-of 2025-07-01 \
  --sessions sessions.txt --prices prices.csv --caps caps.jsonl --benchmark IWM --details \
  --allow-index-times --amendment-quarters 2024q4.zip 2025q1.zip 2025q2.zip --index-dir daily
```

- 季度包和日索引应覆盖预热期及信号期。先用相同输入去掉 `--amendment-quarters` 和 `--index-dir` 跑一遍，保留 `--allow-index-times`，以便比较。对照可能产生新的触发日，需为这些日期和收益端点准备市值与报价。
- 按 4/A 编号、申报日和全部主体核对两种来源，再按发行人 CIK、申报人 CIK 与原申报日关联原件。从首次匹配的日索引时刻开始暂停使用关联原件，逐日重算买家和触发状态。更早的触发保留。多份同日原件可能同时受影响，修订内容不作为新买入。
- 查看 `amendment_review` 的匹配和暂停数。任一来源缺件、原申报日缺失或晚于修订日时不推测，已有可回放记录时返回 `partial` 和退出码 2。`--details` 列出暂停依据和缺口示例。主体冲突会中止。两种来源都缺少的申报无法发现。
- 这是保守的敏感性分析，不能据此认定整份原申报有误，也不能替代逐行阅读修订和脚注。

## 试验口径

- 按 SEC [Form 4](https://www.sec.gov/files/form4.pdf) 表一筛选非衍生证券，须为 P 类买入、方向 A、数量和价格均为正、无权益互换。XML 和季度表都要求每笔交易的权益互换标志明确为 `0` 或 `false`。缺失或空值的交易不计入，同一份申报中的其他合格买入仍可计入。P 同时覆盖公开市场和私下购买，不能把结果全称为公开市场增持。交易日保留 XML 中的日历日期，即使附带时区也不转换日期。授权书和图片附件不参与统计。
- 仅统计明确声明为高管或董事的单一申报人。排除多人联报、行权和派股。4/A 不直接替换交易，未经逐笔核实的样本不应用于正式绩效评估。
- 交易日与披露日均落在以美东日期计算的最近 7 个自然日内，且披露时间不晚于查询时点。依发行人 CIK 分组，按买家 CIK 去重。默认两人入选，分数即独立人数。金额为申报单价乘数量的合计，不做币种转换。门槛可配置。
- 雷达空库返回 `no_data`。零候选仅描述已有资料。13F、财报量价及自动推送仍待实现。下游发布或自动化前需要验证采集完整度、修订去重、可交易时点和退市样本。
