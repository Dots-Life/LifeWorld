"""The two shell dialects, side by side.

Everything here is pure string generation, which is the only reason the windows
half is testable at all on a linux box. What these tests *cannot* tell you is
whether the strings behave on a real windows VM -- they pin the properties that
are checkable without one, and those are mostly the ones ALE got wrong first:
cmd.exe quote mangling, separators, and exit-code propagation.
"""

import base64
import shlex

import pytest

from harbor.environments.cua.shell import (
    PosixShell,
    WindowsShell,
    for_os,
)

POSIX = PosixShell()
WIN = WindowsShell()


def decode(command: str) -> str:
    """Recover the PowerShell script from an -EncodedCommand invocation."""
    prefix = "powershell -NoProfile -EncodedCommand "
    assert command.startswith(prefix), command
    return base64.b64decode(command[len(prefix) :]).decode("utf-16-le")


# ----------------------------------------------------------------- selection


def test_for_os_selects_and_rejects():
    assert isinstance(for_os("linux"), PosixShell)
    assert isinstance(for_os("windows"), WindowsShell)
    assert isinstance(for_os("Windows"), WindowsShell)
    with pytest.raises(ValueError, match="unsupported os_type"):
        for_os("plan9")


def test_the_dialects_agree_on_the_interface():
    # A method added to one and forgotten on the other would only surface on a
    # real VM of the neglected kind.
    posix = {name for name in dir(POSIX) if not name.startswith("_")}
    windows = {name for name in dir(WIN) if not name.startswith("_")}
    assert posix == windows


# --------------------------------------------------------------------- paths


def test_windows_maps_harbor_posix_paths_onto_the_system_drive():
    # Harbor hands out /logs/agent and /tests on every platform; this is the
    # seam that keeps EnvironmentPaths working without a windows branch in the
    # trial code.
    assert WIN.native_path("/logs/agent") == r"C:\logs\agent"
    assert WIN.native_path("/tests") == r"C:\tests"


def test_windows_leaves_real_windows_paths_alone():
    assert WIN.native_path(r"E:\agenthle") == r"E:\agenthle"
    assert WIN.native_path("E:/agenthle/demo") == r"E:\agenthle\demo"


def test_posix_paths_pass_through_untouched():
    assert POSIX.native_path("/logs/agent") == "/logs/agent"


def test_join_uses_the_native_separator():
    assert POSIX.join("/media/data", "demo", "base") == "/media/data/demo/base"
    assert WIN.join(r"E:\agenthle", "demo", "base") == r"E:\agenthle\demo\base"
    # A trailing separator on the root must not double up.
    assert POSIX.join("/media/data/", "demo") == "/media/data/demo"
    assert WIN.join("E:\\agenthle\\", "demo") == r"E:\agenthle\demo"


# ------------------------------------------------------------------ quoting


def test_posix_quotes_with_shlex():
    assert POSIX.quote("/tmp/a b") == shlex.quote("/tmp/a b")


def test_windows_quotes_powershell_style_and_escapes_apostrophes():
    # PowerShell single-quoted strings do not interpolate, so $ and ` are inert;
    # only ' needs escaping, by doubling.
    assert WIN.quote("E:\\a b") == "'E:\\a b'"
    assert WIN.quote("it's") == "'it''s'"
    assert WIN.quote("$env:PATH") == "'$env:PATH'"


def test_no_windows_command_ever_reaches_cmd_exe_with_raw_quotes():
    """The bug this whole design exists to avoid.

    cua-server runs commands through cmd.exe. ALE's windows download_range was
    silently dead because its nested double quotes were mangled there. Every
    command this dialect emits must therefore be base64 -- nothing cmd.exe can
    interpret.
    """
    scripts = [
        WIN.compose("dir", cwd="C:\\work", env={"A": "b"}, user=None),
        WIN.make_dirs(["/logs/agent"], world_writable=True),
        WIN.remove("/tmp/x"),
        WIN.dir_has_content("/tests"),
        WIN.dir_exists_or("/tests", 42),
        WIN.decode_base64(r"E:\a.b64.", r"E:\a"),
        WIN.unpack(r"E:\a.tar.gz", r"E:\out", remove_archive=True),
        WIN.pack(r"E:\out", r"E:\a.tar.gz"),
        WIN.kill_matching("harbor_abc"),
    ]
    for script in scripts:
        command = WIN.wrap(script)
        body = command[len("powershell -NoProfile -EncodedCommand ") :]
        assert set(body) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
        ), script


def test_windows_wrap_round_trips_the_script_exactly():
    script = "Write-Output \"a & b | c > d\"\nif ($x -eq 'y') { exit 3 }"

    assert decode(WIN.wrap(script)) == script


def test_posix_wrap_is_a_quoted_bash_c():
    assert POSIX.wrap("echo hi") == "bash -c 'echo hi'"


# ---------------------------------------------------------------- composing


