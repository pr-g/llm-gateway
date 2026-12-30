# LLM Gateway

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/pr-g/llm-gateway/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pr-g/llm-gateway/actions/workflows/ci.yml)

本地统一大模型网关，面向 Codex、Claude Code 以及其他 OpenAI Responses、Anthropic
Messages、Chat Completions 客户端。默认监听 `http://127.0.0.1:8787`，提供 Provider
路由、协议转换、模型发现、用量与费用统计、配额告警、访问控制和本地看板。仅依赖 Python 3
标准库。

![LLM Gateway 用量看板（演示数据）](docs/dashboard.zh-CN.png)

*完整页面截图（演示数据）。右上角 `中文 / EN` 可切换界面语言。*

## 架构

```text
Codex / Claude Code / 其他客户端
                │
                ▼
llm-gateway (127.0.0.1:8787)
  ├─ <provider>/<model> 路由与协议转换
  ├─ 模型发现、元数据缓存与 Codex 目录
  ├─ 用量/费用统计、配额、统计 API、看板
  ├─ 访问控制与 API Key 管理
  └─ 配置的 Provider ──▶ 官方 API 或本地适配服务
```

客户端只连接本网关；Provider 与模型通过 `~/.config/llm-gateway/config.json` 关联，
不写死在网关代码中。模型标识统一为 `<provider>/<model>`，例如
`deepseek/deepseek-v4.1-flash`。

### 项目结构

```text
gateway.py                  可执行入口
llm_gateway/
  api/                      健康检查、模型、管理与统计响应构建
  catalog.py                上游模型发现、缓存与 Codex 目录
  cli.py                    参数解析、启动与模型同步
  config.py                 配置加载、访问令牌与动态 API Key
  pricing.py                费用估算
  protocols/                工具绑定、Chat 转换与 SSE 流式转换
  providers.py              Provider 定义与解析
  proxy.py                  上游转发与用量记录
  routing.py                模型匹配、命名空间与协议决策
  runtime.py                日志与访问控制
  server.py                 HTTP 生命周期、鉴权与请求分发
  stats/                    指标解析、配额、SQLite 存储与统计查询
  web_assets.py             页面渲染与静态资源解析
web/
  pages/                    看板与管理页 HTML 骨架
  static/                   公共主题/启动脚本与各页面 CSS、JS、i18n
vendor/                     第三方浏览器依赖
tests/                      单元与集成测试
install.sh                  安装与重新部署脚本
llm-gateway-service         服务控制与运维命令
```

`llm_gateway/` 按职责分层：配置与路由不依赖 HTTP 处理，协议转换集中在 `protocols/`，
存储、配额评估与统计分析集中在 `stats/`。

## 功能

- **统一出口**：每个客户端只配置一个指向本网关的 Provider；新增或移除上游只改网关配置。
- **可配置 Provider**：按前缀路由，独立配置端点、认证、原生协议、模型目录来源和兼容
  Adapter。
- **多协议路由**：支持 `/v1/responses`、`/v1/messages` 与 `/v1/chat/completions`；
  同协议透传，跨协议仅在显式启用 Adapter 时转换。
- **Responses 兼容适配**：`responses_via_chat_v1` 可将 Responses 请求转换为 Chat
  Completions，支持流式、工具、图片、usage；配置 `profile: "deepseek"` 时包含
  DeepSeek 推理字段映射。`responses_to_anthropic_messages_v1` 可将 Responses 请求转换为
  Anthropic Messages，支持流式、工具、thinking 与 usage。
- **模型元数据以上游为准**：模型集合、上下文窗口、模态、最大输出和推理档位来自上游
  `catalog_url` 或 `/v1/models` 并本地缓存；静态 `models` 仅作兜底。对外 `GET /v1/models`
  同时返回 `context_window`、`max_output_tokens`、输入/输出模态、`supported_reasoning_levels`、
  `default_reasoning_level` 与 `native_protocols`。
- **用量与费用统计**：记录 Provider、模型、路由、客户端、用户标签、Request ID、思考档位、状态码、
  耗时、TTFT、协议结果、Token 构成与估算费用；默认把每条请求的输入、转换后上游请求和响应正文
  zlib 压缩保存在本地 SQLite，支持定期清理与条数上限。
- **本地看板与管理页**：用量 KPI、配额进度、趋势、模型占比、每日明细、上游异常时间线、
  最近调用、模型目录、Provider 状态与 API Key 自助申请、历史和撤销。
