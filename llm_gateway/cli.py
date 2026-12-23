from __future__ import annotations

import argparse
import json
import logging
import sys
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from .catalog import CatalogSyncer
from .config import Config
from .constants import LOG
from .runtime import configure_file_logging
from .server import GatewayHandler
from .stats import StatsStore


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unified local LLM gateway")
    parser.add_argument(
        "--config",
        default="~/.config/llm-gateway/config.json",
        help="path to config.json",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate config and exit",
    )
    parser.add_argument(
        "--sync-models",
        action="store_true",
        help="sync Codex model catalog from providers and exit",
    )
    parser.add_argument(
        "--prune-stats",
        action="store_true",
        help="prune expired usage stats and exit",
    )
    parser.add_argument(
        "--reprice-stats",
        action="store_true",
        help="recalculate historical usage costs with current pricing and exit",
    )
    return parser.parse_args()


def refresh_running_gateway(config: Config) -> dict[str, object] | None:
    host = config.listen_host.strip()
    if host in ("", "0.0.0.0"):
        host = "127.0.0.1"
    elif host == "::":
        host = "[::1]"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"
    url = f"http://{host}:{config.listen_port}/api/models/refresh"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    token = config.local_access_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("models"), list):
        return payload
    return None


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    config = Config(Path(args.config))
    if args.check:
        print(
            json.dumps(
                {
                    "config": str(config.path),
                    "listen": f"{config.listen_host}:{config.listen_port}",
                    "language": config.ui_language,
                    "default_model": config.default_model,
                    "default_provider": config.default_provider,
                    "providers": [
                        {
                            "id": p.id,
                            "type": p.kind,
                            "prefix": p.prefix,
                        }
                        for p in config.providers
                    ],
                    "stats": {
                        "enabled": config.stats_enabled,
                        "db_path": config.stats_db_path,
                        "retention_days": config.stats_retention_days,
                        "records": {
                            "enabled": config.stats_record_content,
                            "retention_days": config.stats_content_retention_days,
                            "max_bytes": config.stats_content_max_bytes,
                            "max_rows": config.stats_content_max_rows,
                        },
                    },
                    "logging": {
                        "file": config.log_path,
                        "max_bytes": config.log_max_bytes,
                        "backup_count": config.log_backup_count,
                    },
                    "quota_rules": len(config.quota_rules),
                    "access": {
                        "allowed_ips": config.access_allowed_ips,
                        "token_configured": config.has_access_tokens(),
                        "token_labels": sorted(
                            set(config.access_tokens.values())
                            | set(config.access_dynamic_tokens.values())
                        ),
                        "apply_enabled": config.access_apply_enabled,
                    },
                },
                ensure_ascii=False,
            )
        )
        return 0

    if not (
        args.prune_stats
        or args.reprice_stats
        or args.sync_models
    ):
        try:
            configure_file_logging(
                Path(config.log_path),
                config.log_max_bytes,
                config.log_backup_count,
            )
        except Exception:
            LOG.warning(
                "failed to open log file %s; keeping stderr",
                config.log_path,
                exc_info=True,
            )

    stats = StatsStore(
        db_path=Path(config.stats_db_path),
        retention_days=config.stats_retention_days,
        pricing=config.pricing,
        quota_rules=config.quota_rules,
        enabled=config.stats_enabled,
        record_content=config.stats_record_content,
        content_retention_days=config.stats_content_retention_days,
        content_max_bytes=config.stats_content_max_bytes,
        content_max_rows=config.stats_content_max_rows,
        content_max_total_bytes=config.stats_content_max_total_bytes,
    )
    if args.prune_stats:
        deleted = stats.prune_now()
        stats.close()
        print(json.dumps({"pruned": deleted}, ensure_ascii=False))
        return 0
    if args.reprice_stats:
        updated = stats.reprice_all()
        stats.close()
        print(json.dumps({"repriced": updated}, ensure_ascii=False))
        return 0

    syncer = CatalogSyncer(config, stats=stats)
    if args.sync_models:
        refreshed = refresh_running_gateway(config)
        if refreshed is not None:
            print(json.dumps(refreshed, ensure_ascii=False))
            stats.close()
            return 0
        catalog = syncer.sync(force=True, manual=True)
        slugs = [
            str(item.get("slug"))
            for item in (catalog.get("models") or [])
            if isinstance(item, dict)
            and item.get("slug")
            and str(item.get("visibility") or "list") != "hide"
        ]
        print(
            json.dumps(
                {
                    "codex_catalog_path": config.codex_catalog_path,
                    "count": len(slugs),
                    "models": slugs,
                },
                ensure_ascii=False,
            )
        )
        stats.close()
        return 0

    try:
        syncer.sync(force=False)
    except Exception:
        LOG.warning("initial model catalog sync failed", exc_info=True)
    syncer.start_background_loop()

    GatewayHandler.config = config
    GatewayHandler.syncer = syncer
    GatewayHandler.stats = stats
    server = ThreadingHTTPServer(
        (config.listen_host, config.listen_port), GatewayHandler
    )
    LOG.info(
        "listening on http://%s:%s (providers=%s, stats=%s)",
        config.listen_host,
        config.listen_port,
        ",".join(p.id for p in config.providers),
        config.stats_enabled,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        stats.close()
    return 0