def test_windows_compose_uses_powershell_idioms():
    script = WIN.compose("run.exe", cwd="C:\\work", env={"TOKEN": "a b"}, user=None)

    assert "Set-Location -LiteralPath 'C:\\work'" in script
    assert "$env:TOKEN = 'a b'" in script
    assert "run.exe" in script


def test_windows_compose_propagates_a_native_commands_exit_code():
    # Without this a failed install exits 0 and reads as success.
    script = WIN.compose("run.exe", cwd=None, env=None, user=None)

    assert script.rstrip().endswith("if ($LASTEXITCODE) { exit $LASTEXITCODE }")


def test_posix_compose_switches_user_but_windows_has_nothing_to_switch_to():
    posix = POSIX.compose("id", cwd=None, env=None, user="root")
    assert "sudo -n -H -u root" in posix

    # The environment warns and passes user=None on windows; even if it did not,
    # nothing here should silently invent an elevation.
    windows = WIN.compose("whoami", cwd=None, env=None, user="Administrator")
    assert "Administrator" not in windows


def test_privileged_escalates_on_posix_and_is_a_no_op_on_windows():
    assert "sudo -n" in POSIX.privileged("mkdir -p /logs")
    # The ALE windows image already runs cua-server elevated, and a UAC prompt
    # would hang the trial rather than fail it.
    assert WIN.privileged("New-Item x") == "New-Item x"


# ------------------------------------------------------------------ chaining


def test_posix_chain_stops_at_the_first_failure():
    assert POSIX.chain(["a", "b", "c"]) == "a && b && c"


def test_windows_chain_checks_the_exit_code_after_every_step():
    # Windows PowerShell 5.1 has no `&&`.
    chained = WIN.chain(["a", "b"])

    assert chained.splitlines() == [
        "a",
        "if ($LASTEXITCODE) { exit $LASTEXITCODE }",
        "b",
        "if ($LASTEXITCODE) { exit $LASTEXITCODE }",
    ]


def test_a_chain_never_ends_with_a_cleanup_that_would_mask_failure():
    # `a && b ; rm -f x` exits with rm's status. That turned a failed extraction
    # into a silent success in ale_common's staging, so cleanup is a separate
    # call now and chain() must not reintroduce it.
    assert not POSIX.chain(["tar -xf a", "true"]).rstrip().endswith("; true")
    assert ";" not in POSIX.chain(["tar -xf a", "mkdir b"])


# ------------------------------------------------------------------ commands


def test_make_executable_is_a_posix_only_concept():
    assert "chmod +x" in POSIX.make_executable("/data/software")
    # NTFS has no execute bit; ALE skips this branch on windows too.
    assert WIN.make_executable(r"E:\data\software") is None


def test_unpack_auto_detects_compression_on_both():
    # ale_task.json's task_data_archive is not guaranteed to be gzip, and both
    # GNU tar and bsdtar sniff the format.
    assert "tar -xf" in POSIX.unpack("/a.tar.gz", "/out", remove_archive=False)
    assert "tar.exe -xf" in WIN.unpack(r"E:\a.tar.gz", r"E:\out", remove_archive=False)


def test_posix_unpack_keeps_the_extraction_status_when_it_removes_the_archive():
    script = POSIX.unpack("/a.tar.gz", "/out", remove_archive=True)

    # rc is captured before rm and re-raised after it.
    assert "rc=$?" in script
    assert script.rstrip().endswith("exit $rc")


def test_windows_unpack_keeps_the_extraction_status_too():
    script = WIN.unpack(r"E:\a.tar.gz", r"E:\out", remove_archive=True)

    assert "$rc = $LASTEXITCODE" in script
    assert script.rstrip().endswith("exit $rc")
    assert script.index("$rc = $LASTEXITCODE") < script.index("Remove-Item")


def test_unpack_zip_extracts_flat_into_the_target_on_both():
    # A reference.zip has no wrapper dir, so it expands straight into target.
    # tar cannot read zip on linux -- unzip does; bsdtar (tar.exe) reads it on
    # windows.
    posix = POSIX.unpack_zip("/a.zip", "/out/reference")
    assert "mkdir -p /out/reference" in posix
    assert "unzip -o /a.zip -d /out/reference" in posix

    windows = WIN.unpack_zip(r"E:\a.zip", r"E:\out\reference")
    assert "tar.exe -xf" in windows
    # No self-exit: it runs inside chain(), which does its own error check.
    assert "exit" not in windows


def test_decode_base64_reassembles_chunks_in_name_order():
    posix = POSIX.decode_base64("/data/f.b64.", "/data/f")
    assert "base64 -d > /data/f" in posix

    windows = WIN.decode_base64(r"E:\data\f.b64.", r"E:\data\f")
    # Sorted, or part10 lands before part2 and the file is corrupt.
    assert "Sort-Object Name" in windows
    assert "-Filter 'f.b64.*'" in windows
    assert "FromBase64String" in windows


