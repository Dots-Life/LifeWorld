"""Fingerprint the runtime boundary and SDK separately from package wheels."""

from importlib.metadata import version
from pathlib import Path
import platform
import sys
import sysconfig


def runtime_environment():
    from lifeworld.core.events import ENGINE_VERSION
    from lifeworld.plugins.packaging import directory_digest
    from .native_libraries import native_libraries

    repository = Path(__file__).resolve().parents[2]
    return dict(
        engine_version=ENGINE_VERSION,
        python=sys.version,
        implementation=sys.implementation.name,
        abi=sysconfig.get_config_var("SOABI"),
        platform=sysconfig.get_platform(),
        libc=list(platform.libc_ver()),
        native_libraries=dict(native_libraries()),
        sdk_digest=directory_digest(repository / "worldengine_sdk"),
        runtime_digest=directory_digest(Path(__file__).parent),
        ui_dependencies={name: version(name) for name in ("Jinja2", "MarkupSafe")},
    )
