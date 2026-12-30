# LLM Gateway

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/pr-g/llm-gateway/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pr-g/llm-gateway/actions/workflows/ci.yml)

LLM Gateway is a local unified LLM endpoint for Codex, Claude Code, and other OpenAI
Responses, Anthropic Messages, or Chat Completions clients. It listens on
`http://127.0.0.1:8787` by default and provides provider routing, protocol conversion,
model discovery, token/cost accounting, quotas, access control, and a local dashboard.
It uses only the Python 3 standard library.

![LLM Gateway dashboard with demo data](docs/dashboard.png)

*Full-page dashboard (demo data). Use the top-right `中文 / EN` switch to change the UI
language.*

## Architecture

```text
Codex / Claude Code / other clients
                │
                ▼
llm-gateway (127.0.0.1:8787)
  ├─ <provider>/<model> routing and protocol conversion
  ├─ model discovery, metadata cache, and Codex catalog
  ├─ usage/cost accounting, quotas, stats API, dashboard
  ├─ access control and API key management
  └─ configured providers ──▶ official APIs or local adapters
```

Clients connect only to this gateway. Providers and models are attached through
`~/.config/llm-gateway/config.json`, not hardcoded in the gateway. Model identifiers are
canonical `<provider>/<model>` names such as `deepseek/deepseek-v4.1-flash`.

### Project Structure

```text
gateway.py                  executable entry point
llm_gateway/
  api/                      health, models, admin, and stats payload builders
  catalog.py                upstream model discovery, cache, and Codex catalog
  cli.py                    CLI arguments, startup, and model sync
  config.py                 config loading, access tokens, and dynamic API keys
  pricing.py                cost estimation
  protocols/                tool bindings, Chat conversion, and SSE streaming
  providers.py              provider definitions and parsing
  proxy.py                  upstream forwarding and usage recording
  routing.py                model matching, namespacing, and protocol decisions
  runtime.py                logging and access controls
  server.py                 HTTP lifecycle, authentication, and dispatch
  stats/                    metrics, quotas, SQLite store, and analytics queries
  web_assets.py             HTML rendering and static asset resolution
web/
  pages/                    dashboard and admin HTML shells
  static/                   shared theme/bootstrap plus page CSS, JS, and i18n
vendor/                     vendored browser libraries
tests/                      unit and integration tests
install.sh                  installer and redeploy script
llm-gateway-service         service control and operations
```

The `llm_gateway/` package is layered by responsibility: configuration and routing stay
independent of HTTP handling, protocol conversion lives under `protocols/`, and storage,
quota evaluation, and analytics live under `stats/`.

## Features

- **One egress endpoint**: configure one provider in each client; add or remove upstreams
  only in LLM Gateway.
- **Configurable providers**: route by prefix and configure endpoints, authentication,
  native protocols, model catalog sources, and compatibility adapters independently.
- **Multi-protocol routing**: `/v1/responses`, `/v1/messages`, and `/v1/chat/completions`
  are supported. Same-protocol requests pass through; cross-protocol conversion happens
  only when an adapter is explicitly enabled.
- **Responses compatibility adapter**: `responses_via_chat_v1` converts Responses requests
  to Chat Completions for Codex-compatible workflows, including streaming, tools, images,
  usage, and DeepSeek reasoning fields when `profile: "deepseek"` is set.
  `responses_to_anthropic_messages_v1` converts Responses requests to Anthropic Messages, including
  streaming, tools, thinking, and usage.
- **Upstream-driven model metadata**: model lists, context windows, modalities, maximum
  output, and reasoning levels come from upstream `catalog_url` or `/v1/models` and are
  cached locally. Static `models` is fallback only. `GET /v1/models` also exposes
  `context_window`, `max_output_tokens`, input/output modalities, `supported_reasoning_levels`,
  `default_reasoning_level`, and `native_protocols`.
- **Usage and cost accounting**: records provider, model, route, client, user label,
  request ID, reasoning effort, status, latency, TTFT, protocol outcome, token breakdown,
  and estimated cost. By default, each call's input, translated upstream request, and
  response body are zlib-compressed in local SQLite with retention and row caps.
- **Local dashboard and admin pages**: usage KPIs, quota progress, trends, model share,
  daily details, upstream error timelines, recent calls, model catalog, provider status,
  and API key self-service, history, and revocation.
