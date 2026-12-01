import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, time as clock_time, timezone

from argon2.exceptions import VerifyMismatchError
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .db import connect, initialize, passwords
from .plug import CloudPlug, Plug, meter_key, wait_for_scan
from .ssh_host import SSHHost, connection_options
from .automation import Automation, AutomationRule
from .game_control import minecraft_request, run_game_command, stop_game
from .game_catalog import GameInstance, load_catalog, store_catalog
import asyncssh
import anyio

listeners: set[asyncio.Queue] = set()
admin_listeners: set[asyncio.Queue] = set()
game_log_listeners = {}
game_log_tasks = {}
listener_users: dict[asyncio.Queue, int] = {}
log_lines: deque[str] = deque(maxlen=5000)
agent: WebSocket | None = None
pending: dict[str, asyncio.Future] = {}
agent_send_lock = asyncio.Lock()
agent_connect_lock = asyncio.Lock()
state = {"host": "unknown", "minecraft": "unknown", "plug": "unknown"}
logger = logging.getLogger(__name__)
SESSION_REVOKED = 'event: session\ndata: {"status":"revoked"}\n\n'
plug: Plug | None = None
plug_lock = asyncio.Lock()
operation_lock = asyncio.Lock()
current_operation: str | None = None
state_changed = asyncio.Event()
login_attempts: dict[str, list[float]] = {}
start_attempts: dict[int, list[float]] = {}
login_lock = threading.Lock()
cloud_discoveries = {}
ssh_host: SSHHost | None = None
game_instances = {}


def configure_games(host):
    host.games = game_instances
    if any(game["container"] == host.config["container"] for game in game_instances.values()):
        raise ValueError("额外游戏实例不能与 Minecraft 使用同一容器")


def public_games():
    return [*([minecraft_instance()] if minecraft_enabled() else []), *(
        {"id": game["id"], "name": game["name"], "kind": game["kind"], "address": game["address"], "lan_address": game["lan_address"],
         "safe_stop": bool(game["control_port"] and game["control_token"]),
         "command_enabled": bool(game["control_port"] and game["control_token"])}
        for game in game_instances.values()
    )]


def minecraft_enabled():
    return bool(ssh_host.config["container"]) if ssh_host else bool(os.environ.get("MCWEB_AGENT_TOKEN"))


def minecraft_instance():
    return {"id": "minecraft", "name": "Minecraft", "kind": "minecraft",
            "address": state.get("server_address", ""), "lan_address": state.get("server_lan_address", ""),
            "safe_stop": ssh_host is not None, "command_enabled": True}


def set_state(values: dict):
    if any(state.get(key) != value for key, value in values.items()):
        host_changed = "host" in values and state.get("host") != values["host"]
        state.update(values)
        state_changed.set()
        publish("status", state)
        if host_changed and game_log_listeners:
            sync_game_logs()


async def read_plug():
    async with plug_lock:
        if plug is None:
            raise RuntimeError("Smart plug is not configured")
        return await asyncio.to_thread(plug.status)


def update_plug_status(on, **telemetry):
    if on and state.get("shutdown") == "off":
        telemetry["shutdown"] = "none"
    if not on and agent is None and state.get("shutdown") in ("preparing", "poweroff_requested"):
        telemetry["shutdown"] = "off"
        audit(None, "plug_off", "Smart plug reports off after shutdown")
    set_state({"plug": "on" if on else "off", **telemetry})


async def sample_plug():
    async with plug_lock:
        if plug is None:
            return
        try:
            on, watts = await asyncio.to_thread(plug.sample)
        except Exception as exc:
            if state.get("plug") != "unknown":
                logger.warning("Smart plug status failed: %s", type(exc).__name__)
            set_state({"plug": "unknown", "plug_power": None})
            return
        sample = [time.time(), watts] if watts is not None else None
        update_plug_status(on, plug_power=sample)


async def monitor_plug():
    while True:
        await sample_plug()
        await asyncio.sleep(60)


def cleanup_expired():
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
        db.execute("DELETE FROM audit_events WHERE created_at < ?", (time.time() - 90 * 86400,))
        db.execute("DELETE FROM plug_power WHERE sampled_at < ?", (time.time() - 2 * 86400,))


async def maintenance():
    while True:
        await asyncio.to_thread(cleanup_expired)
        await asyncio.sleep(86400)


def publish(event: str, payload: dict, *, admin_only=False):
    message = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    had_admin = bool(admin_listeners)
    for queue in tuple(listeners):
        if admin_only and queue not in admin_listeners:
            continue
        if queue.full():
            close_event_queue(queue)
            continue
        queue.put_nowait(message)
    if had_admin and not admin_listeners:
        asyncio.create_task(sync_log_subscription())


def close_event_queue(queue, event=None):
    listeners.discard(queue)
    admin_listeners.discard(queue)
    if game_log_listeners.pop(queue, None):
        sync_game_logs()
    while not queue.empty():
        queue.get_nowait()
    queue.put_nowait(event)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global plug, state_changed, agent_send_lock, agent_connect_lock, plug_lock, operation_lock, ssh_host
    state_changed = asyncio.Event()
    agent_send_lock = asyncio.Lock()
    agent_connect_lock = asyncio.Lock()
    plug_lock = asyncio.Lock()
    operation_lock = asyncio.Lock()
    initialize()
    minecraft, catalog = load_catalog()
    game_instances.clear()
    game_instances.update(catalog)
    state["server_lan_address"] = minecraft.get("lan_address", os.environ.get("MCWEB_LAN_SERVER_ADDRESS", "192.168.101.41:25565"))
    state["server_address"] = minecraft.get("address", os.environ.get("MCWEB_SERVER_ADDRESS", ""))
    with connect() as db:
        previous = db.execute("SELECT id, kind, status, detail, created_at, instance_id AS instance, failed_step FROM operations ORDER BY created_at DESC LIMIT 1").fetchone()
    state["operation"] = dict(previous) if previous else None
    keys = ("MCWEB_PLUG_IP", "MCWEB_PLUG_TOKEN", "MCWEB_PLUG_MODEL", "MCWEB_PLUG_SWITCH_SIID", "MCWEB_PLUG_SWITCH_PIID")
    with connect() as db:
        cloud_row = db.execute("SELECT did, region, siid, piid, user_id, security, service_token, model FROM cloud_plug WHERE id=1").fetchone()
        row = db.execute("SELECT ip, token, model, siid, piid FROM plug_config WHERE id=1").fetchone()
        if row is None and all(os.environ.get(key) and not os.environ[key].startswith("REPLACE_WITH_") for key in keys):
            db.execute("INSERT INTO plug_config VALUES (1,?,?,?,?,?)", tuple(os.environ[key] for key in keys))
            row = db.execute("SELECT ip, token, model, siid, piid FROM plug_config WHERE id=1").fetchone()
    plug = CloudPlug(**dict(cloud_row)) if cloud_row else Plug(**dict(row)) if row else None
    maintenance_task = asyncio.create_task(maintenance())
    with connect() as db:
        ssh_row = db.execute("SELECT config FROM ssh_host WHERE id=1").fetchone()
    if ssh_row:
        ssh_host = SSHHost(json.loads(ssh_row[0]), state, set_state, ssh_log, current_policy())
        configure_games(ssh_host)
        await ssh_host.start()
    state.update({"ssh_configured": bool(ssh_row), "plug_configured": plug is not None,
                  "game_instances": public_games(),
                  "plug": "unknown", "plug_meter": plug.meter_key if plug else None, "plug_power": None})
    monitor = asyncio.create_task(monitor_plug())
    automation_task = asyncio.create_task(automation.schedule())
    try:
        yield
    finally:
        automation_task.cancel()
        tasks = [automation_task]
        for _, _, task in game_log_tasks.values():
            task.cancel()
            tasks.append(task)
        game_log_tasks.clear()
        if automation.worker and not automation.worker.done():
            automation.worker.cancel()
            tasks.append(automation.worker)
        await asyncio.gather(*tasks, return_exceptions=True)
        if ssh_host:
            await ssh_host.close()
            ssh_host = None
        maintenance_task.cancel()
        await asyncio.gather(maintenance_task, return_exceptions=True)
        if monitor:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        plug = None


