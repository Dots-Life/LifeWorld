"""The gateway cannot turn declared filenames into filesystem/config access."""

import json

import pytest

from harbor.environments.lifeworld.product_assets import declared_website_paths


def manifest(tmp_path, assets):
    directory = tmp_path / "lifeworld-engine/apps/office"
    directory.mkdir(parents=True)
    path = directory / "app.json"
    path.write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.app-package",
                "app_id": "office",
                "client": {
                    "mode": "static",
                    "entrypoint": "index.html",
                    "assets": assets,
                },
            }
        )
    )
    return path


@pytest.mark.parametrize(
    "name",
    [
        "../secret.json",
        "/private.json",
        "a/../../secret.json",
        "bad\\name.js",
        "a//b.js",
        "bad\nconfig.js",
        "",
    ],
)
def test_invalid_public_paths_are_refused(tmp_path, name):
    manifest(tmp_path, [name])
    with pytest.raises(ValueError, match="asset path"):
        declared_website_paths(tmp_path, "office")


def test_manifest_symlink_cannot_escape_bundle(tmp_path):
    path = manifest(tmp_path, ["app.js"])
    outside = tmp_path / "outside.json"
    path.rename(outside)
    path.symlink_to(outside)
    with pytest.raises(ValueError, match="escapes"):
        declared_website_paths(tmp_path, "office")


def test_static_root_and_nested_paths_are_declared_not_discovered(tmp_path):
    path = manifest(tmp_path, ["app.js", "build/config.json"])
    (path.parent / "secret.json").write_text('"private"')
    assert declared_website_paths(tmp_path, "office") == (
        "/index.html",
        "/app.js",
        "/build/config.json",
    )


def test_current_renderer_schema_default_keeps_gui_asset_routes(tmp_path):
    path = manifest(tmp_path, [])
    app = json.loads(path.read_text())
    app.pop("client")
    path.write_text(json.dumps(app))
    assert declared_website_paths(tmp_path, "office") == ()
