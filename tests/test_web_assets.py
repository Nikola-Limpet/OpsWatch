import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from opswatch.web_assets import frontend_asset


@pytest.mark.parametrize(
    ("name", "content", "media_type"),
    [
        ("opswatch-symbol.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml"),
        ("kip-waiting.webp", b"RIFF\x04\x00\x00\x00WEBP", "image/webp"),
        ("dm-sans-latin.woff2", b"wOF2", "font/woff2"),
        ("geist-mono.woff2", b"wOF2", "font/woff2"),
        ("app.js", b"// Dashboard", "text/javascript"),
        ("app.css", b":root {}", "text/css"),
        ("THIRD-PARTY-LICENSES.txt", b"MIT", "text/plain"),
    ],
)
async def test_dashboard_asset_types_do_not_depend_on_host_mime_files(
    tmp_path, monkeypatch, name, content, media_type
):
    # Vercel's Python runtime lacks several entries available on desktop Linux.
    monkeypatch.setattr("starlette.responses.guess_type", lambda _: (None, None))
    directory = tmp_path / "web" / "assets"
    directory.mkdir(parents=True)
    path = tmp_path / name if name == "geist-mono.woff2" else directory / name
    path.write_bytes(content)

    async def asset(request):
        return frontend_asset(tmp_path, request.path_params["name"])

    app = Starlette(routes=[Route("/assets/{name:path}", asset)])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.get(f"/assets/{name}")
    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"].split(";")[0] == media_type


def test_brand_image_support_does_not_expose_files_outside_the_bundle(tmp_path):
    directory = tmp_path / "web" / "assets"
    directory.mkdir(parents=True)
    outside = tmp_path / "private.svg"
    outside.write_text("private content")
    (directory / "escaped.svg").symlink_to(outside)
    (directory / "private.html").write_text("private content")
    (directory / "private.txt").write_text("private")
    for name in [
        "escaped.svg",
        "../../private.svg",
        "/private.svg",
        "missing.webp",
        "private.html",
        "private.txt",
    ]:
        assert frontend_asset(tmp_path, name).status_code == 404
