"""Offline Xvfb corrections reject unknown or corrupted image inputs."""

import hashlib
import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "xvfb_correction",
    Path(__file__).parents[1] / "harbor/native_guest/xvfb_event_copy_patch.py",
)
correction = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(correction)


def fixture_manifest():
    before = b"pinned-operand"
    after = b"pinned-correct"
    return (
        before,
        after,
        {
            "schema_id": "lifeworld.native_xvfb_correction",
            "id": "test-only",
            "upstream_commit": "test-only",
            "upstream_binary_sha256": hashlib.sha256(before).hexdigest(),
            "patched_binary_sha256": hashlib.sha256(after).hexdigest(),
            "replacements": [
                {"offset": 7, "before": b"operand".hex(), "after": b"correct".hex()}
            ],
        },
    )


def test_rejects_unknown_input_and_does_not_mutate_it():
    before, _, manifest = fixture_manifest()
    damaged = before[:-1] + b"!"
    with pytest.raises(ValueError, match="pinned correction input"):
        correction.apply_patch_bytes(damaged, manifest)
    assert damaged == b"pinned-operan!"


def test_backport_is_idempotent_and_rejects_wrong_instruction():
    before, after, manifest = fixture_manifest()
    corrected, receipt = correction.apply_patch_bytes(before, manifest)
    assert corrected == after
    assert correction.apply_patch_bytes(corrected, manifest)[0] == corrected
    assert receipt["patched_binary_sha256"] == hashlib.sha256(after).hexdigest()
    manifest["replacements"][0]["offset"] = 0
    with pytest.raises(ValueError, match="instruction differs"):
        correction.apply_patch_bytes(before, manifest)


def test_rejects_a_wrong_output_lock():
    before, _, manifest = fixture_manifest()
    manifest["patched_binary_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="output digest differs"):
        correction.apply_patch_bytes(before, manifest)


@pytest.mark.parametrize('event_type', [2, 3, 4, 5, 6])
@pytest.mark.parametrize('size', [128, 133, 512, 3008])
def test_real_xserver_header_copies_every_field_and_no_guard_bytes(event_type, size):
    # Xserver's header is uchar, enum(int), int length, CARD32 time. The enum
    # at +4 is intentionally different from length at +8; the rejected patch
    # that copied the enum must fail this test with a short event.
    import ctypes
    import faulthandler
    import json
    import mmap
    import os
    import platform
    import resource
    import signal
    if platform.machine() != 'x86_64' or not hasattr(os, 'fork'):
        pytest.skip('pinned Xvfb executable is x86_64 Linux')

    class EventHeader(ctypes.Structure):
        _fields_ = [('header', ctypes.c_ubyte), ('type', ctypes.c_int),
                    ('length', ctypes.c_int), ('time', ctypes.c_uint32),
                    ('deviceid', ctypes.c_int), ('sourceid', ctypes.c_int)]

    assert EventHeader.type.offset == 4 and EventHeader.length.offset == 8
    header = bytes(EventHeader(255, event_type, size, 123456, 7, 13))
    manifest = json.loads(Path(SPEC.origin).with_name('xvfb-event-copy-patch.json').read_text())
    count, copy = [bytes.fromhex(r['after']) for r in manifest['replacements']]

    def run(count_code, copy_code):
        pid = os.fork()
        if pid == 0:
            faulthandler.disable()
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            source = mmap.mmap(-1, 8192, prot=mmap.PROT_READ | mmap.PROT_WRITE)
            base = ctypes.addressof(ctypes.c_char.from_buffer(source))
            payload = header + bytes((i * 17 + 3) % 256 for i in range(size-len(header)))
            source[4096-size:4096] = payload
            assert ctypes.CDLL(None).mprotect(ctypes.c_void_p(base+4096), 4096, 0) == 0
            target = (ctypes.c_ubyte * 4096)(*([0xa7] * 4096))
            code = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            code.write(bytes.fromhex('f30f1efa534889f3') + count_code + copy_code + bytes.fromhex('5bc3'))
            entry = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(ctypes.addressof(ctypes.c_char.from_buffer(code)))
            entry(ctypes.addressof(target), base+4096-size)
            os._exit(0 if bytes(target[:size]) == payload and all(v == 0xa7 for v in target[size:]) else 2)
        _, status = os.waitpid(pid, 0)
        return status

    # Actual instructions from the manifest, no implementation mirror setting
    # an invented length field at the same offset as the patch.
    result = run(count, copy)
    assert os.WIFEXITED(result) and os.WEXITSTATUS(result) == 0
    rejected = run(bytes.fromhex('8b4b049090'), copy)
    assert os.WIFEXITED(rejected) and os.WEXITSTATUS(rejected) == 2
    old = run(bytes.fromhex('b982010000'), bytes.fromhex('f348a5'))
    assert os.WIFSIGNALED(old) and os.WTERMSIG(old) == signal.SIGSEGV
