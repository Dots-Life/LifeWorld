"""Public website paths from the current sealed Engine App manifests."""

import json
from pathlib import Path, PurePosixPath


def declared_website_paths(environment_dir: Path, app_id: str) -> tuple[str, ...]:
    root = (environment_dir / "lifeworld-engine").resolve(strict=True)
    manifest = root / "apps" / app_id / "app.json"
    if not manifest.resolve(strict=True).is_relative_to(root):
        raise ValueError("App manifest escapes the sealed Engine bundle")
    app = json.loads(manifest.read_text())
    if app.get("schema_id") != "lifeworld.app-package" or app.get("app_id") != app_id:
        raise ValueError("App manifest identity differs from its product host")
    # These are the defaults of the current App package schema. Renderer
    # clients use the existing /gui asset route, not website root paths.
    client = app.get("client", {})
    mode = client.get("mode", "renderer")
    if mode == "renderer":
        return ()
    if mode != "static":
        raise ValueError("Unsupported App website mode")
    assets = client.get("assets", [])
    if (
        type(assets) is not list
        or any(type(name) is not str for name in assets)
        or len(assets) != len(set(assets))
    ):
        raise ValueError("App public assets must be unique paths")
    names = [client.get("entrypoint", "index.html"), *assets]
    for name in names:
        if (
            type(name) is not str
            or not name
            or name.startswith("/")
            or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or any(part in {"", ".", ".."} for part in name.split("/"))
            or PurePosixPath(name).is_absolute()
        ):
            raise ValueError("App public asset path is invalid")
    return tuple("/" + name for name in dict.fromkeys(names))


def nginx_path(value: str) -> str:
    # nginx quoted strings still expand variables. These are literal URI paths,
    # never configuration statements, regular expressions or variable names.
    return json.dumps(value, ensure_ascii=False).replace("$", "\\$")
