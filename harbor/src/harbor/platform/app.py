"""Local LifeWorld platform: run, browse and score experiments on one machine.

    python -m harbor.platform --repo REPO --state /var/lib/lifeworld \
        --models models.yaml --credentials credentials.env \
        --bundle /path/<sha256>.tar.zst [--engine-image IMG] [--port 8900]

Started by ``scripts/start_platform.sh``. Three workspaces: 实验与运行 (submit
experiments, track live compilation/trial progress, inspect errors/logs and
browse full trajectories), 评测看板 (scores by model and harness) and 模型配置
(the local model gateway's LiteLLM model list). There are no accounts: bind
to 127.0.0.1 (the default) and reach it through an SSH tunnel if remote.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path

from fastapi import Body, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import pages
from .agent_view import IMAGE_NAME, view_conversation, view_index
from .eval_board.board import EvaluationSelection, LocalEvaluationBoard
from .eval_board.ui import evaluation_page as rich_evaluation_page
from .experiments import HARNESSES, ContentRoots, PlatformError, Runner, Settings
from .i18n import LANG_COOKIE, normalize_lang, resolve_lang, t
from .models import ModelCatalog
from .raw_panel import RAW_PANEL_SCRIPT, RAW_PANEL_STYLE
from .shell import LANG_SCRIPT, SHELL_STYLE, THEME_SCRIPT, header

NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def create_app(settings: Settings, content_roots: list[Path]) -> FastAPI:
    from .index import PlatformIndex
    from .trials import TrialStore

    catalog = ModelCatalog(settings.models, settings.credentials)
    content = ContentRoots(content_roots)
    index = PlatformIndex(settings.state / "platform" / "index.sqlite")
    trials = TrialStore(settings.trials_dir, settings.repo / "engine")
    runner = Runner(settings, content, catalog, index=index)
    eval_board = LocalEvaluationBoard(settings.state, trials, runner, index=index)
    runner.on_publish_board = eval_board.add_experiment
    runner.on_delete_board = eval_board.remove_experiment

    def _on_runner_state_change() -> None:
        trials.invalidate()
        eval_board.invalidate_cache()

    runner.on_state_change = _on_runner_state_change

    @asynccontextmanager
    async def lifespan(_):
        settings.trials_dir.mkdir(parents=True, exist_ok=True)
        runner.start()
        yield

    app = FastAPI(title="LifeWorld", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.exception_handler(PlatformError)
    async def platform_error(_, error: PlatformError):
        return JSONResponse({"detail": str(error)}, status_code=error.status_code)

    def _lang(request: Request) -> str:
        return resolve_lang(
            request.query_params.get("lang"),
            request.cookies.get(LANG_COOKIE),
            request.headers.get("accept-language"),
        )

    def html(text: str, request: Request) -> HTMLResponse:
        response = HTMLResponse(text, headers={**NO_STORE, "X-Frame-Options": "SAMEORIGIN"})
        explicit = normalize_lang(request.query_params.get("lang"))
        if explicit:
            response.set_cookie(LANG_COOKIE, explicit, max_age=31536000, path="/", samesite="lax")
        return response

    @app.get("/", include_in_schema=False)
    async def home(request: Request):
        explicit = normalize_lang(request.query_params.get("lang"))
        response = RedirectResponse(f"runs?lang={explicit}" if explicit else "runs")
        if explicit:
            response.set_cookie(LANG_COOKIE, explicit, max_age=31536000, path="/", samesite="lax")
        return response

    # -- pages ----------------------------------------------------------

    @app.get("/runs", response_class=HTMLResponse)
    async def runs_page(request: Request):
        return html(pages.runs_page(_lang(request)), request)

    @app.get("/experiments/new", include_in_schema=False)
    async def submit_page(request: Request):
        from urllib.parse import urlencode

        params: dict[str, str] = {"new": "1"}
        explicit = normalize_lang(request.query_params.get("lang"))
        if explicit:
            params["lang"] = explicit
        exp = request.query_params.get("experiment")
        if exp:
            params["experiment"] = exp
        response = RedirectResponse("../runs?" + urlencode(params))
        if explicit:
            response.set_cookie(LANG_COOKIE, explicit, max_age=31536000, path="/", samesite="lax")
        return response

    @app.get("/evaluate", response_class=HTMLResponse)
    async def evaluate_page(request: Request):
        return html(rich_evaluation_page(_lang(request)), request)

    @app.get("/api/evaluation/meta")
    async def evaluation_meta():
        return await asyncio.to_thread(eval_board.meta)

    @app.get("/api/evaluation/experiments")
    async def evaluation_experiments():
        return await asyncio.to_thread(eval_board.catalog)

    @app.get("/api/evaluation")
    async def evaluation_snapshot():
        return await asyncio.to_thread(eval_board.snapshot)

    @app.put("/api/evaluation")
    async def evaluation_save(payload: EvaluationSelection):
        return await asyncio.to_thread(eval_board.save, payload)

    @app.get("/models", response_class=HTMLResponse)
    async def models_page(request: Request):
        return html(pages.models_page(str(settings.models), str(settings.credentials), _lang(request)), request)

    # -- runs -----------------------------------------------------------

    @app.get("/api/runs")
    async def runs():
        return {"runs": await asyncio.to_thread(trials.summaries)}

    @app.get("/runs/{identifier}", response_class=HTMLResponse)
    async def trial_page(identifier: str, request: Request, attempt: int | None = None):
        lang = _lang(request)

        def render():
            raw_url = (
                f"../../api/runs/{identifier}/attempts/{attempt}/raw"
                if attempt is not None
                else f"../../api/runs/{identifier}/raw"
            )
            page = trials.detail_html(identifier, raw_url, attempt=attempt)
            injected = (
                f'<script>document.documentElement.setAttribute("data-lang","{lang}");</script>'
                + THEME_SCRIPT
                + LANG_SCRIPT
                + f'<base href="{identifier}/"><style>{SHELL_STYLE}'
                + "body{margin:0;background:var(--lw-bg);color:var(--lw-text);font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif}"
                + "body>.lw-topbar{position:sticky;top:0;z-index:200}"
                + "html[data-theme]{--bg:var(--lw-bg);--bg2:var(--lw-surface);--bg3:var(--lw-surface-muted);--border:var(--lw-border);"
                + "--fg:var(--lw-text);--fg2:var(--lw-muted);--fg3:var(--lw-subtle);--sidebar-bg:var(--lw-surface-muted);--topnav-bg:var(--lw-surface);"
                + "--term-bg:var(--lw-code-bg);--term-fg:var(--lw-code-text);--green:var(--lw-success);--red:var(--lw-danger);--amber:var(--lw-warning);"
                + "--blue:var(--lw-accent);--purple:var(--lw-task);--orange:var(--lw-records)}"
                + f"</style><style>{RAW_PANEL_STYLE}</style><script>{RAW_PANEL_SCRIPT}</script>"
            )
            return page.replace("<head>", "<head>" + injected, 1).replace("<body>", "<body>" + header("runs", lang, root_prefix="../../"), 1)

        return html(await asyncio.to_thread(render), request)

    @app.get("/runs/{identifier}/lwassets/{slug}/{name}")
    async def trial_asset(identifier: str, slug: str, name: str, attempt: int | None = None):
        response = await asyncio.to_thread(trials.asset, identifier, name, attempt=attempt)
        response.headers["Cache-Control"] = "no-store"
        return response

    def _read_trial_raw(identifier: str, name: str, lang: str, attempt: int | None = None):
        from .agent_view import image
        import json

        path = trials.resolve(identifier, attempt=attempt)
        if name == "agent-view.json":
            return JSONResponse(view_index(path), headers=NO_STORE)
        if name.startswith("agent-view-") and name.endswith(".json"):
            number = name.removeprefix("agent-view-").removesuffix(".json")
            if not number.isdigit():
                raise PlatformError(t(lang, "err_not_found"), 404)
            return Response(json.dumps(view_conversation(path, int(number)), ensure_ascii=False),
                            media_type="application/json", headers=NO_STORE)
        if IMAGE_NAME.fullmatch(name):
            data, media_type = image(path, name)
            return Response(data, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"})
        if name in {"agent.jsonl", "trajectory.json"}:
            source = path / ("sidecar/agent.jsonl" if name == "agent.jsonl" else "agent/trajectory.json")
            if source.is_symlink() or not source.is_file():
                raise PlatformError(t(lang, "err_not_found"), 404)
            from fastapi.responses import FileResponse

            return FileResponse(source, filename=name, headers=NO_STORE)
        raise PlatformError(t(lang, "err_not_found"), 404)

    @app.get("/api/runs/{identifier}/raw/{name}")
    async def trial_raw(identifier: str, name: str, request: Request, attempt: int | None = None):
        lang = _lang(request)
        return await asyncio.to_thread(_read_trial_raw, identifier, name, lang, attempt)

    @app.get("/api/runs/{identifier}/attempts/{attempt}/raw/{name}")
    async def trial_attempt_raw(identifier: str, attempt: int, name: str, request: Request):
        lang = _lang(request)
        return await asyncio.to_thread(_read_trial_raw, identifier, name, lang, attempt)

    # -- experiments ----------------------------------------------------

    @app.get("/api/experiments/options")
    async def options():
        public_models = await asyncio.to_thread(catalog.public)
        names = [row["name"] for row in public_models]
        def pick(*hints):
            for hint in hints:
                for name in names:
                    if hint in name:
                        return name
            return names[0] if names else ""
        return {
            "models": names,
            "model_details": [
                {
                    "name": row["name"],
                    "credential": row["credential"],
                    "key_set": row["key_set"],
                    "key_env": row["key_env"],
                    "supported_endpoints": row["supported_endpoints"],
                    "provider": row["provider"],
                }
                for row in public_models
            ],
            "harnesses": [{"id": key, "label": value["label"]} for key, value in HARNESSES.items()],
            "defaults": {"actor_model": pick("actor"), "judge_model": pick("evaluator", "judge")},
        }

    @app.get("/api/experiments/sources")
    async def sources():
        return {"package_roots": await asyncio.to_thread(content.list)}

    @app.get("/api/experiments/tasks")
    async def tasks(package_root: str, request: Request, collection: str = ""):
        return {"tasks": await asyncio.to_thread(content.tasks, package_root, collection or None, lang=_lang(request))}

    @app.get("/api/experiments")
    async def groups(limit: int | None = None, cursor: str | None = None):
        items, next_cursor = await asyncio.to_thread(
            runner.groups_page, limit=limit, cursor=cursor
        )
        payload: dict = {"experiments": items}
        if next_cursor is not None:
            payload["next_cursor"] = next_cursor
        return payload

    @app.post("/api/experiments")
    async def submit(request: Request, form: dict = Body(...)):
        return await asyncio.to_thread(runner.submit, form, lang=_lang(request))

    @app.get("/api/experiments/{name}")
    async def group(name: str, request: Request):
        return await asyncio.to_thread(runner.group, name, lang=_lang(request))

    @app.post("/api/experiments/{name}/cancel")
    async def cancel(name: str, request: Request, body: dict | None = Body(default=None)):
        indices = None
        if isinstance(body, dict) and body.get("indices") is not None:
            raw = body["indices"]
            if not isinstance(raw, list) or not all(isinstance(i, int) for i in raw):
                raise PlatformError(t(_lang(request), "err_invalid_config"), 400)
            indices = raw
        return await asyncio.to_thread(runner.cancel, name, indices=indices, lang=_lang(request))

    @app.post("/api/experiments/{name}/retry")
    async def retry(name: str, request: Request, body: dict | None = Body(default=None)):
        indices = None
        if isinstance(body, dict) and body.get("indices") is not None:
            raw = body["indices"]
            if not isinstance(raw, list) or not all(isinstance(i, int) for i in raw):
                raise PlatformError(t(_lang(request), "err_invalid_config"), 400)
            indices = raw
        return await asyncio.to_thread(runner.retry, name, indices=indices, lang=_lang(request))

    @app.post("/api/experiments/{name}/rejudge")
    async def rejudge(name: str, request: Request, body: dict | None = Body(default=None)):
        indices = None
        attempt = None
        if isinstance(body, dict):
            if body.get("indices") is not None:
                raw = body["indices"]
                if not isinstance(raw, list) or not all(isinstance(i, int) for i in raw):
                    raise PlatformError(t(_lang(request), "err_invalid_config"), 400)
                indices = raw
            if body.get("attempt") is not None:
                raw_att = body["attempt"]
                if not isinstance(raw_att, int) or isinstance(raw_att, bool) or raw_att < 1:
                    raise PlatformError(t(_lang(request), "err_invalid_config"), 400)
                attempt = raw_att
        return await asyncio.to_thread(
            runner.rejudge, name, indices=indices, attempt=attempt, lang=_lang(request)
        )

    @app.delete("/api/experiments/{name}")
    async def delete_experiment(name: str, request: Request, delete_trials: bool = True):
        return await asyncio.to_thread(runner.delete, name, delete_trials=delete_trials, lang=_lang(request))

    @app.get("/api/platform/concurrency")
    async def get_concurrency():
        return await asyncio.to_thread(runner.concurrency_state)

    @app.put("/api/platform/concurrency")
    async def put_concurrency(request: Request, body: dict = Body(...)):
        return await asyncio.to_thread(runner.set_concurrency, body, lang=_lang(request))

    @app.patch("/api/experiments/{name}/concurrency")
    async def patch_experiment_concurrency(name: str, request: Request, body: dict = Body(...)):
        if not isinstance(body, dict) or "concurrency" not in body:
            raise PlatformError(t(_lang(request), "err_invalid_config"), 400)
        raw = body["concurrency"]
        if isinstance(raw, bool):
            raise PlatformError(t(_lang(request), "err_invalid_config"), 400)
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise PlatformError("concurrency" + t(_lang(request), "err_must_be_number"), 400) from exc
        return await asyncio.to_thread(runner.set_experiment_concurrency, name, val, lang=_lang(request))

    @app.get("/api/experiments/{name}/cells/{index}/log")
    async def cell_log(name: str, index: int, request: Request, source: str = "cell", tail: int = 400):
        tail = max(50, min(int(tail), 2000))
        return await asyncio.to_thread(runner.log, name, index, tail=tail, source=source, lang=_lang(request))

    # -- models ---------------------------------------------------------

    @app.get("/api/models")
    async def models():
        return {"models": await asyncio.to_thread(catalog.public)}

    @app.post("/api/models")
    async def add_model(request: Request, form: dict = Body(...)):
        return await asyncio.to_thread(catalog.save, form, lang=_lang(request))

    @app.put("/api/models/{name}")
    async def edit_model(name: str, request: Request, form: dict = Body(...)):
        return await asyncio.to_thread(catalog.save, form, original=name, lang=_lang(request))

    @app.delete("/api/models/{name}")
    async def delete_model(name: str, request: Request):
        return await asyncio.to_thread(catalog.delete, name, lang=_lang(request))

    @app.post("/api/models/test")
    async def test_draft_model(request: Request, form: dict = Body(...)):
        return await asyncio.to_thread(catalog.test_draft, form, lang=_lang(request))

    @app.post("/api/models/{name}/test")
    async def test_model(name: str, request: Request):
        return await asyncio.to_thread(catalog.test_connection, name, lang=_lang(request))

    app.state.runner = runner
    app.state.trials = trials
    app.state.evaluation_board = eval_board
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, required=True, help="LifeWorld repository root")
    parser.add_argument("--state", type=Path, default=Path("/var/lib/lifeworld"))
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, help="guest runtime bundle <sha256>.tar.zst")
    parser.add_argument("--engine-image", help="World Engine image (default: scripts/build_engine_image.sh)")
    parser.add_argument("--content-root", type=Path, action="append", default=[],
                        help="extra directory to search for task registries (repeatable)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8900)
    env_max_trials = os.environ.get("LIFEWORLD_MAX_CONCURRENT_TRIALS")
    parser.add_argument(
        "--max-concurrent-trials",
        type=int,
        default=int(env_max_trials) if env_max_trials and env_max_trials.strip() else None,
        help="optional host-wide cap on total concurrent trials across all experiment groups",
    )
    parser.add_argument(
        "--backend-plugin",
        default=os.environ.get("LIFEWORLD_BACKEND_PLUGIN") or None,
        help="optional external trial launcher plugin (entry point name or module.path:ClassName)",
    )
    args = parser.parse_args()

    settings = Settings(repo=args.repo, state=args.state, models=args.models, credentials=args.credentials,
                        bundle=args.bundle, engine_image=args.engine_image,
                        max_concurrent_trials=args.max_concurrent_trials,
                        backend_plugin=args.backend_plugin)
    roots = [args.repo / "examples", args.state / "content", *args.content_root]
    import uvicorn

    print(f"LifeWorld platform: http://{args.host}:{args.port}/", flush=True)
    uvicorn.run(create_app(settings, roots), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
