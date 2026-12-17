"""Check that the browser product surface is unavailable to work processes."""

import argparse
from pathlib import Path


def check(time_source: Path, inet: Path, open_source: Path, namei: Path):
    header = time_source.read_text()
    inet_text = inet.read_text()
    open_text = open_source.read_text()
    namei_text = namei.read_text()
    assert "uml_tt_product_connect_blocked" in header
    assert "uml_tt_shell_cgroup" in header
    assert "task_dfl_cgroup(current)" in header
    assert "name_error < 0 || parent_error < 0" in header
    assert 'strcmp(parent_name, "user-1000.slice")' in header
    assert 'strcmp(name, "session-2.scope")' in header
    assert 'strcmp(name, "vte-spawn-1.scope")' in header
    assert 'strcmp(name, "app-cron.scope")' in header
    start = header.index("bool uml_tt_product_connect_blocked")
    blocked = header[start : header.index("EXPORT_SYMBOL_GPL", start)]
    # v3.6 F-1: public product websites (80/443) are reachable from a shell,
    # as from the browser. Only the client bridge and the model port for
    # tool children stay denied.
    assert "htons(443)" not in blocked and "htons(80)" not in blocked
    assert "htons(8000) && uml_tt_work_cli()" in blocked
    assert ">= 19000" in header
    assert "< 20000" in header
    assert '"/opt/product-clients"' in header
    assert '"/home/user/.config/product-clients"' in header
    assert '"/home/user/.local/share/product-clients"' in header
    assert '"/etc/app-connector"' in header
    assert '"/home/user/.config/google-chrome"' in header
    assert '"/home/user/.cache/chromium"' in header
    assert '"/var/lib/chromium"' in header
    assert '"/usr/local/lib/desktop-helpers/shells"' in header
    assert "!uid_eq(current_euid(), GLOBAL_ROOT_UID)" in header
    assert 'uml_tt_path_suffix(resolved, "/environ")' in header
    assert 'uml_tt_path_suffix(resolved, "/mem")' in header
    assert "uml_tt_work_dentry_blocked" in header
    assert "uml_tt_product_connect_blocked(uaddr)" in inet_text
    assert "-ENETUNREACH" in inet_text
    assert "uml_tt_work_path_blocked(f)" in open_text
    assert "-EACCES" in open_text
    assert "#include <linux/um_time_source.h>" in namei_text
    assert "uml_tt_work_dentry_blocked(old_dentry)" in namei_text
    assert "flags & RENAME_EXCHANGE" in namei_text
    assert "uml_tt_work_dentry_blocked(new_dentry)" in namei_text
    print("work cgroup bridge/model connections and client configuration are denied")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--time-source", required=True, type=Path)
    parser.add_argument("--inet", required=True, type=Path)
    parser.add_argument("--open", required=True, type=Path)
    parser.add_argument("--namei", required=True, type=Path)
    args = parser.parse_args()
    check(args.time_source, args.inet, args.open, args.namei)
