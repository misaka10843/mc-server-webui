import json
import os
from typing import Literal

from pydantic import BaseModel, Field

from .db import connect


class GameInstance(BaseModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(min_length=1, max_length=80)
    container: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
    kind: Literal["minecraft", "generic", "zomboid", "terraria"] = "generic"
    address: str = Field(default="", max_length=255, pattern=r"^[^\r\n]*$")
    lan_address: str = Field(default="", max_length=255, pattern=r"^[^\r\n]*$")
    control_port: int | None = Field(default=None, ge=1, le=65535)
    control_token: str = Field(default="", max_length=512)


def load_catalog():
    with connect() as db:
        saved = db.execute("SELECT config FROM game_catalog WHERE id=1").fetchone()
    items = json.loads(saved[0] if saved else os.environ.get("MCWEB_GAME_INSTANCES", "[]"))
    games = {}
    containers = set()
    minecraft = {}
    for item in items:
        if item.get("id") == "minecraft":
            minecraft = item
            continue
        game = GameInstance.model_validate(item)
        if game.id in games or game.container in containers:
            raise ValueError("游戏实例 ID 和容器名必须唯一")
        games[game.id] = game.model_dump()
        containers.add(game.container)
    return minecraft, games


def store_catalog(minecraft, games):
    with connect() as db:
        db.execute("INSERT INTO game_catalog VALUES (1,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config",
                   (json.dumps([minecraft, *games.values()], ensure_ascii=False),))
