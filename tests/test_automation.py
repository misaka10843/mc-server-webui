import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.automation import Automation, AutomationRule


class AutomationTests(unittest.IsolatedAsyncioTestCase):
    async def run_job(self, containers, *, fail=False):
        host = SimpleNamespace(
            connection=True, config={"container": "minecraft"}, state={},
            shutdown_lock=asyncio.Lock(), changed=asyncio.Event(),
            execute=AsyncMock(side_effect=RuntimeError("maa failed") if fail else None),
            poweroff=AsyncMock(return_value=containers),
        )
        state = {}
        automation = Automation(None, None, lambda: host, AsyncMock(), state.update, lambda: False)
        self.assertTrue(automation.start(AutomationRule(protect_containers=["backup"])))
        self.assertTrue(host.automation_active)
        self.assertFalse(automation.start(AutomationRule()))
        await automation.worker
        self.assertFalse(host.automation_active)
        return host, state

    async def test_running_minecraft_or_custom_container_blocks_poweroff(self):
        for container in ("minecraft", "backup"):
            host, state = await self.run_job([container])
            host.poweroff.assert_awaited_once_with(["backup"])
            self.assertIn(container, state["automation"]["detail"])

    async def test_success_powers_off_if_no_blockers(self):
        host, state = await self.run_job([])
        host.poweroff.assert_awaited_once()
        self.assertEqual(state["automation"]["status"], "complete")

    async def test_failure_keeps_power(self):
        host, state = await self.run_job([], fail=True)
        host.poweroff.assert_not_awaited()
        self.assertEqual(state["automation"]["status"], "failed")
