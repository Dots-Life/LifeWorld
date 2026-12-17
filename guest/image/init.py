#!/usr/bin/python3
"""Minimal computer boot: local desktop and a protected hypervisor channel."""

import ctypes
import os
import re
import secrets
import signal
import subprocess
import sys
from pathlib import Path

USER = 1000
HOME = Path("/home/user")
RUNTIME = Path("/usr/local/lib/desktop-helpers/private")
LOGS = Path("/var/log/desktop-helpers")
sys.path.insert(0, str(RUNTIME))
from guest_session import (
    BACKGROUND,
    GROUP,
    WORK,
    WORK_CLI,
    launch_argv,
)


def command(argv):
    subprocess.run(argv, check=True, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})


def xauth_wild_entry(display, cookie):
    """One `xauth nmerge` line: a MIT cookie valid for any hostname."""
    if type(display) is not int or display < 0 or re.fullmatch(r"[0-9a-f]{32}", cookie) is None:
        raise ValueError("invalid display cookie")
    number = str(display).encode().hex()
    name = b"MIT-MAGIC-COOKIE-1".hex()
    return (
        f"ffff 0000  {len(number) // 2:04x} {number} "
        f"{len(name) // 2:04x} {name} {len(cookie) // 2:04x} {cookie}\n"
    )


def mount(kind, target, options=None):
    Path(target).mkdir(parents=True, exist_ok=True)
    table = Path("/proc/self/mountinfo")
    if table.exists():
        matches = []
        for line in table.read_text().splitlines():
            before, after = line.split(" - ", 1)
            if before.split()[4] == target:
                matches.append(after.split()[0])
        if matches:
            if matches != [kind]:
                raise RuntimeError("unexpected filesystem at " + target)
            if target == "/dev":
                stat = Path(target).stat()
                if stat.st_uid != 0 or stat.st_gid != 0 or stat.st_mode & 0o022:
                    raise RuntimeError("unsafe existing device filesystem")
            return
    argv = ["mount", "-t", kind]
    if options is not None:
        argv += ["-o", options]
    command([*argv, kind, target])


SUPPORTED_LOCALES = {
    "zh_CN.UTF-8": "zh_CN:zh",
    "en_US.UTF-8": "en_US:en",
}
DEFAULT_LOCALE = "zh_CN.UTF-8"
DEFAULT_TIMEZONE = "Asia/Shanghai"
TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*$")


def read_boot_locale_and_timezone():
    locale = DEFAULT_LOCALE
    timezone = DEFAULT_TIMEZONE
    cmdline = Path("/proc/cmdline")
    if cmdline.is_file():
        for token in cmdline.read_text(encoding="ascii", errors="ignore").split():
            if token.startswith("locale="):
                candidate = token.split("=", 1)[1].strip()
                if candidate in SUPPORTED_LOCALES:
                    locale = candidate
            elif token.startswith("timezone="):
                candidate = token.split("=", 1)[1].strip()
                if (
                    TIMEZONE_RE.fullmatch(candidate)
                    and (Path("/usr/share/zoneinfo") / candidate).is_file()
                ):
                    timezone = candidate
    return locale, timezone


def user_environment(locale=DEFAULT_LOCALE):
    effective = locale if locale in SUPPORTED_LOCALES else DEFAULT_LOCALE
    return {
        "HOME": str(HOME),
        "USER": "user",
        "LOGNAME": "user",
        "SHELL": "/bin/bash",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": effective,
        "LANGUAGE": SUPPORTED_LOCALES[effective],
        "DISPLAY": ":0",
        "XAUTHORITY": str(HOME / ".Xauthority"),
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "XDG_SESSION_TYPE": "x11",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "LIBGL_ALWAYS_SOFTWARE": "1",
    }


# The file systemd-resolved writes on Ubuntu 22.04 desktops.
STUB_RESOLV_CONF = (
    "# This is /run/systemd/resolve/stub-resolv.conf managed by man:systemd-resolved(8).\n"
    "# Do not edit.\n"
    "#\n"
    "# This file might be symlinked as /etc/resolv.conf. If you're looking at\n"
    "# /etc/resolv.conf and seeing this text, you have followed the symlink.\n"
    "#\n"
    "# This is a dynamic resolv.conf file for connecting local clients to the\n"
    "# internal DNS stub resolver of systemd-resolved. This file lists all\n"
    "# configured search domains.\n"
    "#\n"
    "# Run \"resolvectl status\" to see details about the uplink DNS servers\n"
    "# currently in use.\n"
    "#\n"
    "# Third party programs should typically not access this file directly, but only\n"
    "# through the symlink at /etc/resolv.conf. To manage man:resolv.conf(5) in a\n"
    "# different way, replace this symlink by a static file or a different symlink.\n"
    "#\n"
    "# See man:systemd-resolved.service(8) for details about the supported modes of\n"
    "# operation for /etc/resolv.conf.\n"
    "\n"
    "nameserver 127.0.0.53\n"
    "options edns0 trust-ad\n"
    "search .\n"
)


