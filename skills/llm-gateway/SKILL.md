---
name: llm-gateway
description: Operate the local unified LLM gateway (llm-gateway at 127.0.0.1:8787) used by Codex, Claude Code and other tools. Use when selecting models/providers, checking gateway health, viewing token/cost stats, configuring pricing or quota alerts, or troubleshooting 401/429/502/timeouts. 适用于 LLM 网关、模型/Provider 切换、用量统计、费用估算、配额告警、看板与排障。
---

# LLM Gateway

本地统一大模型网关，默认 `127.0.0.1:8787`：统一出入口、Provider 路由、协议转换、
用量/费用统计、配额告警、看板和访问控制。所有客户端（Codex、Claude Code 等）只连这里；
Provider 统一通过 `~/.config/llm-gateway/config.json` 配置接入，网关本身不内置特定厂商。

```text
Codex / Claude Code
        │
        ▼
llm-gateway (127.0.0.1:8787)
   ├─ <provider>/<model> 路由 / 协议转换
   ├─ 模型发现 / 元数据缓存 / Codex 目录
   ├─ stats / pricing / quota / dashboard
   └─ providers（官方 API 或独立的本地适配服务）
```

## 先看状态

```bash
llm-gateway-service status
llm-gateway-service logs
curl -s http://127.0.0.1:8787/health
llm-gateway-service ui          # 打开用量/配额看板
```

管理页：`/admin/providers`（Provider 原生协议、端点、模型覆盖与 Adapter）、
`/admin/models`（模型目录与主动刷新模型信息）、`/admin/system`（配置、缓存与存储状态）。
`/admin/api-keys`（兼容 `/token`）为 API Key 自助申请页（展示 Codex / Claude Code / cURL
与 VS Code Custom Endpoint 通用接入信息，并支持历史记录与撤销）；管理数据 API 为
`GET /api/admin/overview`，刷新模型仍用 `POST /api/models/refresh`。

`/health` 返回 `status: ok` 并列出已配置 Providers。

## 路由与模型命名

协议是调用方式，不是模型本身属性。一个 Provider 可原生提供多个协议；模型默认继承
Provider 的 `protocols`，可用 `model_protocols` 覆盖。路由规则是：同协议原生透传 →
显式 `adapters` 转换 → 否则返回 400 `unsupported_protocol`。当前跨协议适配器只有
`responses_via_chat_v1`，用于 Responses 客户端调用仅支持 Chat Completions 的 Provider；
DeepSeek 专用字段通过 `profile: "deepseek"` 启用。旧 `responses_mode` 仅作兼容。

| 路径 | 说明 |
| --- | --- |
| `POST /v1/responses` | 统一入口；同协议透传，或经 `responses_via_chat_v1` 转换 |
| `POST /v1/messages` | 转发 Anthropic Messages 到 Provider |
| `POST /v1/chat/completions` | 转发 OpenAI Chat Completions 到 Provider |
| `GET /v1/models` | 聚合各 Provider，统一暴露 `<provider>/<model>` |
| `GET /v1/model_catalog.json` | 聚合后的 Codex 模型目录 |
| `GET /api/stats/*` | 统计与配额查询 API |
| `GET /dashboard` | 内置用量/配额看板 |
| `GET /health` | 服务与 Provider 列表 |

## 统一出口约定与模型命名

- **所有大模型调用统一走 `llm-gateway`**：Codex、Claude Code 及其他工具只配置一个指向
  `http://127.0.0.1:8787`（远程机器用 `http://<网关IP>:8787`）的 provider，不再在客户端
  直连模型厂商或新增直连 provider。
- **新增 Provider/模型只改 `llm-gateway` 配置**：统一在
  `~/.config/llm-gateway/config.json` 的 `providers` 中配置；API Key 放
  `~/.config/llm-gateway/env`，改完执行 `llm-gateway-service restart`。
- **模型标识统一为 `<provider>/<model>`**：Codex 的 `model_provider` 固定为 `llm`
  （只表示本地网关连接配置），`model` 使用规范名如 `deepseek/deepseek-v4.1-flash`；
  看板也只展示规范模型名，Provider 仅作为筛选维度。
- 所有 Provider 均通过配置关联：`prefix` 决定路由前缀，`base_url` / `catalog_url` /
  `models_url` 指向对应上游（官方 API 或独立运行的本地适配服务）；`default_provider`
  仅用于无 `/` 的旧裸模型名兜底。
