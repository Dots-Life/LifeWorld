"""Trusted context adapter for SDK product rendering."""

from worldengine_sdk._gui.business_renderer import BusinessRenderer as SDKRenderer
from .renderer import renderer_context


class BusinessRenderer(SDKRenderer):
    def __init__(self, world, service):
        super().__init__(renderer_context(world, service, self.app_id))
