import asyncio
import json
import struct
import uuid

import requests
from websockets.asyncio.client import connect


async def read_rcon(reader):
    size, = struct.unpack("<i", await reader.readexactly(4))
    if not 10 <= size <= 65536:
        raise RuntimeError("游戏服务端返回了无效的 RCON 数据")
    packet = await reader.readexactly(size)
    request_id, kind = struct.unpack_from("<ii", packet)
    if packet[-2:] != b"\0\0":
        raise RuntimeError("游戏服务端返回了无效的 RCON 数据")
    return request_id, kind, packet[8:-2].decode("utf-8", errors="replace")


def rcon_packet(request_id, kind, value):
    body = value.encode("utf-8")
    if b"\0" in body or len(body) > 4086:
        raise RuntimeError("RCON 输入过长或包含无效字符")
    return struct.pack("<iii", len(body) + 10, request_id, kind) + body + b"\0\0"


async def zomboid_command(connection, port, token, command, *, stopping=False):
    async with asyncio.timeout(10):
        reader, writer = await connection.open_connection("127.0.0.1", port, encoding=None)
        try:
            writer.write(rcon_packet(1, 3, token))
            await writer.drain()
            request_id, kind, _ = await read_rcon(reader)
            if request_id == 1 and kind == 0:
                request_id, kind, _ = await read_rcon(reader)
            if request_id != 1 or kind != 2:
                raise RuntimeError("僵尸毁灭工程拒绝 RCON 认证，请核对密码")
            writer.write(rcon_packet(2, 2, command.removeprefix("/")))
            await writer.drain()
            try:
                request_id, kind, output = await read_rcon(reader)
            except asyncio.IncompleteReadError as exc:
                if stopping and not exc.partial:
                    return []
                raise
            if request_id != 2 or kind != 0:
                raise RuntimeError("僵尸毁灭工程返回了未知的 RCON 响应")
            return output.splitlines()
        finally:
            writer.close()


def tshock_request(port, token, command=None):
    endpoint = "/v3/server/rawcmd" if command is not None else "/v2/server/off"
    params = {"token": token}
    if command is None:
        params.update(confirm="true", nosave="false")
    else:
        params["cmd"] = command if command.startswith(("/", ".")) else "/" + command
    with requests.Session() as session:
        session.trust_env = False
        with session.get(f"http://127.0.0.1:{port}{endpoint}", params=params, timeout=(3, 7),
                         allow_redirects=False) as response:
            if not response.ok:
                raise RuntimeError(f"TShock 拒绝请求（HTTP {response.status_code}），请检查 REST Token 和命令权限")
            data = response.json()
    if str(data.get("status")) != "200":
        raise RuntimeError("TShock 未能执行命令，请检查 REST Token 和命令权限")
    output = data.get("response", [])
    return output if isinstance(output, list) else str(output).splitlines()


async def run_game_command(connection, game, command):
    port, token = game["control_port"], game["control_token"]
    if game["kind"] == "zomboid":
        lines = await zomboid_command(connection, port, token, command)
    elif game["kind"] == "minecraft":
        lines = (await minecraft_request(connection, game, "command", {"input": command})).get("output", [])
    else:
        async with await connection.forward_local_port("127.0.0.1", 0, "127.0.0.1", port) as tunnel:
            lines = await asyncio.to_thread(tshock_request, tunnel.get_port(), token, command)
    return [str(line).replace(token, "[REDACTED]")[:4096] for line in lines[:100]]


async def stop_game(connection, game):
    port, token = game["control_port"], game["control_token"]
    if game["kind"] == "zomboid":
        await zomboid_command(connection, port, token, "save")
        await zomboid_command(connection, port, token, "quit", stopping=True)
    elif game["kind"] == "terraria":
        async with await connection.forward_local_port("127.0.0.1", 0, "127.0.0.1", port) as tunnel:
            await asyncio.to_thread(tshock_request, tunnel.get_port(), token)
    elif game["kind"] == "minecraft":
        await minecraft_request(connection, game, "shutdown_manual", {}, timeout=75)
    else:
        raise RuntimeError("该实例不支持安全停服")


async def minecraft_request(connection, game, kind, payload, *, timeout=10):
    request_id = uuid.uuid4().hex
    async with asyncio.timeout(timeout):
        async with await connection.forward_local_port("127.0.0.1", 0, "127.0.0.1", game["control_port"]) as tunnel:
            async with connect(f"ws://127.0.0.1:{tunnel.get_port()}/ws", proxy=None,
                               additional_headers={"Authorization": "Bearer " + game["control_token"]},
                               max_size=1048576) as socket:
                await socket.send(json.dumps({"id": request_id, "type": kind, **payload}))
                async for raw in socket:
                    result = json.loads(raw)
                    if result.get("type") == "response" and result.get("id") == request_id:
                        if result.get("error"):
                            raise RuntimeError("Command API 拒绝执行此请求")
                        return result
    raise RuntimeError("Command API 未确认请求结果")
