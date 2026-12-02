import { api } from "../api.js";
const { ref, onMounted, defineComponent } = Vue;
export function createAuditLog() {
  return defineComponent({
    name: "AuditLog",
    setup() {
      const items = ref([]);
      const openId = ref(null);
      async function load() { items.value = (await api("/api/audit?limit=200")).items || []; }
      function toggle(id) { openId.value = openId.value === id ? null : id; }
      function pretty(detail) {
        try { return JSON.stringify(JSON.parse(detail), null, 2); }
        catch { return detail; }
      }
      onMounted(load);
      return { items, openId, load, toggle, pretty };
    },
    template: `
    <div class="panel">
      <h3>操作审计</h3>
      <p class="muted">点「详情」可展开完整备注；空桩超时原文（stub.thermo.timeout 的 raw）在此可点开核对。</p>
      <button class="ghost" @click="load">刷新</button>
      <table>
        <thead><tr><th>时间</th><th>操作者</th><th>动作</th><th>实体</th><th>详情</th></tr></thead>
        <tbody>
          <tr v-for="it in items" :key="it.id">
            <td>{{ it.created_at }}</td><td>{{ it.actor }}</td><td>{{ it.action }}</td><td>{{ it.entity }}</td>
            <td>
              <button class="ghost" @click="toggle(it.id)">
                {{ openId === it.id ? '收起' : '详情' }}
                <span v-if="it.action === 'stub.thermo.timeout'" class="tag-bad">含超时原文</span>
              </button>
              <pre v-if="openId === it.id" class="audit-detail">{{ pretty(it.detail) }}</pre>
            </td>
          </tr>
        </tbody>
      </table>
    </div>`,
  });
}