- **Quotas**: daily/monthly limits by global, provider, or model scope using tokens,
  requests, or cost, with `warn` or `block` actions.
- **180-day retention**: SQLite WAL storage with automatic cleanup, rotating logs, and
  no third-party dependencies.

## Routing

| Route | Purpose |
| --- | --- |
| `POST /v1/responses` | Native Responses pass-through or explicit `responses_via_chat_v1` / `responses_to_anthropic_messages_v1` conversion |
| `POST /v1/messages` | Anthropic Messages forwarding |
| `POST /v1/chat/completions` | OpenAI Chat Completions forwarding |
| `GET /v1/models` | Aggregated canonical `<provider>/<model>` list |
| `GET /v1/model_catalog.json` | Aggregated Codex model catalog |
| `POST /api/models/refresh` | Refresh the running gateway's model catalog and remote pricing |
| `GET /api/stats/*` | Summary, trends, models, daily data, recent calls, quotas, storage |
| `GET /api/admin/overview` | Non-sensitive data for admin pages |
| `POST /api/access/apply` | Self-service API key issuance for allowlisted clients |
| `POST /api/access/revoke` | Revoke a self-service API key by record ID |
| `GET /dashboard` | Built-in usage and quota dashboard (same as `/`) |
| `GET /admin/providers` | Provider protocols, endpoints, overrides, and adapters |
| `GET /admin/models` | Unified model catalog and effective pricing |
| `GET /admin/system` | Listen settings, cache, storage, and config paths |
| `GET /admin/api-keys` | API key issuance, shared Custom Endpoint details, and history (alias: `/token`) |
| `GET /health` | Health check and configured provider list |

Protocol resolution order:

```text
native protocol supported -> pass through
else explicitly enabled adapter -> convert and forward
else -> 400 unsupported_protocol
```

Configured providers should declare `protocols` explicitly. Use `model_protocols` for
per-model overrides. Legacy `responses_mode` is accepted for compatibility.

## Quick Start

```bash
git clone https://github.com/pr-g/llm-gateway.git
bash llm-gateway/install.sh
llm-gateway-service status
llm-gateway-service ui
```

`install.sh` supports macOS LaunchAgent and Linux systemd user services. It copies the
application to `~/.local/share/llm-gateway/`, creates `~/.config/llm-gateway/config.json`
from `config.example.json` if missing, and links `llm-gateway-service` into `~/.local/bin/`.

Default paths:

- Config and optional secrets env: `~/.config/llm-gateway/` (`config.json`, `env`)
- Code, service wrapper, logs, stats DB, and model cache: `~/.local/share/llm-gateway/`
  and `~/.local/state/llm-gateway/`
- Codex catalog: `~/.codex/models.llm.json`

Check effective configuration without starting the service:

```bash
python3 gateway.py --config ~/.config/llm-gateway/config.json --check
```

### UI language

Set the default UI language with the top-level `language` field:

```json
{
  "language": "en"
}
```

Accepted values are `en` / `en-US` and `zh` / `zh-CN`; the default is `en`. Invalid values
fall back to `en` with a warning. The dashboard and admin pages also provide a top-right
`中文 / EN` switch. A manual switch is saved in browser local storage and overrides the
configured default for that browser.

## Provider Configuration

Add upstreams under `providers` in `~/.config/llm-gateway/config.json`. See
`config.example.json` for a complete starting point. Minimal DeepSeek provider example:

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

Provider fields:

