(function (global) {
  const { defineComponent, ref, onMounted } = Vue;

  global.DispatchPanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">可调度队列</h2>
        <p class="lot-meta">仅可调度栏批次出现在此；试磨批次禁止标可售色号。错调色须整批冲销或影子隔离择一，不得半冲半留。</p>
        <table class="table-mini panel-card" style="display:block;overflow:auto">
          <thead>
            <tr><th>批号</th><th>色相</th><th>标签</th><th>优先级</th><th>错色状态</th><th>操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="row in queue" :key="row.lot_id">
              <td>{{ row.lot_code }}</td>
              <td>{{ row.hue_name }}</td>
              <td>{{ row.label }}</td>
              <td>{{ row.priority }}</td>
              <td>
                <span v-if="row.wrong_tint" class="tag warn">错调待处置</span>
                <span v-else class="tag ok">正常</span>
              </td>
              <td>
                <button class="btn" v-if="!row.trial_batch && !row.wrong_tint" @click="markSale(row)">标可售色号</button>
                <span v-else-if="row.wrong_tint" class="lot-meta">请在下方错色处置区择一处置</span>
                <span v-else class="lot-meta">试磨</span>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-if="!queue.length" class="empty-hint">暂无调度项</p>

        <h2 style="margin-top:1.5rem">错色整批处置（inkgrind-10 · 错调琥珀金）</h2>
        <p class="lot-meta">甲路径：整批冲销把全部库存分录与可售标记纳入同一事务，失败零改；乙路径：整批迁入影子隔离匣，齐套后原子升正并摘售。两路对同一批次互斥。</p>
        <div class="panel-card" v-if="incidents.length">
          <table class="table-mini" style="display:block;overflow:auto">
            <thead>
              <tr>
                <th>批号</th><th>色相</th><th>处置状态</th><th>可售位</th>
                <th>库存/冲销分录</th><th>影子隔离单</th><th>处置人</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in incidents" :key="m.lot_id">
                <td>{{ m.lot_code }}</td>
                <td>{{ m.hue_name }}</td>
                <td><span class="tag" :class="stateClass(m.tint_state)">{{ m.tint_label }}</span></td>
                <td>
                  <span class="tag" :class="m.sellable ? 'warn' : 'ok'">{{ m.sellable ? '仍可售' : '已摘售' }}</span>
                </td>
                <td class="lot-meta">
                  {{ m.stock_line_count }} 行 / {{ fmtG(m.stock_quantity_g) }}g<br />
                  正式分录 {{ m.ledger_entry_count }} 笔 / {{ fmtG(m.ledger_quantity_g) }}g
                </td>
                <td class="lot-meta" v-if="m.order_id">
                  {{ m.order_no }}<br />
                  {{ m.order_status }} · 齐套 {{ m.kit_lines }}/{{ m.total_lines }}
                </td>
                <td class="lot-meta" v-else>—</td>
                <td>{{ m.correction_actor || '—' }}</td>
                <td>
                  <template v-if="m.tint_state === 'wrong_tint'">
                    <button class="btn primary" :disabled="busy" @click="writeoff(m)">甲·整批冲销</button>
                    <button class="btn" style="margin-left:6px" :disabled="busy" @click="isolate(m)">乙·影子隔离</button>
                  </template>
                  <template v-else-if="m.tint_state === 'shadow_isolating'">
                    <button class="btn primary" :disabled="busy" @click="kitAndPromote(m)">齐套升正·摘售</button>
                  </template>
                  <span v-else class="lot-meta">已收口（{{ m.tint_label }}）</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="empty-hint">暂无错色处置批次</p>
        <p v-if="message" class="error-banner">{{ message }}</p>
      </div>
    `,
    setup() {
      const queue = ref([]);
      const incidents = ref([]);
      const message = ref("");
      const busy = ref(false);

      function fmtG(v) {
        return (Number(v) || 0).toString();
      }
      function stateClass(state) {
        if (state === "wrong_tint") return "warn";
        if (state === "writeoff_posted") return "ok";
        if (state === "shadow_isolated") return "ok";
        return "trial";
      }

      async function load() {
        const [q, inc] = await Promise.all([
          InkApi.dispatchQueue(),
          InkApi.dispatchIncidents().catch(() => ({ incidents: [] })),
        ]);
        queue.value = q.queue || [];
        incidents.value = inc.incidents || [];
      }

      async function markSale(row) {
        const code = prompt("可售色号", "IG-" + row.hue_name);
        if (!code) return;
        message.value = "";
        try {
          await InkApi.markRetail({
            lot_id: row.lot_id,
            sale_color_code: code,
            mark_retail: true,
          });
          message.value = row.lot_code + " 已标记 " + code;
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function writeoff(m) {
        message.value = "";
        busy.value = true;
        try {
          const res = await InkApi.reverseTint({
            lot_id: m.lot_id,
            reason: "错调琥珀金 " + m.lot_code + "：甲路径整批冲销，全量库存入正式分录并摘除可售",
          });
          message.value = m.lot_code + " 已整批冲销：" + res.stock_line_count + " 行库存共 " +
            res.ledger_total_quantity_g + "g，可售位已同事务摘除";
          await load();
        } catch (e) {
          message.value = e.message;
          await load();
        } finally {
          busy.value = false;
        }
      }

      async function isolate(m) {
        message.value = "";
        busy.value = true;
        try {
          const res = await InkApi.shadowIsolate({
            lot_id: m.lot_id,
            reason: "错调琥珀金 " + m.lot_code + "：乙路径整批迁入影子隔离匣，齐套后原子升正",
          });
          message.value = m.lot_code + " 已整批迁入影子隔离匣：隔离单 " + res.order.order_no +
            "（" + res.order.total_lines + " 行），请齐套后升正";
          await load();
        } catch (e) {
          message.value = e.message;
          await load();
        } finally {
          busy.value = false;
        }
      }

      async function kitAndPromote(m) {
        message.value = "";
        busy.value = true;
        try {
          await InkApi.shadowKit(m.order_id, null);
          const res = await InkApi.shadowComplete(m.order_id);
          message.value = m.lot_code + " 隔离单 " + res.order.order_no + " 已齐套原子升正，可售位摘除";
          await load();
        } catch (e) {
          message.value = e.message;
          await load();
        } finally {
          busy.value = false;
        }
      }

      onMounted(load);
      return {
        queue, incidents, message, busy,
        fmtG, stateClass, markSale, writeoff, isolate, kitAndPromote,
      };
    },
  });
})(window);