def test_concat_chunks_reassembles_chunks_in_name_order():
    posix = POSIX.concat_chunks("/data/f.part.", "/data/f")
    assert "cat /data/f.part.* > /data/f" in posix
    # No base64 anywhere: this transport carries bytes, and encoding would cost
    # a third more for nothing.
    assert "base64" not in posix

    windows = WIN.concat_chunks(r"E:\data\f.part.", r"E:\data\f")
    assert "Sort-Object Name" in windows
    assert "FromBase64String" not in windows


def test_concat_chunks_cleanup_cannot_mask_a_failed_join():
    """`&&`, not `;` -- else rm's status is what the caller sees.

    stage_task_data hit exactly this with its own cleanup: a failed extraction
    reported success and the task scored 0 against missing inputs.
    """
    script = POSIX.concat_chunks("/data/f.part.", "/data/f")

    assert "&&" in script
    assert ";" not in script
    assert script.index("cat ") < script.index("rm -f")


def test_concat_chunks_removes_only_the_parts_it_wrote():
    script = POSIX.concat_chunks("/data/f.part.", "/data/f")

    # Never a bare `rm -f /data/f*`, which would take the joined file with it.
    assert "rm -f /data/f.part.*" in script


def test_windows_concat_chunks_streams_rather_than_buffering():
    """The parts exist because the file is large; ReadAllBytes would undo that."""
    script = WIN.concat_chunks(r"E:\data\f.part.", r"E:\data\f")

    assert "CopyTo" in script
    assert "ReadAllBytes" not in script
    # Handles closed on the failure path too, or the file stays locked.
    assert script.count("finally") == 2


def test_dir_exists_or_uses_the_requested_sentinel():
    assert "exit 42" in POSIX.dir_exists_or("/logs", 42)
    assert "exit 42" in WIN.dir_exists_or("/logs", 42)


# ------------------------------------------------------------------ detached


def test_posix_detached_writes_rc_and_a_done_marker():
    job = POSIX.detached("/tmp/harbor_x", "long-job")

    names = [path for path, _ in job.files]
    assert names == ["/tmp/harbor_x/cmd.sh", "/tmp/harbor_x/supervisor.py"]
    assert dict(job.files)["/tmp/harbor_x/cmd.sh"] == "long-job\n"
    assert job.launch.startswith("/usr/bin/python3 ")
    assert " launch " in job.launch
    assert job.make_dir == "install -d -m 0700 /tmp/harbor_x"
    assert "__DONE__" in job.done_check and "__WAIT__" in job.done_check
    assert (
        job.terminate
        == "/usr/bin/python3 /tmp/harbor_x/supervisor.py /tmp/harbor_x stop"
    )
    assert "pkill" not in job.terminate


def test_windows_detached_survives_the_launching_request_ending():
    job = WIN.detached(r"C:\Windows\Temp\harbor_x", "long-job")

    names = [path for path, _ in job.files]
    assert names == [
        r"C:\Windows\Temp\harbor_x\cmd.ps1",
        r"C:\Windows\Temp\harbor_x\wrap.ps1",
    ]
    # Start-Process, not a call: the child must not be a job of the connection
    # that started it, or it dies when the poll request returns.
    assert "Start-Process" in job.launch
    assert "-WindowStyle Hidden" in job.launch
    assert "__DONE__" in job.done_check and "__WAIT__" in job.done_check

    wrapper = dict(job.files)[r"C:\Windows\Temp\harbor_x\wrap.ps1"]
    assert r"C:\Windows\Temp\harbor_x\run.lock" in wrapper
    assert "New-Item -ItemType Directory" in wrapper
    assert "$LASTEXITCODE" in wrapper
    assert job.rc_file == r"C:\Windows\Temp\harbor_x\rc"


def test_detached_result_files_live_under_the_job_dir_on_both():
    for dialect, job_dir in ((POSIX, "/tmp/j"), (WIN, r"C:\Windows\Temp\j")):
        job = dialect.detached(job_dir, "x")
        for path in (job.out_file, job.err_file, job.rc_file):
            assert path.startswith(job_dir), (dialect.os_type, path)


def test_kill_matching_targets_the_job_id_on_both():
    assert "harbor_abc" in POSIX.kill_matching("harbor_abc")
    assert "harbor_abc" in WIN.kill_matching("harbor_abc")


# -------------------------------------------------------------- free space


def test_free_space_check_uses_the_native_idiom():
    posix = POSIX.free_space_at_least("/", 20_000_000_000)
    assert "df -B1 --output=avail" in posix
    assert "-ge 20000000000" in posix

    windows = WIN.free_space_at_least("/logs", 10_000_000_000)
    # Win32_LogicalDisk is per volume, so the harbor path resolves to a drive.
    assert "DeviceID='C:'" in windows
    assert "10000000000" in windows
    assert "exit 1" in windows