| Field | Required | Description |
| --- | --- | --- |
| `id` | yes | Unique provider ID and model route namespace |
| `display_name` | no | Name shown in admin pages and dashboard |
| `type` | no | Upstream type; currently only `http` (default) |
| `prefix` / `strip_prefix` | no | Public model prefix; whether to strip it before forwarding upstream |
| `enabled` | no | Set to `false` to temporarily disable; defaults to `true` |
| `base_url` | required unless `endpoints` is set | Upstream API root, optionally including `/v1`; concrete route paths are derived or overridden via `endpoints` |
| `protocols` / `model_protocols` | no | Native protocol support and per-model protocol overrides |
| `adapters` | no | Explicit compatibility conversions such as `responses_via_chat_v1` / `responses_to_anthropic_messages_v1` |
| `api_key_env` | no | Reads the API key from an environment variable or an entry in `~/.config/llm-gateway/env` |
| `models_url` | no | OpenAI-compatible `GET /models` endpoint |
| `catalog_url` | no | Rich model catalog endpoint (Codex `model_catalog.json` format) |
| `endpoints` | no | Per-route URL overrides for actual calls (`responses` / `messages` / `chat_completions`); only needed when the derived URL does not match |
| `models` | no | Static model list used only when all discovery sources fail |
| `model_defaults` | no | Per-provider fallback metadata (`context_window`, `max_context_window`, `max_output_tokens`, `reasoning_levels` / `supported_reasoning_levels`, `default_reasoning_level`) for models that do not report the field |
| `model_metadata_adapter` | no | Model metadata adapter: `auto` (default), `canonical`, `anthropic`, `gemini`, `openrouter`, `mistral`, `together`, `cohere`, `fireworks`, `xai` |
| `model_metadata_fields` | no | Custom discovery field paths per metadata target (`context_window`, `max_context_window`, `max_output_tokens`, `supported_reasoning_levels`, `default_reasoning_level`); dotted paths such as `effort.supported_levels` are supported |
| `reasoning_profile` | no | Reasoning compatibility profile: built-in `generic` / `deepseek`, a name defined in top-level `reasoning_profiles`, or an inline object |
| `model_prefixes` / `model_prefix_aliases` | no | Additional exposed or rewritten model prefixes |

Model discovery is resolved in this order and stops at the first source that returns models:

1. `catalog_url`: rich catalog with context window, modalities, max output, reasoning levels, and other metadata.
2. `models_url`: OpenAI-style model list.
3. `endpoints.models` (legacy, deprecated): equivalent old form. Loading the config emits a warning; use `models_url` in new configs.
4. `/v1/models` derived from `base_url`.

Static `models` is used only when every discovery source fails or returns no models. Top-level
options include `model_aliases`, `excluded_models`, `model_cache_path`,
`catalog_refresh_interval_sec` (default 300 seconds), and `hide_legacy_model_names`.

Model metadata is resolved in this order: discovered upstream fields -> static `models` ->
provider `model_defaults` -> gateway defaults. `model_defaults` only fills fields that are
absent from the model's discovered or static metadata, so an upstream-reported value always
wins and other providers are unaffected:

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

`reasoning_profile` only maps requested effort levels into the upstream request shape; it
does not declare which levels a model supports. VS Code Custom Endpoint only shows the
Thinking Effort picker when `chatLanguageModels.json` explicitly declares `thinking` and
`supportsReasoningEffort` (plus `reasoningEffortFormat` for the chosen protocol). The admin
template reads levels from the model catalog and writes these fields for the default-model example. Catalog
levels come from upstream metadata, catalog defaults, and provider `model_defaults`; use
`model_defaults.reasoning_levels` / `default_reasoning_level` to override them for
DeepSeek, Hermes, or other OpenAI-compatible models, then run `sync-models` and regenerate
the example or query `/v1/models`.

Vendor-specific token-limit fields are normalized by per-provider metadata adapters into
`context_window` / `max_context_window` and `max_output_tokens`. Each adapter only reads its
own vendor's fields (for example `max_input_tokens` / `max_tokens` for Anthropic,
`inputTokenLimit` / `outputTokenLimit` for Gemini, `max_context_length` for Mistral, and
`context_length` / `top_provider.*` for OpenRouter). `auto` first matches the provider `id`
against adapter names and otherwise tries the built-in adapters in order; set
`model_metadata_adapter` explicitly to pin one. Canonical fields always take precedence.
For a custom or internal upstream whose fields match no built-in adapter, declare its paths
with `model_metadata_fields` (or `model_metadata: {"adapter": ..., "fields": {...}}`):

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

Reasoning effort is accepted from `reasoning.effort` (Responses), `reasoning_effort`
(Chat Completions), and `output_config.effort` (Anthropic Messages). Native protocol
passthrough leaves the original fields intact, so `output_config: {"effort": "max"}` is
forwarded as-is to Anthropic-compatible upstreams. `responses_via_chat_v1` translates the
detected effort to chat `reasoning_effort` and `responses_to_anthropic_messages_v1` translates it to
Anthropic Messages `output_config.effort`, preserves `max`, and applies provider-specific
profiles independently (`profile: "deepseek"` keeps its own effort mapping). Profiles are
configurable: built-in `generic` and `deepseek` presets can be referenced by name, reusable
profiles can be defined under top-level `reasoning_profiles`, and an inline object can be
set on the provider (`reasoning_profile`) or adapter (`profile`). Profile fields are `base`,
`effort_map`, `preserve_unknown_effort`, `reasoning_content`, and `default_effort`; unknown
effort values are dropped unless `preserve_unknown_effort` is true:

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

