import asyncio
import logging
import shlex
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


class AutomationRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    daily_at: str = Field(default="05:15", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    profile: str = Field(default="default", pattern=r"^[\w-]{1,64}$")
    task: str = Field(default="daily", pattern=r"^[\w-]{1,64}$")
    shutdown_after: bool = True
    protect_containers: list[str] = Field(default_factory=list, max_length=32)

    def __init__(self, **data):
        super().__init__(**data)
        for name in self.protect_containers:
            if not name or len(name) > 128 or not name[0].isalnum() or not all(c.isascii() and (c.isalnum() or c in "_.-") for c in name):
                raise ValueError("受保护容器名称无效")


class Automation:
    def __init__(self, load, claim, host, wake, update, busy):
        self.load, self.claim, self.host = load, claim, host
        self.wake, self.update, self.busy = wake, update, busy
        self.running = False
        self.worker = None

    def start(self, rule):
        host = self.host()
        if self.running or self.busy() or not host or host.shutdown_lock.locked():
            return False
        if host.state.get("shutdown") in ("preparing", "poweroff_requested") and host.connection:
            return False
        self.running = True
        host.automation_active = True
        self.update({"automation": {"status": "running", "detail": "等待笔记本 SSH 上线"}})
        self.worker = asyncio.create_task(self.run(host, rule))
        return True

    async def schedule(self):
        while True:
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
            rule = self.load()
            if rule.enabled and now.strftime("%H:%M") == rule.daily_at:
                day = now.date().isoformat()
                if self.claim(day):
                    if not self.start(rule):
                        logger.warning("Scheduled MAA run skipped: host unavailable or busy")
            await asyncio.sleep(60 - now.second - now.microsecond / 1000000)

    async def run(self, host, rule):
        try:
            await self.wake(host)
            async with asyncio.timeout(300):
                while not host.connection:
                    await asyncio.sleep(2)
            self.update({"automation": {"status": "running", "detail": "正在执行 MAA"}})
            command = shlex.join(["maa", "run", rule.task, "--profile", rule.profile])
            await host.execute(
                "sh", "-lc",
                'umask 077; exec flock -n "$HOME/.mcweb-maa.lock" sh -c '
                + shlex.quote('exec timeout --kill-after=15s 2h ' + command + ' >"$HOME/.mcweb-maa.log" 2>&1'),
                timeout=7240,
            )
            detail = "MAA 已完成"
            if rule.shutdown_after:
                async with host.shutdown_lock:
                    if self.busy():
                        detail += "，Minecraft 正在处理电源操作，保持开机"
                    else:
                        containers = await host.execute("docker", "ps", "--format", "{{.Names}}")
                        blockers = set(containers.splitlines()) & {host.config["container"], *rule.protect_containers}
                        if blockers or self.busy():
                            reason = "、".join(sorted(blockers)) or "Minecraft 电源操作"
                            detail += f"，{reason} 阻止关机"
                        else:
                            self.update({"shutdown": "poweroff_requested"})
                            await host.poweroff()
                            detail += "，已请求关机"
            self.update({"automation": {"status": "complete", "detail": detail}})
        except Exception:
            logger.exception("MAA automation failed")
            values = {"automation": {"status": "failed", "detail": "任务失败，请检查 NAS 日志和笔记本 MAA 日志"}}
            if host.state.get("shutdown") == "poweroff_requested":
                values["shutdown"] = "failed"
            self.update(values)
        finally:
            self.running = False
            host.automation_active = False
            host.changed.set()
