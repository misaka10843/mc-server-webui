<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, onUnmounted, ref, watch } from "vue"
import type { MoeNavGroup, MoeNavItem } from "@moetopia/ui/types"
import MoeAlert from "@moetopia/ui/components/Alert"
import MoeBadge from "@moetopia/ui/components/Badge"
import MoeButton from "@moetopia/ui/components/Button"
import MoeCard from "@moetopia/ui/components/Card"
import MoeDialog from "@moetopia/ui/components/Dialog"
import MoeEmptyState from "@moetopia/ui/components/EmptyState"
import MoeIcon from "@moetopia/ui/components/Icon"
import MoeInput from "@moetopia/ui/components/Input"
import MoeSelect from "@moetopia/ui/components/Select"
import MoePageHeading from "@moetopia/ui/components/PageHeading"
import MoeProgress from "@moetopia/ui/components/Progress"
import MoeProvider from "@moetopia/ui/components/Provider"
import MoeSidebar from "@moetopia/ui/components/Sidebar"
import PowerProgress from "./PowerProgress.vue"
import { powerSound } from "./powerSound"
import { apiFetch, apiRequest } from "./api"

const PlugSettings = defineAsyncComponent(() => import("./PlugSettings.vue"))
const GameSettings = defineAsyncComponent(() => import("./GameSettings.vue"))
const GameConsole = defineAsyncComponent(() => import("./GameConsole.vue"))
const PlugPower = defineAsyncComponent(() => import("./PlugPower.vue"))
const AutomationRules = defineAsyncComponent(() => import("./AutomationRules.vue"))
const Policy = defineAsyncComponent(() => import("./Policy.vue"))
const SSHSettings = defineAsyncComponent(() => import("./SSHSettings.vue"))
const Users = defineAsyncComponent(() => import("./Users.vue"))

type User = { username: string; role: "admin" | "user" }
type Operation = { id: string; kind?: string; instance?: string; failed_step?: string; status: string; detail: string; created_at?: number }
type Status = {
  host: string; container?: string; minecraft: string; plug: string
  game_instances?: { id: string; name: string; kind: string; address: string; lan_address?: string; safe_stop?: boolean; command_enabled?: boolean }[]
  instance_containers?: Record<string, string>
  plug_meter?: string | null; plug_power?: [number, number] | null
  automation?: { status: string; detail: string }; ssh_configured?: boolean; plug_configured?: boolean; ssh_error?: string | null; mod_error?: string | null
  server_lan_address?: string; server_address?: string; operation?: Operation | null
  shutdown?: string; shutdown_error?: string | null; policy_revision?: number | null; policy_enabled?: boolean
  idle_since?: number | null; idle_policy?: { day_minutes: number; night_minutes: number; day_start: string; night_start: string; timezone: string }
  online?: number | null; max_players?: number | null; players?: { name: string; uuid: string }[]
  tps?: number | null; mspt?: number | null; memory_used?: number | null; memory_max?: number | null; uptime_seconds?: number | null
  minecraft_version?: string | null; forge_version?: string | null; neoforge_version?: string | null; mod_version?: string | null
}

const current = ref<User | null>(null)
const status = ref<Status>({ host: "unknown", minecraft: "unknown", plug: "unknown" })
const operation = computed(() => status.value.operation ?? null)
const page = ref("overview")
const username = ref("")
const password = ref("")
const setupRequired = ref(false)
const initializing = ref(true)
const authBusy = ref(false)
const busy = ref(false)
const soundEnabled = ref(localStorage.getItem("mcweb-power-sound") !== "off")
const sounds = powerSound()
const error = ref("")
const notice = ref("")
const connected = ref(false)
const confirmShutdown = ref(false)
const confirmStop = ref(false)
const theme = ref<"light" | "dark">("light")
const clock = ref(Date.now())
let source: EventSource | undefined
let clockTimer: ReturnType<typeof setInterval> | undefined
let loggingOut = false

