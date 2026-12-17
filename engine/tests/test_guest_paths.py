"""Agent-visible guest paths never name the evaluation harness, and the image
builder, guest scripts, kernel allow-list and dots-harbor clients agree."""

import ast
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / "harbor/native_guest"
HARBOR = (
    ROOT.parents[2] / "dots-harbor/packages/harbor-cua/src/harbor_cua/guest_paths.py"
)
LEAKY = re.compile(
    r"opt/harbor-|usr/local/(lib|share)/harbor\b|var/lib/harbor\b|lifeworld-browser|harbor-control"
)


def _module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_image_layout_matches_dots_harbor():
    image = _module(GUEST / "guest_paths.py", "image_guest_paths")
    if not HARBOR.exists():
        return  # dots-harbor checkout absent; sibling layout checked in its own suite
    harbor = _module(HARBOR, "harbor_guest_paths")
    for name in (
        "AGENTS_ROOT",
        "PYTHON_ROOT",
        "CLIENT_ROOT",
        "SHARE_ROOT",
        "AGENTS_RECEIPT",
        "BROWSER_ROOT",
    ):
        assert getattr(image, name) == getattr(harbor, name), name


def test_guest_side_literals_match_the_layout():
    image = _module(GUEST / "guest_paths.py", "image_guest_paths")
    assert f'Path("{image.BROWSER_ROOT}")' in (GUEST / "init.py").read_text()
    assert (
        f'Path("{image.DESKTOP_PRODUCTS}")'
        in (GUEST / "desktop_products.py").read_text()
    )
    process = (ROOT / "lifeworld/time_runtime/guest_process.py").read_text()
    device = (ROOT / "lifeworld/time_runtime/native/process_device.c").read_text()
    assert f'default="{image.CONTROL_PORT}"' in process
    assert f'"{image.CONTROL_PORT}", sizeof("{image.CONTROL_PORT}")' in device
    kernel = (
        ROOT / "experiments/unified_time/linux-6.16-controlled-gateway.patch"
    ).read_text()
    assert f'+  "{image.BROWSER_ROOT}",' in kernel


def test_shipped_guest_code_has_no_harness_names():
    shipped = [
        *GUEST.glob("*.py"),
        ROOT / "lifeworld/time_runtime/guest_process.py",
        ROOT / "lifeworld/time_runtime/native/process_device.c",
        ROOT / "experiments/unified_time/linux-6.16-controlled-gateway.patch",
        ROOT / "experiments/unified_time/build_kernel.py",
    ]
    offenders = [
        str(p.relative_to(ROOT)) for p in shipped if LEAKY.search(p.read_text())
    ]
    assert not offenders
    build = (ROOT / "experiments/unified_time/build_kernel.py").read_text()
    env = ast.literal_eval(
        "{"
        + re.search(
            r'"KBUILD_BUILD_USER".*?"KBUILD_BUILD_HOST": "[^"]*"', build, re.S
        ).group(0)
        + "}"
    )
    assert "lifeworld" not in env["KBUILD_BUILD_USER"] + env["KBUILD_BUILD_HOST"]


def test_surface_audit_checks_the_assembled_private_directories():
    # The ordinary-user audit must probe exactly the directories the image makes
    # 0700, and must not demand that the traversable connector parent be closed.
    image = _module(GUEST / "guest_paths.py", "image_guest_paths")
    audit = (ROOT / "scripts/audit_guest_surface.py").read_text()
    private = set(
        re.findall(
            r'"([^"]+)"', re.search(r"PRIVATE_PATHS = \((.*?)\)", audit, re.S).group(1)
        )
    )
    parent = image.CLIENT_ROOT.rsplit("/", 1)[0]
    assemble = (GUEST / "assemble_image.py").read_text()
    for name in ("private", "shells"):
        assert (
            re.search(rf'"{name}"\)?\n\s+\w+\.mkdir\(mode=0o700', assemble)
            or f'desktop-helpers/{name}"' in assemble
        )
        assert f"{parent}/{name}" in private
    assert image.SHARE_ROOT in private
    assert parent not in private and image.CLIENT_ROOT in private
    assert not any(LEAKY.search(path) for path in private)