- **配额控制**：支持全局、Provider、模型维度的日/月限额，可按 Tokens、请求数或费用
  设置 `warn` 或 `block`。
- **180 天滚动保留**：SQLite WAL 存储并自动清理，日志轮转，无第三方依赖。

## 路由

| 路径 | 用途 |
| --- | --- |
| `POST /v1/responses` | 原生 Responses 透传，或显式 `responses_via_chat_v1` / `responses_to_anthropic_messages_v1` 转换 |
| `POST /v1/messages` | 转发 Anthropic Messages |
| `POST /v1/chat/completions` | 转发 OpenAI Chat Completions |
| `GET /v1/models` | 聚合后的 `<provider>/<model>` 列表 |
| `GET /v1/model_catalog.json` | 聚合后的 Codex 模型目录 |
| `POST /api/models/refresh` | 刷新运行中网关的模型目录与远程资费 |
| `GET /api/stats/*` | 汇总、趋势、模型、每日明细、最近调用、配额、存储 API |
| `GET /api/admin/overview` | 管理页使用的非敏感配置 |
| `POST /api/access/apply` | 白名单内自助申请 API Key |
| `POST /api/access/revoke` | 按记录 ID 撤销自助申请的 API Key |
| `GET /dashboard` | 内置用量与配额看板（同 `/`） |
| `GET /admin/providers` | Provider 协议、端点、覆盖规则与 Adapter |
| `GET /admin/models` | 统一模型目录与生效单价 |
| `GET /admin/system` | 监听、缓存、存储与配置路径 |
| `GET /admin/api-keys` | API Key 申请、Custom Endpoint 通用接入与历史管理（兼容 `/token`） |
| `GET /health` | 健康检查与已配置 Provider 列表 |

协议解析顺序：

```text
支持原生协议 -> 直接透传
否则存在显式启用的 Adapter -> 转换后转发
否则 -> 400 unsupported_protocol
```

新配置应显式声明 `protocols`；单个模型可用 `model_protocols` 覆盖。旧的
`responses_mode` 仅作兼容。

## 快速开始

```bash
git clone https://github.com/pr-g/llm-gateway.git
bash llm-gateway/install.sh
llm-gateway-service status
llm-gateway-service ui
```

`install.sh` 支持 macOS LaunchAgent 和 Linux systemd user service。它会将程序安装到
`~/.local/share/llm-gateway/`，缺少配置时从 `config.example.json` 创建
`~/.config/llm-gateway/config.json`，并将 `llm-gateway-service` 链接到 `~/.local/bin/`。

默认路径：

- 配置与可选密钥环境文件：`~/.config/llm-gateway/`（`config.json`、`env`）
- 程序、服务脚本、日志、统计库与模型缓存：`~/.local/share/llm-gateway/`、
  `~/.local/state/llm-gateway/`
- Codex 模型目录：`~/.codex/models.llm.json`

不启动服务，检查生效配置：

```bash
python3 gateway.py --config ~/.config/llm-gateway/config.json --check
```

### 界面语言

通过顶层 `language` 配置默认语言：

```json
{
  "language": "en"
}
```

支持 `en` / `en-US` 与 `zh` / `zh-CN`，默认值为 `en`；非法值会回退到 `en` 并输出警告。
看板与管理页右上角也提供 `中文 / EN` 切换。手动选择会写入浏览器本地存储，并在该浏览器中
覆盖配置的默认值。

## Provider 配置

在 `~/.config/llm-gateway/config.json` 的 `providers` 中添加上游；完整起点见
`config.example.json`。最小 DeepSeek 示例：

```json
{
  "language": "en",
  "default_provider": "deepseek",
  "providers": [
    {
      "id": "deepseek",
      "display_name": "DeepSeek",
      "type": "http",
      "prefix": "deepseek/",
      "strip_prefix": true,
      "api_key_env": "DEEPSEEK_API_KEY",
      "base_url": "https://api.deepseek.com",
      "protocols": {
        "chat_completions": {},
        "messages": {
          "endpoint": "https://api.deepseek.com/anthropic/v1/messages"
        }
      },
      "adapters": {
        "responses_via_chat_v1": {"profile": "deepseek"}
      },
      "models_url": "https://api.deepseek.com/models"
    }
  ]
}
```