const admin = computed(() => current.value?.role === "admin")
const navigation = computed<MoeNavGroup[]>(() => [
  { label: "服务器", items: [
    { id: "overview", label: "服务器概览", icon: "home", href: "#overview" },
    ...(admin.value ? [{ id: "console", label: "日志与命令", icon: "code" as const, href: "#console" }] : []),
  ] },
  ...(admin.value ? [{ label: "管理", items: [
    { id: "connections", label: "连接设置", icon: "grid" as const, href: "#connections" },
    { id: "maa", label: "明日方舟 MAA", icon: "grid" as const, href: "#maa" },
    { id: "automation", label: "自动关机", icon: "moon" as const, href: "#automation" },
    { id: "accounts", label: "账户与审计", icon: "user" as const, href: "#accounts" },
  ] }] : []),
  { label: "个人", items: [{ id: "account", label: "我的账户", icon: "settings", href: "#account" }] },
])
const headings: Record<string, { title: string; description: string }> = {
  overview: { title: "服务器概览", description: "你的世界，现在是什么状态？" },
  console: { title: "日志与命令", description: "实时查看运行日志，像游戏里一样执行命令。" },
  connections: { title: "连接设置", description: "连接笔记本和智能插座，后续操作都在这里完成。" },
  maa: { title: "明日方舟 MAA", description: "配置日常任务、定时运行和关机条件。" },
  automation: { title: "自动关机", description: "有人时安心游玩，无人时按你的计划休息。" },
  accounts: { title: "账户与审计", description: "邀请朋友开服，管理权限和操作记录。" },
  account: { title: "我的账户", description: "管理你的登录密码。" },
}
const heading = computed(() => headings[page.value])
const running = computed(() => operation.value?.status === "running")
const shuttingDown = computed(() => ["preparing", "poweroff_requested"].includes(status.value.shutdown ?? ""))
const needsSetup = computed(() => status.value.ssh_configured === false || status.value.plug_configured === false)
const ready = computed(() => status.value.minecraft === "ready")
const selectedGame = ref("")
const consoleGame = ref("")
const consoleLog = ref<{ line: string }>()
const consoleInstance = computed(() => status.value.game_instances?.find(game => game.id === consoleGame.value))
const gameOptions = computed(() => (status.value.game_instances ?? []).map(game => ({ value: game.id, label: game.name })))
const selectedInstance = computed(() => status.value.game_instances?.find(game => game.id === selectedGame.value))
const connectionAddresses = computed(() => {
  const instance = selectedInstance.value
  return [
    { name: "局域网", value: instance?.lan_address ?? (selectedGame.value === "minecraft" ? status.value.server_lan_address : "") },
    { name: "对外", value: instance?.address ?? (selectedGame.value === "minecraft" ? status.value.server_address : "") },
  ].filter(address => address.value)
})
const selectedContainer = computed(() => selectedGame.value === "minecraft" ? status.value.container : status.value.instance_containers?.[selectedGame.value])
const selectedReady = computed(() => selectedGame.value === "minecraft" ? ready.value : selectedContainer.value === "running")
const startDisabled = computed(() => !selectedGame.value || busy.value || running.value || selectedReady.value || shuttingDown.value || needsSetup.value || !connected.value)
const startStep = computed(() => ready.value ? "ready" : status.value.host === "online" ? status.value.container === "running" ? "loading" : "container" : status.value.plug === "on" ? "host" : "plug")
const steps = [{ value: "plug", label: "插座供电" }, { value: "host", label: "笔记本上线" }, { value: "container", label: "启动容器" }, { value: "loading", label: "加载世界" }, { value: "ready", label: "可以加入" }]
const stopSteps = [{ value: "save", label: "保存并停止游戏" }, { value: "host", label: "关闭笔记本" }, { value: "offline", label: "主机离线" }]
const automaticPhase = ref<"running" | "complete" | "failed" | null>(null)
watch(() => status.value.shutdown, shutdown => {
  if (operation.value?.kind === "shutdown" && operation.value.status === "running") return
  if (shutdown === "preparing" || shutdown === "poweroff_requested") automaticPhase.value = "running"
  else if (automaticPhase.value === "running" && (shutdown === "off" || shutdown === "host_retained")) automaticPhase.value = "complete"
  else if (automaticPhase.value === "running" && shutdown === "failed") automaticPhase.value = "failed"
  else if (shutdown === "none") automaticPhase.value = null
})
const progress = computed(() => {
  const task = operation.value
  const autoStop = automaticPhase.value && task?.status !== "running"
  const kind = autoStop ? "shutdown" : task?.kind
  const phase = autoStop ? automaticPhase.value : task?.status
  if ((kind !== "start" && kind !== "shutdown" && kind !== "stop" && kind !== "poweroff") || (phase !== "running" && phase !== "complete" && phase !== "failed")) return null
  if (kind === "stop") return { id: task?.id, title: "停服进度", detail: task!.detail, phase, steps: stopSteps.slice(0, 1), index: 0 } as const
  if (kind === "poweroff") return { id: task?.id, title: "主机关机", detail: task!.detail, phase, steps: stopSteps.slice(1, 2), index: 0 } as const
  const stopping = kind === "shutdown"
  const extraGame = !stopping && task?.instance && task.instance !== "minecraft"
  const plugOff = status.value.plug === "off"
  return {
    id: autoStop ? "automatic-shutdown" : task?.id,
    title: stopping ? "关机进度" : "开服进度",
    detail: stopping && phase === "complete" && plugOff ? "主机已离线，插座已断电"
      : autoStop ? (phase === "complete" ? (status.value.shutdown === "host_retained" ? "游戏已停止，笔记本保持开机" : "关机已完成") : phase === "failed" ? status.value.shutdown_error || "自动关机未完成" : status.value.shutdown === "preparing" ? "正在保存世界并停止游戏" : "关机请求已发送")
      : task!.detail,
    phase,
    steps: stopping ? (status.value.shutdown === "host_retained" ? stopSteps.slice(0, 1) : stopSteps) : extraGame ? steps.slice(0, 3) : steps,
    index: stopping ? (status.value.shutdown === "poweroff_requested" ? (status.value.host === "online" ? 1 : 2) : 0) : task?.failed_step ? steps.findIndex(step => step.value === task.failed_step) : extraGame ? (status.value.host === "online" ? 2 : status.value.plug === "on" ? 1 : 0) : steps.findIndex(step => step.value === startStep.value),
  } as const
})
const connectionProblem = computed(() => status.value.plug === "off" ? null : status.value.ssh_error || (selectedGame.value === "minecraft" && !ready.value ? status.value.mod_error : null))
watch([() => progress.value?.id, () => progress.value?.phase, connected, connectionProblem], ([id, phase, online, problem], [previousId, previousPhase, wasOnline, previousProblem]) => {
  if (!online) { sounds.stop(); return }
  if (!soundEnabled.value || !current.value) return
  if (phase === "running" && problem) {
    if (problem !== previousProblem) void sounds.play("error")
    else sounds.stop()
  }
  else if (phase === "running") void sounds.play("connecting")
  else if (wasOnline && previousPhase === "running") {
    if (id === previousId && phase === "complete") void sounds.play("complete")
    else if (id === previousId && phase === "failed" && !previousProblem) void sounds.play("error")
    else sounds.stop()
  }
})
function togglePowerSound() {
  soundEnabled.value = !soundEnabled.value
  localStorage.setItem("mcweb-power-sound", soundEnabled.value ? "on" : "off")
  if (!soundEnabled.value) sounds.stop()
  else {
    sounds.unlock()
    if (connected.value && progress.value?.phase === "running" && !connectionProblem.value) void sounds.play("connecting")
  }
}
const summary = computed(() => {
  if (needsSetup.value) return { title: "先完成连接设置", text: admin.value ? "配置笔记本 SSH 和智能插座，就可以开始使用。" : "管理员完成连接设置后，即可在这里开服。" }
  if (shuttingDown.value) return { title: "服务器正在休息", text: status.value.host === "online" ? "正在保存世界并正常关闭，请稍候。" : "关机请求已发送，等待主机和插座完成关闭。" }
  if (running.value) return { title: operation.value?.kind === "start" ? "正在启动游戏实例" : "正在停止服务", text: operation.value!.detail }
  if (!selectedInstance.value) return { title: "尚未配置游戏实例", text: "在连接设置中添加实例后即可开服。" }
  if (selectedGame.value !== "minecraft") return {
    title: selectedInstance.value.name,
    text: selectedReady.value ? "容器正在运行，请使用该实例的连接地址。"
      : selectedContainer.value === "missing" ? "Docker 未找到该实例的容器，请检查实例配置。"
      : "启动所选实例后，可在日志页查看就绪进度。",
  }
  if (ready.value) return { title: "世界已就绪", text: "服务器运行中，复制连接地址就可以加入。" }
  if (status.value.host === "online") return { title: "笔记本已上线", text: "Minecraft 正在准备中，可以在日志页面查看进度。" }
  if (status.value.shutdown === "off" || status.value.plug === "off") return { title: "服务器已休息", text: "准备好继续冒险了吗？点击开服即可唤醒服务器。" }
  return { title: "随时准备开服", text: "启动后会依次开启插座、连接笔记本并加载世界。" }
})
const elapsed = computed(() => operation.value?.created_at ? `${Math.floor(Math.max(0, clock.value / 1000 - operation.value.created_at) / 60)} 分钟` : "")
const memory = computed(() => status.value.memory_used == null ? "—" : `${(status.value.memory_used / 1073741824).toFixed(1)} GB`)
const memoryPercent = computed(() => status.value.memory_used != null && status.value.memory_max ? Math.min(100, status.value.memory_used / status.value.memory_max * 100) : 0)
const uptime = computed(() => status.value.uptime_seconds == null ? "—" : status.value.uptime_seconds < 3600 ? `${Math.floor(status.value.uptime_seconds / 60)} 分钟` : `${Math.floor(status.value.uptime_seconds / 3600)} 小时 ${Math.floor(status.value.uptime_seconds % 3600 / 60)} 分`)
const remaining = computed(() => {
  const policy = status.value.idle_policy
  const start = status.value.idle_since
  if (!status.value.policy_enabled || !policy || start == null || status.value.shutdown === "failed") return null
  const minutes = (value: string) => { const [hour, minute] = value.split(":").map(Number); return hour * 60 + minute }
  const dayStart = minutes(policy.day_start), nightStart = minutes(policy.night_start)
  let point = clock.value, deadline = point
  for (let index = 0; index < 4; index++) {
    const local = point + 28800000, midnight = Math.floor(local / 86400000) * 86400000
    const minute = Math.floor((local - midnight) / 60000), night = minute >= nightStart || minute < dayStart
    const boundary = midnight + (night ? minute >= nightStart ? dayStart + 1440 : dayStart : nightStart) * 60000 - 28800000
    deadline = Math.max(point, start * 1000 + (night ? policy.night_minutes : policy.day_minutes) * 60000)
    if (deadline <= boundary) break
    point = boundary + 1
  }
  const seconds = Math.max(0, Math.ceil((deadline - clock.value) / 1000))
  return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
})
const names: Record<string, string> = { unknown: "未确认", online: "已连接", offline: "离线", starting: "加载中", ready: "运行中", on: "供电中", off: "已断电", running: "运行中", exited: "已停止", created: "待启动", paused: "已暂停" }
function label(value?: string) { return value ? names[value] ?? value : "未确认" }

