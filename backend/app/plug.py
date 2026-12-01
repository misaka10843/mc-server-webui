import hashlib
import json
import math
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from miio import MiotDevice
from miio.exceptions import DeviceException
from mihome_ctl.connector import QrCodeXiaomiCloudConnector
from mihome_ctl.core.cloudapi import api


POWER_PROPERTIES = {"cuco.plug.v3": (11, 2)}


def meter_key(model, *identity):
    if model in POWER_PROPERTIES:
        return hashlib.sha256(":".join((model, *identity)).encode()).hexdigest()


def switch_value(result):
    value = result.get("value")
    if type(value) is not bool:
        raise DeviceException("MIoT switch state is not boolean")
    return value


def decode_sample(results, switch, meter):
    if not isinstance(results, list):
        raise DeviceException("Invalid MIoT property result")
    properties = {(item.get("siid"), item.get("piid")): item for item in results}
    on = switch_value(Plug.check([properties.get(switch, {})]))
    power = properties.get(meter, {})
    watts = power.get("value")
    if power.get("code") != 0 or type(watts) not in (int, float) or not 0 <= watts <= 10000:
        watts = None
    return on, watts


def wait_for_scan(connector, stopped):
    deadline = time.monotonic() + max(1, min(float(connector._timeout), 180))
    while not stopped.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            response = connector._session.get(connector._long_polling_url, timeout=(5, min(5, remaining)))
        except requests.Timeout:
            continue
        response.raise_for_status()
        data = connector.to_json(response.text)
        connector.userId = data["userId"]
        connector._ssecurity = data["ssecurity"]
        connector._cUserId = data["cUserId"]
        connector._pass_token = data["passToken"]
        connector._location = data["location"]
        return True
    return False


class Plug:
    def __init__(self, ip, token, model, siid, piid):
        self.device = MiotDevice(ip=ip, token=token, model=model, timeout=5, mapping={})
        self.token = token
        self.siid = int(siid)
        self.piid = int(piid)
        self.power_property = POWER_PROPERTIES.get(model)
        self.meter_key = meter_key(model, "local", ip, token)

    @staticmethod
    def check(response):
        if not isinstance(response, list) or len(response) != 1 or response[0].get("code") != 0:
            raise DeviceException(f"MIoT device request failed: {response}")
        return response[0]

    def status(self):
        return switch_value(self.check(self.device.get_property_by(self.siid, self.piid)))

    def sample(self):
        if self.power_property is None:
            return self.status(), None
        switch = (self.siid, self.piid)
        params = [{"did": f"{siid}-{piid}", "siid": siid, "piid": piid} for siid, piid in (switch, self.power_property)]
        return decode_sample(self.device.send("get_properties", params), switch, self.power_property)

    def on(self):
        self.check(self.device.set_property_by(self.siid, self.piid, True))


class CloudPlug:
    token = ""

    def __init__(self, did, region, siid, piid, user_id, security, service_token, model=None):
        self.did, self.region, self.siid, self.piid = did, region, siid, piid
        self.power_property = POWER_PROPERTIES.get(model)
        self.meter_key = meter_key(model, "cloud", region, did)
        self.energy_cache = None
        self.connector = QrCodeXiaomiCloudConnector()
        self.connector.userId = user_id
        self.connector._ssecurity = security
        self.connector._serviceToken = service_token
        original = self.connector._session.request

        def bounded(method, url, **kwargs):
            kwargs.setdefault("timeout", 15)
            return original(method, url, **kwargs)

        self.connector._session.request = bounded

    def request(self, operation, params):
        response = api(self.connector, self.region, f"/miotspec/prop/{operation}", {"params": params})
        if not isinstance(response, dict) or response.get("code") != 0:
            raise DeviceException("米家云请求失败，账号会话可能已失效，请重新扫码")
        return response.get("result")

    def status(self):
        params = [{"did": self.did, "siid": self.siid, "piid": self.piid}]
        return switch_value(Plug.check(self.request("get", params)))

    def sample(self):
        if self.power_property is None:
            return self.status(), None
        switch = (self.siid, self.piid)
        params = [{"did": self.did, "siid": siid, "piid": piid} for siid, piid in (switch, self.power_property)]
        return decode_sample(self.request("get", params), switch, self.power_property)

    def on(self):
        params = [{"did": self.did, "siid": self.siid, "piid": self.piid, "value": True}]
        Plug.check(self.request("set", params))

    def daily_energy(self):
        now = int(time.time())
        if self.energy_cache and now - self.energy_cache[0] < 300:
            return self.energy_cache[1]
        response = api(self.connector, self.region, "/v2/user/statistics", {
            "did": self.did, "key": "11.1", "data_type": "stat_day_v3",
            "time_start": now - 32 * 86400, "time_end": now + 60, "limit": 31,
        })
        if not isinstance(response, dict) or response.get("code") != 0 or not isinstance(response.get("result"), list):
            raise DeviceException("米家云未返回有效的电量统计")
        zone = ZoneInfo("Asia/Shanghai")
        days = {}
        for row in response["result"]:
            values = json.loads(row["value"]) if isinstance(row["value"], str) else row["value"]
            if not values:
                continue
            amount = float(values[0])
            if math.isfinite(amount) and amount >= 0:
                day = datetime.fromtimestamp(row["time"], zone).date().isoformat()
                days[day] = amount / 100
        result = {"today": datetime.fromtimestamp(now, zone).date().isoformat(), "days": days}
        self.energy_cache = now, result
        return result
