<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import MoeCard from "@moetopia/ui/components/Card"
import MoeButton from "@moetopia/ui/components/Button"
import MoeTextarea from "@moetopia/ui/components/Textarea"
import MoeAlert from "@moetopia/ui/components/Alert"
import MoeInput from "@moetopia/ui/components/Input"
import MoeSwitch from "@moetopia/ui/components/Switch"
import { apiRequest } from "./api"

defineProps<{ run?: { status: string; detail: string } }>()
const source = ref("")
type Rule = { enabled: boolean; daily_at: string; profile: string; task: string; shutdown_after: boolean; protect_containers: string[] }
const rule = ref<Rule>()
const raw = ref(false)
const output = ref<string>()
const containers = computed({
  get: () => rule.value?.protect_containers.join(", ") ?? "",
  set: (value: string) => { if (rule.value) rule.value.protect_containers = value.split(/[,，]/).map(name => name.trim()).filter(Boolean) },
})
const message = ref("")
const error = ref("")
const busy = ref(false)
async function act(action: "load" | "save" | "run" | "log") {
  busy.value = true
  error.value = ""
  message.value = ""
  try {
    const path = "/api/v1/admin/automation"
    if (action === "run") {
      await apiRequest(path + "/run", { method: "POST" })
      message.value = "已提交已保存的任务"
    } else if (action === "log") {
      output.value = (await apiRequest<{ output: string }>(path + "/log")).output
    } else {
      rule.value = action === "load" ? await apiRequest<Rule>(path) :
        await apiRequest<Rule>(path, { method: "PUT", body: raw.value ? source.value : JSON.stringify(rule.value) })
      source.value = JSON.stringify(rule.value, null, 2)
      if (action === "save") message.value = "规则已保存"
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}
onMounted(() => act("load"))
</script>

<template>
  <MoeCard title="明日方舟 · MAA" description="管理笔记本上的 maa-cli 任务。运行时间使用中国标准时间。">
    <form v-if="rule" @submit.prevent="act('save')">
      <template v-if="!raw">
        <div class="form-grid">
          <MoeSwitch v-model="rule.enabled" label="启用每日任务" />
          <MoeInput name="daily_at" autocomplete="off" v-model="rule.daily_at" label="运行时间" type="time" required />
          <MoeInput name="profile" autocomplete="off" v-model="rule.profile" label="MAA 配置名称" required />
          <MoeInput name="task" autocomplete="off" v-model="rule.task" label="MAA 任务名称" required />
          <MoeSwitch v-model="rule.shutdown_after" label="成功后尝试关机" />
        </div>
        <MoeInput :model-value="containers" label="受保护容器" description="多个容器用逗号分隔。已登记的游戏实例会自动纳入关机检查。" @change="containers = ($event.target as HTMLInputElement).value" />
      </template>
      <MoeTextarea name="source" autocomplete="off" v-else v-model="source" label="JSON 规则" :rows="10" spellcheck="false" />
      <div class="form-actions">
        <MoeButton type="submit" :disabled="busy">保存规则</MoeButton>
        <MoeButton variant="bordered" :disabled="busy || run?.status === 'running'" @click="act('run')">立即运行已保存任务</MoeButton>
        <MoeButton variant="light" :disabled="busy || raw" @click="source = JSON.stringify(rule, null, 2); raw = true">编辑 JSON</MoeButton>
        <MoeButton v-if="raw" variant="light" @click="raw = false">返回表单</MoeButton>
      </div>
    </form>
    <MoeAlert v-if="error" :title="error" color="danger" announce />
    <p v-if="message" role="status">{{ message }}</p>
    <p v-if="run" role="status">{{ run.detail }}</p>
    <MoeButton variant="light" :disabled="busy" @click="act('log')">查看最近日志</MoeButton>
    <pre v-if="output !== undefined" class="console-output">{{ output || "暂无任务日志" }}</pre>
  </MoeCard>
</template>
