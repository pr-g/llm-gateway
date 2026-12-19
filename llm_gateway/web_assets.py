"""HTML page rendering and safe static asset resolution."""

from __future__ import annotations

import re
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"
PAGES_DIR = WEB_DIR / "pages"
STATIC_DIR = WEB_DIR / "static"
VENDOR_DIR = ROOT_DIR / "vendor"

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def page_path(name: str) -> Path:
    return PAGES_DIR / Path(name).name


def render_page(path: Path, language: str = "en") -> bytes | None:
    if not path.is_file():
        return None
    html = path.read_bytes().decode("utf-8")
    ui_language = "zh" if language == "zh" else "en"
    html_lang = "zh-CN" if ui_language == "zh" else "en"
    html = re.sub(
        r'<html\s+lang="[^"]*">',
        f'<html lang="{html_lang}">',
        html,
        count=1,
    )
    html = re.sub(
        r'<meta\s+name="llm-gateway-language"\s+content="[^"]*"\s*/?>',
        f'<meta name="llm-gateway-language" content="{ui_language}" />',
        html,
        count=1,
    )
    return html.encode("utf-8")


def _resolve_asset(root: Path, relative_path: str) -> tuple[Path, str] | None:
    if not relative_path:
        return None
    resolved_root = root.resolve()
    candidate = (resolved_root / relative_path).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate, _CONTENT_TYPES.get(
        candidate.suffix.lower(), "application/octet-stream"
    )


def resolve_static_asset(route: str) -> tuple[Path, str] | None:
    prefix = "/static/"
    if not route.startswith(prefix):
        return None
    return _resolve_asset(STATIC_DIR, route[len(prefix) :])


def resolve_vendor_asset(route: str) -> tuple[Path, str] | None:
    prefix = "/vendor/"
    if not route.startswith(prefix):
        return None
    return _resolve_asset(VENDOR_DIR, route[len(prefix) :])
