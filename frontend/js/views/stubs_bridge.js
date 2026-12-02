import { api } from "../api.js";
const { ref, onMounted, defineComponent } = Vue;
export function createStubsBridge() {
  return defineComponent({
    name: "StubsBridge",
    setup() {
      const thermo = ref({});
      const humidity = ref({});
      const timeoutRaw = ref("THERMO-E42 外置测温仪空桩读秒超时断连 raw=probe/manual");
      async function load() {
        thermo.value = await api("/api/stubs/thermo");
        humidity.value = await api("/api/stubs/humidity");
      }
      async function setThermo(on) {
        await api("/api/stubs/thermo", { method: "POST", body: { connected: on, last_temp_c: on ? 860 : null } });
        await load();
      }
      async function markTimeout() {
        await api("/api/stubs/thermo/timeout", { method: "POST", body: { raw: timeoutRaw.value } });
        await load();
      }
      async function setHumidity(on) {
        await api("/api/stubs/humidity", { method: "POST", body: { connected: on, rh_pct: on ? 42 : null } });
        await load();
      }
      onMounted(load);
      return { thermo, humidity, timeoutRaw, setThermo, setHumidity, markTimeout };
    },
    template: `
    <div class="panel">
      <h3>空桩桥</h3>
      <p class="muted">具名空桩：外置测温仪空桩、窑内湿度空桩。未接通不得用缓存顶替起烧或采温；
      测温仪绿灯只代表实时接通，不代表本窑次测温齐套，封存戳生成前必须读到本窑次真通码。</p>
      <div class="grid">
        <div class="panel">
          <h4>测温仪空桩</h4>
          <p>接通态：
            <span v-if="thermo.status==='online'" class="tag-ok">在线（绿灯非通码）</span>
            <span v-else-if="thermo.status==='timeout'" class="tag-bad">超时断连（禁亮齐套绿）</span>
            <span v-else class="tag-bad">未接通</span>
          </p>
          <p>原始 connected：{{ thermo.connected ? 1 : 0 }} · status：{{ thermo.status || 'offline' }}</p>
          <p>读数：{{ thermo.last_temp_c ?? '—' }}</p>
          <p v-if="thermo.status==='timeout'" class="tag-bad">
            超时原文：{{ thermo.timeout_raw || '—' }}（@ {{ thermo.timeout_at }}）
          </p>
          <p class="muted" v-if="thermo.status==='timeout'">本窑次真通码已吊销，重新接通后方可补发，禁止拿上窑次回执封存。</p>
          <p>
            <button class="primary" @click="setThermo(true)">接通</button>
            <button class="ghost" @click="setThermo(false)">断开</button>
          </p>
          <p>
            <label>超时原文</label>
            <input v-model="timeoutRaw" style="width:60%" />
            <button class="ghost" @click="markTimeout">模拟读秒超时</button>
          </p>
        </div>
        <div class="panel">
          <h4>湿度空桩</h4>
          <p>接通：<span :class="humidity.connected ? 'tag-ok' : 'tag-bad'">{{ humidity.connected ? '是' : '否' }}</span></p>
          <p>湿度：{{ humidity.rh_pct ?? '—' }}%</p>
          <button class="primary" @click="setHumidity(true)">接通</button>
          <button class="ghost" @click="setHumidity(false)">断开</button>
        </div>
      </div>
    </div>`,
  });
}