字段说明：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | Provider 唯一标识，同时是模型路由命名空间 |
| `display_name` | 否 | 管理页和看板显示名 |
| `type` | 否 | 上游类型，目前仅支持 `http`（默认） |
| `prefix` / `strip_prefix` | 否 | 对外模型前缀；转发上游前是否去掉前缀 |
| `enabled` | 否 | 设为 `false` 可临时禁用，默认 `true` |
| `base_url` | 与 `endpoints` 二选一 | 上游 API 根地址，可包含 `/v1`；具体路由路径由网关追加或由 `endpoints` 覆盖 |
| `protocols` / `model_protocols` | 否 | 原生协议声明与单模型协议覆盖 |
| `adapters` | 否 | 显式兼容转换，例如 `responses_via_chat_v1` / `responses_to_anthropic_messages_v1` |
| `api_key_env` | 否 | 从环境变量或 `~/.config/llm-gateway/env` 读取密钥 |
| `models_url` | 否 | 兼容 OpenAI `GET /models` 的模型列表地址 |
| `catalog_url` | 否 | 富模型目录地址（Codex `model_catalog.json` 格式） |
| `endpoints` | 否 | 实际调用路由的 URL 覆盖（`responses` / `messages` / `chat_completions`）；仅默认推导路径不匹配时配置 |
| `models` | 否 | 静态模型列表，仅在模型发现全部失败时兜底 |
| `model_defaults` | 否 | 该 Provider 模型缺失元数据时的默认值（`context_window` / `max_context_window` / `max_output_tokens` / `reasoning_levels`（或 `supported_reasoning_levels`） / `default_reasoning_level`） |
| `model_metadata_adapter` | 否 | 模型元数据适配器：`auto`（默认）、`canonical`、`anthropic`、`gemini`、`openrouter`、`mistral`、`together`、`cohere`、`fireworks`、`xai` |
| `model_metadata_fields` | 否 | 自定义发现字段映射，按目标字段配置路径（`context_window` / `max_context_window` / `max_output_tokens` / `supported_reasoning_levels` / `default_reasoning_level`），支持 `effort.supported_levels` 这类点号路径 |
| `reasoning_profile` | 否 | 推理兼容 profile：内置 `generic` / `deepseek`、顶层 `reasoning_profiles` 中定义的名字，或内联对象 |
| `model_prefixes` / `model_prefix_aliases` | 否 | 额外暴露或重写的模型前缀 |

模型发现按以下顺序解析，命中有效结果后停止：

1. `catalog_url`：富模型目录，提供上下文窗口、模态、最大输出和推理档位等元数据。
2. `models_url`：OpenAI 风格的模型列表。
3. `endpoints.models`（兼容字段，已废弃）：等价的旧写法；加载配置时会输出 warning，
   新配置请使用 `models_url`。
4. 由 `base_url` 推导的 `/v1/models`。

以上来源都失败或为空时，才使用静态 `models` 兜底。顶层可选项包括
`model_aliases`、`excluded_models`、`model_cache_path`、
`catalog_refresh_interval_sec`（默认 300 秒）和 `hide_legacy_model_names`。

模型元数据按以下优先级解析：上游发现字段 -> 静态 `models` -> Provider 的
`model_defaults` -> 网关默认值。`model_defaults` 只补全模型发现结果或静态 `models` 中
缺失的字段，上游明确返回的值始终优先，且只作用于当前 Provider，不影响其他 Provider：

```json
{
  "id": "custom-provider",
  "model_defaults": {
    "context_window": 1000000,
    "reasoning_levels": ["low", "high", "max"],
    "default_reasoning_level": "high"
  }
}
```

`reasoning_profile` 只负责把客户端请求里的档位映射成上游协议格式，并不会对外声明可用档位。
VS Code Custom Endpoint 只有在 `chatLanguageModels.json` 中显式写入 `thinking` 与
`supportsReasoningEffort`（协议不同时还要写 `reasoningEffortFormat`）才会显示思考级别选择器。
管理页示例会从模型目录读取档位并写入默认模型的这些字段；目录档位来自上游元数据、目录默认值和
Provider 的 `model_defaults`。对于 DeepSeek、Hermes 或其他 OpenAI 兼容模型，如档位缺失或
不准确，请配置 `model_defaults.reasoning_levels` / `default_reasoning_level`，执行
`llm-gateway-service sync-models` 后重新复制示例或读取 `/v1/models`。

