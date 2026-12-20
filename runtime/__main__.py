"""Serves one released version: python -m runtime, run from the version's own folder.

Everything comes from the environment; the process holds no model keys, only the world's app token.
"""

import importlib.util
import os
from pathlib import Path

import httpx
import uvicorn

from runtime.app import Runtime, create_app
from runtime.contract import Reading
from runtime.executor import Services
from runtime.state import RuntimeState
from runtime.world import WorldClient


def load(path: Path):
    spec = importlib.util.spec_from_file_location("product_module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    env = os.environ
    desk = httpx.AsyncClient(timeout=60, headers={"authorization": f"Bearer {env['READ_TOKEN']}"})

    async def reader(text: str) -> Reading | None:
        try:
            answer = (await desk.post(env["READ_URL"], json={"text": text})).json()
        except (httpx.HTTPError, ValueError):
            return None
        return Reading.model_validate(answer["reading"]) if answer.get("reading") else None

    world = WorldClient(env["WORLD_URL"], env["WORLD_TOKEN"], timeout_s=30)
    runtime = Runtime(
        load(Path(env.get("MODULE", "app/module.py"))),
        Services(world, env["PRODUCT_ID"]),
        reader,
        RuntimeState(Path(env["STATE_DB"])),
        version=env["VERSION"],
        work_budget_s=float(env.get("WORK_BUDGET_S", "60")),
    )
    uvicorn.run(create_app(runtime), host="127.0.0.1", port=int(env["PORT"]), log_level="warning")


if __name__ == "__main__":
    main()
