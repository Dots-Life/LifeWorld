"""Model credentials stay with the primary harness, not evaluated tool work."""

from lifeworld.time_runtime import computer_cli, guest_process, guest_session


def test_work_cli_is_a_restricted_mode():
    restricted = guest_session.launch_argv(
        ["/bin/true"], 1000, 1000, work=True, work_cli=True
    )
    assert restricted[5] == "work_cli"


def test_nonprimary_environment_removes_model_credentials():
    environment = {
        "HOME": "/home/user",
        "DESKTOP_MODEL_API_KEY": "secret",
        "LIFEWORLD_MODEL_API_KEY": "secret",
        "PATH": "/usr/bin",
    }
    assert guest_process.process_environment(
        environment, primary=False
    ) == {"HOME": "/home/user", "PATH": "/usr/bin"}
    assert guest_process.process_environment(environment, primary=True) == environment


def test_desktop_children_do_not_inherit_model_credentials(monkeypatch):
    monkeypatch.setenv("HOME", "/home/user")
    monkeypatch.setenv("DESKTOP_MODEL_API_KEY", "secret")
    monkeypatch.setenv("LIFEWORLD_MODEL_API_KEY", "secret")
    environment = computer_cli.child_environment()
    assert environment["HOME"] == "/home/user"
    assert "DESKTOP_MODEL_API_KEY" not in environment
    assert "LIFEWORLD_MODEL_API_KEY" not in environment


def test_desktop_children_drop_any_conventional_credential(monkeypatch):
    monkeypatch.setenv("HOME", "/home/user")
    monkeypatch.setenv("SERVICE_ACTOR_API_KEY", "secret")
    monkeypatch.setenv("SERVICE_MODEL_AUTH_TOKEN", "secret")
    environment = computer_cli.child_environment()
    assert environment["HOME"] == "/home/user"
    assert "SERVICE_ACTOR_API_KEY" not in environment
    assert "SERVICE_MODEL_AUTH_TOKEN" not in environment
