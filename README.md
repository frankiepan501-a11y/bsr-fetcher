# BSR Fetcher

亚马逊月度 BSR (Best Sellers Rank) 数据拉取服务。每月 1 号 09:00 BJ 自动由 n8n 触发，从领星 ERP 拉上月 BSR + 写飞书永久 sheet `SPrzs1uZfhtHpmtNHRqchad1n3o`。

下游：KPI 工作流 `UHWSqKkJ9Xwylxdx` 节点 3 读这个 sheet 算 KPI3 4 大指标。

## 数据流

```
n8n cron 0 1 1 * * → POST /bsr/fetch
    ↓
拉所有 active 店铺 listings (sid+msku+parent_asin+owner)
    ↓
按 mid 分组合并 sids 一次拉 (16 mid 远少于 65 sid, 缓解限流)
    ↓
调领星 /bd/productPerformance/openApi/asinList (sleep 6s 间隔)
    ↓
反映射 parent_asin → owner|msku (一个 parent_asin 对应多个 msku 变体)
    ↓
写飞书 sheet BSR-YYYY-MM 标签页
    ↓
飞书私聊告知 Frankie + 一森完成状态
```

## API

| Endpoint | 用途 |
|---|---|
| `GET /healthz` | 健康检查 |
| `GET /` | 服务信息 |
| `GET /bsr/status?month=YYYY-MM` | 查指定月份的拉取状态 |
| `POST /bsr/fetch?month=YYYY-MM` | 触发拉取（异步，立即返回 accepted） |
| `POST /bsr/fetch-sync?month=YYYY-MM` | 同步拉取（5-15 min，仅本地测试） |

Auth: `Authorization: Bearer <API_TOKEN>` (env 配置)

`month` 省略时默认拉**上月**。

## 环境变量

| 名 | 说明 |
|---|---|
| `LX_ID` | 领星 appId (= `ak_B1P0qz2mkImfS`) |
| `LX_SECRET` | 领星 appSecret |
| `FEISHU_APP_ID` | 聪哥 2 号 `cli_a93785277ef8dcb0` |
| `FEISHU_APP_SECRET` | 聪哥 2 号 secret |
| `BSR_SHEET_TOKEN` | `SPrzs1uZfhtHpmtNHRqchad1n3o` (BSR 月度快照表) |
| `API_TOKEN` | webhook 鉴权 token (n8n 调用时用) |
| `FEISHU_ALERT_OPEN_IDS` | 逗号分隔，完成/失败时飞书私聊给这些人 |
| `REQUEST_SLEEP` | (可选) asinList 间隔，默认 6s |
| `MAX_RETRIES` | (可选) 限流重试次数，默认 3 |

## 本地开发

```bash
pip install -r requirements.txt
export LX_ID=ak_B1P0qz2mkImfS
export LX_SECRET=...
export FEISHU_APP_ID=cli_a93785277ef8dcb0
export FEISHU_APP_SECRET=...
export BSR_SHEET_TOKEN=SPrzs1uZfhtHpmtNHRqchad1n3o
export API_TOKEN=dev-token

uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload

# 触发拉取
curl -X POST -H "Authorization: Bearer dev-token" "http://localhost:8080/bsr/fetch?month=2026-04"

# 查状态
curl "http://localhost:8080/bsr/status?month=2026-04"
```

## 关键踩坑（已避免）

- **领星 asinList sids 必须紧凑 JSON**：`json.dumps(sids, separators=(',', ':'))`，否则签名错误 code=2001006
- **限流**：code=103 时 sleep 12/24/36s 重试 3 次
- **聪哥 2 号 token 读 sheet**：BSR sheet 是聪哥 2 号建的，KPI 工作流也用聪哥 2 号 btToken 读

## 关联资源

- 本地手工脚本（兜底）：`C:/Users/Administrator/scripts/bsr_fetcher/fetch_bsr.py`
- 上游 memory: `project_kpi_workflow_v18_2026_05.md`
- KPI 工作流: `UHWSqKkJ9Xwylxdx`
- BSR sheet: https://u1wpma3xuhr.feishu.cn/sheets/SPrzs1uZfhtHpmtNHRqchad1n3o