function restorePage() {
  const target = location.hash.slice(1)
  if (navigation.value.some(group => group.items.some(item => item.id === target))) page.value = target
  else if (!target) page.value = "overview"
}
function navigate(event: MouseEvent, item: MoeNavItem) {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return
  event.preventDefault()
  page.value = item.id
  error.value = ""
  notice.value = ""
}
function subscribe() {
  source?.close()
  connected.value = false
  const gameLog = admin.value && page.value === "console" ? encodeURIComponent(consoleGame.value) : ""
  source = new EventSource(`/api/v1/events?game_log=${gameLog}`)
  const appendLog = (event: Event) => { consoleLog.value = JSON.parse((event as MessageEvent).data) }
  source.addEventListener("game_log", appendLog)
  source.addEventListener("log", appendLog)
  source.addEventListener("status", event => { status.value = JSON.parse((event as MessageEvent).data) })
  source.addEventListener("session", () => {
    source?.close(); current.value = null; connected.value = false
    if (!loggingOut) error.value = "登录已失效，请重新登录"
  })
  source.onopen = () => { connected.value = true }
  source.onerror = () => { connected.value = false }
}
async function lifecycle(path: string) {
  if (soundEnabled.value) sounds.unlock()
  automaticPhase.value = null
  busy.value = true; error.value = ""; notice.value = ""
  try {
    const instance = selectedGame.value
    const endpoint = path === "server/start" ? `games/${encodeURIComponent(instance)}/start` : path
    await apiRequest(`/api/v1/${endpoint}`, { method: "POST" })
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
    if (soundEnabled.value && progress.value?.phase !== "running") void sounds.play("error")
  }
  finally { busy.value = false; confirmShutdown.value = false; confirmStop.value = false }
}
async function copyAddress(address: string) {
  try { await navigator.clipboard.writeText(address); notice.value = "游戏地址已复制" }
  catch { notice.value = `请手动复制：${address}` }
}
async function authenticate() {
  authBusy.value = true; error.value = ""
  try {
    current.value = await apiRequest<User>(setupRequired.value ? "/api/v1/setup" : "/api/v1/auth/login", { method: "POST", body: JSON.stringify({ username: username.value, password: password.value }) })
    password.value = ""; setupRequired.value = false; page.value = "overview"; subscribe()
  } catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { authBusy.value = false }
}
async function logout() {
  loggingOut = true
  try {
    await apiRequest("/api/v1/auth/logout", { method: "POST" })
    source?.close(); current.value = null; connected.value = false; error.value = ""; notice.value = ""; status.value = { host: "unknown", minecraft: "unknown", plug: "unknown" }
  } catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { loggingOut = false }
}
watch(page, (value, old) => {
  if (location.hash !== `#${value}`) history.pushState(null, "", `#${value}`)
  if (!current.value || (value !== "console" && old !== "console")) return
  if (current.value) subscribe()
})
watch(consoleGame, () => {
  consoleLog.value = undefined
  if (page.value !== "console" || !current.value) return
  subscribe()
})
watch(gameOptions, options => {
  if (!options.some(option => option.value === selectedGame.value)) selectedGame.value = options[0]?.value ?? ""
  if (!options.some(option => option.value === consoleGame.value)) consoleGame.value = options[0]?.value ?? ""
})
watch(theme, value => { document.documentElement.dataset.theme = value; localStorage.setItem("mcweb-theme", value) })
onMounted(async () => {
  window.addEventListener("hashchange", restorePage)
  theme.value = localStorage.getItem("mcweb-theme") === "dark" ? "dark" : "light"
  document.documentElement.dataset.theme = theme.value
  clockTimer = setInterval(() => { clock.value = Date.now() }, 1000)
  try {
    const setup = await apiRequest<{ required: boolean }>("/api/v1/setup")
    setupRequired.value = setup.required
    if (!setup.required) {
      const response = await apiFetch("/api/v1/auth/me")
      if (response.ok) { current.value = await response.json(); restorePage(); subscribe() }
      else if (response.status !== 401) throw new Error("暂时无法读取登录状态")
    }
  } catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { initializing.value = false }
})
watch(current, user => { if (!user) sounds.stop() })
onUnmounted(() => { window.removeEventListener("hashchange", restorePage); sounds.close(); source?.close(); if (clockTimer) clearInterval(clockTimer) })
</script>