各家不同的 Token 上限字段由按 Provider 隔离的元数据适配器归一化为
`context_window` / `max_context_window` 与 `max_output_tokens`。每个适配器只读取对应厂商
自己的字段（例如 Anthropic 的 `max_input_tokens` / `max_tokens`、Gemini 的
`inputTokenLimit` / `outputTokenLimit`、Mistral 的 `max_context_length`，以及 OpenRouter 的
`context_length` / `top_provider.*`）。默认 `auto` 会先用 provider `id` 匹配适配器名，未匹配
时再按内置顺序尝试；也可以显式设置 `model_metadata_adapter` 固定使用某一个。标准字段
始终优先。自定义或内部上游如果字段名与内置适配器都不匹配，可用 `model_metadata_fields`
（或 `model_metadata: {"adapter": ..., "fields": {...}}`）声明字段路径：

```json
{
  "id": "custom-provider",
  "model_metadata_fields": {
    "context_window": ["contextWindow", "context_length"],
    "max_output_tokens": ["maxOutputTokens"],
    "supported_reasoning_levels": ["effort.supported_levels"],
    "default_reasoning_level": ["effort.default_level"]
  }
}
```

推理深度兼容三种请求写法：Responses 的 `reasoning.effort`、Chat Completions 的
`reasoning_effort`，以及 Anthropic Messages 的 `output_config.effort`。同协议透传会保留
原始字段，因此 `output_config: {"effort": "max"}` 会原样发给 Anthropic 兼容上游；
`responses_via_chat_v1` 会把识别到的档位转换为 Chat 的 `reasoning_effort`，保留 `max`，
`responses_to_anthropic_messages_v1` 会把档位转换为 Anthropic Messages 的 `output_config.effort`；
两者均按 Provider 的 `profile` 独立映射（`profile: "deepseek"` 仍使用自己的档位映射）。
Profile 本身可配置：内置 `generic` 与 `deepseek` 预设可直接按名称引用，也可在顶层
`reasoning_profiles` 定义可复用 Profile，或在 Provider 的 `reasoning_profile` / 适配器
`profile` 中写内联对象。可用字段：`base`、`effort_map`、`preserve_unknown_effort`、
`reasoning_content`、`default_effort`；未开启 `preserve_unknown_effort` 时未知档位会被丢弃：

```json
{
  "reasoning_profiles": {
    "internal": {
      "base": "generic",
      "effort_map": {"low": "low", "high": "high", "max": "high"},
      "preserve_unknown_effort": true
    }
  },
  "providers": [
    {
      "id": "custom-provider",
      "reasoning_profile": "internal"
    }
  ]
}
```

模型发现结果按 Provider 缓存在 `model_cache_path`，刷新支持 `ETag` 与 `Last-Modified`，
刷新失败时保留上次成功快照；同步模型时也会按需更新 `pricing-cache.json` 资费缓存。运行
`llm-gateway-service sync-models` 或管理页的“立即更新模型信息”可立即刷新模型目录、
元数据与资费；Codex 看到新模型前通常还需重启 app-server 或重开客户端。

## 费用、配额与存储

### 费用估算

计价配置位于 `stats.pricing`：

- `models`：每百万 Token 单价，可按 `<provider>/<model>`、裸模型名或通配符配置，支持
  `tiers` 与 `currency`。
- `adapters`：Provider 级计费策略；示例中 DeepSeek 使用 `deepseek_weekday_peak`。
- 查找优先级依次为 `models.dev` Provider 资费、LiteLLM 单模型资费、本地
  Provider/模型、Provider 通配、裸模型名与全局兜底。将 Provider 列入
  `remote.prefer_local` 后，该 Provider 的本地单价优先于远程资费（本地未配置的模型
  仍会回退到远程），例如官方按人民币定价的 DeepSeek。

主流 Provider 默认自动同步远程资费，优先使用 `models.dev`，仅在其缺少某个模型时回退到
LiteLLM；保留原始币种，不做汇率换算。远程规则（峰谷、阶梯、倍率）直接作用于对应模型，
优先于本地手写单价与 Adapter。可通过 `stats.pricing.remote` 调整：

```json
{
  "stats": {
    "pricing": {
      "remote": {
        "enabled": true,
        "litellm_fallback": true,
        "litellm_max_models": 8,
        "prefer_local": ["deepseek"],
        "cache_path": "~/.local/state/llm-gateway/pricing-cache.json",
        "providers": {"custom-deepseek": "deepseek"}
      }
    }
  }
}
```