Model discovery is cached per provider at `model_cache_path`. Refresh supports `ETag` and
`Last-Modified`; failed refreshes keep the last successful snapshot, and model sync also
updates `pricing-cache.json` on demand. Run `llm-gateway-service sync-models` or the admin
page's immediate update action to refresh the catalog, metadata, and pricing; restart the
Codex app-server or reopen the client when new models need to appear.

## Cost, Quotas, and Storage

### Cost estimation

Pricing lives under `stats.pricing`:

- `models`: price per million tokens, keyed by `<provider>/<model>`, bare model name, or
  wildcard; supports `tiers` and `currency`.
- `adapters`: provider-specific billing logic. The example uses `deepseek_weekday_peak`
  for weekday peak pricing.
- Lookup prefers `models.dev` provider pricing, then LiteLLM per-model pricing, then local
  exact provider/model, provider wildcards, bare model names, and global fallbacks.
  Providers listed in `remote.prefer_local` use local prices first (models without a
  local entry still fall back to remote), which keeps official CNY price lists such as
  DeepSeek's from being converted from USD.

Mainstream providers sync remote pricing automatically, using `models.dev` first and
falling back to LiteLLM only when a model is missing there. Prices stay in their original
currency without conversion. Remote rules (peak/off-peak, tiers, multipliers) apply directly
to matching models and take precedence over local prices and adapters. Configure behavior
under `stats.pricing.remote`:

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

- `models.dev` fetches `index.json` first and requests a provider shard only when its
  `hash` changes, using `ETag` / `Last-Modified` conditionals. Failures retain the last
  successful cache and local configuration.
- `prefer_local` accepts a provider ID list (or `true` for every provider). Matching
  providers use local `stats.pricing.models` prices and adapters before remote pricing.
- Automatic LiteLLM fallback queries at most `litellm_max_models` missing models per
  provider per cycle; manual refresh has no cap. 404 responses are cached for 24 hours and
  network/service errors for 30 minutes.
- `providers` explicitly maps a custom provider ID to a `models.dev` provider ID. Built-in
  mappings cover DeepSeek, OpenAI, Anthropic, Google/Vertex, xAI, Moonshot/Kimi, Zhipu/Z.AI,
  MiniMax, Alibaba/Qwen, OpenRouter, Groq, Mistral, Cohere, Cerebras, DeepInfra, Perplexity,
  Volcengine, SiliconFlow, Together, Fireworks, Azure, and Bedrock.
- Set `LLM_GATEWAY_PRICING_REMOTE=0` or `LLM_GATEWAY_PRICING_LITELLM=0` to disable remote
  pricing or the LiteLLM fallback independently.
- Scheduled sync, `llm-gateway-service sync-models`, and `POST /api/models/refresh`
  atomically replace the live pricing table so new requests use updated prices immediately;
  previously recorded historical costs are not recalculated automatically.

Run `llm-gateway-service reprice-stats` when retained history should be recalculated with
current prices. Filter by `provider=deepseek` when reconciling against DeepSeek's official
bill.

### Quotas

Configure daily or monthly limits under `stats.quota.rules`:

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

Scopes are `global`, `provider`, and `model`; metrics are `tokens`, `requests`, and
`cost`. `action: "warn"` alerts and adds quota headers; `action: "block"` returns HTTP 429
without forwarding upstream. Quota state is shown in the dashboard and returned by
`GET /api/stats/quotas`.

### Storage and logs

- Usage is stored in `~/.local/state/llm-gateway/usage.db` (SQLite WAL), retained for 180
  days by default.
- Metadata and content use separate tables: metadata in `usage_events`, content in
  `request_records`, linked by `event_id`. Content includes the client request, translated
  upstream request, raw upstream response (recorded when adapted or normalized; identical
  to the client response for native passthrough), and response body sent to the client
  (raw SSE for streaming); each field is truncated at `max_bytes` and zlib-compressed
  before storage. Plaintext API keys and upstream secrets are never stored.
