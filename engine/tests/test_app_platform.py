from tests.async_action_fixture import settle_action
import pytest

from lifeworld.apps.manifests import (
    validate_manifests,
)
from lifeworld.apps.platform import AppCommand, AppCommandError
from lifeworld.apps.package_schema import (
    AppPackageError,
    _validate_value_schema,
    list_installed_packages,
)
from lifeworld.gui.products import list_product_bundles, validate_product_bundles
from lifeworld.gui.renderer import get_renderer
from lifeworld.apps.validation import AppPackageValidator
from lifeworld.server.service import WorldMCPService
from lifeworld.worldgen import Persona


@pytest.mark.parametrize(
    "schema",
    (
        {"type": "array"},
        {"type": "object"},
        {"type": "string", "enum": [1]},
        {"type": "number", "minLength": 1},
    ),
)
def test_structured_product_schemas_must_be_closed_and_type_consistent(schema):
    with pytest.raises(AppPackageError):
        _validate_value_schema(schema, label="test.field")


# The packaged renovation workflow is exercised in
# test_legacy_app_owner_migration: its actual provider must countersign and
# final acceptance is an explicit customer action, not a fixture shortcut.
