from __future__ import annotations

import logging
from pathlib import Path


LOG = logging.getLogger("llm-gateway")
STATE_DIR = Path.home() / ".local" / "state" / "llm-gateway"
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 5
MAX_DYNAMIC_ACCESS_TOKENS = 200
MAX_DYNAMIC_ACCESS_TOKEN_RECORDS = 1000


CATALOG_DEFAULTS: dict[str, object] = {
    "prefer_websockets": False,
    "support_verbosity": False,
    "default_verbosity": "low",
    "apply_patch_tool_type": "freeform",
    "web_search_tool_type": "text",
    "input_modalities": ["text", "image"],
    "supports_image_detail_original": False,
    "truncation_policy": {"mode": "tokens", "limit": 10000},
    "supports_parallel_tool_calls": False,
    "tool_mode": None,
    "multi_agent_version": "v2",
    "use_responses_lite": False,
    "include_skills_usage_instructions": False,
    "auto_review_model_override": None,
    "context_window": 272000,
    "max_context_window": 272000,
    "effective_context_window_percent": 95,
    "auto_compact_token_limit": None,
    "comp_hash": "3000",
    "reasoning_summary_format": "experimental",
    "default_reasoning_summary": "auto",
    "default_reasoning_level": "high",
    "supported_reasoning_levels": [
        {
            "effort": "low",
            "description": "Fast responses with lighter reasoning",
        },
        {
            "effort": "medium",
            "description": "Balances speed and reasoning depth for everyday tasks",
        },
        {
            "effort": "high",
            "description": "Greater reasoning depth for complex problems",
        },
        {
            "effort": "xhigh",
            "description": "Extra high reasoning depth for complex problems",
        },
    ],
    "shell_type": "shell_command",
    "visibility": "list",
    "minimal_client_version": "0.144.0",
    "supported_in_api": True,
    "availability_nux": None,
    "upgrade": None,
    "experimental_supported_tools": [],
    "supports_search_tool": False,
    "default_service_tier": None,
    "supports_reasoning_summaries": True,
}

REASONING_LEVEL_DESCRIPTIONS: dict[str, str] = {
    "none": "Disables reasoning for faster responses",
    "minimal": "Minimal reasoning for faster responses",
    "low": "Fast responses with lighter reasoning",
    "medium": "Balances speed and reasoning depth for everyday tasks",
    "high": "Greater reasoning depth for complex problems",
    "xhigh": "Extra high reasoning depth for complex problems",
    "max": "Maximum reasoning depth for the hardest problems",
    "ultra": "Ultra reasoning depth for the hardest problems",
}

MODEL_METADATA_FIELDS: tuple[str, ...] = (
    "description",
    "visibility",
    "prefer_websockets",
    "support_verbosity",
    "default_verbosity",
    "apply_patch_tool_type",
    "web_search_tool_type",
    "output_modalities",
    "supports_image_detail_original",
    "truncation_policy",
    "supports_parallel_tool_calls",
    "tool_mode",
    "multi_agent_version",
    "multi_agent_reasoning_effort",
    "use_responses_lite",
    "include_skills_usage_instructions",
    "include_apps_usage_instructions",
    "include_plugin_usage_instructions",
    "auto_review_model_override",
    "context_window",
    "max_context_window",
    "max_output_tokens",
    "effective_context_window_percent",
    "auto_compact_token_limit",
    "comp_hash",
    "reasoning_summary_format",
    "default_reasoning_summary",
    "supports_reasoning_summaries",
    "supports_reasoning_effort_updates",
    "shell_type",
    "supported_in_api",
    "supports_search_tool",
    "default_service_tier",
    "experimental_supported_tools",
)