- `models.dev` 先拉取 `index.json`，仅在 Provider `hash` 变化时按需拉取其分片，并支持
  `ETag` / `Last-Modified` 条件请求，失败时沿用上次成功缓存与本地配置。
- `prefer_local` 可填 Provider ID 列表（或 `true` 表示全部 Provider）。命中的 Provider
  优先使用 `stats.pricing.models` 中的本地单价与 Adapter，避免官方人民币价目被美元
  远程资费按汇率换算后产生偏差。
- LiteLLM 自动刷新按 Provider 限制每轮最多查询 `litellm_max_models` 个缺失模型；手工
  刷新不设上限。404 结果缓存 24 小时，网络或服务错误缓存 30 分钟。
- `providers` 可将自定义 Provider ID 显式映射到 `models.dev` Provider ID；内置映射覆盖
  DeepSeek、OpenAI、Anthropic、Google/Vertex、xAI、Moonshot/Kimi、智谱/Z.AI、MiniMax、
  阿里/Qwen、OpenRouter、Groq、Mistral、Cohere、Cerebras、DeepInfra、Perplexity、
  火山、SiliconFlow、Together、Fireworks、Azure 与 Bedrock。
- 也可用环境变量 `LLM_GATEWAY_PRICING_REMOTE=0` 或
  `LLM_GATEWAY_PRICING_LITELLM=0` 分别关闭远程资费或 LiteLLM 兜底。
- 定时同步、`llm-gateway-service sync-models` 与 `POST /api/models/refresh` 会原子替换
  运行时计价表，新请求立即使用最新资费；已记录的历史费用不会自动重算。

需要按当前单价重算保留期内历史费用时执行 `llm-gateway-service reprice-stats`；与
DeepSeek 官方账单核对时请使用 `provider=deepseek` 筛选。

### 配额

在 `stats.quota.rules` 中配置日/月限额：

```json
{
  "stats": {
    "quota": {
      "warn_ratio": 0.8,
      "rules": [
        {
          "id": "global-monthly-tokens",
          "scope": "global",
          "target": "*",
          "action": "warn",
          "monthly": {"tokens": 4000000000}
        }
      ]
    }
  }
}
```

作用域支持 `global`、`provider`、`model`；指标支持 `tokens`、`requests`、`cost`。
`action: "warn"` 仅告警并返回配额响应头；`action: "block"` 超限时直接返回 HTTP 429，
不转发上游。配额状态可在看板查看，也可通过 `GET /api/stats/quotas` 获取。

### 存储与日志

- 统计库位于 `~/.local/state/llm-gateway/usage.db`（SQLite WAL），默认保留 180 天。
- 请求元数据与正文分表存储：元数据在 `usage_events`，正文在 `request_records`，通过
  `event_id` 关联。正文包括客户端请求、转换后发往上游的请求、上游原始响应（经适配器或
  归一化转换时记录；原生透传时与响应正文一致）以及返回客户端的响应（流式响应保存 SSE），
  写入前按单条 `max_bytes` 截断并用 zlib 压缩；不保存明文 API Key 或上游密钥。
- `stats.records` 控制正文记录与清理策略：

```json
{
  "stats": {
    "records": {
      "enabled": true,
      "retention_days": 30,
      "max_bytes": 2097152,
      "max_rows": 2000,
      "max_total_bytes": 5368709120
    }
  }
}
```

`enabled: false` 时只保留元数据与 Token/费用；`max_bytes` 是单条正文上限（`0` 表示不截断），
`max_rows` 是正文表总条数上限（`0` 表示不限），`max_total_bytes` 是正文压缩后总容量上限
（默认 5GB，`0` 表示不限）。超过保留期或任一上限的正文会在启动、定时清理和
`llm-gateway-service prune-stats` 时删除，写入导致总容量超限时也会立即按最旧记录开始淘汰；
元数据仍按 `stats.retention_days` 保留。
- 日志由进程内轮转（默认 `10 MB` × `5`），查询串中的 `token` 会自动脱敏。
- `GET /api/stats/storage` 与看板页脚显示元数据/正文行数、保留窗口和磁盘占用；
  `GET /api/stats/request?id=<event_id>` 或 `?request_id=<request_id>` 返回单条事件与解码后的正文。
- 正文可能包含 Prompt 与回复原文。看板与统计接口沿用现有 GET 访问策略（监听地址与
  `access.allowed_ips`）；把看板开放给多人网络时，请限制可访问来源或关闭 `stats.records`。

