<script setup lang="ts">
import { onMounted, ref } from "vue"
import MoeAlert from "@moetopia/ui/components/Alert"
import MoeButton from "@moetopia/ui/components/Button"
import MoeCard from "@moetopia/ui/components/Card"
import MoeInput from "@moetopia/ui/components/Input"
import MoeSelect from "@moetopia/ui/components/Select"
import { apiRequest } from "./api"

type Game = { id: string; name: string; container: string; kind: string; address: string; lan_address: string; control_port: number | null; control_token: string; control_configured?: boolean }
const games = ref<Game[]>([])
const loading = ref(true)
const loaded = ref(false)
const saving = ref(false)
const error = ref("")
const saved = ref(false)
const kinds = [{ value: "generic", label: "通用 Docker 容器" }, { value: "minecraft", label: "Minecraft · Command API" }, { value: "zomboid", label: "僵尸毁灭工程 · RCON" }, { value: "terraria", label: "泰拉瑞亚 · TShock REST" }]
const normalize = (items: Game[]) => items.map(game => ({ ...game, control_token: "" }))
function add() {
  games.value.push({ id: "", name: "", container: "", kind: "generic", address: "", lan_address: "", control_port: null, control_token: "" })
}
async function save() {
  saving.value = true; error.value = ""; saved.value = false
  try {
    const result = await apiRequest<Game[]>("/api/v1/admin/games", { method: "PUT", body: JSON.stringify(games.value) })
    games.value = normalize(result)
    saved.value = true
  } catch (e) { error.value = e instanceof Error ? e.message : "无法保存实例" }
  finally { saving.value = false }
}
onMounted(async () => {
  try { games.value = normalize(await apiRequest<Game[]>("/api/v1/admin/games")); loaded.value = true }
  catch (e) { error.value = e instanceof Error ? e.message : "无法读取游戏实例" }
  finally { loading.value = false }
})
</script>

<template>
  <MoeCard title="游戏实例" description="填写笔记本上已有的 Docker 容器。保存后，实例会出现在开服页。" padding="lg">
    <p v-if="loading" role="status">正在读取实例…</p>
    <form v-else-if="loaded" @submit.prevent="save">
      <fieldset v-for="(game, index) in games" :key="index" class="game-settings-form" :disabled="saving">
        <legend>{{ game.name || "新游戏实例" }}</legend>
        <div class="form-grid">
          <template v-if="game.id !== 'minecraft'">
          <MoeInput v-model="game.name" name="game-name" label="显示名称" autocomplete="off" required />
          <MoeInput v-model="game.id" name="game-id" label="实例 ID" pattern="[a-z0-9][a-z0-9_-]*" autocomplete="off" spellcheck="false" placeholder="例如 zomboid…" required />
          <MoeInput v-model="game.container" name="game-container" label="Docker 容器名" autocomplete="off" spellcheck="false" required />
          <MoeSelect v-model="game.kind" label="游戏与命令接口" :options="kinds" />
          </template>
          <p v-else class="panel-note form-span">Minecraft 容器 · <code translate="no">{{ game.container }}</code>。容器名、端口和密钥在「笔记本连接」配置。</p>
          <MoeInput v-model="game.lan_address" name="game-lan-address" label="局域网连接地址（可选）" autocomplete="off" spellcheck="false" />
          <MoeInput v-model="game.address" name="game-address" label="对外连接地址（可选）" placeholder="例如 play.example.com:25565…" autocomplete="off" spellcheck="false" />
          <template v-if="game.kind !== 'generic' && game.id !== 'minecraft'">
            <MoeInput :model-value="game.control_port == null ? '' : String(game.control_port)"
              name="control-port" inputmode="numeric" pattern="[0-9]{1,5}" maxlength="5" autocomplete="off"
              :label="game.kind === 'zomboid' ? 'RCON 端口（可选）' : game.kind === 'minecraft' ? 'Command API 端口（可选）' : 'TShock REST 端口（可选）'"
              @update:model-value="value => game.control_port = value ? Number(value) : null" />
            <MoeInput v-if="game.control_port" v-model="game.control_token" name="control-token" type="password" autocomplete="off"
              :label="game.kind === 'zomboid' ? 'RCON 密码' : game.kind === 'minecraft' ? 'Command API 密钥' : 'TShock REST Token'"
              :description="game.control_configured ? '留空沿用原密钥。清空端口即可禁用命令接口。' : '填写游戏服务端设置的密钥。'" />
          </template>
        </div>
        <MoeButton v-if="game.id !== 'minecraft'" type="button" variant="light" color="danger" @click="games.splice(index, 1)">从配置移除</MoeButton>
      </fieldset>
      <div class="form-actions">
        <MoeButton type="button" variant="bordered" :disabled="saving" @click="add">添加实例</MoeButton>
        <MoeButton type="submit" :disabled="saving">{{ saving ? "正在保存…" : "保存实例配置" }}</MoeButton>
      </div>
    </form>
    <MoeAlert v-if="error" class="form-message" title="实例设置未完成" color="danger" announce>{{ error }}</MoeAlert>
    <MoeAlert v-else-if="saved" class="form-message" title="游戏实例已更新" color="success" announce />
  </MoeCard>
</template>

<style scoped>
.game-settings-form { min-width: 0; padding: 1rem; margin-block: 0 1rem; border: 1px solid var(--moe-line); border-radius: 12px; }
.game-settings-form legend { padding-inline: .5rem; font-weight: 650; overflow-wrap: anywhere; }
.game-settings-form .form-grid { margin-bottom: .8rem; }
</style>
