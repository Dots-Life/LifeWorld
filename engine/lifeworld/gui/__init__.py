"""LifeWorld GUI — service-side rendered web UI for the synthetic apps.

Architecture (decoupled from the channel):

    Layer 1: GUI renderers (this package)
        Each App has a renderer that knows how to render its pages.
        Renderers read from the same WorldMCPService that the CLI uses,
        so a GUI action and a CLI command hit the same code path.

    Layer 2: HTTP transport (http_api.py)
        GET  /gui/<app>/[page]   → render HTML
        POST /gui/<app>/<action> → call tool, redirect to result
        GET  /render/<app>/[page] → render PNG (screenshot)

    Layer 3: Agent channel (not here)
        MCP server, CLI shim, ALE browser — all consume Layer 2.

The renderers are pure functions of world state: same seed → same HTML.
"""

from .renderer import BaseRenderer, get_renderer, list_renderers
from .synth import SynthImage

__all__ = ["BaseRenderer", "SynthImage", "get_renderer", "list_renderers"]
