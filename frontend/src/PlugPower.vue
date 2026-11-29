<script setup lang="ts">
import { computed, ref, watch } from "vue"
import MoeCard from "@moetopia/ui/components/Card"
import MoeInput from "@moetopia/ui/components/Input"
import { apiRequest } from "./api"

type Sample = [time: number, watts: number]
const props = defineProps<{ sample?: Sample | null; connected: boolean; minute: number }>()
const samples = ref<Sample[]>([])
const tariff = ref(localStorage.getItem("mcweb-electricity-rate") ?? "")
const loadError = ref("")
const day = 86400
const bucket = 900
const start = computed(() => props.minute * 60 - day)
const currentWatts = computed(() => props.connected && props.sample && props.sample[0] >= props.minute * 60 - 120 ? props.sample[1] : null)
const tariffValue = computed(() => tariff.value.trim() && Number.isFinite(Number(tariff.value)) && Number(tariff.value) >= 0 ? Number(tariff.value) : null)

function merge(incoming: Sample[]) {
  const byTime = new Map<number, Sample>()
  for (const sample of [...samples.value, ...incoming]) {
    if (sample[0] >= start.value - 120) byTime.set(sample[0], sample)
  }
  samples.value = [...byTime.values()].sort((a, b) => a[0] - b[0])
}

watch(() => props.sample?.[0], () => { if (props.sample) merge([props.sample]) }, { immediate: true })
watch(() => props.connected, async (connected, _, onCleanup) => {
  if (!connected) return
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  try {
    const result = await apiRequest<{ samples: Sample[] }>("/api/v1/server/plug/power", { signal: controller.signal })
    if (!controller.signal.aborted) {
      merge(result.samples)
      loadError.value = ""
    }
  } catch {
    if (!controller.signal.aborted) loadError.value = "暂时无法加载用电历史"
  }
}, { immediate: true })
watch(tariff, value => localStorage.setItem("mcweb-electricity-rate", value))

const chart = computed(() => {
  const bins = Array.from({ length: 96 }, () => ({ watts: 0, count: 0 }))
  let wattSeconds = 0
  let covered = 0
  let previous: Sample | undefined
  for (const point of samples.value) {
    const [time, watts] = point
    const index = Math.floor((time - start.value) / bucket)
    if (index >= 0 && index <= bins.length) {
      const bin = bins[Math.min(index, bins.length - 1)]
      bin.watts += watts
      bin.count++
    }
    if (previous && time > start.value && time - previous[0] <= 120) {
      const seconds = time - Math.max(start.value, previous[0])
      const firstWatts = watts + (previous[1] - watts) * seconds / (time - previous[0])
      wattSeconds += (firstWatts + watts) / 2 * seconds
      covered += seconds
    }
    previous = point
  }
  const bars = bins.map(bin => bin.count ? bin.watts / bin.count : null)
  return { bars, peak: Math.max(1, ...bars.map(watts => watts ?? 0)), covered, kwh: wattSeconds / 3600000 }
})
</script>

<template>
  <MoeCard title="插座用电" description="最近 24 小时 · 每 15 分钟平均功率">
    <div class="power-summary">
      <div><span>当前功率</span><strong>{{ currentWatts !== null ? `${currentWatts.toFixed(1)} W` : "—" }}</strong></div>
      <div><span>记录时段耗电</span><strong>{{ chart.covered ? `${chart.kwh.toFixed(3)} kWh` : "—" }}</strong></div>
      <div><span>估算电费</span><strong>{{ chart.covered && tariffValue !== null ? `¥${(chart.kwh * tariffValue).toFixed(2)}` : "—" }}</strong></div>
      <MoeInput v-model="tariff" label="电价（元/kWh）" inputmode="decimal" placeholder="填写你家的电价" />
    </div>
    <p v-if="loadError" class="panel-note">{{ loadError }}</p>
    <template v-if="chart.bars.some(watts => watts !== null)">
      <div class="power-chart" role="img" aria-label="最近 24 小时的平均功率柱状图，空白表示没有数据">
        <div v-for="(watts, index) in chart.bars" :key="index" class="power-column"
          :title="watts === null ? '无记录' : `${new Date((start + index * 900) * 1000).toLocaleString()} · ${watts.toFixed(1)} W`">
          <span v-if="watts !== null" :style="{ height: `${Math.max(2, watts / chart.peak * 100)}%` }" />
        </div>
      </div>
      <div class="power-axis"><span>24 小时前</span><span>12 小时前</span><span>现在</span></div>
      <p class="panel-note">采样覆盖 {{ Math.min(100, Math.floor(chart.covered / 864)) }}%。耗电和电费根据已采集的功率估算，断线时段留空。</p>
    </template>
    <p v-else class="panel-note">等待插座上报功率，或检查米家设备是否在线。</p>
  </MoeCard>
</template>

<style scoped>
.power-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(8rem, 1fr)); gap: 1rem; align-items: end; }
.power-summary > div { display: grid; gap: .25rem; }
.power-summary span, .power-axis { opacity: .75; font-size: .85rem; }
.power-summary strong { font-size: 1.35rem; font-variant-numeric: tabular-nums; }
.power-chart { display: grid; grid-template-columns: repeat(96, minmax(0, 1fr)); height: 8rem; margin-top: 1.25rem; border-block-end: 1px solid currentColor; }
.power-column { display: flex; align-items: end; padding-inline: .25px; }
.power-column span { width: 100%; background: #639fef; border-radius: 2px 2px 0 0; }
.power-axis { display: flex; justify-content: space-between; padding-top: .4rem; }
</style>