- `stats.records` controls content recording and cleanup:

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

With `enabled: false`, only metadata and token/cost data are kept. `max_bytes` caps each
payload field (`0` disables truncation), `max_rows` caps the content table (`0` means
unlimited), and `max_total_bytes` caps total compressed content size (default 5GB, `0`
means unlimited). Expired or excess content is removed at startup, immediately when a
write exceeds `max_total_bytes` (oldest first), during periodic maintenance, and by
`llm-gateway-service prune-stats`; metadata remains under `stats.retention_days`.
- Logs rotate in-process (`10 MB` × `5` by default). Query-string `token` values are
  redacted.
- `GET /api/stats/storage` and the dashboard footer show metadata/content rows, retention,
  and disk use. `GET /api/stats/request?id=<event_id>` (or `?request_id=<request_id>`)
  returns one event with decoded payloads.
- Stored content can contain prompts and responses. The dashboard and stats API follow the
  gateway's existing GET access policy (listen host and `access.allowed_ips`); bind to a
  trusted interface or disable `stats.records` when the dashboard is shared.

## Dashboard and Admin

Open `http://127.0.0.1:8787/dashboard` or run `llm-gateway-service ui`. The dashboard
includes KPI comparisons, monthly quota overview, month-end forecast, token/cost trends,
latency/TTFT/success/cache trends, daily details, model share, and paginated recent calls.
An "Upstream errors" table groups traffic by provider and model and shows a status timeline
for upstream failures with uptime and error counts; local quota rejections, invalid
requests, and client disconnects are excluded. Timeline granularity adapts to the selected
range, and rows can be sorted by error count or error rate.
Stats refresh every 60 seconds while recent calls update only on expand, pagination, filter,
or manual refresh, and the dashboard supports light/dark themes. The expanded recent-calls
table shows at least 10 rows. Recent calls show reasoning effort; click any row to open
request metadata. Total tokens of 200K / 400K / 600K or more are marked elevated (amber),
high (orange), and critical (red). Content defaults to the client request and
client response, with an "Upstream (translated)" tab for the translated upstream request
and raw upstream response (formatted JSON, copy button, and truncation/expiry notices).

Management pages:

- `/admin/providers`: provider protocols, endpoints, model overrides, and adapters.
- `/admin/models`: unified catalog, capabilities, effective prices, and manual refresh.
- `/admin/system`: listen settings, config, cache, and stats storage.
- `/admin/api-keys` (alias `/token`): request an API key, view Codex, Claude Code, cURL,
  and VS Code Custom Endpoint details, and manage or revoke historical records.

Stats API:

| Endpoint | Main parameters |
| --- | --- |
| `GET /api/stats/summary` | `range` or `from`/`to`; `provider`, `model`, `token_label` |
| `GET /api/stats/timeseries` | `granularity`, `metric`, `group_by`, filters |
| `GET /api/stats/upstream-errors` | `range` or `from`/`to`; filters; the dashboard uses `granularity=auto` to target 180 blocks over the effective date range. Defaults to daily if omitted. |
| `GET /api/stats/models` | `range` or `from`/`to`; filters |
| `GET /api/stats/daily` | `range` or `from`/`to`; filters |
| `GET /api/stats/recent` | `limit`, `offset`, date filters, `result`, `request_id` |
| `GET /api/stats/request` | `id` (event ID) or `request_id`; returns metadata and payload details |
| `GET /api/stats/quotas` | Quota rules, current usage, alerts, forecast |
| `GET /api/stats/storage` | Row count, retention, disk usage |

## LAN Access and API Keys

The gateway binds to `127.0.0.1` by default. For access from other computers, set
`listen.host` to `0.0.0.0` and configure `access.allowed_ips` and `access.user_tokens`.
An example is included in `config.example.json`.

- `access.allowed_ips` is a CIDR allowlist; loopback is always allowed.
- Dashboard, `/admin/*`, `/api/*` (stats, model management, API key management), health,
  and model lists are open to allowlisted clients without an API key.
- Model calls (`/v1/*`) require an API key when `access.user_tokens` is configured,
  including from loopback.