## 看板与管理页

打开 `http://127.0.0.1:8787/dashboard`，或执行 `llm-gateway-service ui`。看板包含 KPI
环比、月度配额概览、月末预测、Tokens/费用趋势、耗时/TTFT/成功率/缓存命中趋势、每日明细、
模型占比、上游异常和分页最近调用；统计区每 60 秒自动刷新，最近调用只在展开、翻页、筛选或手动刷新时
更新，并支持浅色/深色主题。最近调用展开后至少显示 10 条，会显示思考档位；总 Token
达到 20 万 / 40 万 / 60 万时分别以偏高（黄）/ 高（橙）/ 严重（红）标记，
点击任意一行可查看该次请求的元数据，正文默认展示“客户端请求 + 返回客户端响应”，并可切换到
“上游转换”查看转换后的上游请求和上游原始响应（JSON 自动格式化、支持复制，并提示截断或
已清理状态）。

“上游异常”表按 Provider 与模型汇总发往上游的请求，并用状态时间线展示正常、降级、异常与
无统计时段，同时给出可用率和异常数；本地配额拒绝、参数错误与客户端断开不计入异常。时间线
粒度随所选日期范围自动调整，可按异常数或异常率排序。

管理页：

- `/admin/providers`：Provider 协议、端点、模型覆盖与 Adapter。
- `/admin/models`：统一目录、模型能力、生效单价与手动刷新。
- `/admin/system`：监听、配置、缓存与统计存储。
- `/admin/api-keys`（兼容 `/token`）：申请 API Key，查看 Codex、Claude Code、cURL 和
  VS Code Custom Endpoint 接入信息，并管理历史记录、查看记录 ID 或撤销旧 Key。

统计 API：

| 路径 | 主要参数 |
| --- | --- |
| `GET /api/stats/summary` | `range` 或 `from`/`to`；`provider`、`model`、`token_label` |
| `GET /api/stats/timeseries` | `granularity`、`metric`、`group_by`、筛选条件 |
| `GET /api/stats/upstream-errors` | `range` 或 `from`/`to`；筛选条件；看板用 `granularity=auto` 按实际日期范围选择接近 180 格的时间粒度，省略时按天统计 |
| `GET /api/stats/models` | `range` 或 `from`/`to`；筛选条件 |
| `GET /api/stats/daily` | `range` 或 `from`/`to`；筛选条件 |
| `GET /api/stats/recent` | `limit`、`offset`、日期、`result`、`request_id` |
| `GET /api/stats/request` | `id`（事件 ID）或 `request_id`；返回元数据与正文详情 |
| `GET /api/stats/quotas` | 配额规则、当前用量、告警与预测 |
| `GET /api/stats/storage` | 行数、保留窗口与磁盘占用 |

## 局域网访问与 API Key

网关默认只监听 `127.0.0.1`。需要其他电脑访问时，将 `listen.host` 改为 `0.0.0.0`，并配置
`access.allowed_ips` 与 `access.user_tokens`；示例见 `config.example.json`。

- `access.allowed_ips` 为 CIDR 白名单，回环地址始终允许。
- 看板、`/admin/*`、`/api/*`（统计、模型管理、API Key 管理等）、健康检查和模型列表
  对白名单内客户端开放，不需要 API Key。
- 配置 `access.user_tokens` 后，模型调用（`/v1/*`）需 API Key，本机回环也不例外。
- `access.apply_enabled: false` 只关闭新 API Key 申请。
- 支持 `Authorization: Bearer <token>`、`x-api-key: <token>`、`?token=<token>` 或
  Cookie。动态 Key 以 SHA-256 哈希存储在
  `~/.local/state/llm-gateway/access-tokens.json`（权限 `0600`），同时保存标签、签发/撤销
  时间和不可逆短 ID；不保存明文。撤销立即生效，记录继续保留在历史中；统计库只记录标签。

## 客户端接入

Codex（`~/.codex/config.toml`）：

```toml
model = "deepseek/deepseek-v4.1-flash"
model_reasoning_effort = "max"
model_provider = "llm"
model_catalog_json = ""

[model_providers.llm]
name = "LLM Gateway"
base_url = "http://127.0.0.1:8787/v1"
model_catalog_url = "http://127.0.0.1:8787/v1/model_catalog.json"
env_key = "LLM_GATEWAY_API_KEY"
wire_api = "responses"
stream_max_retries = 100
```

