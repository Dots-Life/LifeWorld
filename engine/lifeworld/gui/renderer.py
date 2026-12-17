"""Trusted assembly of scoped SDK renderer contexts and the desktop shell."""

from pathlib import Path
from types import SimpleNamespace
from jinja2 import Environment, FileSystemLoader, select_autoescape
from worldengine_sdk._gui.renderer import BaseRenderer as SDKRenderer
from .products import get_product_bundle

_TEMPLATE_DIR = str(Path(__file__).with_name("templates"))
_env = Environment(
    loader=FileSystemLoader([_TEMPLATE_DIR]),
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


def renderer_context(world, service, app_id):
    protocol = service.renderer_protocol(app_id)
    package = protocol.manifest
    return SimpleNamespace(
        protocol=protocol,
        package=package,
        product=get_product_bundle(app_id, package),
        timezone_name=world.clock.timezone.key,
        template_roots=[str(package.client_root()), _TEMPLATE_DIR],
    )


class BaseRenderer(SDKRenderer):
    def __init__(self, world, service):
        super().__init__(renderer_context(world, service, self.app_id))


def get_renderer(app_id: str, package=None) -> type[BaseRenderer] | None:
    if package is None:
        from lifeworld.apps.package_schema import load_installed_package

        package = load_installed_package(app_id)
    return package.load_renderer_class()


def list_renderers() -> list[str]:
    from lifeworld.apps.package_schema import list_installed_packages

    return sorted(
        app_id
        for app_id, package in list_installed_packages().items()
        if package.renderer
    )
