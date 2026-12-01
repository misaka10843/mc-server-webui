<script setup lang="ts">
import { onMounted, ref, watch } from "vue"
import MoeAlert from "@moetopia/ui/components/Alert"
import MoeTabs from "@moetopia/ui/components/Tabs"
import LogViewer from "./LogViewer.vue"
import Console from "./Console.vue"
import { apiRequest } from "./api"

const props = defineProps<{ instance: string; kind?: string; commandEnabled?: boolean; liveLog?: { line: string } }>()
const logs = ref<string[]>([])
const error = ref("")
const loading = ref(false)
const tab = ref("logs")
const path = `/api/v1/admin/games/${encodeURIComponent(props.instance)}`
async function load() {
  if (loading.value) return
  loading.value = true; error.value = ""
  try { logs.value = (await apiRequest<{ lines: string[] }>(path + "/logs")).lines }
  catch (e) { error.value = e instanceof Error ? e.message : "无法读取日志" }
  finally { loading.value = false }
}
watch(() => props.liveLog, entry => {
  if (!entry) return
  logs.value.push(entry.line)
  if (logs.value.length > 5000) logs.value.splice(0, logs.value.length - 5000)
})
onMounted(load)
</script>

<template>
  <div class="settings-stack">
    <MoeAlert v-if="error" title="游戏控制台" color="warning" announce>{{ error }}</MoeAlert>
    <MoeTabs v-model="tab" label="控制台内容" variant="segmented"
      :items="[{ value: 'logs', label: '实时日志' }, { value: 'commands', label: '命令终端' }]">
      <template #logs><LogViewer :lines="logs" :loading="loading" @reload="load" /></template>
      <template #commands>
        <Console v-if="commandEnabled" :instance="instance" :completion="kind === 'minecraft'"
          :player-command="kind === 'zomboid' ? 'players' : kind === 'terraria' ? '/playing' : 'list'" />
        <p v-else class="panel-note">此实例尚未配置命令接口。</p>
      </template>
    </MoeTabs>
  </div>
</template>
