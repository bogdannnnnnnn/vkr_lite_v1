<script setup lang="ts">
import { onMounted, onBeforeUnmount, watch, ref } from "vue";
import * as echarts from "echarts/core";
import { LineChart } from "echarts/charts";
import {
  GridComponent,
  TooltipComponent,
  LegendComponent,
  DataZoomComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
echarts.use([
  LineChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  DataZoomComponent,
  CanvasRenderer,
]);
const props = defineProps<{ series: any[]; unit?: string; time?: boolean; points?: boolean }>();
const el = ref<HTMLDivElement>();
let chart: echarts.ECharts | undefined;
let observer: ResizeObserver;
function draw() {
  chart?.setOption(
    {
      animation: false,
      color: ["#2d9581", "#c39345", "#8075b5"],
      grid: { left: 55, right: 20, top: 40, bottom: 50 },
      legend: { top: 0, textStyle: { color: "#718079" } },
      tooltip: { trigger: "axis" },
      xAxis: {
        type: props.time ? "time" : "value",
        axisLabel: { color: "#7b8880", fontSize: 10 },
        splitLine: { show: false },
      },
      yAxis: {
        type: "value",
        name: props.unit || "g",
        axisLabel: { color: "#7b8880", fontSize: 10 },
        splitLine: { lineStyle: { color: "#edf0eb" } },
      },
      dataZoom: [{ type: "inside" }],
      series: props.series.map((s) => ({
        ...s,
        type: "line",
        showSymbol: props.points || false,
        showAllSymbol: props.points || false,
        symbol: "circle",
        symbolSize: props.points ? 6 : 4,
        smooth: false,
        connectNulls: false,
        lineStyle: { width: 1.5 },
      })),
    },
    true,
  );
}
onMounted(() => {
  chart = echarts.init(el.value!);
  observer = new ResizeObserver(() => chart?.resize());
  observer.observe(el.value!);
  draw();
});
watch(() => [props.series, props.points], draw, { deep: true });
onBeforeUnmount(() => {
  observer?.disconnect();
  chart?.dispose();
});
</script>
<template>
  <div
    ref="el"
    class="chart"
    role="img"
    :aria-label="`График ${unit || 'ускорения'}, оси X Y Z`"
  ></div>
</template>