- `hide_legacy_model_names: true` 时旧别名（如 `legacy/...`）保留兼容但隐藏。
- 模型集合与上下文/模态/最大输出/推理档位由 `llm-gateway` 从上游真实获取并缓存
  （`catalog_url` 优先，其次 `models_url`，最后按 `base_url` 推导 `/v1/models`；旧
  `endpoints.models` 兼容但会告警）；按 TTL 与 `ETag`/`Last-Modified` 刷新，上游不可用时
  保留上次可用快照（`~/.local/state/llm-gateway/models-cache.json`）。不要在
  `llm-gateway` 配置里重复手写模型元数据；`excluded_models` 是唯一用户级模型排除入口。
- 需要让客户端看到新模型时运行 `llm-gateway-service sync-models`，它会立即刷新运行中的
  网关目录（未运行时回退本地同步，默认 TTL 为 `catalog_refresh_interval_sec=300`），再
  重启对应客户端/daemon（Codex：`codex app-server daemon restart`）。

## 切换模型

Codex：

```text
/model
/model deepseek/deepseek-v4.1-flash
/model deepseek/deepseek-flash
/model deepseek/deepseek-v4-pro
```

Claude Code：

```text
/model
/model deepseek/deepseek-v4.1-flash
/model deepseek/deepseek-flash
```

Codex 的 provider 不能会话内切，当前固定为 `llm`；本机覆盖层示例：

```toml
# ~/.codex/config.toml
model_provider = "llm"
model = "deepseek/deepseek-v4.1-flash"
model_reasoning_effort = "max"
model_catalog_json = ""
```

```bash
cfg link
```

Claude Code 的 provider 由 `ANTHROPIC_BASE_URL` 决定；改完重开 `claude`。

## Provider 配置

- 所有 Provider 都配置在 `llm-gateway` 的 `providers` 中；上游认证、SSO 或本地进程由
  独立的适配服务自行处理，`llm-gateway` 只通过配置中的 URL 与协议访问它。
- 通用 Provider 示例：

```json
{
  "id": "local",
  "display_name": "Local Adapter",
  "type": "http",
  "prefix": "local/",
  "strip_prefix": true,
  "base_url": "http://127.0.0.1:9000/v1",
  "catalog_url": "http://127.0.0.1:9000/v1/model_catalog.json"
}
```

- DeepSeek 等外部 Provider 直接配置在 `llm-gateway` 的 `providers` 中（示例配置里
  `deepseek` 默认 `enabled: false`）。启用步骤：把 `DEEPSEEK_API_KEY=...` 写入
  `~/.config/llm-gateway/env`，将 `deepseek` 的 `enabled` 改为 `true`，执行
  `llm-gateway-service restart`。

## 用量统计、费用与配额

- 统计库：`~/.local/state/llm-gateway/usage.db`（SQLite WAL，默认 180 天滚动保留，启动及
  每 6 小时清理，增量回收空间并截断 WAL）；可用 `GET /api/stats/storage` 查看条数与占用。
- 只记录元数据（Provider、模型、路由、客户端、`request_id`、状态码、耗时、TTFT、各类
  Token、估算费用），以及用户 API Key 标签（不保存明文 API Key），不保存 Prompt/回复
  原文。每次模型请求透传合法 `X-Request-ID` 或生成 `req_<32位hex>`，在响应头
  `X-Request-ID`、网关日志和统计库中保持一致。访问控制支持
  `access.user_tokens: [{"label":"local","token":"..."},{"label":"alice","token":"..."}]`
  （兼容旧的 `access.token` + `token_label`）；本机也使用 `local` API Key，走与其他设备
  相同的校验流程；`/admin/api-keys`（兼容 `/token`）可自助申请临时分配的 API Key
  （`POST /api/access/apply`；`POST /api/access/revoke` 可按不可逆短 ID 立即撤销，记录保留在
  历史中）。动态记录保存 SHA-256 哈希、标签与签发/撤销时间到
  `~/.local/state/llm-gateway/access-tokens.json`，不保存明文，重启后仍有效；
  `access.apply_enabled: false` 只关闭新申请）；Codex 配置使用
  `env_key = "LLM_GATEWAY_API_KEY"` 从环境变量
  （或 `~/.codex/.env`）读取 Token，不把 Token 写进仓库配置；
  看板顶部“全部用户”下拉按标签筛选，最近记录也会显示标签。
- 每日明细：`GET /api/stats/daily?range=today|7d|30d|90d|180d&provider=&model=`；看板含
  “每日使用明细”表，每 60 秒自动刷新并保留筛选条件。
