import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from opswatch.web_assets import frontend_asset, frontend_page


def test_vercel_static_output_exists_without_bypassing_fastapi_csrf_html():
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / "vercel.json").read_text())
    output = root / config.get("outputDirectory", "public")
    assert output.is_dir(), "Vercel requires its configured static output directory after the build"
    assert not list(output.rglob("*.html")), (
        "FastAPI must inject the CSRF token before serving application HTML"
    )
    assert (root / "src/opswatch/dashboard_assets/web/index.html").is_file()
    assert config["rewrites"] == [{"source": "/(.*)", "destination": "/api/index"}]


def test_cloud_bundle_contains_only_public_sources_and_assets(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "build-cloud-dashboard.py"
    spec = importlib.util.spec_from_file_location("cloud_bundle", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "requirements.txt").write_text("fastapi==1.2.3\n")
    source = tmp_path / "src" / "opswatch"
    source.mkdir(parents=True)
    for name in (
        "cloud_relay.py",
        "cloud_store.py",
        "favicons.py",
        "web_assets.py",
        "studio_api.py",
        "studio_protocol.py",
    ):
        (source / name).write_text("# public application source\n")
    assets = source / "dashboard_assets"
    assets.mkdir()
    for name in (
        "geist-sans.woff2",
        "geist-mono.woff2",
        "FONT-LICENSE.txt",
    ):
        (assets / name).write_text("public asset")
    (assets / "web" / "assets" / "chunks").mkdir(parents=True)
    (assets / "web" / "index.html").write_text("public React index")
    (assets / "web" / "assets" / "app.js").write_text("public compiled React")
    (assets / "web" / "assets" / "THIRD-PARTY-LICENSES.txt").write_text("MIT notices")
    (assets / "web" / "assets" / "chunks" / "chat-123.js").write_text("public lazy chat")
    brand_files = ("opswatch-symbol-123.svg", "kip-waiting-123.webp", "dm-sans-123.woff2")
    for name in brand_files:
        (assets / "web" / "assets" / name).write_text("public brand asset")
    (assets / "web" / "private.svg").write_text("PRIVATE-CREDENTIAL-MUST-NOT-UPLOAD")
    (assets / "web" / "assets" / "symlink.webp").symlink_to(assets / "web" / "private.svg")
    (assets / "web" / "assets" / "private.map").write_text("PRIVATE-CREDENTIAL-MUST-NOT-UPLOAD")
    (assets / "web" / "secret.json").write_text("PRIVATE-CREDENTIAL-MUST-NOT-UPLOAD")
    for path in (tmp_path / ".env", tmp_path / "config.local.yaml", source / "private_credentials.json"):
        path.write_text("PRIVATE-CREDENTIAL-MUST-NOT-UPLOAD")
    stage = module.build(tmp_path)
    assert (stage / "requirements.txt").read_text() == "fastapi==1.2.3\n"
    assert stage.parent == tmp_path / "data"
    assert (stage / "api" / "index.py").exists()
    assert (stage / "opswatch" / "cloud_relay.py").exists()
    assert (stage / "opswatch" / "dashboard_assets" / "web" / "assets" / "app.js").exists()
    assert (stage / "opswatch" / "dashboard_assets" / "web" / "assets" / "THIRD-PARTY-LICENSES.txt").exists()
    assert (stage / "opswatch" / "dashboard_assets" / "web" / "assets" / "chunks" / "chat-123.js").exists()
    for name in brand_files:
        assert (stage / "opswatch" / "dashboard_assets" / "web" / "assets" / name).is_file()
    assert not any(
        "PRIVATE-CREDENTIAL-MUST-NOT-UPLOAD" in path.read_text()
        for path in stage.rglob("*")
        if path.is_file()
    )
    assert not (stage / ".env").exists() and not (stage / "config.local.yaml").exists()


def test_relay_requirements_are_the_exact_locked_runtime_dependencies():
    if sys.platform != "linux" or sys.version_info[:2] != (3, 12) or sys.implementation.name != "cpython":
        pytest.skip("The relay runs on CPython 3.12 on Linux")
    root = Path(__file__).resolve().parents[1]
    expected = subprocess.check_output([sys.executable, root / "scripts/relay-requirements.py"])
    assert (root / "requirements.txt").read_bytes() == expected
    assert b"psycopg-binary==" in expected and b"pytest==" not in expected


@pytest.mark.parametrize("contents", ["fastapi>=1\n", "--extra-index-url https://example.invalid\n", ""])
def test_bundle_rejects_unpinned_or_private_requirements(tmp_path, contents):
    import runpy

    build = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/build-cloud-dashboard.py"))[
        "build"
    ]
    (tmp_path / "requirements.txt").write_text(contents)
    with pytest.raises(ValueError, match="exact package pins"):
        build(tmp_path)
    (tmp_path / "outside").write_text("fastapi==1.0\n")
    (tmp_path / "requirements.txt").unlink()
    (tmp_path / "requirements.txt").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="regular"):
        build(tmp_path)
    assert not (tmp_path / "data").exists()


def test_production_bundle_serves_themes_fonts_and_brand_with_injected_csrf():
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "build-cloud-dashboard.py"
    spec = importlib.util.spec_from_file_location("cloud_bundle_assets", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stage = module.build(root)
    try:
        assert (stage / "requirements.txt").read_bytes() == (root / "requirements.txt").read_bytes()
        assets = stage / "opswatch" / "dashboard_assets"
        web = assets / "web" / "assets"
        html = frontend_page(assets, "test-csrf").body.decode()
        assert 'name="opswatch-csrf" content="test-csrf"' in html
        assert "__OPSWATCH_CSRF__" not in html
        text = html + "".join(path.read_text() for path in web.iterdir() if path.suffix in {".js", ".css"})
        names = set(re.findall(r"/assets/([\w.-]+\.(?:js|css|woff2|svg|webp))", text))
        assert {"app.js", "app.css", "geist-mono.woff2"} <= names
        assert any(name.startswith("dm-sans-") for name in names)
        assert any(name.startswith("opswatch-symbol-") for name in names)
        assert any(name.startswith("kip-") for name in names)
        for name in names:
            assert frontend_asset(assets, name).status_code == 200, name
        assert "The DM Sans Project Authors" in (web / "THIRD-PARTY-LICENSES.txt").read_text()
    finally:
        shutil.rmtree(stage)


def test_entrypoint_exports_only_the_instantiated_asgi_app(tmp_path, monkeypatch):
    import runpy
    import sys
    import types

    from starlette.applications import Starlette

    script = Path(__file__).resolve().parents[1] / "scripts" / "build-cloud-dashboard.py"
    spec = importlib.util.spec_from_file_location("cloud_bundle_entrypoint", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = script.parents[1]
    stage = module.build(root)
    try:
        fake = types.ModuleType("opswatch.cloud_store")
        fake.PostgresRelay = lambda dsn: object()
        monkeypatch.setitem(sys.modules, "opswatch.cloud_store", fake)
        relay = types.ModuleType("opswatch.cloud_relay")
        relay.application = lambda *args: Starlette()
        monkeypatch.setitem(sys.modules, "opswatch.cloud_relay", relay)
        for name in ("DATABASE_URL", "BRIDGE_TOKEN", "CSRF_TOKEN"):
            monkeypatch.setenv("OPSWATCH_RELAY_" + name, "test-placeholder")
        entry = runpy.run_path(str(stage / "api" / "index.py"))
        assert isinstance(entry["app"], Starlette)
        assert "application" not in entry
    finally:
        shutil.rmtree(stage)