本机 Token 写入 `~/.codex/.env` 的 `LLM_GATEWAY_API_KEY=<token>`，不要写入
`config.toml`；远程机器将地址改为 `http://<gateway-ip>:8787`，并使用
`/admin/api-keys` 申请的 API Key。

Claude Code：

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
export ANTHROPIC_AUTH_TOKEN="<local token>"
export ANTHROPIC_MODEL="deepseek/deepseek-v4.1-flash"
export CLAUDE_CODE_MAX_CONTEXT_TOKENS="1000000"
export CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT="1"
```

VS Code（Custom Endpoint）：

1. 在 `/admin/api-keys` 为对方单独签发 Key；不要把同一个 Key 发给多人。
2. 在 VS Code 命令面板执行 `Chat: Manage Language Models`，选择 `Add Models` →
   `Custom Endpoint`，填入刚签发的 Key，API 类型优先选 `Responses`。
3. 将模型 `url` 填为完整接口路径；页面会按当前服务地址为默认模型生成可复制示例，
   支持 Responses 时优先使用 Responses，否则回退到 Messages / Chat Completions，
   并按需写入 `thinking`、`supportsReasoningEffort`、`reasoningEffortFormat` 与
   `statefulResponses: false`；其他模型按同样格式补充即可。
   若从本机打开页面，先在“对外访问地址”填入对方可访问的网关地址。

如果模型目录里的思考档位缺失或与实际模型不符，请在对应 Provider 配置
`model_defaults.reasoning_levels` / `default_reasoning_level` 后执行
`llm-gateway-service sync-models`，再复制示例或读取 `/v1/models`。

通用接入信息：

| 项目 | 值 |
| --- | --- |
| Base URL | `http://<gateway-ip>:8787/v1` |
| Responses | `http://<gateway-ip>:8787/v1/responses` |
| Chat Completions | `http://<gateway-ip>:8787/v1/chat/completions` |
| Anthropic Messages | `http://<gateway-ip>:8787/v1/messages` |
| 认证 | `Authorization: Bearer <api-key>` 或 `x-api-key: <api-key>` |

Custom Endpoint 的模型 `url` 必须包含 `/v1/responses` 等完整路径，不能只填 Base URL。
不要把明文 Key 写入可能提交的 `chatLanguageModels.json`。

协议选择建议：VS Code Custom Endpoint / Codex 在模型支持时优先 `Responses`（也可用于
仅配置了兼容 Adapter 的模型，思考级别、工具调用与流式最完整）；Claude Code 使用
Anthropic Messages；其他 OpenAI 兼容客户端或仅支持 Chat 的模型使用 Chat Completions。
管理页会对推荐项打标并给出相同提示；生成示例时会为默认模型自动选择匹配的协议和完整 URL。

## 运维命令

```bash
llm-gateway-service status         # 健康检查
llm-gateway-service logs           # 实时日志
llm-gateway-service restart        # 重启服务
llm-gateway-service deploy         # 同步仓库最新代码并重启
llm-gateway-service sync-models    # 刷新模型目录与资费
llm-gateway-service prune-stats    # 清理超过保留期的统计
llm-gateway-service reprice-stats  # 按当前单价重算历史费用
llm-gateway-service ui             # 打开看板
```

## 开发

测试仅依赖 Python 3.12 标准库：

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

GitHub Actions 在 Pull Request 和推送到 `main` 时运行同一套测试；推送 `v*` 标签会创建
GitHub Release，附带 `llm-gateway-<version>.tar.gz` 与 `.sha256` 校验文件。

## 安全

- 除非需要局域网访问，否则保持默认回环监听；对外暴露时同时配置 `allowed_ips` 和强
  `user_tokens`。
- 上游密钥放在环境变量或 `~/.config/llm-gateway/env`（`chmod 600`），不要提交到仓库。
- 不要把网关 API Key 写入可能被提交的客户端配置文件。
- 统计与日志不包含明文 Key 或密钥；访问日志会脱敏含 `token` 的查询串。
- 启用 `stats.records` 时，请求/响应正文会 zlib 压缩保存在本机 `usage.db`（权限 `0600`），
  默认保留 30 天、最多 2000 条且总容量上限 5GB；不需要正文时可将
  `stats.records.enabled` 设为 `false`。
- 看板响应带 `Referrer-Policy: no-referrer`。