- 运维日志：`~/.local/state/llm-gateway/gateway.log` 默认 10MB × 5 轮转；URL 查询串中的
  `?token=` 自动脱敏，不记录 Prompt/回复/Authorization/API Key。`/v1/models` 与
  `/v1/model_catalog.json` 共用缓存的合并模型目录，不逐请求访问上游；缓存文件为
  `~/.local/state/llm-gateway/models-cache.json`，Codex 目录为 `~/.codex/models.llm.json`。
- 费用单价在 `stats.pricing.models` 配置，单位为每百万 Token。查找顺序：
  `<provider>/<model>` 精确价 → `<provider>/<glob>` → `<provider>/*` → 裸模型名
  `<model>` 精确/通配兜底 → `*` 全局兜底，优先使用 Provider 提供的价格。不同 Provider
  需要不同价格时配置对应 `<provider>/<model>` 覆盖；当前配置已将跨 Provider 同价模型
  合并为裸模型条目。按模型 `currency` 通过 `exchange_rates` 折算：

```json
"pricing": {
  "currency": "CNY",
  "exchange_rates": {"USD": 7.2},
  "adapters": {
    "deepseek": {"type": "deepseek_weekday_peak"},
    "deepseek-*": {"type": "deepseek_weekday_peak"}
  },
  "models": {
    "deepseek-flash": {"input": 1.0, "output": 4.0, "cache_read": 0.02},
    "deepseek-v4.1-flash": {"input": 1.0, "output": 4.0, "cache_read": 0.02},
    "glm-5.4": {"input": 8.0, "output": 28.0, "cache_read": 2.0, "cache_write": 0},
    "gemini-4-neon": {"input": 3.0, "output": 15.0, "cache_read": 0.15, "currency": "USD"}
  }
}
```

  计价分成 `models`（每百万 Token 单价与阶梯价）和 `adapters`（按 Provider 或
  `<provider>/<model>` / 模型通配配置的计费策略，精确模型 > Provider 通配 > Provider >
  裸模型精确/通配 > `*`）。当前 `deepseek` 与 `deepseek-*` 使用
  `deepseek_weekday_peak` 适配器，统一覆盖所有 Provider 下的 DeepSeek 模型：中国站
  人民币原价，北京时间工作日 09:00–12:00、14:00–18:00 峰时 ×2，其他时段、周末及
  中国法定节假日全天按空闲价。适配器内置国务院办公厅 2025–2027 年节假日安排；
  `holidays` 覆盖内置列表（`[]` 关闭），`extra_holidays` 追加自定义日期。其余模型走
  标准平价估算，可独立设 0。
  与 DeepSeek 官网对账时只看 `provider=deepseek`；官网还包含账号下所有 API Key 的
  调用，网关只统计经过本地网关的请求。配置为 `0` 或未匹配到条目的模型费用显示 `0`，
  首次未命中价格会记录 warning；未配置币种汇率也会记录 warning 并按 1.0 折算；
  更新单价后运行 `llm-gateway-service reprice-stats` 重算保留期内历史费用（未匹配条目重置
  为 0）。费用按请求开始时间确定峰谷与日期，以 8 位小数落库和聚合；看板小于 `0.0001`
  的金额显示为 `<¥0.0001`，悬停可看精确值。
- 配额/告警在 `stats.quota.rules` 配置，支持 `scope: global | provider | model`，
  `daily` / `monthly` 限额可选 `tokens` / `requests` / `cost`，`action: warn | block`：
  - `warn`：达到阈值给出 `X-LLM-Quota-Status` 响应头并在看板告警
  - `block`：超过 100% 直接返回 429（不转发上游）
- 当前默认规则：仅全局每月 ≤ 40 亿 Token（不设每日 Token 上限），`action: warn`
  （到 100% 只告警不中断；如需硬拦截改成 `block`）。各模型使用占比直接在看板
  “模型使用占比”中查看。
