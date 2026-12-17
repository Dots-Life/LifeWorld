"""A diagnostic producer failure must be observed and preserved before cleanup."""

import base64
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from lifeworld.time_runtime.daemon import NativeGuestDaemon, NativeGuestService
from lifeworld.time_runtime.process import ExitReceipt
from tests.probes import native_stdio_batch_probe
from tests.test_native_guest_daemon import EPOCH, FixtureGuest


@pytest.mark.asyncio
async def test_probe_observes_early_exit_and_archives_gui_error_before_close(tmp_path):
    guest = FixtureGuest()
    open_process = guest.open_native_process
    diagnostic = b"original GUI fixture failure detail\n"

    async def failing_producer(*args, **kwargs):
        channel = await open_process(*args, **kwargs)
        send = channel.send

        async def input_then_fail(data):
            receipt = await send(data)
            encoded = {
                "gui.log": {
                    "data_b64": base64.b64encode(diagnostic).decode(),
                    "original_bytes": len(diagnostic), "truncated": False,
                }
            }
            (channel.log_dir / "stderr.txt").write_text(
                "LIFEWORLD_GUI_FIXTURE_EVIDENCE " + json.dumps(encoded) + "\n"
            )
            channel.exit.set_result(ExitReceipt(EPOCH + 30, 30, 17, EPOCH + 31))
            return receipt

        channel.send = input_then_fail
        return channel

    guest.open_native_process = failing_producer

    async def factory():
        return guest

    service = NativeGuestService(factory, run_id="probe-failure", evidence_root=tmp_path / "evidence")
    daemon = NativeGuestDaemon(service, token="a" * 32, cua_token="b" * 32)
    addresses = await daemon.listen(private_port=0, cua_port=0)
    shape = tmp_path / "shape.json"
    shape.write_text(json.dumps({"chunks": []}))
    import harbor

    # Exclude optional SDK imports from the early-exit protocol deadline.
    __import__("harbor.environments.lifeworld.native_client")
    __import__("harbor_cua.stdio_transport")
    args = SimpleNamespace(
        output=tmp_path / "controller", url="http://%s:%d" % addresses["private"],
        run_id="probe-failure", shape=shape, gui_load=False, gui_seconds=60,
        fragment_delay=.075,
        harbor_root=Path(harbor.__file__).resolve().parents[2],
    )
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="exited before control_request: 17"):
            await native_stdio_batch_probe.controller(args)
        assert time.monotonic() - started < 5
        report = json.loads((args.output / "report.json").read_text())
        assert report["producer_early_exit"]["returncode"] == 17
        assert report["native_close"] is True
        assert (args.output / "gui-failure-artifacts/gui.log").read_bytes() == diagnostic
        assert report["raw_evidence"]["stderr.txt"]["bytes"] > len(diagnostic)
        assert (args.output / "stdout.jsonl").is_file()
        assert (args.output / "stdout.timing.jsonl").is_file()
    finally:
        await daemon.close()
