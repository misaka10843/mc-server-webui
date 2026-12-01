<script setup lang="ts">
import { computed, ref, watch } from "vue"
import MoeButton from "@moetopia/ui/components/Button"
import MoeCard from "@moetopia/ui/components/Card"
import MoeInput from "@moetopia/ui/components/Input"
import { apiRequest } from "./api"

type History = { supported: boolean; today?: string; days?: Record<string, number> }
const props = defineProps<{ sample?: [number, number] | null; connected: boolean }>()
const history = ref<History>()
const tariff = ref(localStorage.getItem("mcweb-electricity-rate") ?? "")
const period = ref(7)
const selected = ref("")
const error = ref("")
const loading = ref(false)
const kwh = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const yuan = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" })
const watts = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 })
const shortDate = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", timeZone: "UTC" })
const tariffValue = computed(() => tariff.value.trim() && Number.isFinite(Number(tariff.value)) && Number(tariff.value) >= 0 ? Number(tariff.value) : null)

async function load(signal?: AbortSignal) {
  loading.value = true
  error.value = ""
  try {
    const data = await apiRequest<History>("/api/v1/server/plug/energy", { signal })
    if (!signal?.aborted) history.value = data
  } catch (e) {
    if (!signal?.aborted) error.value = e instanceof Error ? e.message : "暂时无法读取米家电量"
  } finally {
    if (!signal?.aborted) loading.value = false
  }
}
watch(() => props.connected, (connected, _, onCleanup) => {
  if (!connected) { loading.value = false; return }
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  void load(controller.signal)
}, { immediate: true })
watch(tariff, value => localStorage.setItem("mcweb-electricity-rate", value))

const days = computed(() => {
  if (!history.value?.today) return []
  const end = Date.parse(history.value.today)
  return Array.from({ length: period.value }, (_, index) => {
    const date = new Date(end - (period.value - 1 - index) * 86400000)
    const key = date.toISOString().slice(0, 10)
    return { key, label: shortDate.format(date), value: history.value?.days?.[key] ?? null }
  })
})
const measured = computed(() => days.value.filter(day => day.value !== null))
const total = computed(() => measured.value.reduce((sum, day) => sum + (day.value ?? 0), 0))
const peak = computed(() => {
  const max = Math.max(.01, ...measured.value.map(day => day.value ?? 0))
  const unit = 10 ** Math.floor(Math.log10(max))
  return Math.ceil(max / unit) * unit
})
const active = computed(() => days.value.find(day => day.key === selected.value) ?? days.value.at(-1))
</script>

<template>
  <MoeCard title="插座用电" description="米家云日用电量 · 中国标准时间">
    <div class="energy-metrics">
      <div><span>当前功率</span><strong>{{ connected && sample ? `${watts.format(sample[1])} W` : "—" }}</strong></div>
      <div><span>{{ period }} 天已记录用电</span><strong>{{ measured.length ? `${kwh.format(total)} kWh` : "—" }}</strong></div>
      <div><span>估算电费</span><strong>{{ measured.length && tariffValue !== null ? yuan.format(total * tariffValue) : "—" }}</strong></div>
      <MoeInput v-if="history?.supported" v-model="tariff" label="电价（元/kWh）" name="electricity-rate" autocomplete="off" inputmode="decimal" placeholder="例如 0.60…" />
    </div>
    <div v-if="history?.supported || error" class="energy-actions">
      <template v-if="history?.supported">
        <MoeButton v-for="range in [7, 30]" :key="range" size="sm" :variant="period === range ? 'solid' : 'bordered'" :aria-pressed="period === range" @click="period = range">{{ range }} 天</MoeButton>
      </template>
      <MoeButton size="sm" variant="light" :disabled="loading || !connected" @click="load()">重新读取</MoeButton>
    </div>
    <p v-if="error" role="status" class="field-error">{{ error }}</p>
    <p v-else-if="loading && !history" role="status" class="panel-note">正在读取米家电量…</p>
    <p v-else-if="history?.supported === false" class="panel-note">日用电历史需要通过米家云连接支持该功能的插座。</p>
    <p v-else-if="history?.supported && !measured.length" class="panel-note">米家暂无这段时间的用电记录。</p>
    <template v-if="measured.length">
      <div class="energy-chart">
        <div class="energy-axis" aria-hidden="true"><span>{{ kwh.format(peak) }}</span><span>{{ kwh.format(peak / 2) }}</span><span>0</span></div>
        <div class="energy-plot" :style="{ '--columns': period }" aria-label="每日用电量（kWh）">
          <button v-for="day in days" :key="day.key" type="button"
            :aria-label="`${day.label}：${day.value === null ? '无记录' : kwh.format(day.value) + ' kWh'}`"
            :aria-pressed="active?.key === day.key" @click="selected = day.key">
            <span v-if="day.value !== null" :style="{ height: `${day.value / peak * 100}%` }" />
          </button>
        </div>
        <div class="energy-dates"><span>{{ days[0]?.label }}</span><span>{{ days[Math.floor(days.length / 2)]?.label }}</span><span>{{ days.at(-1)?.label }}</span></div>
      </div>
      <p v-if="active" class="energy-selection" role="status">{{ active.label }} · {{ active.value === null ? "无记录" : `${kwh.format(active.value)} kWh` }}</p>
      <p class="panel-note">米家返回 {{ measured.length }} / {{ period }} 天记录。缺失日期留空，电费只计已记录用电。</p>
    </template>
  </MoeCard>
</template>

<style scoped>
.energy-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(8rem, 1fr)); align-items: end; gap: 1rem; }
.energy-metrics > div { display: grid; min-width: 0; gap: .3rem; }
.energy-metrics span, .energy-axis, .energy-dates { color: var(--moe-muted); font-size: .82rem; }
.energy-metrics strong { font-size: 1.3rem; font-variant-numeric: tabular-nums; }
.energy-actions { display: flex; gap: .5rem; flex-wrap: wrap; margin-block: 1.25rem 1rem; }
.energy-chart { display: grid; grid-template-columns: 3rem minmax(0, 1fr); gap: .45rem .5rem; }
.energy-axis { display: flex; flex-direction: column; justify-content: space-between; text-align: end; }
.energy-plot { display: grid; grid-template-columns: repeat(var(--columns), minmax(0, 1fr)); gap: clamp(1px, .5vw, 5px); height: 10rem; border-block: 1px solid var(--moe-line); background: linear-gradient(var(--moe-line), var(--moe-line)) center / 100% 1px no-repeat; }
.energy-plot button { display: flex; align-items: end; min-width: 0; border: 0; padding: 0; touch-action: manipulation; }
.energy-plot button:is(:hover, [aria-pressed="true"]) { background: var(--moe-accent); }
.energy-plot button:focus-visible { outline: 2px solid var(--moe-primary); outline-offset: -2px; }
.energy-plot button span { width: 100%; min-height: 2px; background: var(--moe-primary); border-radius: 4px 4px 0 0; }
.energy-dates { grid-column: 2; display: flex; justify-content: space-between; }
.energy-selection { margin: .9rem 0 .3rem; font-weight: 650; }
</style>
