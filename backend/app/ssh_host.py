import asyncio
import json
import logging
import shlex
import time
import uuid
from datetime import datetime, time as clock_time, timedelta
from zoneinfo import ZoneInfo

import asyncssh
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from mc_agent.idle import IdlePolicy, IdleTracker

logger = logging.getLogger(__name__)
MOD_FIELDS = ("minecraft", "minecraft_version", "forge_version", "neoforge_version", "mod_version",
              "online", "max_players", "players", "boot_id", "activity_version", "uptime_seconds",
              "mspt", "tps", "memory_used", "memory_max")
DISCONNECTED_MOD = {**dict.fromkeys(MOD_FIELDS), "minecraft": "unknown", "players": []}


def connection_options(config):
    keys = [asyncssh.import_private_key(config["private_key"])] if config.get("private_key") else None
    return dict(host=config["host"], port=config["port"], username=config["username"],
                password=config.get("password") or None, client_keys=keys,
                known_hosts=([asyncssh.import_public_key(config["host_key"])], [], []),
                agent_path=None, agent_identities=None, x509_trusted_certs=None,
                x509_trusted_cert_paths=None, config=None, connect_timeout=10, login_timeout=15,
                keepalive_interval=15, keepalive_count_max=3)


class SSHHost:
    def __init__(self, config, state, update, log, policy):
        self.config = config
        self.state = state
        self.update = update
        self.log = log
        self.policy = policy
        self.connection = None
        self.mod = None
        self.pending = {}
        self.tasks = []
        self.log_task = None
        self.want_logs = False
        self.shutdown_task = None
        self.shutdown_lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.automation_active = False
        self.games = {}
        self.wake_not_before = 0
        self.apply_policy(policy)

    def publish(self, values):
        self.update(values)
        self.changed.set()

    def apply_policy(self, policy):
        if self.shutdown_lock.locked():
            raise RuntimeError("关机进行中，请稍后修改策略")
        self.policy = policy
        self.publish({"policy_revision": policy["revision"], "policy_enabled": bool(policy["enabled"]),
                      "idle_policy": {**policy, "timezone": "Asia/Hong_Kong"},
                      "shutdown": "none", "shutdown_error": None})

    async def start(self):
        self.tasks = [asyncio.create_task(self.run()), asyncio.create_task(self.idle_scheduler())]

    async def close(self):
        if self.mod:
            await self.mod.close()
        tasks = self.tasks + [task for task in (self.log_task, self.shutdown_task) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.connection:
            self.connection.close()
            await self.connection.wait_closed()

    async def execute(self, *args, timeout=30):
        if self.connection is None:
            raise ConnectionError("SSH 尚未连接")
        result = await self.connection.run(shlex.join(args), check=False, timeout=timeout)
        if result.exit_status != 0:
            raise RuntimeError("SSH 命令执行失败：" + result.stderr.strip()[:300])
        return result.stdout.strip()

    async def inspect(self, name=None):
        data = json.loads(await self.execute("docker", "inspect", "--format", "{{json .}}", name or self.config["container"]))
        return data

    async def refresh_container(self):
        data = await self.inspect()
        details = data["State"]
        self.publish({"container": details["Status"], "container_exit_code": details["ExitCode"], "container_started_at": details["StartedAt"]})
        return data

    async def container_states(self):
        raw = await self.execute("docker", "ps", "-a", "--format", "{{.Names}} {{.State}}", timeout=10)
        return dict(line.split(maxsplit=1) for line in raw.splitlines())

    async def refresh_games(self):
        states = await self.container_states()
        self.publish({"instance_containers": {key: states.get(game["container"], "missing") for key, game in self.games.items()}})
        return states

    async def run(self):
        delay = 1
        last_failure = None
        while True:
            remaining = self.wake_not_before - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)
                continue
            phase = "SSH 连接"
            try:
                async with asyncssh.connect(**connection_options(self.config)) as connection:
                    self.connection = connection
                    boot = await self.execute("cat", "/proc/sys/kernel/random/boot_id")
                    self.publish({"host": "online", "host_boot_id": boot, "ssh_error": None})
                    delay = 1
                    phase = "维持 SSH 和 Docker 事件连接"
                    async with asyncio.TaskGroup() as group:
                        if self.config["container"]:
                            group.create_task(self.watch_minecraft(connection))
                        group.create_task(self.watch_container())
                        group.create_task(self.watch_connection(connection))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, asyncssh.PermissionDenied):
                    reason = "认证被拒绝，请检查 SSH 用户名及密码或私钥。"
                elif isinstance(exc, asyncssh.HostKeyNotVerifiable):
                    reason = "主机密钥不匹配，请确认笔记本身份后重新保存连接。"
                elif isinstance(exc, PermissionError):
                    reason = "WebUI 容器被拒绝访问本地资源，请检查容器用户的文件权限。"
                elif isinstance(exc, (TimeoutError, OSError)):
                    errno_hint = f"（系统错误 {exc.errno}）" if exc.errno is not None else ""
                    reason = f"NAS 到笔记本的连接失败{errno_hint}，请检查笔记本是否在线、IP 和 SSH 端口。"
                else:
                    reason = f"连接中断（{type(exc).__name__}）。"
                operation = self.state.get("operation") or {}
                waiting = (phase == "SSH 连接" and isinstance(exc, OSError) and not isinstance(exc, PermissionError)
                           and (self.state.get("plug") == "off" or
                                operation.get("kind") == "start" and operation.get("status") == "running"))
                if not waiting:
                    failure = (phase, reason)
                    if last_failure != failure:
                        logger.warning("SSH host connection unavailable during %s: %s", phase, reason)
                    last_failure = failure
                    self.publish({"ssh_error": f"{phase}失败。{reason}"})
            finally:
                self.connection = None
                self.mod = None
                self.publish({**DISCONNECTED_MOD, "host": "unknown", "container": "unknown", "idle_since": None, "instance_containers": {}})
                if self.log_task:
                    self.log_task.cancel()
                    await asyncio.gather(self.log_task, return_exceptions=True)
                    self.log_task = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def watch_connection(self, connection):
        if self.want_logs:
            self.log_task = asyncio.create_task(self.follow_logs())
        await connection.wait_closed()
        raise ConnectionError("SSH disconnected")

    async def watch_minecraft(self, connection):
        try:
            async with await connection.forward_local_port("127.0.0.1", 0, "127.0.0.1", self.config["mod_port"]) as tunnel:
                await self.watch_mod(tunnel.get_port())
        except (OSError, asyncssh.Error) as exc:
            logger.warning("Minecraft SSH tunnel unavailable: %s", type(exc).__name__)
            self.publish({"mod_error": "无法建立 Minecraft 管理隧道，其他实例仍可通过 SSH 管理。"})

    async def watch_container(self):
        process = await self.connection.create_process(shlex.join(["docker", "events", "--filter", "type=container", "--format", "{{json .}}"]), stderr=asyncssh.DEVNULL)
        try:
            await self.refresh_container_events(include_primary=True)
            async for line in process.stdout:
                event = json.loads(line)
                action = event.get("Action")
                if action not in ("create", "start", "stop", "die", "restart", "pause", "unpause", "destroy", "rename"):
                    continue
                name = event.get("Actor", {}).get("Attributes", {}).get("name")
                primary_changed = name == self.config["container"] or action == "rename"
                if primary_changed or any(game["container"] == name for game in self.games.values()):
                    await self.refresh_container_events(include_primary=primary_changed)
                if name == self.config["container"] and action in ("start", "restart") and self.want_logs:
                    if self.log_task:
                        self.log_task.cancel()
                        await asyncio.gather(self.log_task, return_exceptions=True)
                    self.log_task = asyncio.create_task(self.follow_logs())
            raise ConnectionError("Docker event stream ended")
        finally:
            process.close()

    async def refresh_container_events(self, *, include_primary):
        states = await self.refresh_games()
        primary = self.config["container"]
        if include_primary and primary:
            if primary in states:
                await self.refresh_container()
            else:
                self.publish({"container": "missing", "container_started_at": None, "container_exit_code": None})

    async def watch_mod(self, port):
        delay = 1
        last_error = None
        ready_container_start = None
        while True:
            try:
                async with connect(f"ws://127.0.0.1:{port}/ws", additional_headers={"Authorization": "Bearer " + self.config["mod_token"]}, max_size=1048576, max_queue=32, ping_interval=20, ping_timeout=20) as ws:
                    self.mod = ws
                    delay = 1
                    async for raw in ws:
                        message = json.loads(raw)
                        if message.get("type") == "status":
                            if message.get("minecraft") == "ready":
                                ready_container_start = self.state.get("container_started_at")
                                last_error = None
                            self.publish({**{key: message.get(key) for key in MOD_FIELDS}, "mod_error": None})
                        elif message.get("type") == "response":
                            future = self.pending.get(message.get("id"))
                            if future and not future.done():
                                future.set_result(message)
            except (OSError, ConnectionClosed, InvalidHandshake, TimeoutError) as exc:
                denied = isinstance(exc, InvalidStatus) and exc.response.status_code == 401
                started = self.state.get("container_started_at")
                starting = False
                if self.state.get("container") == "running" and started and started != ready_container_start:
                    try:
                        age = time.time() - datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
                        starting = 0 <= age < 300
                    except ValueError:
                        pass
                if denied:
                    error = "command-api 密钥不匹配，请核对 COMMAND_API_TOKEN"
                elif isinstance(exc, InvalidStatus):
                    error = f"command-api 端口返回 HTTP {exc.response.status_code}，请确认映射的是 mod 的 WebSocket 端口。"
                elif starting:
                    error = None
                else:
                    error = "SSH 已连接，但 command-api 未完成 WebSocket 握手，请检查本次开服日志是否出现监听端口，以及容器端口映射。"
                if error and error != last_error:
                    logger.info("Minecraft mod connection unavailable over SSH: %s", type(exc).__name__)
                last_error = error
                self.publish({"mod_error": error})
            finally:
                self.mod = None
                for future in tuple(self.pending.values()):
                    if not future.done():
                        future.set_exception(ConnectionError("Minecraft 连接中断，命令结果未知"))
                self.publish(DISCONNECTED_MOD)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def mod_request(self, kind, data, timeout=10):
        if self.mod is None:
            raise ConnectionError("Minecraft mod 尚未连接")
        if len(self.pending) >= 64:
            raise RuntimeError("请求过多")
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.mod.send(json.dumps({"type": kind, "id": request_id, **data}))
            response = await asyncio.wait_for(future, timeout)
            if response.get("error"):
                raise RuntimeError(response["error"])
            return response
        finally:
            self.pending.pop(request_id, None)

    async def request(self, kind, data, timeout):
        if kind in ("command", "completion"):
            return await self.mod_request(kind, data, timeout)
        if kind == "set_policy":
            self.apply_policy(data["policy"])
            return {"applied": True, "effective_enabled": bool(self.policy["enabled"])}
        if kind == "start_container":
            if self.shutdown_lock.locked():
                raise RuntimeError("正在关机")
            await self.execute("docker", "start", self.config["container"])
            await self.refresh_container()
            return {}
        if kind == "shutdown_manual":
            if self.shutdown_lock.locked() or (self.shutdown_task and not self.shutdown_task.done()):
                raise RuntimeError("正在关机")
            self.shutdown_task = asyncio.create_task(self.shutdown())
            return {"accepted": True}
        raise ValueError("Unsupported SSH operation")

    async def subscribe_logs(self, enabled):
        if enabled == self.want_logs and (not enabled or (self.log_task and not self.log_task.done())):
            return
        self.want_logs = enabled
        if self.log_task:
            self.log_task.cancel()
            await asyncio.gather(self.log_task, return_exceptions=True)
            self.log_task = None
        if enabled and self.connection:
            self.log_task = asyncio.create_task(self.follow_logs())

    async def follow_logs(self, game=None, emit=None):
        process = None
        emit = emit or self.log
        container = game["container"] if game else self.config["container"]
        secret = game["control_token"] if game else ""
        try:
            process = await self.connection.create_process(shlex.join(["docker", "logs", "--follow", "--tail", "0" if game else "100", container]), stderr=asyncssh.STDOUT)
            buffer = ""
            while chunk := await process.stdout.read(4096):
                parts = (buffer + chunk).split("\n")
                buffer = parts.pop()[-4096:]
                for line in parts:
                    for key in ("password", "private_key", "mod_token"):
                        if self.config.get(key):
                            line = line.replace(self.config[key], "[REDACTED]")
                    if secret:
                        line = line.replace(secret, "[REDACTED]")
                    emit(line[:4096])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("SSH log stream failed: %s", type(exc).__name__)
            emit("日志连接中断，请重新加载日志")
        finally:
            if process:
                process.close()

    async def game_logs(self, game):
        args = ["docker", "logs", "--tail", "200", game["container"]]
        async with asyncio.timeout(10):
            process = await self.connection.create_process(shlex.join(args), stderr=asyncssh.STDOUT)
            try:
                chunks = []
                remaining = 262145
                while remaining and (chunk := await process.stdout.read(min(remaining, 8192))):
                    chunks.append(chunk)
                    remaining -= len(chunk)
                output = "".join(chunks)
                if len(output) <= 262144 and (await process.wait()).exit_status != 0:
                    raise RuntimeError("Docker 无法读取实例日志")
            finally:
                process.close()
        token = game.get("control_token")
        if token:
            output = output.replace(token, "[REDACTED]")
        return [line[:4096] for line in output[:262144].splitlines()]

    async def poweroff(self, protected=()):
        blockers = await self.poweroff_blockers(protected)
        if blockers:
            self.publish({"shutdown": "host_retained", "shutdown_error": None})
            return blockers
        args = ["systemctl", "poweroff"] if self.config["username"] == "root" else ["sudo", "-n", "systemctl", "poweroff"]
        self.publish({"shutdown": "poweroff_requested"})
        try:
            command = shlex.join(args)
            await self.execute("sh", "-lc", 'exec flock -n "$HOME/.mcweb-maa.lock" ' + command, timeout=15)
        except asyncssh.ConnectionLost:
            logger.info("SSH disconnected after poweroff request")
        return []

    async def poweroff_blockers(self, protected=()):
        operation = self.state.get("operation") or {}
        if operation.get("status") == "running" and operation.get("kind") == "start":
            return ["正在启动的游戏实例"]
        containers = {*(game["container"] for game in self.games.values()), *protected}
        if self.config["container"]:
            containers.add(self.config["container"])
        if not containers:
            return []
        states = await self.container_states()
        return sorted(name for name in containers if states.get(name) not in ("exited", "created"))

    def check_stoppable(self, container):
        if container["State"]["Status"] != "running" or container["HostConfig"]["RestartPolicy"]["Name"] not in ("no", ""):
            raise RuntimeError("安全停服要求容器正在运行且 restart 策略为 no")

    async def wait_stopped(self, before):
        code = await self.execute("docker", "wait", before["Id"], timeout=300)
        after = await self.inspect(before["Id"])
        if (code != "0" or after["State"]["Status"] != "exited" or after["State"]["ExitCode"] != 0
                or after["State"]["StartedAt"] != before["State"]["StartedAt"]
                or after["RestartCount"] != before["RestartCount"]
                or after["HostConfig"]["RestartPolicy"]["Name"] not in ("no", "")):
            raise RuntimeError("实例未正常退出或容器状态已改变")

    async def shutdown(self, automatic=None):
        async with self.shutdown_lock:
            if self.automation_active or (automatic and self.operation_running()):
                return
            try:
                before = await self.inspect()
                self.check_stoppable(before)
                self.publish({"shutdown": "preparing", "shutdown_kind": "automatic" if automatic else "manual", "shutdown_error": None})
                if automatic:
                    await self.mod_request("shutdown", automatic)
                else:
                    await self.mod_request("shutdown_manual", {}, 75)
                await self.wait_stopped(before)
                await self.poweroff()
            except Exception as exc:
                logger.warning("SSH shutdown stopped: %s", type(exc).__name__)
                if automatic and str(exc) in ("Shutdown request expired", "Shutdown conditions changed"):
                    self.publish({"shutdown": "none", "shutdown_error": None})
                else:
                    self.publish({"shutdown": "failed", "shutdown_error": str(exc)[:500]})

    def operation_running(self):
        return (self.state.get("operation") or {}).get("status") == "running"

    async def idle_scheduler(self):
        tracker = IdleTracker()
        generation = None
        while True:
            self.changed.clear()
            policy = self.policy
            current_generation = (self.state.get("boot_id"), self.state.get("activity_version"))
            if generation != current_generation:
                tracker.update(ready=False, player_count=0, monotonic_now=time.monotonic())
                generation = current_generation
            ready = bool(policy["enabled"] and self.mod and self.state.get("minecraft") == "ready" and isinstance(self.state.get("online"), int) and isinstance(generation[0], str) and isinstance(generation[1], int) and self.state.get("shutdown") not in ("preparing", "poweroff_requested", "failed"))
            tracker.update(ready=ready, player_count=self.state.get("online") or 0, monotonic_now=time.monotonic())
            elapsed = tracker.elapsed(time.monotonic())
            self.update({"idle_since": None if elapsed is None else time.time() - elapsed})
            now = datetime.now(ZoneInfo("Asia/Hong_Kong"))
            idle_policy = IdlePolicy(day_timeout=timedelta(minutes=policy["day_minutes"]), night_timeout=timedelta(minutes=policy["night_minutes"]), night_start=clock_time.fromisoformat(policy["night_start"]), day_start=clock_time.fromisoformat(policy["day_start"]))
            if (self.automation_active or self.operation_running()) and elapsed is not None and idle_policy.is_due(now, elapsed):
                await self.changed.wait()
                continue
            if elapsed is not None and idle_policy.is_due(now, elapsed):
                boundaries = [datetime.combine(now.date() + timedelta(days=day), boundary, tzinfo=now.tzinfo) for day in (0, 1) for boundary in (idle_policy.day_start, idle_policy.night_start)]
                expiry = min(int(now.timestamp() * 1000) + 10000, int(min(point for point in boundaries if point > now).timestamp() * 1000))
                await self.shutdown({"boot_id": generation[0], "activity_version": generation[1], "min_idle_seconds": int(idle_policy.threshold(now).total_seconds()), "expires_at_ms": expiry})
                generation = None
                continue
            if elapsed is None:
                await self.changed.wait()
            else:
                boundaries = [datetime.combine(now.date() + timedelta(days=day), boundary, tzinfo=now.tzinfo) for day in (0, 1) for boundary in (idle_policy.day_start, idle_policy.night_start)]
                wait = min(idle_policy.threshold(now).total_seconds() - elapsed, min((point - now).total_seconds() for point in boundaries if point > now))
                try:
                    await asyncio.wait_for(self.changed.wait(), max(0.01, wait))
                except TimeoutError:
                    pass