app = FastAPI(lifespan=lifespan)


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class SetupAccount(Login):
    password: str = Field(min_length=8, max_length=1024)


class CreateUser(Login):
    role: str = Field(pattern="^(user|admin)$")


class UserUpdate(BaseModel):
    role: str = Field(pattern="^(user|admin)$")
    enabled: bool
    password: str | None = Field(default=None, min_length=8, max_length=1024)


class PasswordChange(BaseModel):
    old_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=8, max_length=1024)


class PolicyUpdate(BaseModel):
    enabled: bool
    day_minutes: int = Field(ge=1, le=1440)
    night_minutes: int = Field(ge=1, le=1440)
    night_start: str = Field(pattern=r"^\d{2}:\d{2}$")
    day_start: str = Field(pattern=r"^\d{2}:\d{2}$")


class PlugConfig(BaseModel):
    ip: str = Field(min_length=1, max_length=255)
    token: str = Field(default="", max_length=128)
    model: str = Field(min_length=1, max_length=255)
    siid: int = Field(ge=1, le=65535)
    piid: int = Field(ge=1, le=65535)


class CloudLogin(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=1024)
    locale: str = Field(pattern="^(cn|de|i2|ru|sg|us)$")


class CloudRegion(BaseModel):
    locale: str = Field(pattern="^(cn|de|i2|ru|sg|us|tw|in)$")


class CloudPlugSelection(BaseModel):
    discovery: str = Field(min_length=1, max_length=128)
    did: str = Field(min_length=1, max_length=128)
    siid: int = Field(ge=1, le=65535)
    piid: int = Field(ge=1, le=65535)


class CommandRequest(BaseModel):
    input: str = Field(min_length=1, max_length=4096)


class CompletionRequest(BaseModel):
    input: str = Field(max_length=4096)
    cursor: int = Field(ge=0, le=4096)


class SSHAddress(BaseModel):
    host: str = Field(min_length=1, max_length=255, pattern=r"^[a-zA-Z0-9.:-]+$")
    port: int = Field(default=22, ge=1, le=65535)


class SSHConfig(SSHAddress):
    username: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")
    password: str = Field(default="", max_length=1024)
    private_key: str = Field(default="", max_length=32768)
    host_key: str = Field(default="", max_length=8192)
    container: str = Field(default="", max_length=128, pattern=r"^([a-zA-Z0-9][a-zA-Z0-9_.-]*)?$")
    mod_port: int = Field(default=8766, ge=1, le=65535)
    mod_token: str = Field(default="", max_length=1024)


async def agent_request(kind: str, data: dict, timeout: float = 10, request_id: str | None = None):
    if ssh_host is not None:
        try:
            return await ssh_host.request(kind, data, timeout)
        except TimeoutError as exc:
            raise HTTPException(504, "SSH 请求超时，执行结果未知") from exc
        except (OSError, RuntimeError, ValueError, asyncssh.Error) as exc:
            raise HTTPException(503, str(exc)) from exc
    peer = agent
    if peer is None:
        raise HTTPException(503, "Server agent is offline")
    if len(pending) >= 64:
        raise HTTPException(503, "Server is busy")
    request_id = request_id or uuid.uuid4().hex
    future = asyncio.get_running_loop().create_future()
    pending[request_id] = future
    try:
        async with agent_send_lock:
            if peer is not agent:
                raise HTTPException(503, "Server agent disconnected")
            try:
                await peer.send_json({"type": kind, "id": request_id, **data})
            except (WebSocketDisconnect, RuntimeError, OSError):
                raise HTTPException(503, "Agent connection lost; command outcome may be unknown")
        try:
            result = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise HTTPException(504, "Request timed out; command outcome may be unknown")
        if "error" in result:
            raise HTTPException(503, result["error"])
        return result
    finally:
        pending.pop(request_id, None)


def user(mc_session: str | None = Cookie(default=None)):
    if not mc_session:
        raise HTTPException(401, "Not authenticated")
    digest = hashlib.sha256(mc_session.encode()).hexdigest()
    with connect() as db:
        row = db.execute("SELECT users.id, username, role, expires_at, csrf_hash FROM sessions JOIN users ON users.id=sessions.user_id WHERE token_hash=? AND expires_at>? AND enabled=1", (digest, time.time())).fetchone()
    if not row:
        raise HTTPException(401, "Session expired")
    return dict(row)


def admin(current=Depends(user)):
    if current["role"] != "admin":
        raise HTTPException(403, "Administrator required")
    return current


def check_origin(request: Request):
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if not host or origin not in (f"http://{host}", f"https://{host}"):
        raise HTTPException(403, "Origin rejected")


def check_csrf(request: Request, current: dict):
    check_origin(request)
    cookie = request.cookies.get("mc_csrf", "")
    token = request.headers.get("x-csrf-token", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token) or not current.get("csrf_hash") or not hmac.compare_digest(cookie, token) or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), current["csrf_hash"]):
        raise HTTPException(403, "CSRF token rejected")


def audit(user_id, action, detail=""):
    with connect() as db:
        db.execute("INSERT INTO audit_events(created_at,user_id,action,detail) VALUES(?,?,?,?)", (time.time(), user_id, action, detail))


def ssh_log(line):
    log_lines.append(line)
    publish("log", {"line": line}, admin_only=True)


@app.get("/api/v1/admin/games")
def get_games(current=Depends(admin)):
    return [
        *([{**minecraft_instance(), "container": ssh_host.config["container"] if ssh_host else "minecraft", "control_port": None}]
          if minecraft_enabled() else []),
        *(
        {**{key: value for key, value in game.items() if key != "control_token"},
         "control_configured": bool(game["control_token"])}
        for game in game_instances.values()
        ),
    ]


@app.put("/api/v1/admin/games")
async def save_games(games: list[GameInstance], request: Request, current=Depends(admin)):
    check_csrf(request, current)
    minecraft = [game for game in games if game.id == "minecraft"]
    if len(minecraft) > 1 or any(game.kind != "minecraft" for game in minecraft):
        raise HTTPException(422, "Minecraft 主实例只能配置一次")
    games = [game for game in games if game.id != "minecraft"]
    if len(games) > 32:
        raise HTTPException(422, "最多配置 32 个额外游戏实例")
    async with operation_lock:
        host = ssh_host
        if current_operation or automation.running or (host and host.shutdown_lock.locked()):
            raise HTTPException(409, "请等待当前电源操作或自动化任务结束")
        if games and not host:
            raise HTTPException(409, "请先保存笔记本 SSH 连接")
        catalog = {}
        containers = {host.config["container"]} if host else set()
        for game in games:
            if game.id in catalog or game.container in containers:
                raise HTTPException(422, "实例 ID 或容器名已被使用")
            item = game.model_dump()
            item["address"] = game.address.strip()
            item["lan_address"] = game.lan_address.strip()
            previous = game_instances.get(game.id)
            if not item["control_token"] and previous and previous["kind"] == game.kind and previous["container"] == game.container:
                item["control_token"] = previous["control_token"]
            if game.kind == "generic" or game.control_port is None:
                item["control_token"] = ""
            elif not item["control_token"]:
                raise HTTPException(422, f"请填写 {game.name} 的控制密钥")
            containers.add(game.container)
            catalog[game.id] = item
        removed = [old for old in game_instances.values() if old["container"] not in containers]
        targets_changed = {key: value["container"] for key, value in catalog.items()} != {
            key: value["container"] for key, value in game_instances.items()
        }
        if removed and (not host or not host.connection):
            raise HTTPException(409, "笔记本离线，无法确认被移除的容器已停止")
        observed = None
        if targets_changed and host and host.connection:
            try:
                observed = await host.container_states()
            except (OSError, RuntimeError, asyncssh.Error) as exc:
                if removed:
                    raise HTTPException(502, "无法确认被移除的容器已停止") from exc
                logger.warning("Could not read container states for updated catalog: %s", type(exc).__name__)
        if observed is not None:
            for old in removed:
                if observed.get(old["container"]) not in (None, "created", "exited"):
                    raise HTTPException(409, f"请先停止 {old['name']} 再移除实例")
        if host and host.shutdown_lock.locked():
            raise HTTPException(409, "正在关机，请稍后再保存")
        primary = minecraft_instance()
        if minecraft:
            primary.update(address=minecraft[0].address.strip(), lan_address=minecraft[0].lan_address.strip())
        store_catalog(primary, catalog)
        game_instances.clear()
        game_instances.update(catalog)
        state.update(server_address=primary["address"], server_lan_address=primary["lan_address"])
        updates = {"game_instances": public_games()}
        if targets_changed:
            updates["instance_containers"] = (
                {key: observed.get(game["container"], "missing") for key, game in catalog.items()}
                if observed is not None and host.connection else {}
            )
        set_state(updates)
        sync_game_logs()
    audit(current["id"], "update_games", f"{len(catalog)} instances")
    return get_games(current)


