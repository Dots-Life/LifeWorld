"""Structured build diagnostics; never emitted on the agent's application channel."""

from contextlib import contextmanager, nullcontext
import json
import sys

from .packaging import PackageBuildError

STAGES = {
    "task-input": "输入与依赖检查",
    "software-build": "软件构建",
    "world-assembly": "世界与数据装配",
    "world-initialization": "运行时初始化",
    "opening-history": "开场历史执行",
    "handoff-validation": "交接与验收引用检查",
    "interface-validation": "应用接口与页面检查",
    "artifact-validation": "产物完整性检查",
}


def emit(stage, status, *, event="build-stage", **metrics):
    print(
        json.dumps(
            {
                "event": event,
                "stage": stage,
                "title": STAGES[stage],
                "status": status,
                **metrics,
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
        flush=True,
    )


@contextmanager
def build_stage(stage):
    from .opening_progress import OpeningProgress

    emit(stage, "started")
    try:
        with (
            OpeningProgress(emit)
            if stage == "opening-history"
            else nullcontext() as progress
        ):
            yield progress
    except Exception as error:
        # A nested history failure belongs to history, not its enclosing initializer.
        if getattr(error, "stage", None) in STAGES and error.stage != stage:
            raise
        emit(stage, "failed")
        raise PackageBuildError(str(error), stage=stage) from error
    emit(stage, "completed")
