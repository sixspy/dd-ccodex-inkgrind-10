(function (global) {
  const { defineComponent, ref, onMounted } = Vue;

  global.LabPanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">色样比对实验室</h2>
        <p class="lot-meta">ΔE 须在容差内方可锁定配方；试磨批次不得标可售色号。错调色须整批冲销或影子隔离择一，实验室错色标记与可售显示必须一致。</p>

        <div class="panel-card" style="margin-bottom:1rem">
          <h3>错色标记（inkgrind-10 · 错调琥珀金）</h3>
          <p class="lot-meta">ΔE 27.3 的琥珀金为错调批次；红态时这里曾把它显示成「可售」。处置后错色标记保留、可售投影必须翻为不可售。</p>
          <table class="table-mini" style="display:block;overflow:auto" v-if="marks.length">
            <thead>
              <tr>
                <th>批号</th><th>色相</th><th>ΔE</th><th>错色标记</th><th>实验室可售显示</th>
                <th>处置口径</th><th>隔离齐套</th><th>操作人</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in marks" :key="m.lot_id">
                <td>{{ m.lot_code }}</td>
                <td>{{ m.hue_name }}</td>
                <td>{{ m.swatch_delta_e?.toFixed(1) ?? '—' }}</td>
                <td><span class="tag" :class="m.wrong_tint ? 'warn' : 'ok'">{{ m.tint_label }}</span></td>
                <td><span class="tag" :class="m.sellable ? 'warn' : 'ok'">{{ m.sellable ? '可售（错误）' : '不可售' }}</span></td>
                <td class="lot-meta">{{ m.correction_mode === 'full_writeoff' ? '甲·整批冲销' : (m.correction_mode === 'shadow_isolate' ? '乙·影子隔离' : '未选择') }}</td>
                <td class="lot-meta" v-if="m.order_id">{{ m.order_status }} {{ m.kit_lines }}/{{ m.total_lines }}</td>
                <td class="lot-meta" v-else>—</td>
                <td>{{ m.correction_actor || '—' }}</td>
                <td>
                  <template v-if="m.tint_state === 'wrong_tint'">
                    <button class="btn primary" :disabled="busy" @click="isolate(m)">乙·影子隔离</button>
                    <button class="btn" style="margin-left:6px" :disabled="busy" @click="writeoff(m)">甲·整批冲销</button>
                  </template>
                  <button v-else-if="m.tint_state === 'shadow_isolating'" class="btn primary" :disabled="busy" @click="kitAndPromote(m)">齐套升正</button>
                  <span v-else class="lot-meta">已收口</span>
                </td>
              </tr>
            </tbody>
          </table>
          <p v-else class="empty-hint">暂无错色标记批次</p>
        </div>

        <div class="panel-grid">
          <div class="panel-card">
            <h3>色样比对</h3>
            <div class="field"><label>批次 ID</label><input v-model.number="sw.lot_id" type="number" /></div>
            <div class="field"><label>目标 L/a/b</label>
              <motion-input-triple v-model="sw.target" />
            </div>
            <div class="field"><label>实测 L/a/b</label>
              <motion-input-triple v-model="sw.measured" />
            </div>
            <button class="btn primary" @click="compare">提交比对</button>
            <p v-if="compareResult" class="lot-meta">ΔE {{ compareResult.delta_e?.toFixed(2) }} · {{ compareResult.approved ? '通过' : '未通过' }}</p>
          </div>
          <div class="panel-card">
            <h3>配方锁定</h3>
            <div class="field"><label>批次 ID</label><input v-model.number="lockId" type="number" /></div>
            <button class="btn primary" @click="lock">锁定配方</button>
          </div>
          <div class="panel-card">
            <h3>参照色相库</h3>
            <table class="table-mini">
              <tr v-for="p in palette" :key="p.name">
                <td>{{ p.name }}</td>
                <td>{{ p.l }} / {{ p.a }} / {{ p.b }}</td>
              </tr>
            </table>
          </div>
        </div>
        <p v-if="message" class="error-banner" style="margin-top:1rem">{{ message }}</p>
      </div>
    `,
    components: {
      MotionInputTriple: {
        props: ["modelValue"],
        emits: ["update:modelValue"],
        template: `
          <div style="display:flex;gap:6px">
            <input type="number" step="0.1" :value="modelValue.l" @input="patch('l', $event.target.value)" />
            <input type="number" step="0.1" :value="modelValue.a" @input="patch('a', $event.target.value)" />
            <input type="number" step="0.1" :value="modelValue.b" @input="patch('b', $event.target.value)" />
          </div>
        `,
        methods: {
          patch(key, val) {
            const next = Object.assign({}, this.modelValue, { [key]: parseFloat(val) });
            this.$emit("update:modelValue", next);
          },
        },
      },
    },
    setup() {
      const sw = ref({
        lot_id: 2,
        target: { l: 38, a: 32, b: -28 },
        measured: { l: 39, a: 30, b: -26 },
      });
      const lockId = ref(2);
      const palette = ref([]);
      const marks = ref([]);
      const message = ref("");
      const compareResult = ref(null);
      const busy = ref(false);

      async function loadPalette() {
        const data = await InkApi.palette();
        palette.value = data.references || [];
      }

      async function loadMarks() {
        try {
          const data = await InkApi.tintBoard();
          marks.value = data.marks || [];
        } catch (e) {
          message.value = e.message;
        }
      }

      async function compare() {
        message.value = "";
        try {
          const body = {
            lot_id: sw.value.lot_id,
            target_l: sw.value.target.l,
            target_a: sw.value.target.a,
            target_b: sw.value.target.b,
            measured_l: sw.value.measured.l,
            measured_a: sw.value.measured.a,
            measured_b: sw.value.measured.b,
          };
          compareResult.value = await InkApi.compareSwatch(body);
        } catch (e) {
          message.value = e.message;
        }
      }

      async function lock() {
        try {
          await InkApi.lockFormula(lockId.value);
          message.value = "批次 " + lockId.value + " 配方已锁定";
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
            reason: "错调琥珀金 " + m.lot_code + "：实验室发起甲路径整批冲销",
          });
          message.value = m.lot_code + " 已整批冲销（" + res.ledger_total_quantity_g + "g），可售显示已摘除";
          await loadMarks();
        } catch (e) {
          message.value = e.message;
          await loadMarks();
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
            reason: "错调琥珀金 " + m.lot_code + "：实验室发起乙路径整批影子隔离",
          });
          message.value = m.lot_code + " 已迁入影子隔离匣 " + res.order.order_no + "，齐套后可升正";
          await loadMarks();
        } catch (e) {
          message.value = e.message;
          await loadMarks();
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
          message.value = m.lot_code + " 隔离单已齐套升正：" + res.order.status + "，可售显示已摘除";
          await loadMarks();
        } catch (e) {
          message.value = e.message;
          await loadMarks();
        } finally {
          busy.value = false;
        }
      }

      onMounted(() => {
        loadPalette();
        loadMarks();
      });
      return {
        sw, lockId, palette, marks, message, compareResult, busy,
        compare, lock, writeoff, isolate, kitAndPromote,
      };
    },
  });
})(window);