- Set `access.apply_enabled: false` to disable only new API key applications.
- Accepted credentials: `Authorization: Bearer <token>`, `x-api-key: <token>`,
  `?token=<token>`, or the gateway cookie. Dynamic keys are stored as SHA-256 hashes in
  `~/.local/state/llm-gateway/access-tokens.json` (mode `0600`), together with the label,
  issuance/revocation timestamps, and an irreversible short record ID. Plaintext keys are
  never stored. Revocation takes effect immediately while the record remains in history;
  stats store only the label.

## Client Integration

Codex (`~/.codex/config.toml`):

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

Put the local token in `~/.codex/.env` as `LLM_GATEWAY_API_KEY=<token>` rather than in
`config.toml`. For remote machines, use `http://<gateway-ip>:8787` and an API key from
`/admin/api-keys`.

Claude Code:

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
export ANTHROPIC_AUTH_TOKEN="<local token>"
export ANTHROPIC_MODEL="deepseek/deepseek-v4.1-flash"
export CLAUDE_CODE_MAX_CONTEXT_TOKENS="1000000"
export CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT="1"
```

VS Code (Custom Endpoint):

1. Issue a dedicated key at `/admin/api-keys`; do not share one key between multiple users.
2. Run `Chat: Manage Language Models` from the Command Palette, choose `Add Models` →
   `Custom Endpoint`, enter the newly issued key, and prefer the `Responses` API type.
3. Use the full API path as the model `url`. The page generates a copyable example for the
   default model, preferring Responses when supported and falling back to Messages or Chat
   Completions otherwise, with `thinking`, `supportsReasoningEffort`,
   `reasoningEffortFormat`, and `statefulResponses: false` written as needed. Add other
   models in the same format. If the page is opened locally, first set **Public gateway
   address** to an address the other user can reach.

If a model's catalog levels are missing or do not match what the model actually accepts,
set the provider's `model_defaults.reasoning_levels` / `default_reasoning_level`, run
`llm-gateway-service sync-models`, then regenerate the example or query `/v1/models`.

Shared connection details:

| Item | Value |
| --- | --- |
| Base URL | `http://<gateway-ip>:8787/v1` |
| Responses | `http://<gateway-ip>:8787/v1/responses` |
| Chat Completions | `http://<gateway-ip>:8787/v1/chat/completions` |
| Anthropic Messages | `http://<gateway-ip>:8787/v1/messages` |
| Authentication | `Authorization: Bearer <api-key>` or `x-api-key: <api-key>` |

The Custom Endpoint model `url` must include the complete path, such as
`/v1/responses`, not only the Base URL. Never write a plaintext key into a
`chatLanguageModels.json` file that may be committed.

Protocol guidance: prefer `Responses` for VS Code Custom Endpoint / Codex when the model
supports it (natively or through an enabled compatibility adapter) for the fullest
reasoning, tool, and streaming support; use Anthropic Messages for Claude Code; use Chat
Completions for other OpenAI-compatible clients or chat-only models. The admin page marks
the recommended option and shows the same guidance; the generated example automatically
uses the matching protocol and full URL for the default model.

## Operations

```bash
llm-gateway-service status         # health check
llm-gateway-service logs           # follow logs
llm-gateway-service restart        # restart service
llm-gateway-service deploy         # sync latest repo code and restart
llm-gateway-service sync-models    # refresh model catalog and pricing
llm-gateway-service prune-stats    # remove stats beyond retention
llm-gateway-service reprice-stats  # recalculate retained historical cost
llm-gateway-service ui             # open dashboard
```

## Development

Tests require only Python 3.12 and the standard library:

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

GitHub Actions runs the tests on pull requests and pushes to `main`. Pushing a `v*` tag
creates a GitHub Release with `llm-gateway-<version>.tar.gz` and a `.sha256` checksum.

## Security

- Keep the default loopback binding unless LAN access is needed; when exposing the
  service, configure both `allowed_ips` and strong `user_tokens`.
- Store upstream credentials in environment variables or `~/.config/llm-gateway/env`
  (`chmod 600`); never commit them.
- Do not put gateway API keys in client config files that may be committed.
- Stats and logs omit plaintext keys and secrets; token-bearing query strings are redacted
  in access logs.
- When `stats.records` is enabled, request/response bodies are zlib-compressed in the local
  `usage.db` (mode `0600`), retained for 30 days and capped at 2000 rows and 5GB total by
  default. Set `stats.records.enabled` to `false` if content storage is not wanted.
- Dashboard responses include `Referrer-Policy: no-referrer`.
