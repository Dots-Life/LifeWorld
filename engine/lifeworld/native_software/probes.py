"""Real file operations used by the isolated image builder, never a fake tool."""

import json
from pathlib import Path


BLENDER_SCRIPT = """import bpy
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.mesh.primitive_cube_add(size=2)
cube=bpy.context.object
cube.name='Package capability check'
bpy.ops.object.camera_add(location=(4,-4,3))
camera=bpy.context.object
from mathutils import Vector
camera.rotation_euler=(Vector((0,0,0))-camera.location).to_track_quat('-Z','Y').to_euler()
bpy.context.scene.camera=camera
bpy.ops.object.light_add(type='AREA',location=(2,-3,4))
bpy.context.object.data.energy=500
scene=bpy.context.scene
scene.render.engine='CYCLES'
scene.cycles.device='CPU'
scene.cycles.samples=1
scene.render.resolution_x=32
scene.render.resolution_y=32
scene.render.resolution_percentage=100
scene.render.filepath='/tmp/native-software-check/render.png'
bpy.ops.wm.save_as_mainfile(filepath='/tmp/native-software-check/check.blend')
bpy.ops.render.render(write_still=True)
bpy.ops.wm.open_mainfile(filepath='/tmp/native-software-check/check.blend',load_ui=False)
assert bpy.data.objects['Package capability check'].type=='MESH'
"""


def probe(root, package, execute):
    """execute must drop to the ordinary guest UID in an isolated build root."""
    stage = Path(root) / "tmp/native-software-check"
    stage.mkdir(mode=0o777)
    stage.chmod(0o777)
    try:
        if package["probe"] == "ffmpeg":
            version = version_line(
                execute("/usr/bin/ffmpeg", "-version"), "ffmpeg version "
            )
            execute(
                "/usr/bin/ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=32x32:rate=2",
                "-t",
                "1",
                "-threads",
                "1",
                "-c:v",
                "mpeg4",
                "/tmp/native-software-check/check.mp4",
            )
            data = json.loads(
                execute(
                    "/usr/bin/ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-of",
                    "json",
                    "/tmp/native-software-check/check.mp4",
                )
            )
            stream = data["streams"][0]
            if (stream["width"], stream["height"], stream["codec_name"]) != (
                32,
                32,
                "mpeg4",
            ):
                raise ValueError("FFmpeg real encode/decode probe failed")
        else:
            version = version_line(execute("/usr/bin/blender", "--version"), "Blender ")
            (stage / "check.py").write_text(BLENDER_SCRIPT)
            execute(
                "/usr/bin/blender",
                "--background",
                "--factory-startup",
                "--disable-autoexec",
                "-t",
                "1",
                "--python-exit-code",
                "1",
                "--python",
                "/tmp/native-software-check/check.py",
            )
            if (
                not (stage / "render.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
                or (stage / "check.blend").stat().st_size < 100
            ):
                raise ValueError("Blender real CPU render/save/reopen probe failed")
        if package["version"] not in version.split():
            # Distro FFmpeg appends its package release to the upstream version.
            if not any(
                word.startswith(package["version"] + "-") for word in version.split()
            ):
                raise ValueError(
                    "native software executable version differs from its package"
                )
        return {"version_output": version, "cpu_file_probe": "passed"}
    finally:
        import shutil

        shutil.rmtree(stage)


def version_line(output, prefix):
    rows = [row for row in output.splitlines() if row.startswith(prefix)]
    if len(rows) != 1:
        raise ValueError("native software omitted its unique version identity")
    return rows[0]