<template>
  <MoeProvider>
    <div v-if="initializing" class="app-loading"><MoeProgress label="正在连接控制台" :value="null" /></div>
    <main v-else-if="!current" class="auth-page">
      <section class="auth-intro"><div class="brand"><span class="brand-mark"><MoeIcon name="grid" /></span><span>MC SERVER<span class="brand-caption">你的私人服务器</span></span></div><div class="auth-story"><span class="eyebrow">一个世界，随时出发</span><h1>想玩的时候，<br />再叫醒服务器。</h1><p>开服、查看状态、邀请朋友。<br />剩下的，交给你的 NAS。</p><div class="auth-cubes" aria-hidden="true"><span></span><span></span><span></span><span></span></div></div><p class="auth-footnote">按需开机 · 空闲休眠 · 实时管理</p></section>
      <section class="auth-main"><MoeCard class="auth-card" padding="lg"><div class="auth-heading"><MoeBadge color="primary">{{ setupRequired ? '首次使用' : '欢迎回来' }}</MoeBadge><h2>{{ setupRequired ? '创建管理员' : '登录控制台' }}</h2><p>{{ setupRequired ? '设置一个管理员账户，然后在网页连接你的设备。' : '使用管理员提供的账户，继续你的冒险。' }}</p></div><form @submit.prevent="authenticate"><MoeInput v-model="username" label="用户名" name="username" spellcheck="false" autocomplete="username" placeholder="你的账户名称" required /><MoeInput v-model="password" label="密码" name="password" type="password" :autocomplete="setupRequired ? 'new-password' : 'current-password'" :minlength="setupRequired ? 8 : undefined" :description="setupRequired ? '至少 8 位，无需包含特殊符号。' : undefined" required /><MoeAlert v-if="error" title="暂时无法继续" color="danger" announce>{{ error }}</MoeAlert><MoeButton type="submit" size="lg" :disabled="authBusy">{{ authBusy ? '正在处理…' : setupRequired ? '创建并进入控制台' : '登录' }}<MoeIcon name="arrow-right" /></MoeButton></form></MoeCard><p class="auth-help">{{ setupRequired ? '已有数据库会自动保留账户，无需重新初始化。' : '还没有账户？请联系服务器管理员。' }}</p></section>
    </main>
    <div v-else class="dashboard">
      <a class="skip-link" href="#main-content">跳到主要内容</a>
      <MoeSidebar class="app-sidebar" label="主导航" :groups="navigation" :active="page" @navigate="navigate"><template #header><div class="brand"><span class="brand-mark"><MoeIcon name="grid" /></span><span>MC SERVER<span class="brand-caption">服务器控制台</span></span></div></template><template #footer><div class="sidebar-account"><span class="account-avatar">{{ current.username.slice(0, 1).toUpperCase() }}</span><div><strong>{{ current.username }}</strong><span>{{ admin ? '管理员' : '玩家' }}</span></div><MoeButton icon-only variant="light" color="default" aria-label="退出登录" @click="logout"><MoeIcon name="logout" /></MoeButton></div></template></MoeSidebar>
      <div class="dashboard-main"><header class="topbar"><span class="topbar-location">控制台 <span>/</span> {{ heading.title }}</span><div class="topbar-actions"><span class="live-label"><i :class="{ connected }"></i>{{ connected ? '实时连接' : '正在重连' }}</span><MoeButton icon-only variant="light" color="default" :aria-label="theme === 'light' ? '切换深色主题' : '切换浅色主题'" @click="theme = theme === 'light' ? 'dark' : 'light'"><MoeIcon :name="theme === 'light' ? 'moon' : 'sun'" /></MoeButton><MoeButton class="mobile-logout" icon-only variant="light" color="default" aria-label="退出登录" @click="logout"><MoeIcon name="logout" /></MoeButton></div></header>
        <main id="main-content" tabindex="-1" class="page-content"><MoePageHeading :title="heading.title" :description="heading.description" /><MoeAlert v-if="error" class="page-feedback" title="操作未完成" color="danger" announce>{{ error }}</MoeAlert><MoeAlert v-else-if="notice" class="page-feedback" :title="notice" color="success" announce />
          <template v-if="page === 'overview'">
            <section class="server-hero" :data-ready="ready"><div class="hero-content"><MoeBadge :color="selectedReady ? 'success' : running ? 'info' : 'default'"><span class="status-dot"></span>{{ shuttingDown || (running && operation?.kind === 'shutdown') ? '正在关闭' : selectedReady ? '正在运行' : running ? '启动中' : '按需开服' }}</MoeBadge><h2>{{ summary.title }}</h2><p>{{ summary.text }}</p><div v-if="gameOptions.length > 1" class="game-picker"><MoeSelect v-model="selectedGame" label="选择要启动的游戏" :options="gameOptions" :disabled="busy || running" /></div><div class="hero-actions"><MoeButton v-if="needsSetup && admin" @click="page = 'connections'">配置设备 <MoeIcon name="arrow-right" /></MoeButton><MoeButton v-else :disabled="startDisabled" size="lg" @click="lifecycle('server/start')">{{ selectedReady ? '所选实例运行中' : running ? '操作进行中…' : '启动所选服务器' }}<MoeIcon v-if="!ready && !running" name="arrow-right" /></MoeButton><MoeButton v-if="admin && selectedInstance?.safe_stop && selectedReady" variant="bordered" color="default" :disabled="busy || running || shuttingDown || !connected" @click="confirmStop = true">停止所选实例</MoeButton><MoeButton v-if="admin && status.host === 'online'" variant="light" color="default" :disabled="busy || running || shuttingDown || !connected" @click="confirmShutdown = true">关闭笔记本</MoeButton><span v-if="running && elapsed" class="hero-elapsed">已用时 {{ elapsed }}</span><MoeButton class="hero-sound" variant="bordered" color="default" size="sm" :aria-pressed="soundEnabled" @click="togglePowerSound">音效 · {{ soundEnabled ? '开' : '关' }}</MoeButton></div></div>
              <PowerProgress v-if="progress" v-bind="progress" />
              <MoeAlert v-if="admin && (connectionProblem) && status.plug !== 'off'" class="hero-diagnostic" title="连接诊断" color="warning">
                <p>{{ connectionProblem }}</p>
                <MoeButton size="sm" variant="bordered" @click="page = 'connections'">打开连接设置</MoeButton>
              </MoeAlert>
            </section>
            <MoeAlert v-if="status.shutdown === 'failed' && progress?.phase !== 'failed'" title="关机已暂停" color="warning" class="page-feedback">{{ status.shutdown_error || '上一次关机未完成，请检查连接。' }}<template v-if="admin" #actions><MoeButton variant="light" size="sm" @click="page = 'automation'">查看关机设置</MoeButton></template></MoeAlert>
            <MoeAlert v-if="operation?.status === 'failed' && !progress" title="上次操作未完成" color="warning" class="page-feedback">{{ operation.detail }}</MoeAlert>
            <div v-if="selectedGame === 'minecraft'" class="metric-grid"><MoeCard><span class="metric-label">在线玩家</span><strong class="metric-value">{{ status.online ?? '—' }}<small> / {{ status.max_players ?? '—' }}</small></strong><span class="metric-hint">{{ ready ? status.online ? '有人正在探索世界' : '世界安静，等待下一次冒险' : '服务器就绪后显示' }}</span></MoeCard><MoeCard><span class="metric-label">服务器 TPS</span><strong class="metric-value">{{ status.tps?.toFixed(1) ?? '—' }}<small> / 20</small></strong><span class="metric-hint">{{ status.mspt == null ? '等待性能数据' : `${status.mspt.toFixed(1)} ms / tick` }}</span></MoeCard><MoeCard><span class="metric-label">游戏内存</span><strong class="metric-value">{{ memory }}</strong><MoeProgress v-if="status.memory_max" label="游戏内存使用" :value="memoryPercent" /><span v-else class="metric-hint">服务器就绪后显示</span></MoeCard><MoeCard><span class="metric-label">本次运行</span><strong class="metric-value metric-uptime">{{ uptime }}</strong><span class="metric-hint">{{ remaining ? `${remaining} 后进入关机流程` : status.policy_enabled ? '空闲时自动关机' : '自动关机未启用' }}</span></MoeCard></div>
            <div class="overview-grid">
              <div class="overview-primary">
                <MoeCard v-if="selectedGame === 'minecraft'" title="在线玩家" :description="status.online ? `${status.online} 位玩家正在服务器中` : '邀请朋友，一起填满这个世界'"><div v-if="status.players?.length" class="player-list"><div v-for="player in status.players" :key="player.uuid" class="player-item"><span class="player-avatar">{{ player.name.slice(0, 1).toUpperCase() }}</span><strong>{{ player.name }}</strong><MoeBadge color="success">在线</MoeBadge></div></div><MoeEmptyState v-else :title="ready ? '现在还没有玩家' : '服务器尚未就绪'" :description="ready ? '复制连接地址，邀请朋友加入。' : '开服后会实时显示在线玩家。'" icon="user" /></MoeCard><MoeCard v-if="selectedGame === 'minecraft' && status.minecraft_version" class="version-card"><span>运行版本</span><div><MoeBadge>Minecraft {{ status.minecraft_version }}</MoeBadge><MoeBadge v-if="status.forge_version">Forge {{ status.forge_version }}</MoeBadge><MoeBadge v-else-if="status.neoforge_version">NeoForge {{ status.neoforge_version }}</MoeBadge><MoeBadge>Command API {{ status.mod_version }}</MoeBadge></div></MoeCard>
                <PlugPower v-if="status.plug_meter" :key="status.plug_meter" :sample="status.plug_power" :connected="connected" />
              </div>
              <div class="overview-secondary">
                <MoeCard title="连接状态"><div class="connection-row"><span>笔记本 SSH</span><MoeBadge :color="status.host === 'online' ? 'success' : 'default'">{{ label(status.host) }}</MoeBadge></div><div class="connection-row"><span>所选实例容器</span><MoeBadge :color="selectedContainer === 'running' ? 'success' : 'default'">{{ label(selectedContainer) }}</MoeBadge></div><div class="connection-row"><span>智能插座</span><MoeBadge :color="status.plug === 'on' ? 'success' : 'default'">{{ label(status.plug) }}</MoeBadge></div></MoeCard>
                <MoeCard :title="`${selectedInstance?.name ?? 'Minecraft'} 连接地址`"><div v-for="address in connectionAddresses" :key="address.name" class="address-item"><span>{{ address.name }}</span><code>{{ address.value }}</code><MoeButton icon-only variant="light" color="default" :aria-label="`复制${address.name}地址`" @click="copyAddress(address.value!)"><MoeIcon name="copy" /></MoeButton></div><p class="panel-note">{{ connectionAddresses.length ? '按所在网络选择连接地址。' : '此实例尚未配置玩家连接地址。' }}</p></MoeCard>
              </div>
            </div>
          </template>
          <template v-else-if="page === 'console' && admin"><MoeSelect v-if="gameOptions.length > 1" v-model="consoleGame" class="game-picker" label="管理哪个游戏实例" :options="gameOptions" /><GameConsole v-if="consoleInstance" :key="consoleInstance.id" :instance="consoleInstance.id" :kind="consoleInstance.kind" :command-enabled="consoleInstance.command_enabled" :live-log="consoleLog" /><MoeAlert v-else title="尚未配置游戏实例" color="info">在连接设置添加实例后即可查看日志与命令。</MoeAlert></template>
          <template v-else-if="page === 'connections' && admin"><div class="settings-stack"><SSHSettings /><GameSettings /><PlugSettings /></div></template>
          <AutomationRules v-else-if="page === 'maa' && admin" :run="status.automation" />
          <template v-else-if="page === 'automation' && admin"><MoeAlert v-if="!gameOptions.some(game => game.value === 'minecraft')" title="暂无支持空闲规则的实例" color="info">当前空闲规则需要兼容 Minecraft 的玩家状态流。</MoeAlert><Policy v-else class="automation-note" :applied-revision="status.policy_revision" :effective-enabled="status.policy_enabled" :shutdown-state="status.shutdown" :shutdown-error="status.shutdown_error" /><MoeCard v-if="gameOptions.some(game => game.value === 'minecraft')" class="automation-note" title="关机如何进行"><ol><li>NAS 根据在线人数和日夜时间计算连续空闲。</li><li>达到阈值后，mod 再次检查玩家状态并保存世界。</li><li>Minecraft 容器正常退出后，NAS 复核所有实例，再决定是否关闭笔记本。</li><li>插座按米家中的低功率规则断电。</li></ol><p class="panel-note">NAS 和笔记本失去连接时，自动关机会暂停。有人加入时重新计时。</p></MoeCard></template>
          <Users v-else-if="page === 'accounts' && admin" :is-admin="true" />
          <Users v-else-if="page === 'account'" :is-admin="false" />
          <footer class="page-footer"><span>MC Server WebUI</span><span>按需开服，安心游玩。</span></footer>
        </main>
      </div>
      <MoeDialog v-model:open="confirmStop" :title="`停止 ${selectedInstance?.name ?? '实例'}？`" description="将请求保存并停止所选游戏。笔记本保持开机。" close-label="关闭对话框" :show-close-action="false"><template #footer><div class="dialog-actions"><MoeButton variant="bordered" color="default" @click="confirmStop = false">取消</MoeButton><MoeButton color="danger" :disabled="busy" @click="lifecycle(`admin/games/${encodeURIComponent(selectedGame)}/stop`)">确认停服</MoeButton></div></template></MoeDialog>
      <MoeDialog v-model:open="confirmShutdown" title="关闭笔记本？" description="NAS 会复核所有受管实例。还有游戏运行或状态未知时，笔记本保持开机。" close-label="关闭对话框" :show-close-action="false"><template #footer><div class="dialog-actions"><MoeButton variant="bordered" color="default" @click="confirmShutdown = false">取消</MoeButton><MoeButton color="danger" :disabled="busy" @click="lifecycle('admin/host/poweroff')">{{ busy ? '正在提交…' : '确认关机' }}</MoeButton></div></template></MoeDialog>
    </div>
  </MoeProvider>
</template>
