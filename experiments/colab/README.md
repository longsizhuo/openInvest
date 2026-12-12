# openInvest · Google Colab + Drive 量化工作台

一键在 Google Colab 打开（支持 Google AI Ultra 的 L4/A100 GPU、CPU High-RAM 与 24 小时后台持续运行）：

👉 [在 Google Colab 打开 openinvest_quant_workbench.ipynb](https://colab.research.google.com/github/longsizhuo/openInvest/blob/main/experiments/colab/openinvest_quant_workbench.ipynb)

## 怎么用最省计算单元（CU）

| 任务类型 | 推荐运行时 | 说明 |
|---|---|---|
| **Chronos-Bolt / FinBERT 批量推理与扫描** | **L4 GPU** | 比 CPU 快一个量级，比 A100/H100 省大量 CU |
| **`oracle_redesign` / `C3-v2` / `optuna` / 历史扫描** | **CPU + High-RAM** | 纯数值回测不开 GPU，省 5–10 倍 CU，可后台跑满 24h |

## Drive 数据湖目录结构（自动创建，防 24h 回收丢数据）

挂载在 `MyDrive/openInvest-lake/`：
- `cache/hf/`：持久化 HuggingFace 权重（`amazon/chronos-bolt-small`、双语 FinBERT），重启免重下
- `cache/shared/market-cache.sqlite3`：与 Hosted MCP 完全兼容的共享缓存文件
- `market/parquet/`：全市场历史日线 Parquet 温/冷存储
- `runs/`：扫描与回测产物 CSV / JSON
- `bundles/`：导出的签名研究包
