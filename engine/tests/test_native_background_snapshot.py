import pytest

from lifeworld.time_runtime.snapshot import read_file


def test_snapshot_retains_readable_temporary_log_without_executing_guest(tmp_path):
    directory = tmp_path / "tmp/job"
    directory.mkdir(parents=True)
    directory.parent.chmod(0o755)
    directory.chmod(0o755)
    log = directory / "followup.log"
    log.write_text("native attach failed, exit=1\n")
    log.chmod(0o644)
    result = read_file(tmp_path, "/tmp/job/followup.log", 1024)
    assert result["status"] == "captured"


def test_temporary_snapshot_keeps_normal_user_permissions_and_rejects_links(tmp_path):
    directory = tmp_path / "tmp"
    directory.mkdir()
    directory.chmod(0o755)
    private = directory / "private.log"
    private.write_text("not readable by the persona")
    private.chmod(0o600)
    assert read_file(tmp_path, "/tmp/private.log", 1024)["status"] == "unreadable"
    (directory / "link.log").symlink_to(private)
    assert read_file(tmp_path, "/tmp/link.log", 1024)["status"] == "unsafe_path"


@pytest.mark.parametrize(
    "path", ["/tmp/../etc/secret.log", "/etc/secret.log", "/tmp//job.log"]
)
def test_background_snapshots_cannot_widen_to_host_or_privileged_paths(tmp_path, path):
    with pytest.raises(ValueError):
        read_file(tmp_path, path, 1024)
