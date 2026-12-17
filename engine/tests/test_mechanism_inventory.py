"""Keep the maintainer map synchronized with registered engine boundaries."""
from scripts.generate_mechanism_inventory import generated_artifacts


def test_checked_in_mechanism_map_matches_canonical_assembly():
    for path, expected in generated_artifacts().items():
        assert path.read_text(encoding='utf-8') == expected, (
            f'{path.name} is stale; run python3 scripts/generate_mechanism_inventory.py'
        )
