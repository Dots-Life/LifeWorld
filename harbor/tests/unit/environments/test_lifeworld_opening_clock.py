"""Historical construction time is not charged to the evaluated agent."""

from harbor.environments.lifeworld.verifier import TypedTruthResolver


def test_elapsed_truth_uses_handoff_relative_clock(tmp_path):
    resolver = TypedTruthResolver(
        evidence={"world_sec": 1900, "elapsed_sec": 100},
        agent_dir=tmp_path,
        native_input_path=tmp_path / "delivery.json",
    )
    value, provenance = resolver.resolve("world.elapsed_sec")
    assert value == 100
    assert provenance["source"] == "world_clock"
