# 笔记本游戏自动化方案

NAS 继续负责米家插座和局域网 SSH。游戏与助手运行在笔记本上。先验证明日方舟和 MAA 的一条日常任务，再决定是否加入星穹铁道。

| 组合 | 运行方式 | 接入前需验证 |
| --- | --- | --- |
| 明日方舟 + MAA | Redroid 容器运行安卓版，笔记本上的 `maa-cli` 通过 ADB 操作 | 安卓容器启动、游戏登录、截图和触控、一次日常任务成功退出 |
| 星穹铁道 + 三月七小助手 | 安卓游戏和助手 APK 在同一个安卓环境，按助手要求授权 Shizuku 或 Root | 游戏渲染、ABI 兼容、助手授权、截图和触控、一次日常任务 |

MAA 提供 Linux CLI 和 ADB 配置。Redroid 依赖笔记本内核的 Binder 支持，图形性能取决于 GPU、驱动和容器配置。先验证一款游戏，再决定两款是否共享或分别使用安卓实例。

三月七小助手现在提供 Android APK。Docker 可以承载安卓环境，助手仍由安卓环境运行。上游文档未确认星穹铁道与该助手在你的 Redroid 环境中的兼容性，因此它属于可选验证项。未通过时仅保留 MAA。

## 从手动运行到定时运行

1. 在笔记本上安装游戏并手动登录，完成一次 MAA 日常。把 MAA 的任务配置和安卓数据存放在笔记本上。ADB 仅绑定笔记本回环地址，调试通过 SSH 隧道访问。
2. NAS 通过 SSH 提交预先配置的任务，记录开始、结束、退出码和日志。任务运行期间，Minecraft 空闲关机必须等待；任务结束后再按照玩家状态复核。先处理任务与关机的互斥，再启用无人值守。
3. 定时功能由常开的 NAS 负责。笔记本离线时，NAS 请求插座供电并等待 SSH 就绪，然后执行任务。游戏任务唤醒与玩家开服应分别处理，避免跑日常时顺便启动 Minecraft。任务超时后显示失败，保留日志供检查。

## 部署明日方舟

在笔记本确认 Binder 和 GPU render 节点。根据当前 Ubuntu 内核按 Redroid 上游文档启用 Binder。使用仓库的 `deploy/maa/compose.yaml`，通过 `ANDROID_GPU_NODE` 选择实际显卡，然后执行 `docker compose up -d`。配置固定使用宿主 GPU 模式。用 `adb connect 127.0.0.1:5555` 连接后，执行 `adb -s 127.0.0.1:5555 shell dumpsys SurfaceFlinger | grep GLES`，确认实际渲染器为宿主 GPU，再安装、登录和测试游戏。

以 WebUI 使用的同一个 SSH 用户安装并配置 maa-cli，ADB 地址填 `127.0.0.1:5555`。确认非交互 SSH 中能执行 `maa run daily --profile default`。默认任务名 daily，需要提前在 maa-cli 中创建。安卓容器由 Docker 随笔记本开机启动。

## 配置触发器

在 WebUI 的「明日方舟 MAA」页填写任务、运行时间和关机条件。也可以点「编辑 JSON」直接修改下列规则。保存后可点「立即运行已保存任务」：

```json
{
  "enabled": false,
  "daily_at": "05:15",
  "profile": "default",
  "task": "daily",
  "shutdown_after": true,
  "protect_containers": ["backup"]
}
```

开启 enabled 后，NAS 在每天指定分钟尝试运行一次。NAS 离线或已有电源操作时，该次跳过，不跨时段补跑。Minecraft 容器是内置关机阻止条件，额外容器可通过 protect_containers 添加。任务失败、Docker 状态检查失败、Minecraft 或受保护容器仍在运行时保持供电。Minecraft 可在 MAA 期间开服，其空闲计时逻辑会等 MAA 结束再尝试关机。两个入口也会在笔记本上用同一把文件锁执行最终关机。

规则只支持示例中的字段。任务进度通过 SSE 展示，「查看最近日志」读取当前或最近一次运行的最后 32 KiB 输出。此页面控制 maa-cli，桌面版 MAA 的所有功能和安卓画面未嵌入其中。

## GPU 与本地测试

笔记本当前使用 NVIDIA 专有驱动。Redroid 的原生 Mesa 路径识别 AMD amdgpu 和 NVIDIA nouveau，切换到专有驱动对应的 render 节点无法保证加速。当前部署选择 AMD 节点。若试验 NVIDIA 路线，需另行验证兼容的驱动或定制镜像，最终以容器的 GLES 渲染器输出为准。

在 Windows 可用 WSL 的 docker 发行版模拟 NAS。用生产 Dockerfile 构建镜像，以临时数据库启动在回环端口，再执行 `python tests/maa_webui_smoke.py http://127.0.0.1:18686`。测试会在空数据库创建管理员，验证规则保存和无 SSH 时的错误响应。不要指向已有账号的部署。

## 上游文档

- [MAA 的 Linux 模拟器与容器文档](https://docs.maa.plus/en-us/manual/device/linux.html)
- [maa-cli 配置说明](https://github.com/MaaAssistantArknights/maa-cli/blob/main/crates/maa-cli/docs/en-US/config.md)
- [Redroid 项目文档](https://github.com/remote-android/redroid-doc)
- [三月七小助手及 Android 安装说明](https://github.com/moesnow/March7thAssistant)
