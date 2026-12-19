from __future__ import annotations

import ipaddress
import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .constants import LOG_FORMAT

_TOKEN_QUERY_RE = re.compile(r"(?i)([?&]token=)[^&\s\"']+")


def expand_path(value: str) -> str:
    return str(Path(value).expanduser()) if value else ""


def redact_sensitive_text(text: str) -> str:
    return _TOKEN_QUERY_RE.sub(r"\1***", text)


class _PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):  # type: ignore[no-untyped-def]
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


def configure_file_logging(
    path: Path, max_bytes: int, backup_count: int
) -> RotatingFileHandler:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = _PrivateRotatingFileHandler(
        path,
        maxBytes=max(1024 * 1024, int(max_bytes)),
        backupCount=max(1, int(backup_count)),
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers = [handler]
    return handler


def is_ip_allowed(client_ip: str, allowed_ips: list[str]) -> bool:
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    if not allowed_ips:
        return True
    for entry in allowed_ips:
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False
