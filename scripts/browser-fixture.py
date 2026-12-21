"""Emit synthetic API responses and production HTML/CSP without listening on a socket."""

import json
import tempfile

from opswatch.cloud_relay import ASSETS, CSP
from opswatch.config import Config
from opswatch.dashboard import snapshot
from opswatch.studio import studio_snapshot
from opswatch.web_assets import FONT_NAMES, frontend_page

with tempfile.TemporaryDirectory() as directory:
    config = Config(data_dir=directory)
    print(
        json.dumps(
            {
                "snapshot": snapshot(config),
                "studio": studio_snapshot(config),
                "html": frontend_page(ASSETS, "smoke").body.decode(),
                "policy": CSP,
                "assets": {
                    "/assets/" + path.name: str(path)
                    for path in [*(ASSETS / name for name in FONT_NAMES), *(ASSETS / "web/assets").iterdir()]
                    if path.is_file()
                },
            }
        )
    )
