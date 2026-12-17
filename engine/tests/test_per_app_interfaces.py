"""The selected product surfaces are enforced over actual HTTP requests."""

import json
import shutil
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from lifeworld.apps.package_schema import AppPackageError, load_app_package
from lifeworld.task_package.compiler import compile_task_package, load_engine_bundle
from lifeworld.task_package.harbor import build_harbor_case


@pytest.mark.parametrize(
    "selection", [None, [], ["cli", "gui"], ["gui", "gui"], ["desktop"]]
)
def test_interface_selection_rejects_missing_or_invalid_values(selection):
    from lifeworld.task_package.runtime_capabilities import (
        RuntimeCapabilityContractError,
        validate_app_interfaces,
    )

    with pytest.raises(RuntimeCapabilityContractError):
        validate_app_interfaces(selection)
