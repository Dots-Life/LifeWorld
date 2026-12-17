"""Trusted pip resolver entrypoint: metadata preparation accepts only wheels.

pip's --only-binary controls index candidates, but a transitive direct URL can
still name an sdist. Guard preparation before pip unpacks or executes it. This
process never receives author code on its import path (-I), and installs none.
"""

from functools import wraps
import sys

from pip._internal.cli.main import main
from pip._internal.exceptions import InstallationError
from pip._internal.operations.prepare import RequirementPreparer


def wheels_only(method):
    @wraps(method)
    def prepare(self, requirement, *args, **kwargs):
        link = requirement.link
        if link is None or not link.is_wheel or link.is_existing_dir():
            raise InstallationError(
                "LifeWorld build dependencies require wheel archives; source preparation is disabled"
            )
        return method(self, requirement, *args, **kwargs)

    return prepare


def no_editables(*args, **kwargs):
    raise InstallationError("Editable dependencies are not allowed in package builds")


def no_processes(event, args):
    # Defense in depth for future pip metadata paths. Only the trusted resolver
    # runs here; build backends execute exclusively in the offline build jail.
    if event in {
        "subprocess.Popen",
        "os.system",
        "os.fork",
        "os.forkpty",
        "os.posix_spawn",
        "os.exec",
    }:
        raise RuntimeError("The wheel resolver cannot execute build tools")


if __name__ == "__main__":
    # pip gathers trusted OS information with lsb_release for its User-Agent.
    # Finish this before dependency metadata is read and child creation closes.
    from pip._internal.network.session import user_agent

    user_agent()
    for name in ("prepare_linked_requirement", "_prepare_linked_requirement"):
        setattr(
            RequirementPreparer, name, wheels_only(getattr(RequirementPreparer, name))
        )
    RequirementPreparer.prepare_editable_requirement = no_editables
    sys.addaudithook(no_processes)
    raise SystemExit(main(sys.argv[1:]))
