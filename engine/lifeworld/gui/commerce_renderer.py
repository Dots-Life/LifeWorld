"""Trusted context adapter for SDK product rendering."""

from worldengine_sdk._gui.commerce_renderer import CommerceRenderer as SDKRenderer
from .renderer import renderer_context


class CommerceRenderer(SDKRenderer):
    def __init__(self, world, service):
        super().__init__(renderer_context(world, service, self.app_id))
