# SPDX-License-Identifier: AGPL-3.0
"""Run this source checkout with its matching Windows runtime on loopback."""

import argparse
import json
import os
import shutil
from contextlib import asynccontextmanager
from importlib import import_module
from importlib.metadata import distribution
from pathlib import Path

from openviking.service.super_memory_embedder import (
    DEFAULT_E5_MODEL,
    download_local_e5_model,
    find_local_e5_model,
)


def install_native_runtime(repo):
    installed = Path(distribution("openviking").locate_file("openviking"))
    for relative, pattern in (("lib", "ragfs_python*.pyd"), ("storage/vectordb/engine", "*.pyd")):
        target = repo / "openviking" / relative
        target.mkdir(parents=True, exist_ok=True)
        for source in (installed / relative).glob(pattern):
            if not (target / source.name).exists():
                shutil.copy2(source, target / source.name)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=19433)
    parser.add_argument("--data-directory", type=Path, required=True)
    parser.add_argument("--model-config", type=Path)
    parser.add_argument("--local-embedding-model", type=Path)
    parser.add_argument("--no-local-embedding", action="store_true")
    parser.add_argument("--download-local-embedding", action="store_true")
    args = parser.parse_args()
    root = args.data_directory.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    model = (
        json.loads(args.model_config.read_text(encoding="utf-8-sig")) if args.model_config else {}
    )
    if args.model_config and not model.get("vlm"):
        parser.error("--model-config requires an OpenViking vlm object")

    # The upstream dev server validates both providers at startup. In explicit
    # capture mode the unused provider URLs stay on this server and return 404.
    offline_provider = {
        "provider": "openai",
        "model": "disabled",
        "api_key": "unused-local-placeholder",
        "api_base": f"http://127.0.0.1:{args.port}/_disabled-provider/v1",
    }

    embedding = model.get("embedding") or {}
    config = {
        "storage": {
            "workspace": str(root / "data"),
            "agfs": {"backend": "local"},
            "vectordb": {"backend": "local"},
        },
        "server": {
            "host": "127.0.0.1",
            "port": args.port,
            "super_memory_enabled": True,
            "super_memory_model_extraction": bool(args.model_config),
        },
        "enable_watch_scheduler": False,
        "enable_default_resources": False,
        "vlm": model.get("vlm") or offline_provider,
        "embedding": embedding or {"dense": {**offline_provider, "dimension": 2048}},
    }
    local_model = args.local_embedding_model
    if local_model is None and not args.no_local_embedding:
        local_model = find_local_e5_model(root)
        if local_model is None and args.download_local_embedding:
            local_model = download_local_e5_model(root / "models" / DEFAULT_E5_MODEL["id"])
        if local_model is not None:
            try:
                import_module("onnxruntime")
                import_module("numpy")
            except (ImportError, OSError):
                local_model = None
    if local_model is not None:
        config["server"]["super_memory_local_embedding_model"] = str(
            local_model.expanduser().resolve()
        )
        semantic = "local onnx"
    else:
        semantic = "provider" if embedding.get("hybrid") or embedding.get("dense") else "lexical"
    # Keep provider credentials in their original config file. The launcher only
    # needs a non-secret path for upstream configuration discovery.
    marker = root / "local.conf"
    marker.write_text(
        json.dumps({"storage": config["storage"], "server": config["server"]}), encoding="utf-8"
    )
    os.environ["OPENVIKING_CONFIG_FILE"] = str(marker)
    repo = Path(__file__).resolve().parent.parent
    install_native_runtime(repo)
    studio = repo / "web-studio" / "dist"
    if (studio / "index.html").is_file():
        os.environ.setdefault("OPENVIKING_WEB_STUDIO_DIR", str(studio))

    import uvicorn

    from openviking.server.app import create_app
    from openviking.server.config import load_server_config
    from openviking.server.dependencies import get_service
    from openviking.server.identity import RequestContext, Role
    from openviking_cli.session.user_id import UserIdentifier
    from openviking_cli.utils.config.open_viking_config import (
        OpenVikingConfig,
        set_openviking_config,
    )

    set_openviking_config(OpenVikingConfig.from_dict(config))
    app = create_app(config=load_server_config(str(marker)))
    app.state.codex_history_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    app.state.codex_history_origin = f"http://127.0.0.1:{args.port}"
    server_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with server_lifespan(application) as state:
            # Studio verifies a connection by listing viking://. Make the local
            # directories available without triggering default vector indexing.
            ctx = RequestContext(UserIdentifier.the_default_user(), Role.ROOT)
            filesystem = get_service().viking_fs
            await filesystem.mkdir("viking://resources", exist_ok=True, ctx=ctx)
            await filesystem.mkdir(f"viking://user/{ctx.user.user_id}", exist_ok=True, ctx=ctx)
            yield state

    app.router.lifespan_context = lifespan
    mode = "model extraction" if args.model_config else "explicit"
    print(f"OpenViking Super Memory: http://127.0.0.1:{args.port} ({mode}, semantic: {semantic})", flush=True)
    if os.environ.get("OPENVIKING_WEB_STUDIO_DIR"):
        print(f"OpenViking Studio: http://127.0.0.1:{args.port}/studio/super-memory", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