def connected_game(instance):
    game = game_instances.get(instance)
    if not game:
        raise HTTPException(404, "未配置这个游戏实例")
    if not ssh_host or not ssh_host.connection:
        raise HTTPException(503, "笔记本 SSH 未连接")
    return game, ssh_host


@app.get("/api/v1/admin/games/{instance}/logs")
async def game_logs(instance: str, current=Depends(admin)):
    if instance == "minecraft" and minecraft_enabled():
        return await recent_logs(current)
    game, host = connected_game(instance)
    try:
        lines = await host.game_logs(game)
    except (OSError, RuntimeError, asyncssh.Error) as exc:
        raise HTTPException(502, "无法读取此容器的日志，请检查容器是否存在及 Docker 权限") from exc
    sync_game_logs()
    return {"lines": lines}


def sync_game_logs():
    host = ssh_host
    wanted = {instance: game_instances[instance] for instance in set(game_log_listeners.values())
              if instance in game_instances and host and host.connection and state.get("host") == "online"}
    for instance, (owner, game, task) in tuple(game_log_tasks.items()):
        if owner is not host or game != wanted.get(instance) or task.done():
            task.cancel()
            game_log_tasks.pop(instance)
    for instance, game in wanted.items():
        if instance in game_log_tasks:
            continue
        def emit(line, key=instance):
            message = f"event: game_log\ndata: {json.dumps({'line': line}, ensure_ascii=False)}\n\n"
            for queue, selected in tuple(game_log_listeners.items()):
                if selected == key:
                    if queue.full():
                        close_event_queue(queue)
                    else:
                        queue.put_nowait(message)
        game_log_tasks[instance] = (host, game, asyncio.create_task(host.follow_logs(game, emit)))


@app.post("/api/v1/admin/games/{instance}/commands")
async def game_command(instance: str, data: CommandRequest, request: Request, current=Depends(admin)):
    if instance == "minecraft" and minecraft_enabled():
        return await command(data, request, current)
    check_csrf(request, current)
    game, host = connected_game(instance)
    if not game["control_port"] or not game["control_token"]:
        raise HTTPException(409, "请先在游戏实例设置中配置命令接口")
    audit(current["id"], "game_command", instance)
    try:
        return {"output": await run_game_command(host.connection, game, data.input)}
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:
        logger.warning("Game command failed for %s: %s", instance, type(exc).__name__)
        raise HTTPException(502, "命令接口未响应，请确认游戏已就绪及管理端口映射") from exc


@app.post("/api/v1/admin/games/{instance}/completions")
async def game_completions(instance: str, data: CompletionRequest, request: Request, current=Depends(admin)):
    if instance == "minecraft" and minecraft_enabled():
        return await completions(data, request, current)
    check_csrf(request, current)
    game, host = connected_game(instance)
    if game["kind"] != "minecraft" or not game["control_port"] or not game["control_token"]:
        raise HTTPException(404, "此实例不支持命令补全")
    if data.cursor > len(data.input.encode("utf-16-le")) // 2:
        raise HTTPException(422, "光标超出命令范围")
    try:
        response = await minecraft_request(host.connection, game, "completion", data.model_dump())
    except Exception as exc:
        raise HTTPException(502, "无法读取命令补全，请检查 Command API") from exc
    return {"suggestions": response.get("suggestions", [])}


@app.get("/api/v1/admin/ssh")
def get_ssh_config(current=Depends(admin)):
    with connect() as db:
        row = db.execute("SELECT config FROM ssh_host WHERE id=1").fetchone()
    if not row:
        return None
    config = json.loads(row[0])
    return {key: value for key, value in config.items() if key not in ("password", "private_key", "mod_token")}


async def prepare_ssh_config(data):
    config = data.model_dump()
    with connect() as db:
        row = db.execute("SELECT config FROM ssh_host WHERE id=1").fetchone()
    previous = json.loads(row[0]) if row else {}
    same_host = all(config[key] == previous.get(key) for key in ("host", "port"))
    if same_host and not config["host_key"]:
        config["host_key"] = previous.get("host_key", "")
    if same_host and config["username"] == previous.get("username"):
        for key in ("password", "private_key", "mod_token"):
            if not config[key]:
                config[key] = previous.get(key, "")
    if data.password and not data.private_key:
        config["private_key"] = ""
    if not (config["password"] or config["private_key"]):
        raise HTTPException(422, "请填写 SSH 密码或私钥")
    if config["container"] and not config["mod_token"]:
        raise HTTPException(422, "启用 Minecraft 时请填写 Command API 密钥")
    if not config["host_key"]:
        try:
            key = await asyncio.wait_for(asyncssh.get_server_host_key(config["host"], config["port"], config=None), 15)
            if key is None:
                raise ValueError("Missing host key")
            config["host_key"] = key.export_public_key().decode().strip()
        except (OSError, ValueError, asyncssh.Error, TimeoutError) as exc:
            raise HTTPException(502, "首次连接需要读取主机密钥，请确认笔记本已开机且 SSH 可访问") from exc
    try:
        connection_options(config)
    except (ValueError, asyncssh.Error) as exc:
        raise HTTPException(422, "SSH 私钥或主机密钥格式无效") from exc
    return config


