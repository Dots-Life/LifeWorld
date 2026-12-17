"""Explicit author probe using a real Task, Engine Pod and isolated native guest.

This is a workload measurement, not an agent trial or a substitute actor. The
normal product interfaces submit a dossier and query its asynchronous review.
All business time is driven by the production NativeProvider/WorldPort pair.
"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import time
import uuid


async def receive_with_health(process, sampler):
    pending = asyncio.create_task(process.receive())
    try:
        done, _ = await asyncio.wait(
            (pending, sampler), return_when=asyncio.FIRST_COMPLETED
        )
        if sampler in done:
            sampler.result()
            raise RuntimeError("Author status sampler stopped unexpectedly")
        return pending.result()
    finally:
        if not pending.done():
            pending.cancel()
        # Retrieve a simultaneous transport failure too; the health error is
        # still primary when both are ready, with no abandoned receive task.
        await asyncio.gather(pending, return_exceptions=True)


async def run(args):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor.models.task.task import Task
    from harbor.models.trial.paths import TrialPaths

    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    task = Task(args.task)
    kwargs = json.loads(args.trial_config.read_text())["environment"]["kwargs"]
    assembly = json.loads(args.assembly_report.read_text())
    assert Path(assembly["task_dir"]).resolve() == args.task.resolve()
    # Freeze author inputs before slow provisioning, and retain identities so
    # a later comparison cannot accidentally mix different task/workload cuts.
    workload = args.workload.read_bytes()
    profile = args.profile.read_bytes()
    kwargs.update(assembly["environment_kwargs"])
    run_id = "v24-task-wait-" + uuid.uuid4().hex
    kwargs.update(
        run_id=run_id,
        engine_image=args.engine_image,
        native_bundle={"url": args.bundle_url, "sha256": args.bundle_sha256},
        engine_task_total_max_bytes=args.task_max_bytes,
    )
    for role in ("actor_model_service", "judge_model_service"):
        kwargs[role].update(model="deepseek-v4.1-flash", protocol="openai")
    paths = TrialPaths(trial_dir=args.output / "owner")
    paths.trial_dir.mkdir()
    env = LifeWorldCuaEnvironment(
        task.paths.environment_dir,
        "author-task-wait",
        run_id,
        paths,
        task.config.environment,
        **kwargs,
    )
    env.bind_world_model_services()
    report = {
        "scope": "real R21 Task / Engine Pod / isolated native guest; author workload",
        "run_id": run_id,
        "engine_image": args.engine_image,
        "bundle_sha256": args.bundle_sha256,
        "task_sha256": hashlib.sha256(
            (args.task / "lifeworld-build.json").read_bytes()
        ).hexdigest(),
        "engine_task_sha256": hashlib.sha256(
            (Path(assembly["engine_dir"]) / "task.json").read_bytes()
        ).hexdigest(),
        "workload_sha256": hashlib.sha256(workload).hexdigest(),
        "profile_sha256": hashlib.sha256(profile).hexdigest(),
        "duration_sec": args.duration,
        "poll_interval_sec": args.poll_interval,
        "samples": [],
    }

    def save(name, value):
        (args.output / name).write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        )

    async def sample():
        while True:
            await asyncio.sleep(10)
            status = await env._native.status()
            report["samples"].append({"host_ns": time.monotonic_ns(), "native": status})
            report["samples"] = report["samples"][-360:]
            save("progress.json", report)
            # Calendar liveness does not establish Actor health. Abort the
            # author workload on the same owned failures as a formal trial.
            await env._require_world_runtime()

    process = None
    sampler = None
    error = None
    setup_started = time.monotonic()
    try:
        await env.start(False)
        report["setup_host_sec"] = time.monotonic() - setup_started
        report["carrier"] = {"instance": env._instance_id, "endpoint": env.endpoint}
        save("setup.json", report)
        await env.before_agent()
        sampler = asyncio.create_task(sample())
        process = await env.open_native_process(
            ["/usr/bin/python3", "-u", "-c", workload.decode()],
            {"DISPLAY": ":0", "XAUTHORITY": "/home/user/.Xauthority"},
            "/home/user",
            log_dir=paths.agent_dir / "wait-workload",
            episode_primary=True,
        )
        pending = bytearray()
        async with asyncio.timeout(args.timeout):
            while True:
                chunk = await receive_with_health(process, sampler)
                if getattr(chunk, "kind", None) == "exit":
                    assert chunk.returncode == 0, chunk
                    report["exit_world_time_ns"] = chunk.world_time_ns
                    break
                pending.extend(chunk.data)
                rows = []
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    rows.append(json.loads(line))
                async with process.clock.operation(
                    "author-output:" + str(chunk.receipt)
                ):
                    await process.acknowledge(chunk.receipt)
                    for row in rows:
                        phase = row["phase"]
                        save(phase + ".json", row)
                        if phase == "ready":
                            settings = {
                                "profile": json.loads(profile),
                                "duration": args.duration,
                                "poll_interval": args.poll_interval,
                            }
                            receipt = await process.send(
                                (json.dumps(settings) + "\n").encode()
                            )
                            await env.complete_native_bootstrap(process, receipt)
                        elif phase == "prepared":
                            report["before"] = await env._native.status()
                            save(
                                "world-before.json",
                                await env._engine.request_privileged(
                                    "GET", "/persisted-state"
                                ),
                            )
                            report["wait_started_host_ns"] = time.monotonic_ns()
                            await process.send(b"WAIT\n")
                            print(
                                "Real task review submitted; unified waiting begins",
                                flush=True,
                            )
                        elif phase == "done":
                            report["wait_host_sec"] = (
                                time.monotonic_ns() - report["wait_started_host_ns"]
                            ) / 1e9
                            report["workload"] = row
                            report["after"] = await env._native.status()
                if chunk.eof:
                    exited = await process.wait_exit()
                    assert exited.returncode == 0, exited
                    report["exit_world_time_ns"] = exited.world_time_ns
                    break
        await process.close()
        process = None
        await env._require_world_runtime()
        save(
            "world-after.json",
            await env._engine.request_privileged("GET", "/persisted-state"),
        )
        report["completed"] = True
    except BaseException as caught:
        error = caught
        report["error"] = {"type": type(caught).__name__, "message": str(caught)}
        raise
    finally:
        if sampler:
            sampler.cancel()
            try:
                await sampler
            except asyncio.CancelledError:
                pass
            except Exception as sampling_error:
                report["sampling_error"] = {
                    "stage": "sampler",
                    "type": type(sampling_error).__name__,
                    "message": str(sampling_error),
                }
                if error:
                    error.add_note(
                        f"Status sampling failed: {type(sampling_error).__name__}"
                    )
        for label, action in (
            ("process", process.close if process else None),
            ("environment", lambda: env.stop(delete=True)),
        ):
            if action is None:
                continue
            try:
                await action()
            except Exception as cleanup_error:
                report.setdefault("cleanup_errors", []).append(
                    {
                        "stage": label,
                        "type": type(cleanup_error).__name__,
                        "message": str(cleanup_error),
                    }
                )
                if error:
                    error.add_note(
                        f"{label} cleanup failed: {type(cleanup_error).__name__}"
                    )
        report["host_total_sec"] = time.monotonic() - setup_started
        save("result.json", report)
    if report.get("cleanup_errors"):
        raise RuntimeError("Author probe cleanup failed; inspect result.json")
    print(
        json.dumps(
            {
                key: report.get(key)
                for key in ("completed", "wait_host_sec", "host_total_sec")
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "task",
        "assembly-report",
        "trial-config",
        "output",
        "workload",
        "profile",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("engine-image", "bundle-url", "bundle-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--duration", type=float, default=600)
    parser.add_argument("--poll-interval", type=float, default=45)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--task-max-bytes", type=int, default=128 * 1024 * 1024)
    asyncio.run(run(parser.parse_args()))