def launch(name, argv, *, user=False, pass_fds=(), locale=DEFAULT_LOCALE):
    log = (LOGS / (name + ".log")).open("ab", buffering=0)
    try:
        return subprocess.Popen(
            launch_argv(argv, USER, USER) if user else argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env=user_environment(locale)
            if user
            else {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
            user=0,
            group=0,
            extra_groups=[],
            cwd=HOME if user else Path("/"),
            pass_fds=pass_fds,
        )
    finally:
        log.close()


def ready_child(name, arguments, expected, *, locale=DEFAULT_LOCALE):
    read_fd, write_fd = os.pipe()
    try:
        process = launch(
            name, arguments(write_fd), user=True, pass_fds=(write_fd,), locale=locale
        )
    finally:
        os.close(write_fd)
    try:
        with os.fdopen(read_fd, "rb", closefd=False) as stream:
            line = stream.readline(4096)
        if (
            not line.endswith(b"\n")
            or re.fullmatch(expected, line.strip().decode()) is None
        ):
            log = LOGS / (name + ".log")
            detail = (
                log.read_bytes()[-4096:].decode(errors="replace")
                if log.is_file()
                else ""
            )
            raise RuntimeError(
                name
                + " did not publish its complete readiness record"
                + (": " + detail if detail else "")
            )
    finally:
        os.close(read_fd)
    return process


def poweroff():
    os.sync()
    if ctypes.CDLL(None, use_errno=True).reboot(0x4321FEDC) != 0:
        raise OSError(ctypes.get_errno(), "computer poweroff failed")


def main():
    if os.getpid() != 1 or os.getuid() != 0:
        raise RuntimeError("this entrypoint is only the computer init process")
    os.environ.clear()
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        mount("proc", "/proc")
        boot_locale, boot_timezone = read_boot_locale_and_timezone()
        Path("/etc/default/locale").write_text(
            f"LANG={boot_locale}\n", encoding="ascii"
        )
        zone_file = Path("/usr/share/zoneinfo") / boot_timezone
        if zone_file.is_file():
            localtime = Path("/etc/localtime")
            localtime.unlink(missing_ok=True)
            localtime.symlink_to(zone_file)
            Path("/etc/timezone").write_text(boot_timezone + "\n", encoding="ascii")
        mount("sysfs", "/sys")
        mount("cgroup2", "/sys/fs/cgroup")
        GROUP.parent.mkdir(mode=0o755)
        GROUP.mkdir(mode=0o700)
        work = GROUP / WORK
        work.mkdir(mode=0o755)
        work_cli = GROUP / WORK_CLI
        work_cli.mkdir(mode=0o755)
        background = GROUP / BACKGROUND
        background.mkdir(mode=0o755)
        for name, value in {
            "dmesg_restrict": "1",
            "kptr_restrict": "2",
            "unprivileged_bpf_disabled": "2",
            "yama/ptrace_scope": "2",
        }.items():
            setting = Path("/proc/sys/kernel") / name
            if not setting.exists():
                continue
            setting.write_text(value + "\n")
            if setting.read_text().strip() != value:
                raise RuntimeError("kernel diagnostic access policy was not applied")
        mount("devtmpfs", "/dev")
        for name, target in {
            "fd": "/proc/self/fd",
            "stdin": "/proc/self/fd/0",
            "stdout": "/proc/self/fd/1",
            "stderr": "/proc/self/fd/2",
        }.items():
            link = Path("/dev") / name
            if link.is_symlink():
                link.unlink()
            elif link.exists():
                raise RuntimeError("unexpected standard device: " + str(link))
            link.symlink_to(target)
        mount("tmpfs", "/run", "mode=755")
        mount("tmpfs", "/tmp", "mode=1777")
        Path("/tmp/.X11-unix").mkdir(mode=0o1777)
        os.chmod("/tmp/.X11-unix", 0o1777)
        mount("devpts", "/dev/pts", "mode=620,ptmxmode=666")
        mount("tmpfs", "/dev/shm", "mode=1777,size=512m")
        LOGS.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(LOGS, 0o700)
        browser_root = Path("/var/lib/chromium")
        browser_profile = browser_root / "profile"
        browser_root.mkdir(mode=0o755, parents=True, exist_ok=True)
        browser_profile.mkdir(mode=0o700, exist_ok=True)
        browser_root.chmod(0o755)
        browser_profile.chmod(0o700)
        os.chown(browser_root, 0, 0)
        os.chown(browser_profile, USER, USER)
        Path("/etc/machine-id").write_text(secrets.token_hex(16) + "\n")
        command(["hostname", Path("/etc/hostname").read_text().strip() or "ubuntu"])
        command(["ip", "link", "set", "lo", "up"])
        command(["ip", "link", "set", "eth0", "mtu", "9000", "up"])
        command(["ip", "addr", "add", "192.168.1.42/24", "dev", "eth0"])
        command(["ip", "route", "add", "default", "via", "192.168.1.1"])
        # The isolated network has a local, non-recursive resolver. Unknown
        # public names receive an ordinary negative answer, never a blackholed
        # query to an upstream resolver that the network policy cannot reach.
        hostname = Path("/etc/hostname").read_text().strip() or "ubuntu"
        Path("/etc/hosts").write_text(
            "127.0.0.1\tlocalhost\n"
            f"127.0.1.1\t{hostname}\n\n"
            "# The following lines are desirable for IPv6 capable hosts\n"
            "::1     ip6-localhost ip6-loopback\n"
            "fe00::0 ip6-localnet\nff00::0 ip6-mcastprefix\n"
            "ff02::1 ip6-allnodes\nff02::2 ip6-allrouters\n"
        )
        product_hosts = Path("/run/local-resolver.hosts")
        product_hosts.touch(mode=0o600)
        product_hosts.chmod(0o600)
        os.chown(product_hosts, 0, 0)
        resolver = launch(
            "resolver",
            [
                "dnsmasq",
                "--keep-in-foreground",
                "--conf-file=/dev/null",
                # v3.6 F-11: answer on the systemd-resolved stub addresses a
                # stock Ubuntu desktop shows (`ss -ltn`, /etc/resolv.conf),
                # not a bare 127.0.0.1:53 that reads as a hand-run resolver.
                "--listen-address=127.0.0.53",
                "--listen-address=127.0.0.54",
                "--bind-interfaces",
                "--no-resolv",
                "--no-negcache",
                "--user=root",
                "--group=root",
                "--local=/#/",
                "--addn-hosts=" + str(product_hosts),
                "--neg-ttl=300",
                "--pid-file=/run/local-resolver.pid",
            ],
        )
        Path("/etc/resolv.conf").write_text(STUB_RESOLV_CONF)
        run_user = Path("/run/user/1000")
        run_user.mkdir(mode=0o700, parents=True)
        os.chown(run_user, USER, USER)
        # v3.6 F-11: the product setup renames the machine after its owner.
        # A hostname-keyed `xauth add :0` entry stops matching after that
        # rename ("Authorization required ... Can't open display"). Register
        # the cookie in FamilyWild form (family 0xffff, empty address), which
        # libXau matches for any host -- the same form GDM writes on Ubuntu.
        cookie = secrets.token_hex(16)
        subprocess.run(
            ["xauth", "-f", str(HOME / ".Xauthority"), "nmerge", "-"],
            input=xauth_wild_entry(0, cookie).encode("ascii"),
            env=user_environment(boot_locale),
            user=USER,
            group=USER,
            extra_groups=[],
            check=True,
        )
        display = ready_child(
            "display",
            lambda fd: [
                "Xvfb",
                ":0",
                "-screen",
                "0",
                "1280x720x24",
                "-nolisten",
                "tcp",
                "-noreset",
                "-dumbSched",
                "-auth",
                str(HOME / ".Xauthority"),
                "-displayfd",
                str(fd),
            ],
            "0",
            locale=boot_locale,
        )
        bus = ready_child(
            "session-bus",
            lambda fd: [
                "dbus-daemon",
                "--session",
                "--nofork",
                "--nopidfile",
                "--address=unix:path=/run/user/1000/bus",
                "--print-address=" + str(fd),
            ],
            "unix:path=/run/user/1000/bus,guid=[0-9a-f]{32}",
            locale=boot_locale,
        )
        desktop = launch("desktop", ["xfce4-session"], user=True, locale=boot_locale)
        cron = launch(
            "cron",
            [
                "/bin/sh",
                "-c",
                "echo $$ > /sys/fs/cgroup/user.slice/user-1000.slice/app-cron.scope/cgroup.procs "
                "&& exec /usr/sbin/cron -f -L 15",
            ],
        )
        endpoint = launch(
            "process-channel",
            [
                "/usr/bin/python3",
                "-u",
                str(RUNTIME / "guest_process.py"),
                "--uid",
                "1000",
                "--gid",
                "1000",
                "--home",
                str(HOME),
            ],
        )
        essential = {
            resolver.pid: "resolver",
            display.pid: "display",
            bus.pid: "session-bus",
            desktop.pid: "desktop",
            cron.pid: "cron",
            endpoint.pid: "process-channel",
        }
        signal.signal(signal.SIGTERM, lambda *_: poweroff())
        # Native waitpid reaps all children. There is no periodic process scan,
        # guest budget timer or automatic restart of an abandoned conversation.
        while True:
            pid, status = os.wait()
            if pid in essential:
                name = essential[pid]
                log = LOGS / (name + ".log")
                print(
                    log.read_bytes()[-8192:].decode(errors="replace"),
                    file=sys.stderr,
                    flush=True,
                )
                raise RuntimeError(
                    f"computer service {name} ({pid}) exited with status {status}"
                )
    except BaseException as error:  # noqa: BLE001 -- boot must always power off
        print("Computer stopped: " + str(error), file=sys.stderr, flush=True)
        poweroff()


if __name__ == "__main__":
    main()