- 看板：`http://127.0.0.1:8787/dashboard`，包含 KPI 上一周期对比、双栏配额与月度概览、
  月末预测、用量趋势、性能与质量趋势、每日使用明细、模型使用占比（饼图 + 明细）、汇总表与最近调用
  记录（每页 50 条，支持翻页，展开后至少显示 10 条，右上角可按 Provider/结果/Request ID 过滤，列表不自动刷新）；顶部快捷档位默认今日，控制 KPI、每日明细、模型汇总与最近调用；用量趋势独立选择
  近 7 / 30 / 90 / 180 天（默认近 7 天），支持 Tokens、请求数、费用、Token 构成；性能与质量趋势同样
  独立选择近 7 / 30 / 90 / 180 天（默认近 30 天），支持按天 / 按小时聚合，展示平均耗时、首包耗时、成功率和缓存命中率。
  本月使用概览含成功率、平均耗时、缓存命中率与 Token 构成，统计区每 60 秒自动刷新，最近调用列表不随定时刷新跳动。
  看板默认展示今日，右上角太阳/月亮图标可切换浅色 / 深色主题（选择保存在浏览器本地）；配额超限仅通过
  进度条红色标识，不显示顶部告警横幅。管理页模型目录同时展示当前费用配置。看板支持
  Provider/模型/用户 API Key 组合筛选，统计 API 对应参数为 `token_label`。

## 常见故障

| 现象 | 处理 |
| --- | --- |
| `llm-gateway` `/health` 异常或改配置后 | `llm-gateway-service restart` |
| 新模型未出现在 Codex `/model` | `llm-gateway-service sync-models`，再 `codex app-server daemon restart` 并重开 Codex |
| 429 且 `X-LLM-Quota-Status: blocked` | 检查 `llm-gateway` 的 `stats.quota.rules` 或看板配额区 |
| 费用一直是 0 | 检查 `stats.pricing.models` 是否把该模型配成 0 或缺失；更新单价后执行 `llm-gateway-service reprice-stats` |
| 模型调用返回 400 | 检查该模型的 `protocols` / `model_protocols` / `adapters`，或是否需要加入 `excluded_models` |
| Claude Code 提示 unrecognized model | 确认 `CLAUDE_CODE_MAX_CONTEXT_TOKENS=1000000` 和 `CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT=1` |
| 8787 被占用 | `lsof -nP -iTCP:8787 -sTCP:LISTEN` |
| Provider 401 | 检查 `~/.config/llm-gateway/env` 中对应 `api_key_env` 或配置里的密钥 |

## 文件位置

- 源码：`llm-gateway` 仓库
- 安装后：`~/.local/share/llm-gateway/`
- 配置：`~/.config/llm-gateway/config.json`
- Provider 密钥：`~/.config/llm-gateway/env`（可选，`KEY=VALUE`）
- 统计库/日志：`~/.local/state/llm-gateway/usage.db`、`gateway.log`
- 模型元数据缓存：`~/.local/state/llm-gateway/models-cache.json`
- Codex 动态目录文件：`~/.codex/models.llm.json`
- 命令：`~/.local/bin/llm-gateway-service`

## 安装或修复

```bash
bash /path/to/llm-gateway/install.sh
llm-gateway-service deploy   # 已有安装时同步 llm-gateway 仓库最新代码并重启
llm-gateway-service status
```

## 验证

```bash
curl -s http://127.0.0.1:8787/health
curl -s http://127.0.0.1:8787/v1/models
curl -s http://127.0.0.1:8787/v1/model_catalog.json | jq '.models | length'
jq '.providers | keys' ~/.local/state/llm-gateway/models-cache.json
curl -s 'http://127.0.0.1:8787/api/stats/summary?range=today'
curl -s 'http://127.0.0.1:8787/api/stats/daily?range=7d'
curl -s http://127.0.0.1:8787/api/stats/storage
curl -s http://127.0.0.1:8787/v1/responses \
  -H "Authorization: Bearer $(cat ~/.config/llm-gateway/local-token)" \
  -H 'Content-Type: application/json' \
  -d '{"model":"deepseek/deepseek-v4.1-flash","input":"reply only OK","max_output_tokens":16}'
```

## 安全

- 主网关默认只绑定 `127.0.0.1`；如需其他电脑访问，把 `listen.host` 改为 `0.0.0.0`，
  同时配置 `access.allowed_ips`（CIDR 白名单）与 `access.user_tokens`（按设备/用户配置 API Key）。
- 白名单内的看板、各 `/admin/*` 管理页及 `/api/stats/*`、`/api/admin/overview`
  等只读 GET 接口免 API Key；`/admin/api-keys`（兼容 `/token`）、`POST /api/access/apply`
  与 `POST /api/access/revoke` 同样只受 `allowed_ips` 限制、无需已有 API Key
  （`access.apply_enabled: false` 只关闭新申请）。模型调用和管理操作
  POST 仍需要 API Key，本机回环也不例外。`?token=` 旧方式兼容且日志自动脱敏。
- 不要在 Skill、日志或对话里写真实 Key；密钥放 `~/.config/llm-gateway/env` 或本机配置。
