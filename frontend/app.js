'use strict';

(() => {
  const $ = (id) => document.getElementById(id);
  const strategies = [
    ['joint', '联合规划', '共同优化任务接纳、排期与各场景热调度，最小化最坏场景净成本。'],
    ['compute-first', '算力优先', '先忽略供热优化算力排期，再固定任务决策求热调度；供热不可行是有效的比较结果。'],
    ['no-heat', '不回收余热', '将余热回收比例设为零，在相同供热要求下重新优化全部任务与调度。'],
    ['no-storage', '无储热', '将储热容量、初末库存与充放能力设为零，重新优化全部任务与调度。']
  ];
  const strategyNames = new Map(strategies.map(([key, name]) => [key, name]));
  const statusNames = { optimal: '最优 · optimal', infeasible: '不可行 · infeasible', solver_limit: '达到限制 · solver_limit' };
  const series = [
    ['grid_kwh', '并网用电', '#286588', ''],
    ['heat_demand_kwh', '供热需求', '#252c29', '7 4'],
    ['hp_output_kwh', '热泵产热', '#a54827', ''],
    ['storage_end_kwh', '槽末储热', '#17615f', '3 4'],
    ['backup_heat_kwh', '备用供热', '#8c6528', '1 4']
  ];
  const slotFields = [
    ['slot', '时槽'], ['it_kwh', 'IT 用电'], ['base_kwh', '基础用电'],
    ['source_available_kwh', '可用热源'], ['source_used_kwh', '已用热源'],
    ['hp_output_kwh', '热泵产热'], ['hp_electricity_kwh', '热泵用电'],
    ['hp_direct_kwh', '热泵直供'], ['storage_charge_kwh', '储热充入'],
    ['storage_discharge_kwh', '储热供出'], ['storage_start_kwh', '槽初库存'],
    ['storage_end_kwh', '槽末库存'], ['backup_heat_kwh', '备用供热'],
    ['backup_electricity_kwh', '备用用电'], ['heat_demand_kwh', '供热需求'], ['grid_kwh', '并网用电']
  ];
  const state = { busy: false, results: new Map(), selected: null, input: null, inputText: null, revision: 0 };
  const finite = (value) => typeof value === 'number' && Number.isFinite(value);
  const format = (value) => {
    if (!finite(value)) return '—';
    if (value !== 0 && Math.abs(value) < 0.0001) return value.toExponential(2);
    return value.toLocaleString('zh-CN', { maximumFractionDigits: 4 });
  };
  const element = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const setMessage = (message) => { $('activity').textContent = message; };
  const clearError = () => { $('error').hidden = true; $('error').textContent = ''; };
  const showError = (message) => { $('error').textContent = message; $('error').hidden = false; };

  function setBusy(busy) {
    state.busy = busy;
    $('input-json').readOnly = busy;
    $('strategy').disabled = busy;
    $('load-demo').disabled = busy;
    $('solve').disabled = busy || !$('input-json').value.trim();
    $('compare').disabled = busy || !$('input-json').value.trim();
    $('download-input').disabled = busy || !$('input-json').value.trim();
    $('download-result').disabled = busy || !currentResult();
    $('scenario').disabled = busy;
    $('results').setAttribute('aria-busy', String(busy));
    $('activity').dataset.busy = String(busy);
    document.querySelectorAll('.table-action').forEach((button) => { button.disabled = busy; });
  }

  function parseInput() {
    let input;
    try { input = JSON.parse($('input-json').value); }
    catch (error) { throw new Error(`输入 JSON 无法解析：${error.message}`); }
    if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('输入必须是 JSON 对象。');
    return input;
  }

  function updateInputFacts() {
    try {
      const input = parseInput();
      const parts = [];
      if (Array.isArray(input.prices)) parts.push(`${input.prices.length} 个时槽`);
      if (finite(input.slot_hours)) parts.push(`${format(input.slot_hours)} 小时 / 槽`);
      if (Array.isArray(input.jobs)) parts.push(`${input.jobs.length} 个任务`);
      if (Array.isArray(input.scenarios)) parts.push(`${input.scenarios.length} 个场景`);
      $('input-facts').textContent = parts.length ? parts.join(' · ') : 'JSON 可解析；结构与物理约束由服务端校验。';
    } catch {
      $('input-facts').textContent = $('input-json').value.trim() ? 'JSON 尚未有效；编辑内容将原样保留。' : '等待输入。';
    }
  }

  function invalidateResults() {
    state.results.clear();
    state.selected = null;
    state.input = null;
    state.inputText = null;
    renderComparison();
    renderResult();
  }

  $('input-json').addEventListener('input', () => {
    state.revision += 1;
    $('input-origin').textContent = '用户编辑';
    invalidateResults();
    clearError();
    updateInputFacts();
    setBusy(state.busy);
    setMessage('输入已变更，旧结果已清除。请重新求解。');
  });

  async function requestJSON(url, options) {
    let response;
    try { response = await fetch(url, { cache: 'no-store', ...options }); }
    catch { throw new Error('无法连接本地 API。请确认 Heat Pact 本地服务正在运行；输入未改动。'); }
    const text = await response.text();
    let data;
    try { data = JSON.parse(text); }
    catch { throw new Error(`服务返回非 JSON 响应（HTTP ${response.status}）。输入未改动。`); }
    if (!response.ok) {
      const detail = typeof data?.error === 'string' ? data.error : response.statusText;
      throw new Error(`HTTP ${response.status}：${detail || '请求失败'}`);
    }
    return data;
  }

  async function loadDemo() {
    if (state.busy) return;
    const revision = state.revision;
    const originalText = $('input-json').value;
    setBusy(true);
    clearError();
    setMessage('正在 GET /api/demo，等待真实示例输入…');
    try {
      const input = await requestJSON('/api/demo');
      if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('示例 API 未返回输入对象。');
      if (revision !== state.revision || originalText !== $('input-json').value) {
        setMessage('加载期间输入已变更，未覆盖编辑内容。');
        return;
      }
      $('input-json').value = JSON.stringify(input, null, 2);
      state.revision += 1;
      invalidateResults();
      $('input-origin').textContent = '合成示例';
      updateInputFacts();
      setMessage('合成示例已加载，可编辑。尚未运行求解器。');
    } catch (error) {
      showError(error.message);
      setMessage('示例加载失败；现有输入与对应结果未改动。');
    } finally { setBusy(false); }
  }

  function validateOutput(output, strategy) {
    if (!output || typeof output !== 'object' || !Object.hasOwn(statusNames, output.status)) {
      throw new Error('API 未返回契约规定的求解状态。未显示任何规划指标。');
    }
    if (output.schema_version !== '1.0' || output.strategy !== strategy) {
      throw new Error('API 的 schema_version 或策略与请求不一致。未显示此响应。');
    }
    return output;
  }

  async function runPlans(compareAll) {
    if (state.busy) return;
    clearError();
    let input;
    try { input = parseInput(); }
    catch (error) { showError(error.message); setMessage('未发送请求。请修正 JSON；原文已保留。'); return; }
    const inputText = $('input-json').value;
    const revision = state.revision;
    const requested = compareAll ? strategies.map(([key]) => key) : [$('strategy').value];
    if (state.inputText !== inputText) invalidateResults();
    state.input = input;
    state.inputText = inputText;
    if (compareAll) state.results.clear();
    requested.forEach((key) => { state.results.set(key, { phase: 'queued' }); });
    state.selected = null;
    renderResult();
    setBusy(true);
    let succeeded = 0;
    let failures = 0;
    let invalidated = false;
    try {
      for (let index = 0; index < requested.length; index += 1) {
        const key = requested[index];
        state.results.set(key, { phase: 'pending' });
        renderComparison();
        setMessage(`${compareAll ? `顺序比较 ${index + 1} / ${requested.length} · ` : ''}${strategyNames.get(key)}求解中。等待服务端响应；达到求解限制也会如实显示。`);
        let entry;
        try {
          const output = validateOutput(await requestJSON('/api/plan', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ input, strategy: key })
          }), key);
          entry = { phase: 'done', output };
        } catch (error) { entry = { phase: 'error', error: error.message }; }
        if (revision !== state.revision || inputText !== $('input-json').value) {
          invalidateResults();
          invalidated = true;
          setMessage('输入已改变，已丢弃旧输入的响应；未继续发送求解请求。');
          break;
        }
        state.results.set(key, entry);
        if (entry.phase === 'done') {
          succeeded += 1;
          if (!state.selected) state.selected = key;
          renderResult();
        } else {
          failures += 1;
          showError(`${strategyNames.get(key)}：${entry.error}`);
        }
        renderComparison();
      }
      if (!invalidated) {
        setMessage(`请求结束：${succeeded} 个有效求解响应${failures ? `，${failures} 个请求失败（见表中错误）` : ''}。不可行与达到限制不等于最优；点击策略查看详情。`);
      }
    } finally { setBusy(false); }
  }

  function currentResult() { return state.results.get(state.selected)?.output ?? null; }
  function hasPlan(output) {
    return output.status !== 'infeasible' && Array.isArray(output.schedule) &&
      Array.isArray(output.scenarios) && output.scenarios.length > 0 &&
      output.scenarios.every((scenario) => Array.isArray(scenario.slots) && scenario.slots.length > 0);
  }

  function statusBadge(status) {
    const badge = element('span', statusNames[status], 'status-badge');
    badge.dataset.status = status;
    return badge;
  }

  function renderComparison() {
    const body = $('comparison-body');
    body.replaceChildren();
    $('comparison-wrap').hidden = state.results.size === 0;
    $('comparison-empty').hidden = state.results.size !== 0;
    for (const [key, name] of strategies) {
      const entry = state.results.get(key);
      if (!entry) continue;
      const row = element('tr');
      if (state.selected === key) row.className = 'selected';
      const nameCell = element('th');
      nameCell.scope = 'row';
      if (entry.phase === 'done') {
        const button = element('button', name, 'table-action');
        button.type = 'button';
        button.disabled = state.busy;
        button.setAttribute('aria-pressed', String(state.selected === key));
        button.addEventListener('click', () => {
          state.selected = key;
          renderComparison();
          renderResult();
          $('download-result').disabled = !currentResult();
        });
        nameCell.append(button);
      } else nameCell.textContent = name;
      row.append(nameCell);
      const statusCell = element('td');
      if (entry.phase === 'done') statusCell.append(statusBadge(entry.output.status));
      else {
        statusCell.textContent = { pending: '正在求解…', queued: '等待顺序调用', error: '请求失败' }[entry.phase];
        if (entry.error) statusCell.append(element('p', entry.error, 'help'));
      }
      row.append(statusCell);
      const summary = entry.output && hasPlan(entry.output) ? entry.output.summary : null;
      for (const field of ['worst_net_cost', 'expected_net_cost', 'expected_carbon_kg', 'expected_backup_heat_kwh']) row.append(element('td', format(summary?.[field])));
      const counts = summary && finite(summary.accepted_jobs) && finite(summary.rejected_jobs) ? `${format(summary.accepted_jobs)} / ${format(summary.rejected_jobs)}` : '—';
      row.append(element('td', counts));
      body.append(row);
    }
  }

  function metric(label, value, unit) {
    const node = element('div', undefined, 'metric');
    node.append(element('p', label, 'metric-label'), element('div', value, 'metric-value'), element('div', unit, 'metric-unit'));
    return node;
  }

  function renderResult() {
    const output = currentResult();
    $('result-empty').hidden = Boolean(output);
    $('result-content').hidden = !output;
    $('download-result').disabled = state.busy || !output;
    $('metrics').replaceChildren();
    $('scenario').replaceChildren();
    for (const id of ['chart', 'series-table', 'schedule', 'slot-table', 'scenario-metrics', 'limitations-list']) $(id).replaceChildren();
    if (!output) return;
    $('result-strategy').textContent = strategyNames.get(output.strategy);
    $('result-status').textContent = statusNames[output.status];
    $('result-status').dataset.status = output.status;
    const plan = hasPlan(output);
    $('dispatch-content').hidden = !plan;
    $('result-outcome').textContent = output.status === 'optimal'
      ? '服务端报告最优；以下为当前输入、此策略的模拟规划结果。'
      : output.status === 'infeasible'
        ? '该策略在当前输入下不可行。这是有效求解结论，不代表请求失败；不展示零成本、虚构排期或曲线。'
        : plan
          ? '已达到求解限制。以下仅为服务端返回的候选方案，不保证最优，请结合 gap 与求解消息判断。'
          : '已达到求解限制，未返回可展示的完整候选调度。没有将其标为最优，也未补造指标。';
    if (plan) {
      const summary = output.summary;
      $('metrics').append(
        metric('最坏场景净成本', format(summary?.worst_net_cost), '输入货币单位 · 含收入抵扣'),
        metric('期望碳排', format(summary?.expected_carbon_kg), 'kgCO₂ · 场景加权'),
        metric('期望备用供热', format(summary?.expected_backup_heat_kwh), 'kWh · 场景加权'),
        metric('任务接纳 / 拒绝', summary ? `${format(summary.accepted_jobs)} / ${format(summary.rejected_jobs)}` : '—', '个任务 · 所有场景固定')
      );
    }
    const solver = output.solver;
    const gap = finite(solver?.mip_gap) ? `${format(solver.mip_gap * 100)}%` : '未提供';
    $('solver-facts').textContent = `${solver?.name ?? '求解器名称未提供'} · status ${solver?.status ?? '未提供'} · gap ${gap} · ${format(solver?.seconds)} s · 目标净成本 ${plan ? format(output.objective_net_cost) : '—'}`;
    $('solver-message').textContent = typeof solver?.message === 'string' ? solver.message : '服务端未提供求解消息。';
    if (Array.isArray(output.limitations)) {
      output.limitations.forEach((limitation) => { $('limitations-list').append(element('li', String(limitation))); });
    }
    if (!plan) return;
    output.scenarios.forEach((scenario, index) => {
      const option = element('option', String(scenario.id));
      option.value = String(index);
      $('scenario').append(option);
    });
    renderSchedule(output);
    renderScenario();
  }

  function createTable(headers, caption) {
    const table = element('table');
    table.append(element('caption', caption, 'sr-only'));
    const head = element('thead');
    const headerRow = element('tr');
    headers.forEach((label) => {
      const cell = element('th', label);
      cell.scope = 'col';
      headerRow.append(cell);
    });
    head.append(headerRow);
    const body = element('tbody');
    table.append(head, body);
    return { table, body, headerRow };
  }

  function numericTable(fields, slots, caption) {
    const { table, body } = createTable(fields.map(([, label]) => label), caption);
    slots.forEach((slot) => {
      const row = element('tr');
      fields.forEach(([field], index) => {
        const cell = element(index === 0 ? 'th' : 'td', format(slot[field]));
        if (index === 0) cell.scope = 'row';
        row.append(cell);
      });
      body.append(row);
    });
    return table;
  }

  function renderSchedule(output) {
    const horizon = state.input?.prices?.length;
    const hours = state.input?.slot_hours;
    const { table, body, headerRow } = createTable(['任务 ID', '决策', '开始槽', '结束边界', '运行时长 h', '规划时间轴'], '全部任务的跨场景固定排期，开始包含、结束不包含。');
    if (finite(horizon) && finite(hours)) {
      const scale = element('div', undefined, 'timeline-scale');
      scale.append(element('span', '0 h'), element('span', `${format(horizon * hours)} h`));
      headerRow.lastChild.append(scale);
    }
    output.schedule.forEach((job) => {
      const row = element('tr');
      const name = element('th', String(job.id));
      name.scope = 'row';
      const accepted = job.accepted === true;
      row.append(name, element('td', accepted ? '已接纳' : '已拒绝', accepted ? '' : 'rejected'), element('td', format(job.start)), element('td', format(job.finish)));
      row.append(element('td', accepted && finite(job.start) && finite(job.finish) && finite(hours) ? format((job.finish - job.start) * hours) : '—'));
      const cell = element('td', undefined, 'timeline-cell');
      if (accepted && finite(job.start) && finite(job.finish) && finite(horizon) && horizon > 0) {
        const track = element('div', undefined, 'timeline');
        track.setAttribute('role', 'img');
        track.setAttribute('aria-label', `任务 ${job.id}，时槽 ${job.start} 至 ${job.finish}，结束边界不包含。`);
        const bar = element('span', undefined, 'job-bar');
        bar.style.left = `${job.start / horizon * 100}%`;
        bar.style.width = `${(job.finish - job.start) / horizon * 100}%`;
        track.append(bar);
        cell.append(track);
      } else cell.textContent = accepted ? '未提供运行窗口' : '不运行';
      row.append(cell);
      body.append(row);
    });
    $('schedule').replaceChildren(table);
  }

  function renderScenario() {
    const output = currentResult();
    const scenario = output?.scenarios?.[Number($('scenario').value)];
    if (!scenario) return;
    const host = $('scenario-metrics');
    host.replaceChildren();
    for (const [field, label, unit] of [
      ['electricity_cost', '电费', '输入货币'], ['carbon_cost', '碳成本', '输入货币'],
      ['revenue', '任务收入', '输入货币'], ['net_cost', '净成本', '输入货币'], ['carbon_kg', '碳排', 'kgCO₂']
    ]) {
      const item = element('span', `${label} `);
      item.append(element('strong', `${format(scenario[field])} ${unit}`));
      host.append(item);
    }
    renderChart(scenario);
    const fields = [['slot', '时槽'], ...series.map(([field, label]) => [field, `${label} kWh`])];
    $('series-table').replaceChildren(numericTable(fields, scenario.slots, `场景 ${scenario.id} 的图表数值；除时槽编号外，单位均为 kWh。`));
    $('slot-table').replaceChildren();
    if ($('slot-details').open) renderFullSlots();
  }

  function renderFullSlots() {
    const scenario = currentResult()?.scenarios?.[Number($('scenario').value)];
    if (!scenario) return;
    $('slot-table').replaceChildren(numericTable(slotFields.map(([field, label]) => [field, field === 'slot' ? label : `${label} kWh`]), scenario.slots, `场景 ${scenario.id} 完整逐槽明细。除时槽编号外，全部单位为 kWh。`));
  }

  function renderChart(scenario) {
    const slots = scenario.slots;
    const namespace = 'http://www.w3.org/2000/svg';
    const svgNode = (tag, attributes = {}, text) => {
      const node = document.createElementNS(namespace, tag);
      for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value));
      if (text !== undefined) node.textContent = text;
      return node;
    };
    const width = Math.max(680, Math.min(3000, slots.length * 38));
    const height = 270;
    const left = 60;
    const right = width - 25;
    const top = 28;
    const bottom = height - 42;
    let max = 0;
    let min = 0;
    slots.forEach((slot) => series.forEach(([field]) => {
      if (finite(slot[field])) { max = Math.max(max, slot[field]); min = Math.min(min, slot[field]); }
    }));
    // A zero-only result still needs a nonzero axis range; this is a scale, not a reported metric.
    if (max === min) max = min + 1;
    const padding = (max - min) * 0.08;
    max += padding;
    if (min < 0) min -= padding;
    const x = (index) => slots.length === 1 ? (left + right) / 2 : left + index / (slots.length - 1) * (right - left);
    const y = (value) => bottom - (value - min) / (max - min) * (bottom - top);
    const svg = svgNode('svg', { viewBox: `0 0 ${width} ${height}`, role: 'img', 'aria-labelledby': 'chart-title chart-desc' });
    svg.append(svgNode('title', { id: 'chart-title' }, `场景 ${scenario.id} 的热电与储热时序`));
    svg.append(svgNode('desc', { id: 'chart-desc' }, '并网用电、供热需求、热泵产热、槽末储热与备用供热，单位 kWh。精确数值见下方可访问数据表。'));
    svg.append(svgNode('text', { x: 12, y: 17, fill: '#62675e', 'font-size': 10 }, 'kWh'));
    for (let i = 0; i <= 4; i += 1) {
      const value = min + (max - min) * i / 4;
      svg.append(svgNode('line', { x1: left, x2: right, y1: y(value), y2: y(value), stroke: '#dcded2', 'stroke-width': 1 }));
      svg.append(svgNode('text', { x: left - 9, y: y(value) + 4, 'text-anchor': 'end', fill: '#62675e', 'font-size': 10 }, format(value)));
    }
    const labelEvery = Math.max(1, Math.ceil(slots.length / 18));
    slots.forEach((slot, index) => {
      if (index % labelEvery !== 0 && index !== slots.length - 1) return;
      svg.append(svgNode('text', { x: x(index), y: bottom + 20, 'text-anchor': 'middle', fill: '#62675e', 'font-size': 10 }, format(slot.slot)));
    });
    svg.append(svgNode('text', { x: right, y: height - 5, 'text-anchor': 'end', fill: '#62675e', 'font-size': 10 }, '时槽'));
    series.forEach(([field, label, color, dash]) => {
      let path = '';
      let connected = false;
      slots.forEach((slot, index) => {
        if (!finite(slot[field])) { connected = false; return; }
        path += `${connected ? 'L' : 'M'}${x(index)},${y(slot[field])} `;
        connected = true;
      });
      svg.append(svgNode('path', { d: path, fill: 'none', stroke: color, 'stroke-width': 2.2, 'stroke-dasharray': dash, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }));
      slots.forEach((slot, index) => {
        if (!finite(slot[field])) return;
        const point = svgNode('circle', { cx: x(index), cy: y(slot[field]), r: slots.length > 100 ? 1.5 : 2.5, fill: color });
        point.append(svgNode('title', {}, `${label} · 时槽 ${slot.slot}：${format(slot[field])} kWh`));
        svg.append(point);
      });
    });
    $('chart').replaceChildren(svg);
  }

  function download(filename, text) {
    const url = URL.createObjectURL(new Blob([text], { type: 'application/json;charset=utf-8' }));
    const anchor = element('a');
    anchor.href = url;
    anchor.download = filename;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  $('load-demo').addEventListener('click', loadDemo);
  $('strategy').addEventListener('change', () => {
    $('strategy-help').textContent = strategies.find(([key]) => key === $('strategy').value)[2];
  });
  $('solve').addEventListener('click', () => runPlans(false));
  $('compare').addEventListener('click', () => runPlans(true));
  $('scenario').addEventListener('change', renderScenario);
  $('slot-details').addEventListener('toggle', () => { if ($('slot-details').open) renderFullSlots(); });
  $('download-input').addEventListener('click', () => download('heat-pact-input.json', $('input-json').value));
  $('download-result').addEventListener('click', () => {
    const output = currentResult();
    if (output) download(`heat-pact-${output.strategy}-result.json`, JSON.stringify(output, null, 2));
  });
  loadDemo();
})();
