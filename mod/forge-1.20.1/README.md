# Command API · Forge 1.20.1

服务端模组，默认针对 Minecraft 1.20.1、Forge 47.4.2 和 Java 17 构建。玩家客户端无需安装。需要更换 Forge 构建版本时，只需修改 `gradle.properties` 中的 `forge_version`。

```powershell
$env:JAVA_HOME = 'D:\PL\java\17'
.\gradlew.bat build
```

产物在 `build/libs/command-api-forge-1.20.1-0.1.0-all.jar`。将带 `-all` 的 Forge 版本放入 1.20.1 服务端的 `mods/`，它包含 WebSocket 所需的 Netty HTTP 模块。

启动服务端进程前设置 `COMMAND_API_TOKEN`。`COMMAND_API_PORT` 默认 8766。对 Docker 服务端，把端口发布为 `127.0.0.1:8766:8766`，让 NAS 使用 SSH 隧道访问。WebUI 的端口和密钥字段与 NeoForge 版相同。