@app.post("/api/v1/admin/ssh/test")
async def test_ssh_config(data: SSHConfig, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    config = await prepare_ssh_config(data)
    try:
        async with asyncssh.connect(**connection_options(config)) as connection:
            container = None
            if config["container"]:
                result = await connection.run("docker inspect --format '{{json .State}}' " + config["container"], check=True, timeout=15)
                container = json.loads(result.stdout)["Status"]
            else:
                await connection.run("docker ps -a --format '{{.Names}}'", check=True, timeout=15)
            poweroff = True
            if config["username"] != "root":
                result = await connection.run("sudo -n -l -- systemctl poweroff", check=False, timeout=10)
                poweroff = result.exit_status == 0
    except asyncssh.HostKeyNotVerifiable as exc:
        raise HTTPException(409, "SSH 主机密钥已变化。若笔记本重装过系统，请在高级设置中更新主机指纹") from exc
    except (OSError, ValueError, KeyError, asyncssh.Error, TimeoutError) as exc:
        raise HTTPException(502, "连接测试失败，请检查 SSH 认证、容器名及 Docker 权限") from exc
    return {"host_key": config["host_key"], "container": container, "poweroff": poweroff}


@app.post("/api/v1/admin/ssh/probe")
async def probe_ssh(data: SSHAddress, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    try:
        key = await asyncio.wait_for(asyncssh.get_server_host_key(data.host, data.port, config=None), 15)
        if key is None:
            raise ValueError("SSH 未返回主机密钥")
        return {"host_key": key.export_public_key().decode().strip(), "fingerprint": key.get_fingerprint()}
    except (OSError, ValueError, asyncssh.Error, TimeoutError) as exc:
        raise HTTPException(502, "无法读取 SSH 主机密钥，请确认笔记本已开机且 SSH 可访问") from exc


@app.put("/api/v1/admin/ssh")
async def save_ssh_config(data: SSHConfig, request: Request, current=Depends(admin)):
    global ssh_host
    check_csrf(request, current)
    async with operation_lock:
        if current_operation or automation.running or (ssh_host and ssh_host.shutdown_lock.locked()):
            raise HTTPException(409, "服务器电源操作进行中，请稍后修改 SSH")
        if agent is not None:
            raise HTTPException(409, "请先停止旧版笔记本代理，再启用 SSH")
        config = await prepare_ssh_config(data)
        if any(game["container"] == config["container"] for game in game_instances.values()):
            raise HTTPException(422, "Minecraft 容器已被额外游戏实例使用")
        if ssh_host:
            previous_container = ssh_host.config["container"]
            if previous_container and previous_container != config["container"]:
                try:
                    containers = await ssh_host.container_states()
                except (OSError, RuntimeError, asyncssh.Error) as exc:
                    raise HTTPException(409, "无法确认原 Minecraft 容器已停止，请保留原配置") from exc
                if containers.get(previous_container) not in (None, "created", "exited"):
                    raise HTTPException(409, "请先停止原 Minecraft 容器再修改配置")
            await ssh_host.close()
        with connect() as db:
            db.execute("INSERT INTO ssh_host VALUES (1,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config", (json.dumps(config),))
        ssh_host = SSHHost(config, state, set_state, ssh_log, current_policy())
        configure_games(ssh_host)
        await ssh_host.start()
        await ssh_host.subscribe_logs(bool(admin_listeners))
        set_state({"ssh_configured": True, "game_instances": public_games()})
    audit(current["id"], "update_ssh", config["host"])
    return {"ok": True}


def current_policy():
    with connect() as db:
        return dict(db.execute("SELECT revision, enabled, day_minutes, night_minutes, night_start, day_start FROM server_policy WHERE id=1").fetchone())


def load_automation():
    with connect() as db:
        row = db.execute("SELECT rule FROM automation_rule WHERE id=1").fetchone()
    return AutomationRule.model_validate_json(row[0]) if row else AutomationRule()


def claim_automation(day):
    with connect() as db:
        return db.execute("UPDATE automation_rule SET last_day=? WHERE id=1 AND last_day IS NOT ?", (day, day)).rowcount == 1


async def wake_automation(host):
    if host.connection:
        return
    async with plug_lock:
        if plug is None:
            raise RuntimeError("请先配置插座")
        if not await asyncio.to_thread(plug.status):
            await asyncio.to_thread(plug.on)
        set_state({"plug": "on", "shutdown": "none"})


automation = Automation(load_automation, claim_automation, lambda: ssh_host, wake_automation, set_state, lambda: current_operation is not None or operation_lock.locked())


@app.get("/api/v1/admin/automation")
def get_automation(current=Depends(admin)):
    return load_automation()


@app.get("/api/v1/admin/automation/log")
async def get_automation_log(current=Depends(admin)):
    if ssh_host is None or ssh_host.connection is None:
        raise HTTPException(503, "笔记本 SSH 未连接")
    try:
        output = await ssh_host.execute("sh", "-c", 'test ! -f "$HOME/.mcweb-maa.log" || tail -c 32768 "$HOME/.mcweb-maa.log"', timeout=10)
    except (OSError, RuntimeError, asyncssh.Error) as exc:
        raise HTTPException(502, "无法读取 MAA 日志") from exc
    return {"output": output}


@app.put("/api/v1/admin/automation")
async def save_automation(data: AutomationRule, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    with connect() as db:
        db.execute("INSERT INTO automation_rule (id,rule) VALUES (1,?) ON CONFLICT(id) DO UPDATE SET rule=excluded.rule", (data.model_dump_json(),))
    return data


@app.post("/api/v1/admin/automation/run")
async def run_automation(request: Request, current=Depends(admin)):
    check_csrf(request, current)
    if not automation.start(load_automation()):
        raise HTTPException(409, "请先配置 SSH，或等待当前任务及电源操作结束")
    return {"ok": True}


@app.get("/api/v1/admin/plug")
def get_plug_config(current=Depends(admin)):
    with connect() as db:
        cloud = db.execute("SELECT did, region, model, siid, piid FROM cloud_plug WHERE id=1").fetchone()
        if cloud:
            return {**dict(cloud), "mode": "cloud"}
        row = db.execute("SELECT ip, model, siid, piid FROM plug_config WHERE id=1").fetchone()
    return {**dict(row), "mode": "local"} if row else None


@app.post("/api/v1/server/plug/refresh")
async def refresh_plug(request: Request, current=Depends(user)):
    check_csrf(request, current)
    try:
        value = await read_plug()
    except Exception as exc:
        set_state({"plug": "unknown", "plug_power": None})
        raise HTTPException(502, "无法读取插座，请检查设备在线状态；米家云模式下可能需要管理员重新扫码") from exc
    update_plug_status(value)
    return {"plug": "on" if value else "off"}


@app.get("/api/v1/server/plug/energy")
async def plug_energy_history(current=Depends(user)):
    async with plug_lock:
        if not isinstance(plug, CloudPlug) or not plug.meter_key:
            return {"supported": False}
        try:
            history = await asyncio.to_thread(plug.daily_energy)
        except Exception as exc:
            logger.warning("Mi Home energy history unavailable: %s", type(exc).__name__)
            raise HTTPException(502, "暂时无法读取米家用电记录，请稍后重试或检查米家云连接") from exc
        return {"supported": True, **history}


@app.put("/api/v1/admin/plug")
async def save_plug_config(data: PlugConfig, request: Request, current=Depends(admin)):
    global plug
    check_csrf(request, current)
    async with operation_lock:
        if current_operation is not None:
            raise HTTPException(409, "服务器电源操作进行中，请稍后修改插座")
        async with plug_lock:
            with connect() as db:
                previous = db.execute("SELECT token FROM plug_config WHERE id=1").fetchone()
                token = data.token or (previous[0] if previous else "")
                if not re.fullmatch(r"[0-9a-fA-F]{32}", token):
                    raise HTTPException(422, "设备 token 必须为 32 位十六进制字符")
                candidate = Plug(data.ip, token, data.model, data.siid, data.piid)
                try:
                    value = await asyncio.to_thread(candidate.status)
                except Exception as exc:
                    detail = str(exc).replace(token, "[REDACTED]")[:300]
                    logger.warning("Smart plug verification failed: %s: %s", type(exc).__name__, detail)
                    raise HTTPException(502, f"无法读取插座：{type(exc).__name__}: {detail}") from exc
                db.execute("INSERT INTO plug_config VALUES (1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET ip=excluded.ip, token=excluded.token, model=excluded.model, siid=excluded.siid, piid=excluded.piid", (data.ip, token, data.model, data.siid, data.piid))
                db.execute("DELETE FROM cloud_plug")
            plug = candidate
            update_plug_status(value, plug_configured=True, plug_meter=meter_key(data.model, "local", data.ip, token), plug_power=None)
    audit(current["id"], "update_plug", data.model)
    return {"ok": True}


@app.put("/api/v1/admin/plug/cloud")
async def save_cloud_plug(data: CloudPlugSelection, request: Request, current=Depends(admin)):
    global plug
    check_csrf(request, current)
    discovery = cloud_discoveries.get(data.discovery)
    if not discovery or discovery["user"] != current["id"] or discovery["expires"] < time.monotonic():
        raise HTTPException(400, "扫码会话已过期，请重新扫码")
    device = discovery["devices"].get(data.did)
    if device is None:
        raise HTTPException(400, "请从扫码结果中选择插座")
    candidate = CloudPlug(data.did, discovery["region"], data.siid, data.piid, *discovery["session"], model=device["model"])
    async with operation_lock:
        if current_operation is not None:
            raise HTTPException(409, "服务器电源操作进行中，请稍后修改插座")
        async with plug_lock:
            try:
                value = await asyncio.to_thread(candidate.status)
            except Exception as exc:
                logger.warning("Cloud plug verification failed: %s", type(exc).__name__)
                raise HTTPException(502, "米家云读取插座失败，请检查设备在线状态或重新扫码") from exc
            with connect() as db:
                db.execute("INSERT INTO cloud_plug VALUES (1,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET did=excluded.did, region=excluded.region, model=excluded.model, siid=excluded.siid, piid=excluded.piid, user_id=excluded.user_id, security=excluded.security, service_token=excluded.service_token", (data.did, discovery["region"], device["model"], data.siid, data.piid, *discovery["session"]))
            plug = candidate
            update_plug_status(value, plug_configured=True, plug_meter=candidate.meter_key, plug_power=None)
    cloud_discoveries.pop(data.discovery, None)
    audit(current["id"], "update_plug_cloud", device["model"])
    return {"ok": True}


@app.post("/api/v1/admin/plug/discover")
async def discover_plugs(data: CloudLogin, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    if request.url.scheme != "https" and request.url.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise HTTPException(400, "米家账号登录需要 HTTPS 或本机访问")
    from miio.cloud import CloudInterface
    try:
        devices = await asyncio.to_thread(CloudInterface(data.username, data.password).get_devices, data.locale)
    except Exception:
        raise HTTPException(502, "米家登录或读取设备失败，请检查账号、地区及验证要求")
    return [{"name": d.name, "ip": d.ip, "token": d.token, "model": d.model} for d in devices.values() if not d.parent_id]


@app.post("/api/v1/admin/plug/qr")
async def discover_plugs_qr(data: CloudRegion, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    from mihome_ctl.connector import QrCodeXiaomiCloudConnector
    from mihome_ctl.core.cloudapi import collect

    async def events():
        connector = QrCodeXiaomiCloudConnector()
        original_request = connector._session.request
        stopped = threading.Event()
        worker = None

        async def run(function, *args):
            nonlocal worker
            worker = asyncio.create_task(asyncio.to_thread(function, *args))
            return await asyncio.shield(worker)

        def bounded_request(method, url, **kwargs):
            if stopped.is_set():
                raise RuntimeError("扫码已取消")
            kwargs.setdefault("timeout", 15)
            return original_request(method, url, **kwargs)

        connector._session.request = bounded_request
        try:
            if not await run(connector.login_step_1):
                raise RuntimeError("无法获取米家登录二维码")
            image = await run(connector._session.get, connector._qr_image_url)
            image.raise_for_status()
            qr = base64.b64encode(image.content).decode("ascii")
            yield f"event: qr\ndata: {json.dumps({'image': qr})}\n\n"
            if not await run(wait_for_scan, connector, stopped) or not await run(connector.login_step_4):
                raise RuntimeError("扫码登录失败或二维码已过期")
            rows = await run(collect, connector, [data.locale])
            devices = [{"name": row["name"], "did": row["did"], "model": row["model"]} for row in rows if row.get("did")]
            now = time.monotonic()
            for key, item in list(cloud_discoveries.items()):
                if item["expires"] < now or item["user"] == current["id"]:
                    cloud_discoveries.pop(key, None)
            if len(cloud_discoveries) >= 32:
                raise RuntimeError("扫码会话过多")
            key = secrets.token_urlsafe(32)
            cloud_discoveries[key] = {"user": current["id"], "expires": now + 600, "region": data.locale, "session": (str(connector.userId), connector._ssecurity, connector._serviceToken), "devices": {device["did"]: device for device in devices}}
            yield f"event: devices\ndata: {json.dumps({'discovery': key, 'devices': devices}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            logger.warning("Xiaomi QR discovery failed: %s", type(exc).__name__)
            yield 'event: error\ndata: {"message":"扫码登录或读取设备失败，请重试并确认米家地区"}\n\n'
        finally:
            stopped.set()
            with anyio.CancelScope(shield=True):
                if worker is not None:
                    await asyncio.gather(worker, return_exceptions=True)
                connector._session.close()

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/v1/admin/policy")
def get_policy(current=Depends(admin)):
    return {**current_policy(), "applied_revision": state.get("policy_revision"), "effective_enabled": state.get("policy_enabled", False)}


@app.put("/api/v1/admin/policy")
async def set_policy(data: PolicyUpdate, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    try:
        night = clock_time.fromisoformat(data.night_start)
        day = clock_time.fromisoformat(data.day_start)
    except ValueError:
        raise HTTPException(422, "Invalid time")
    if night <= day:
        raise HTTPException(422, "Night interval must cross midnight")
    with connect() as db:
        db.execute("UPDATE server_policy SET revision=revision+1, enabled=?, day_minutes=?, night_minutes=?, night_start=?, day_start=? WHERE id=1", (data.enabled, data.day_minutes, data.night_minutes, data.night_start, data.day_start))
    policy = current_policy()
    audit(current["id"], "update_policy", json.dumps(policy))
    try:
        response = await agent_request("set_policy", {"policy": policy})
        applied = response.get("applied", False)
    except HTTPException:
        applied = False
    return {**policy, "applied": applied}


def update_operation(operation_id: str, status: str, detail: str, *, failed_step=None):
    previous = state.get("operation") or {}
    if previous.get("id") == operation_id and previous.get("status") == status and previous.get("detail") == detail:
        return
    with connect() as db:
        db.execute("UPDATE operations SET status=?, detail=?, updated_at=?, failed_step=? WHERE id=?",
                   (status, detail, time.time(), failed_step, operation_id))
        row = db.execute("SELECT id, kind, status, detail, created_at, instance_id AS instance, failed_step FROM operations WHERE id=?", (operation_id,)).fetchone()
    record = dict(row)
    set_state({"operation": record})
    if ssh_host is not None:
        ssh_host.changed.set()


def create_operation(current, kind, detail, action, instance=None):
    global current_operation
    operation_id = uuid.uuid4().hex
    now = time.time()
    with connect() as db:
        db.execute("INSERT INTO operations(id,user_id,kind,status,detail,created_at,updated_at,instance_id) VALUES(?,?,?,?,?,?,?,?)",
                   (operation_id, current["id"], kind, "running", detail, now, now, instance))
        db.execute("INSERT INTO audit_events(created_at,user_id,action,detail) VALUES(?,?,?,?)",
                   (now, current["id"], action, json.dumps({"id": operation_id, "instance": instance})))
    current_operation = operation_id
    set_state({"operation": {"id": operation_id, "kind": kind, "status": "running", "detail": detail,
                             "created_at": now, "instance": instance}})
    return operation_id


async def run_start(operation_id: str, instance: str = "minecraft"):
    global current_operation
    stage = "检查笔记本和插座"
    try:
        with connect() as db:
            requested_at = db.execute("SELECT created_at FROM operations WHERE id=?", (operation_id,)).fetchone()[0]
        if state["host"] == "online" and ssh_host is None:
            if state["minecraft"] != "ready":
                if state.get("container") in ("exited", "created"):
                    update_operation(operation_id, "running", "正在启动 Minecraft 容器")
                    await agent_request("start_container", {}, 30)
                elif state.get("container") != "running":
                    raise RuntimeError("无法确认 Minecraft 容器状态，请检查主机")
        elif state["host"] != "online":
            update_operation(operation_id, "running", "正在确认插座状态")
            powered = await read_plug()
            if powered and ssh_host is None:
                raise RuntimeError("插座仍在供电且主机状态未知，请检查主机")
            if not powered:
                set_state({"plug": "off"})
                update_operation(operation_id, "running", "正在开启插座")
                async with plug_lock:
                    await asyncio.to_thread(plug.on)
                if ssh_host is not None:
                    ssh_host.wake_not_before = time.monotonic() + 20
                    set_state({"ssh_error": None, "mod_error": None})
            set_state({"plug": "on", "shutdown": "none"})
        deadline = asyncio.get_running_loop().time() + 900
        if ssh_host is not None:
            while state["host"] != "online" or ssh_host.connection is None:
                stage = "等待笔记本 SSH"
                update_operation(operation_id, "running", "正在等待笔记本启动并开放 SSH")
                state_changed.clear()
                await asyncio.wait_for(state_changed.wait(), max(0, deadline - asyncio.get_running_loop().time()))
            game = game_instances.get(instance)
            container = game["container"] if game else ssh_host.config["container"]
            name = game["name"] if game else "Minecraft"
            stage = f"启动 {name} 容器"
            update_operation(operation_id, "running", f"正在启动 {name}")
            info = await ssh_host.inspect(container)
            if info["State"]["Status"] in ("exited", "created"):
                await ssh_host.execute("docker", "start", container)
                info = await ssh_host.inspect(container)
            if info["State"]["Status"] != "running":
                raise RuntimeError(f"{name} 容器未进入运行状态，请检查容器日志")
            if game:
                await ssh_host.refresh_games()
                update_operation(operation_id, "complete", f"{name} 容器已运行")
                return
        while state["minecraft"] != "ready":
            if state.get("container") == "exited" and state.get("container_started_at"):
                try:
                    started_at = datetime.fromisoformat(state["container_started_at"].replace("Z", "+00:00"))
                except ValueError:
                    raise RuntimeError("Docker 返回了无效的容器启动时间")
                if started_at >= datetime.fromtimestamp(requested_at, timezone.utc):
                    raise RuntimeError(f"Minecraft 容器已退出，退出码：{state.get('container_exit_code')}，请检查日志")
            if state["host"] == "online":
                stage = "等待 Minecraft 就绪"
                detail = "主机已上线，正在等待 Minecraft 就绪"
            else:
                stage = "等待笔记本 SSH"
                detail = "正在等待笔记本启动并开放 SSH"
            update_operation(operation_id, "running", detail)
            state_changed.clear()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError
            await asyncio.wait_for(state_changed.wait(), remaining)
        update_operation(operation_id, "complete", "服务器可以加入")
    except TimeoutError:
        hint = {
            "等待笔记本 SSH": state.get("ssh_error") or "请确认笔记本已启动，并能从 NAS 访问 SSH 端口。",
            "等待 Minecraft 就绪": state.get("mod_error") or "请检查 Minecraft 容器日志和 command-api 状态。",
        }.get(stage, "请检查插座状态或目标容器日志。")
        logger.warning("Server start timed out during %s", stage)
        failed_step = {"等待笔记本 SSH": "host", "等待 Minecraft 就绪": "loading"}.get(stage, "container" if stage.endswith("容器") else "plug")
        update_operation(operation_id, "failed", f"{stage}超时。{hint}", failed_step=failed_step)
    except Exception as exc:
        logger.warning("Server start failed: %s", exc)
        update_operation(operation_id, "failed", str(exc) or "启动超时")
    finally:
        current_operation = None


async def run_shutdown(operation_id: str):
    global current_operation
    try:
        set_state({"shutdown": "preparing", "shutdown_error": None})
        update_operation(operation_id, "running", "正在通知玩家并关闭服务器")
        await agent_request("shutdown_manual", {}, 15)
        deadline = asyncio.get_running_loop().time() + 1200
        while True:
            if state.get("shutdown") == "failed":
                raise RuntimeError(state.get("shutdown_error") or "关机未完成")
            if state.get("shutdown") == "host_retained":
                update_operation(operation_id, "complete", "Minecraft 已停服，其他游戏仍需笔记本保持开机")
                break
            if ssh_host is not None and state.get("host") != "online" and state.get("shutdown") == "poweroff_requested":
                update_operation(operation_id, "complete", "主机已离线，插座状态会自动更新")
                break
            if state.get("shutdown") == "off" and state.get("plug") == "off":
                update_operation(operation_id, "complete", "插座已断电")
                break
            if state.get("host") != "online":
                detail = "主机已离线，等待插座自动断电"
            else:
                detail = "正在通知玩家并关闭服务器"
            update_operation(operation_id, "running", detail)
            state_changed.clear()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("等待插座断电超时，请检查设备")
            await asyncio.wait_for(state_changed.wait(), remaining)
    except Exception as exc:
        logger.warning("Server shutdown failed: %s", exc)
        update_operation(operation_id, "failed", str(exc) or "关机超时")
        if state.get("host") == "online":
            set_state({"shutdown": "failed", "shutdown_error": str(exc)})
    finally:
        current_operation = None


async def run_instance_stop(operation_id, instance, host, game):
    global current_operation
    name = game["name"] if game else "Minecraft"
    try:
        async with host.shutdown_lock:
            update_operation(operation_id, "running", f"正在保存并停止 {name}")
            before = await host.inspect(game["container"] if game else host.config["container"])
            host.check_stoppable(before)
            if game:
                await stop_game(host.connection, game)
            else:
                await host.mod_request("shutdown_manual", {}, 75)
            await host.wait_stopped(before)
            if game:
                await host.refresh_games()
            else:
                await host.refresh_container()
            update_operation(operation_id, "complete", f"{name} 已安全停止")
    except Exception as exc:
        logger.warning("Instance stop failed for %s: %s", instance, type(exc).__name__)
        detail = str(exc) if isinstance(exc, RuntimeError) else "未能确认安全停服，请检查管理接口和容器日志"
        update_operation(operation_id, "failed", detail)
    finally:
        current_operation = None


async def run_host_poweroff(operation_id, host):
    global current_operation
    try:
        async with host.shutdown_lock:
            update_operation(operation_id, "running", "正在复核主机上的游戏实例")
            blockers = await host.poweroff()
            if blockers:
                raise RuntimeError(f"笔记本保持开机，以下实例仍在运行或状态未知：{'、'.join(blockers)}")
            update_operation(operation_id, "complete", "已请求笔记本关机，插座状态会自动更新")
    except Exception as exc:
        logger.warning("Host poweroff failed: %s", type(exc).__name__)
        if state.get("shutdown") == "poweroff_requested":
            set_state({"shutdown": "failed"})
        update_operation(operation_id, "failed", str(exc) if isinstance(exc, RuntimeError) else "无法确认主机可安全关机")
    finally:
        current_operation = None


@app.post("/api/v1/admin/host/poweroff")
async def poweroff_host(request: Request, current=Depends(admin)):
    check_csrf(request, current)
    async with operation_lock:
        host = ssh_host
        if not host or not host.connection:
            raise HTTPException(503, "笔记本 SSH 未连接")
        if not (host.config["container"] or game_instances):
            raise HTTPException(409, "尚未配置受管游戏实例，无法确认主机可安全关机")
        if current_operation or automation.running or host.shutdown_lock.locked():
            raise HTTPException(409, "已有其他电源操作或自动化任务进行中")
        operation_id = create_operation(current, "poweroff", "准备关机", "poweroff_host")
        asyncio.create_task(run_host_poweroff(operation_id, host))
        return {"id": operation_id}


@app.post("/api/v1/admin/games/{instance}/stop")
async def stop_instance(instance: str, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    async with operation_lock:
        host = ssh_host
        if instance == "minecraft" and minecraft_enabled():
            game = None
            if not host or not host.mod:
                raise HTTPException(503, "Minecraft 安全停服需要 SSH 和 Command API 已连接")
        else:
            game, host = connected_game(instance)
            if not game["control_port"] or not game["control_token"]:
                raise HTTPException(409, "此实例未配置安全停服接口")
        if current_operation or automation.running or host.shutdown_lock.locked():
            raise HTTPException(409, "已有其他电源操作或自动化任务进行中")
        operation_id = create_operation(current, "stop", "准备停服", "stop_instance", instance)
        asyncio.create_task(run_instance_stop(operation_id, instance, host, game))
        return {"id": operation_id}


@app.post("/api/v1/admin/server/shutdown")
async def stop_server(request: Request, current=Depends(admin)):
    check_csrf(request, current)
    async with operation_lock:
        if not minecraft_enabled():
            raise HTTPException(404, "未配置 Minecraft 实例")
        if automation.running:
            raise HTTPException(409, "MAA 正在运行，暂不能关机")
        if current_operation:
            raise HTTPException(409, "Another lifecycle operation is in progress")
        if state.get("host") != "online" or state.get("minecraft") != "ready" or plug is None:
            raise HTTPException(409, "Host, Minecraft, or smart plug is unavailable")
        operation_id = create_operation(current, "shutdown", "准备关机", "shutdown", "minecraft")
        asyncio.create_task(run_shutdown(operation_id))
        return {"id": operation_id}


@app.post("/api/v1/server/start")
async def start_server(request: Request, instance: str = "minecraft", current=Depends(user)):
    check_csrf(request, current)
    async with operation_lock:
        if instance == "minecraft" and not minecraft_enabled():
            raise HTTPException(404, "未配置 Minecraft 实例")
        if instance != "minecraft" and (instance not in game_instances or ssh_host is None):
            raise HTTPException(404, "未配置这个游戏实例")
        if ssh_host is not None and ssh_host.shutdown_lock.locked():
            raise HTTPException(409, "正在停服，请稍后再启动")
        if automation.running and state.get("host") != "online":
            raise HTTPException(409, "MAA 正在唤醒笔记本，请等 SSH 上线后再开服")
        if state.get("shutdown") in ("preparing", "poweroff_requested"):
            raise HTTPException(409, "Server is shutting down; wait for the plug to turn off")
        if current_operation:
            active = state.get("operation") or {}
            if active.get("id") != current_operation or active.get("kind") != "start" or active.get("instance") != instance:
                raise HTTPException(409, "已有其他开关机操作进行中")
            return {"id": current_operation}
        now_monotonic = time.monotonic()
        recent = [value for value in start_attempts.get(current["id"], []) if value > now_monotonic - 60]
        if len(recent) >= 3:
            raise HTTPException(429, "Too many start requests")
        recent.append(now_monotonic)
        start_attempts[current["id"]] = recent
        if state.get("shutdown") == "failed":
            set_state({"shutdown": "none", "shutdown_error": None})
        operation_id = create_operation(current, "start", "准备启动", "start", instance)
        asyncio.create_task(run_start(operation_id, instance))
        return {"id": operation_id}


@app.get("/api/v1/operations/{operation_id}")
def get_operation(operation_id: str, current=Depends(user)):
    with connect() as db:
        row = db.execute("SELECT id, kind, status, detail, created_at, updated_at, instance_id AS instance, failed_step FROM operations WHERE id=?", (operation_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Operation not found")
    return dict(row)


@app.post("/api/v1/games/{instance}/start")
async def start_game_instance(instance: str, request: Request, current=Depends(user)):
    return await start_server(request, instance, current)


@app.post("/api/v1/admin/commands")
async def command(data: CommandRequest, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    request_id = uuid.uuid4().hex
    command_text = data.input
    for secret in (os.environ.get("MCWEB_AGENT_TOKEN"), plug.token if plug else None):
        if secret:
            command_text = command_text.replace(secret, "[REDACTED]")
    audit(current["id"], "command", json.dumps({"id": request_id, "input": command_text}, ensure_ascii=False))
    try:
        result = await agent_request("command", data.model_dump(), request_id=request_id)
    except HTTPException as exc:
        audit(current["id"], "command_result", json.dumps({"id": request_id, "status": "unknown" if exc.status_code in (503, 504) else "failed"}))
        raise
    audit(current["id"], "command_result", json.dumps({"id": request_id, "status": "completed"}))
    return result


@app.post("/api/v1/admin/completions")
async def completions(data: CompletionRequest, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    if data.cursor > len(data.input.encode("utf-16-le")) // 2:
        raise HTTPException(422, "Cursor exceeds input length")
    return await agent_request("completion", data.model_dump())


def create_session(account, response):
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    with connect() as db:
        db.execute("INSERT INTO sessions(token_hash,user_id,expires_at,csrf_hash) VALUES(?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), account["id"], time.time() + 86400, hashlib.sha256(csrf.encode()).hexdigest()))
    secure = os.environ.get("MCWEB_SECURE_COOKIE") == "true"
    response.set_cookie("mc_session", token, httponly=True, samesite="lax", secure=secure, max_age=86400)
    response.set_cookie("mc_csrf", csrf, samesite="lax", secure=secure, max_age=86400)
    return {key: account[key] for key in ("id", "username", "role")}


@app.get("/api/v1/setup")
def setup_status():
    with connect() as db:
        return {"required": db.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone() is None}


@app.post("/api/v1/setup")
def setup_account(data: SetupAccount, request: Request, response: Response):
    check_origin(request)
    with connect() as db:
        if db.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone():
            raise HTTPException(409, "管理员已经创建，请直接登录")
    password_hash = passwords.hash(data.password)
    with connect() as db:
        try:
            result = db.execute("INSERT INTO users(username,password_hash,role) SELECT ?,?,'admin' WHERE NOT EXISTS (SELECT 1 FROM users WHERE role='admin')", (data.username, password_hash))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "用户名已存在，请换一个名称") from exc
        if result.rowcount != 1:
            raise HTTPException(409, "管理员已经创建，请直接登录")
        account = dict(db.execute("SELECT id,username,role FROM users WHERE id=?", (result.lastrowid,)).fetchone())
    audit(account["id"], "setup")
    return create_session(account, response)


@app.post("/api/v1/auth/login")
def login(data: Login, request: Request, response: Response):
    check_origin(request)
    now = time.monotonic()
    with login_lock:
        if len(login_attempts) >= 4096 and data.username not in login_attempts:
            for key in list(login_attempts):
                if not login_attempts[key] or login_attempts[key][-1] < now - 300:
                    del login_attempts[key]
            if len(login_attempts) >= 4096:
                raise HTTPException(429, "Too many login attempts")
        attempts = [entry for entry in login_attempts.get(data.username, []) if entry > now - 300]
        if len(attempts) >= 5:
            raise HTTPException(429, "Too many login attempts")
        attempts.append(now)
        login_attempts[data.username] = attempts
    with connect() as db:
        row = db.execute("SELECT * FROM users WHERE username=? AND enabled=1", (data.username,)).fetchone()
        try:
            valid = row is not None and passwords.verify(row["password_hash"], data.password)
        except VerifyMismatchError:
            valid = False
        if not valid:
            audit(None, "login_failed", data.username)
            raise HTTPException(401, "Invalid credentials")
    with login_lock:
        login_attempts.pop(data.username, None)
    audit(row["id"], "login")
    return create_session(row, response)


@app.post("/api/v1/auth/logout")
async def logout(request: Request, response: Response, mc_session: str = Cookie(), current=Depends(user)):
    check_csrf(request, current)
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(mc_session.encode()).hexdigest(),))
    response.delete_cookie("mc_session")
    response.delete_cookie("mc_csrf")
    disconnect_user(current["id"])
    audit(current["id"], "logout")
    return {"ok": True}


@app.get("/api/v1/auth/me")
def me(current=Depends(user)):
    return {key: current[key] for key in ("id", "username", "role", "expires_at")}


@app.get("/api/v1/server/status")
def status(current=Depends(user)):
    return state


@app.post("/api/v1/admin/users")
def create_user(data: CreateUser, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    if len(data.password) < 8:
        raise HTTPException(422, "密码至少需要 8 位")
    with connect() as db:
        try:
            db.execute("INSERT INTO users(username,password_hash,role) VALUES(?,?,?)", (data.username, passwords.hash(data.password), data.role))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Username already exists")
    audit(current["id"], "create_user", data.username)
    return {"ok": True}


@app.get("/api/v1/admin/users")
def list_users(current=Depends(admin)):
    with connect() as db:
        rows = db.execute("SELECT id, username, role, enabled FROM users ORDER BY username").fetchall()
    return {"users": [dict(row) for row in rows]}


def disconnect_user(user_id: int):
    for queue, owner in tuple(listener_users.items()):
        if owner == user_id:
            close_event_queue(queue, SESSION_REVOKED)


@app.put("/api/v1/admin/users/{user_id}")
async def update_user(user_id: int, data: UserUpdate, request: Request, current=Depends(admin)):
    check_csrf(request, current)
    password_hash = await asyncio.to_thread(passwords.hash, data.password) if data.password else None
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        target = db.execute("SELECT id, username, role, enabled FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(404, "User not found")
        if target["role"] == "admin" and target["enabled"] and (data.role != "admin" or not data.enabled):
            count = db.execute("SELECT count(*) FROM users WHERE role='admin' AND enabled=1").fetchone()[0]
            if count <= 1:
                raise HTTPException(409, "Cannot disable the last administrator")
        db.execute("UPDATE users SET role=?, enabled=?, password_hash=COALESCE(?, password_hash) WHERE id=?", (data.role, data.enabled, password_hash, user_id))
        changed = target["role"] != data.role or bool(target["enabled"]) != data.enabled or password_hash is not None
        if changed:
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    if changed:
        disconnect_user(user_id)
    audit(current["id"], "update_user", target["username"])
    return {"ok": True}


@app.post("/api/v1/auth/password")
async def change_password(data: PasswordChange, request: Request, current=Depends(user)):
    check_csrf(request, current)
    with connect() as db:
        row = db.execute("SELECT password_hash FROM users WHERE id=?", (current["id"],)).fetchone()
        try:
            valid = await asyncio.to_thread(passwords.verify, row["password_hash"], data.old_password)
        except VerifyMismatchError:
            valid = False
        if not valid:
            raise HTTPException(400, "Incorrect password")
        new_hash = await asyncio.to_thread(passwords.hash, data.new_password)
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (new_hash, current["id"]))
        db.execute("DELETE FROM sessions WHERE user_id=?", (current["id"],))
    disconnect_user(current["id"])
    audit(current["id"], "change_password")
    return {"ok": True}


@app.get("/api/v1/events")
async def events(request: Request, logs: bool = False, game_log: str = "", current=Depends(user)):
    queue = asyncio.Queue(maxsize=128)
    snapshot = f"event: status\ndata: {json.dumps(state)}\n\n"
    listeners.add(queue)
    listener_users[queue] = current["id"]
    is_admin = current["role"] == "admin" and (logs or (game_log == "minecraft" and minecraft_enabled()))
    async def stream():
        try:
            if is_admin and queue in listeners:
                admin_listeners.add(queue)
                await sync_log_subscription()
            if game_log in game_instances and current["role"] == "admin" and queue in listeners:
                game_log_listeners[queue] = game_log
                sync_game_logs()
            if queue in listeners and time.time() < current["expires_at"]:
                yield snapshot
            while True:
                remaining = current["expires_at"] - time.time()
                if remaining <= 0:
                    yield 'event: session\ndata: {"status":"expired"}\n\n'
                    break
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=min(20, remaining))
                except TimeoutError:
                    if remaining > 20:
                        yield ": heartbeat\n\n"
                    continue
                if message == SESSION_REVOKED:
                    yield message
                    break
                if message is None:
                    break
                if queue not in listeners:
                    continue
                if time.time() < current["expires_at"]:
                    yield message
        finally:
            listeners.discard(queue)
            listener_users.pop(queue, None)
            if game_log_listeners.pop(queue, None):
                sync_game_logs()
            if is_admin:
                admin_listeners.discard(queue)
                await sync_log_subscription()
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def sync_log_subscription():
    if ssh_host is not None:
        await ssh_host.subscribe_logs(bool(admin_listeners))
        return
    peer = agent
    if peer is not None:
        async with agent_send_lock:
            if peer is agent:
                try:
                    await peer.send_json({"type": "logs_subscribe", "enabled": bool(admin_listeners)})
                except (WebSocketDisconnect, RuntimeError, OSError):
                    logger.info("Agent disconnected while changing log subscription")
@app.get("/api/v1/admin/logs")
async def recent_logs(current=Depends(admin)):
    if ssh_host is not None:
        await ssh_host.subscribe_logs(bool(admin_listeners))
    return {"lines": list(log_lines)[-500:]}


@app.get("/api/v1/admin/audit")
def audit_log(current=Depends(admin)):
    with connect() as db:
        rows = db.execute("SELECT audit_events.id, created_at, users.username, action, detail FROM audit_events LEFT JOIN users ON users.id=audit_events.user_id ORDER BY audit_events.id DESC LIMIT 200").fetchall()
    return {"events": [dict(row) for row in rows]}


@app.websocket("/internal/v1/agent")
async def agent_socket(ws: WebSocket):
    global agent
    expected = os.environ.get("MCWEB_AGENT_TOKEN", "")
    supplied = ws.headers.get("authorization", "")
    if not expected or not hmac.compare_digest(supplied, "Bearer " + expected):
        await ws.close(code=1008)
        return
    async with agent_connect_lock:
        if agent is not None or ssh_host is not None or game_instances:
            await ws.close(code=1008)
            return
        await ws.accept()
        agent = ws
    try:
        async with agent_send_lock:
            await ws.send_json({"type": "set_policy", "policy": current_policy()})
            if admin_listeners:
                await ws.send_json({"type": "logs_subscribe", "enabled": True})
        while True:
            message = await ws.receive_json()
            if message.get("type") == "status" and isinstance(message.get("data"), dict):
                incoming = message["data"]
                phase = incoming.get("shutdown")
                if phase in ("preparing", "failed", "poweroff_requested") and phase != state.get("shutdown"):
                    audit(None, "shutdown_" + phase, str(incoming.get("shutdown_kind", "unknown"))[:32])
                set_state(message["data"])
            elif message.get("type") == "response":
                future = pending.get(message.get("id"))
                if future is not None and not future.done():
                    future.set_result(message)
            elif message.get("type") == "log" and isinstance(message.get("line"), str):
                line = message["line"][:4096]
                for secret in (os.environ.get("MCWEB_AGENT_TOKEN"), plug.token if plug else None):
                    if secret:
                        line = line.replace(secret, "[REDACTED]")
                log_lines.append(line)
                publish("log", {"line": line}, admin_only=True)
    except WebSocketDisconnect:
        pass
    finally:
        agent = None
        for future in tuple(pending.values()):
            if not future.done():
                future.set_result({"error": "Agent disconnected; command outcome may be unknown"})
        set_state({"host": "unknown", "host_boot_id": None, "container": "unknown", "container_exit_code": None, "container_started_at": None, "minecraft": "unknown", "minecraft_version": None, "forge_version": None, "neoforge_version": None, "mod_version": None, "online": None, "max_players": None, "players": [], "uptime_seconds": None, "mspt": None, "tps": None, "memory_used": None, "memory_max": None, "host_cpu": None, "host_memory_used": None, "host_memory_max": None, "boot_id": None, "activity_version": None, "idle_since": None, "policy_revision": None, "policy_enabled": False})


static_dir = os.environ.get("MCWEB_STATIC_DIR")
if static_dir:
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")
