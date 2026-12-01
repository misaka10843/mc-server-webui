<script setup lang="ts">
defineProps<{
  title: string
  steps: { value: string; label: string }[]
  index: number
  phase: "running" | "complete" | "failed"
  detail: string
}>()
</script>

<template>
  <section class="power-progress" :data-phase="phase" :aria-label="title">
    <header>
      <div class="power-signal" aria-hidden="true"><i /><i /><i /><b /></div>
      <div><strong>{{ title }}</strong><p role="status">{{ detail }}</p></div>
    </header>
    <ol>
      <li v-for="(step, position) in steps" :key="step.value"
        :data-state="phase === 'complete' || position < index ? 'done' : position === index ? phase : 'pending'"
        :aria-current="phase === 'running' && position === index ? 'step' : undefined">
        <span class="step-dot" aria-hidden="true">{{ phase === 'complete' || position < index ? '✓' : phase === 'failed' && position === index ? '!' : '' }}</span>
        <span>{{ step.label }}</span>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.power-progress { grid-column: 1 / -1; min-width: 0; padding: 16px 20px; border: 1px solid var(--moe-line); border-radius: 16px; background: var(--moe-surface); }
header { display: flex; gap: 14px; align-items: center; }
header > div:last-child { min-width: 0; overflow-wrap: anywhere; }
header p { margin: 4px 0 0; font-size: .83rem; color: var(--moe-muted); }
ol { display: grid; grid-auto-columns: minmax(0, 1fr); grid-auto-flow: column; gap: 8px; padding: 0; margin: 16px 0 0; list-style: none; }
li { display: flex; align-items: center; gap: 7px; padding-block: 9px 2px; border-top: 2px solid var(--moe-line); font-size: .78rem; color: var(--moe-muted); }
li[data-state="done"], li[data-state="running"] { border-color: var(--moe-primary); color: var(--moe-primary); }
.step-dot { width: 16px; height: 16px; flex: 0 0 16px; display: grid; place-items: center; border-radius: 50%; background: var(--moe-accent); }
li[data-state="running"] .step-dot { background: currentColor; animation: step-pulse 1.4s ease-out infinite; }
.power-signal { position: relative; width: 42px; height: 42px; flex: 0 0 42px; border-radius: 12px; background: var(--moe-accent); color: var(--moe-primary); }
.power-signal i { position: absolute; left: 50%; top: calc(50% + 6px); width: var(--arc); height: var(--arc); translate: -50% -50%; border: 2px solid transparent; border-top-color: currentColor; border-radius: 50%; }
.power-signal i:nth-child(1) { --arc: 32px; --delay: .4s; }
.power-signal i:nth-child(2) { --arc: 23px; --delay: .2s; }
.power-signal i:nth-child(3) { --arc: 14px; --delay: 0s; }
.power-signal b { position: absolute; top: calc(50% + 8px); left: 50%; translate: -50% -50%; width: 4px; height: 4px; border-radius: 50%; background: currentColor; }
[data-phase="running"] i { animation: signal 1.4s var(--delay) 3 both; }
[data-phase="complete"] .power-signal { animation: step-pulse .55s ease-out; }
[data-phase="failed"] .power-signal, li[data-state="failed"] { color: #d75062; }
[data-phase="failed"] .power-signal { animation: signal-error .35s ease-out; }
li[data-state="failed"] { border-color: currentColor; }
@keyframes signal { 0%, 85%, 100% { opacity: .25; } 30%, 65% { opacity: 1; } }
@keyframes step-pulse { 0% { box-shadow: 0 0 0 0 currentColor; } 100% { box-shadow: 0 0 0 8px transparent; } }
@keyframes signal-error { 25%, 75% { transform: translateX(-3px); } 50% { transform: translateX(3px); } }
@media (max-width: 700px) { ol { grid-auto-flow: row; gap: 4px; } li { border-top: 0; border-inline-start: 2px solid var(--moe-line); padding: 4px 8px; } }
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation: none !important; } }
</style>
