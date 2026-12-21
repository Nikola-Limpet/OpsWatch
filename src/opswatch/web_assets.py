"""Serve only the built React application and explicitly supported static assets."""

from __future__ import annotations

import html
import re
import secrets
from pathlib import Path

from starlette.responses import FileResponse, HTMLResponse, Response

SPA_PATHS = (
    "/",
    "/projects",
    "/incidents",
    "/agents",
    "/reviews",
    "/queries",
    "/studio",
    "/reports",
    "/workflow",
)
FONT_NAMES = {"geist-sans.woff2", "geist-mono.woff2", "FONT-LICENSE.txt"}
WEB_NOTICES = "THIRD-PARTY-LICENSES.txt"
# Minimal serverless images may have no system MIME database.
WEB_MEDIA_TYPES = {
    ".css": "text/css",
    ".js": "text/javascript",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}
ASSET_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*\Z")


def content_policy(style_nonce: str | None = None) -> str:
    styles = f" 'nonce-{style_nonce}'" if style_nonce else ""
    return (
        f"default-src 'self'; script-src 'self'; style-src 'self'{styles}; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


CSP = content_policy()


def frontend_page(assets: Path, token: str) -> HTMLResponse:
    page = assets / "web" / "index.html"
    if not page.is_file():
        return HTMLResponse(
            "<html><head><title>OpsWatch</title></head><body><h1>Build the OpsWatch frontend</h1>"
            "<p>Run <code>npm ci --prefix frontend &amp;&amp; npm run build --prefix frontend</code>, "
            "then restart the dashboard.</p></body></html>",
            status_code=503,
        )
    # A style nonce belongs to one response, independent of the session's CSRF token.
    nonce = secrets.token_urlsafe(24)
    document = page.read_text().replace("__OPSWATCH_STYLE_NONCE__", nonce)
    return HTMLResponse(
        document.replace("__OPSWATCH_CSRF__", html.escape(token, quote=True)),
        headers={"Content-Security-Policy": content_policy(nonce), "Cache-Control": "no-store"},
    )


def frontend_asset(assets: Path, name: str) -> Response:
    suffix = Path(name).suffix
    if name in FONT_NAMES:
        path = assets / name
    elif name == WEB_NOTICES:
        path = assets / "web" / "assets" / name
    elif ASSET_PATH.fullmatch(name) and suffix in WEB_MEDIA_TYPES:
        directory = (assets / "web" / "assets").resolve()
        path = (directory / name).resolve()
        if not path.is_relative_to(directory):
            return Response(status_code=404)
    else:
        return Response(status_code=404)
    if not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, media_type=WEB_MEDIA_TYPES.get(suffix, "text/plain"))
