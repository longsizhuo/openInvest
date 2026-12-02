# 公共研究包和账户预览

研究发布者按公共投资范围下发同一份签名 JSON。账户实例下载一次，后续验签、用途审核和账户预览都在本地完成。Direct 在多标的分发前解析整包，Coordinator 备题时调用同一个 resolver。Quant、Risk、CIO 和事实核验员只接收当前标的、当前允许用于建议的字段。委员会的宿主及其模型仍按原有机制接收备题内容。

## 在账户实例上使用

```sh
at=2026-06-11T12:00:00Z
openinvest research_bundle get public-us v1 --as-of "$at" > ref.json
openinvest research_bundle resolve ref.json --as-of "$at" --use evaluate
openinvest research_bundle preview ref.json account.json policy.json --as-of "$at"
openinvest prepare_committee AAA --research-bundle-ref ref.json
openinvest run_committee AAA --research-bundle-ref ref.json
```

前两项标识符取自发布者的目录。示例中的日期是显式回放时点。日常委托委员会使用账户实例的当前时钟。MCP 的 `prepare_committee` 和 `run_committee` 接受 `ref.json` 的 JSON 对象作为 `research_bundle_ref`。同一个引用要求该实例已经缓存对应整包。提交 Coordinator 结果时带回本次的 `context_id`。

## 发布与信任契约

| 接口 | 输入与效果 |
| --- | --- |
| `get_research_bundle(universe_id, as_of, version)` | 从预配置发布源读取 `<universe_id>/<version>.json`，验签后原子写入 `INVEST_HOME/research_bundles/` 下的同名路径。返回公共范围、版本及载荷 SHA-256。同版本收到不同内容会报错。 |
| `resolve_research_view(bundle_ref, as_of, use)` | 从本地重新验签并读取当前审核、兼容性及撤销状态。生效区间为左闭右开。无法通过完整性检查会报错；过期或撤销的可选增强返回停用原因。 |
| `preview_constrained_plan(view, account_snapshot, user_policy)` | 对已解析的 `advice` 视图做确定性组合计算。输出原始目标权重、受限后的权重和数量、约束原因、可分配金额、压力损失估计与执行权限。 |

发布文件含 `payload` 和小写十六进制 `signature`。Ed25519 签名和引用中的 SHA-256 使用相同的 UTF-8 载荷字节。规范编码为 Python `json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')`。

载荷版本 `schema_version=1` 绑定 `universe_id`、`version`、`author`、`feature_version`、`universe_version`、`currency`、`price_basis`、`protocol_sha256`、`parent_hashes`、`rollback_version` 和 `fields`。五个带时区的时间依次为 `training_cutoff`、`data_available_at`、`first_available_at`、`effective_at`、`expires_at`。回退时显式选择先前版本，并用当前撤销清单和本地审核重新校验。

每个字段含 `kind`、`unit` 和按标的索引的 `values`。当前支持以下组合。

| 字段 | 类型 | 单位与范围 |
| --- | --- | --- |
| `annualized_volatility` | `descriptive_risk` | `fraction_per_sqrt_year`，非负有限数 |
| `factor_score` | `predictive` | `normalized_score`，−1 到 1 |
| `target_weight` | `predictive` | `fraction`，0 到 1，全包合计最多为 1 |

管理员在 `INVEST_HOME/integrity/research_authority.json` 配置发布源 `origin`（HTTPS 地址或本地静态镜像的绝对路径）、`public_key`（32 字节公钥的小写十六进制）、`universes`（公共范围到兼容版本的映射）、`feature_version`、`revoked_sha256` 和 `approvals`。审核授权按载荷 SHA-256、字段名两级索引，每条记录含 `reviewed_at` 和按角色索引的 `reviewers`。描述风险需要数据评审，预测字段需要工程、数据、统计三位独立评审。由管理员在核对实际评审结果后登记。

用作建议或评估的父证据须按签名载荷中的 ID 和内容哈希匹配本地资格账本，协议登记键为 `research_protocol:<protocol_sha256>`。本地检查引用的祖先、用途、审核时点及当前撤销。对于时点和资格允许的包，`audit` 将原始字段放在 `shadow`，`evaluate` 区分已审字段和影子比较，`advice` 只输出已审核字段。账户上下文封存实际展示的标的视图、包引用、父证据及账户快照；已用字段失效时需要重新备题。

## 本地预览的输入

下面是一份单基币、只做多账户的示例。每个有目标权重的标的都需要一行账户事实，新建仓使用显式零持有量。权益包含非管理仓位，可用现金已扣除冻结和在途款项；单价使用可交易单位的本币价格，历史价格口径另行声明。

```json
{
  "observed_at": "2026-06-11T12:00:00Z",
  "currency": "USD", "equity": 1000, "available_cash": 500,
  "allocation_cash_eligible": true, "fee_rate": 0,
  "positions": {
    "AAA": {"currency": "USD", "price": 10, "quote_qualified": true,
            "history_basis_qualified": true, "history_price_basis": "adjusted_close",
            "units": 50, "sellable_units": 40, "lot_size": 1}
  }
}
```

策略输入由账户所有者提供。下例保留 100 美元现金，允许新增敞口承受 50 美元压力损失，假设情景跌幅为 20%。

```json
{
  "cash_floor": 100, "remaining_loss_budget": 50, "stress_loss_fraction": 0.2,
  "prohibited_buys": [], "prohibited_sells": [], "execution_authorized": false
}
```

例如合格研究目标为 60%，当前仓位为 50%，若现金仍待核，预览保留 60% 的原始提议和买入方向，同时返回 `REVIEW_REQUIRED`、`allocation_cash_unverified` 及零可分配金额。若必需行情混用口径，返回 `UNCLEAR` / `DATA_UNTRUSTED`。新增压力损失按预计买入名义金额乘以情景跌幅并加上买入费用计算。预览只产生结果，策略变更及实际执行仍需走各自入口。
