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
    ],
)
async def test_bundled_brand_images_are_served_with_their_image_type(tmp_path, name, content, media_type):
    directory = tmp_path / "web" / "assets"
    directory.mkdir(parents=True)
    (directory / name).write_bytes(content)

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
    for name in ["escaped.svg", "../../private.svg", "/private.svg", "missing.webp", "private.html"]:
        assert frontend_asset(tmp_path, name).status_code == 404
