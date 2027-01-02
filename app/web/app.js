const state = {
  page: 'workbench',
  runId: '',
  selectedApprovalId: '',
  detailTab: 'detail',
  filter: 'all',
  search: '',
  detail: null,
  simPage: 1,
  simSize: 3,
  simPages: 1,
  simSearch: '',
  doctor: null,
  evidencePool: [],
  attPool: [],
  lastRunnerRunning: false,
  lastRpaApproval: '',
  aiReview: null,
  savedAiReview: null,
  aiStatus: null,
  aiLoading: false,
  aiError: '',
  pureAi: null,           // { saved, pending, job, code }
  pureAiError: '',
  aiShowGuide: false,
  openReviewIds: new Set(),
};

const RULE_NAMES = {
  ATTACHMENT_REQUIRED: '必要凭证检查',
  AMOUNT_MATCH: '金额一致性核对',
  INVOICE_FIELDS: '票据要素完整性',
  DUPLICATE_VOUCHER: '重复报销与文件查重',
  CROSS_FILE_AMOUNT: '跨附件金额核对',
  FILE_SECURITY: '附件安全与可读性',
};
const RULE_STATUS_LABEL = {
  MISMATCH: '存在异常', MISSING: '凭证缺失', REVIEW: '待确认', ERROR: '系统异常', PASS: '通过', NOT_APPLICABLE: '不适用',
};
const COMP_LABELS = {
  form_amount: '表单金额', receipt_sum: '票据合计', payment_amount: '附件付款金额', budget_amount: '申请/预算金额',
  quote_amount: '报价金额', list_total: '清单金额', quote_total: '报价金额', approval_amount: '审批金额',
  doc_stated_amount: '说明金额', trip_budget: '出差预算', identified_expense: '已识别费用', diff: '差额',
  invoice_no: '发票号码', sha256: '文件哈希', attachment_count: '附件数', existing_files: '已有附件', required_keywords: '要求关键词',
};

const STATUS_LABELS = {
  PENDING: '待采集', DETAIL_CAPTURED: '详情已采集', ATTACHMENTS_ENUMERATED: '附件已枚举',
  DOWNLOADING: '下载中', DOWNLOAD_VERIFIED: '下载已校验', EXTRACTION_RUNNING: '解析中',
  AUDIT_DONE: '核验完成', MANUAL_REVIEW: '待人工复核', RETRYABLE: '待重试/续跑',
  BLOCKED: '已阻塞', FAILED: '失败', COMPLETED: '已完成', PARTIAL: '部分完成',
  PROCESSING: '处理中', CREATED: '已创建', DISCOVERING: '发现列表中', CONNECTING: '连接检查中', RUNNING: '执行中',
};
const ST_LABEL = (s) => STATUS_LABELS[s] || s || '-';
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmtSize = (n) => { if (!n) return '0 B'; if (n < 1024) return n + ' B'; if (n < 1048576) return (n / 1024).toFixed(1) + ' KB'; return (n / 1048576).toFixed(2) + ' MB'; };

async function api(path, options = {}) {
  const res = await fetch(path, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `请求失败 ${res.status}`);
  return data;
}
function postJson(path, body) {
  return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
}
function toast(msg, ms = 3400) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => { el.style.display = 'none'; }, ms);
}

function switchPage(page) {
  state.page = page;
  if (page !== 'runs' && window.__runsTimer) { clearTimeout(window.__runsTimer); window.__runsTimer = null; }
  document.querySelectorAll('.nav-tab').forEach(b => b.classList.toggle('active', b.dataset.page === page));
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('active', p.id === 'page-' + page));
  if (page === 'sim') loadSimList();
  if (page === 'runs') loadRuns();
  if (page === 'workbench') { loadRunsSelect(); loadApprovals(); }
  if (page === 'import') refreshMacStatus();
  if (page === 'compare') {
    const fr = document.getElementById('compareFrame');
    if (fr && !fr.getAttribute('src')) fr.setAttribute('src', fr.dataset.src || '/compare.html');
  }
  try { history.replaceState(null, '', '#' + page); } catch (e) {}
}

function openCompareInNewTab() {
  window.open('/compare.html', '_blank');
}

function saveReviewer() {
  const v = document.getElementById('reviewerName').value;
  localStorage.setItem('auditor_reviewer', v);
}

async function init() {
  const savedReviewer = localStorage.getItem('auditor_reviewer');
  if (savedReviewer) document.getElementById('reviewerName').value = savedReviewer;

  const boot = await api('/api/bootstrap');
  state.doctor = boot.doctor;
  applyPlatformUI(boot.doctor);
  renderDoctor(boot.doctor);
  state.runId = boot.latest_run_id || '';
  await loadRunsSelect(boot.latest_run_id);
  await refreshAll();
  document.getElementById('impFiles').addEventListener('change', (e) => {
    const files = Array.from(e.target.files || []);
    document.getElementById('impFileList').textContent = files.length ? `已选择 ${files.length} 个文件：${files.map(f => f.name).join('、')}` : '';
  });
  const hashPage = (location.hash || '').replace(/^#/, '');
  if (['workbench', 'runs', 'compare'].includes(hashPage)) switchPage(hashPage);
  const wantApproval = new URLSearchParams(location.search).get('approval');
  if (wantApproval) { state.selectedApprovalId = wantApproval; await loadDetail(wantApproval); renderApprovalList((await api('/api/approvals?pending_only=1')).approvals || []); }
  if (new URLSearchParams(location.search).get('schedule') === '1') openScheduleModal();
  if (new URLSearchParams(location.search).get('notify') === '1') openNotifyModal();
  if (new URLSearchParams(location.search).get('settings') === '1') openSettingsModal();
  setInterval(pollTick, 1100);
  setInterval(pollSchedulePill, 60000);
  pollSchedulePill();
  resumeLiveFetchIfRunning();
}

async function pollTick() {
  try {
    const ov = await api('/api/overview?run_id=' + encodeURIComponent(state.runId));
    renderRunnerAndKpis(ov);
    if (state.page === 'sim') renderSimBanner(ov.runner);
    const r = ov.runner || {};
    const rpaChanged = r.current_approval_id && r.current_approval_id !== state.lastRpaApproval;
    state.lastRpaApproval = r.current_approval_id || '';
    if (state.page === 'workbench') {
      if (r.running || state.lastRunnerRunning !== r.running) {
        await loadApprovals();
        if (state.selectedApprovalId && rpaChanged && !isEditingDetail()) await loadDetail(state.selectedApprovalId, true);
      }
      state.lastRunnerRunning = !!r.running;
    }
  } catch (e) { /* 短暂网络错误忽略 */ }
}

function isEditingDetail() {
  const active = document.activeElement;
  if (!active) return false;
  return active.matches('#detailBody textarea, #detailBody input');
}

let liveFetchTimer = null;
let liveFetchClearTimer = null;

function applyPlatformUI(doc) {
  if (!doc || doc.platform !== 'Windows') return;
  const btnFetch = document.getElementById('btnFetchLive');
  if (btnFetch) btnFetch.textContent = '开始抓取';
  const setText = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
  setText('bridgeCardTitle', '连接本机真实企业微信（Windows 后台只读采集）');
  setText('bridgeCardDesc', '后台 PostMessage 消息 + 系统只读接口读取真实审批详情（不点同意/驳回、不注入键盘鼠标、不碰剪贴板），采完自动走规则核验与 AI 复核。');
  document.querySelectorAll('.mac-only-action').forEach(el => { el.style.display = 'none'; });
  const actions = document.querySelector('.mac-actions');
  if (actions && !document.getElementById('btnWinLiveCard')) {
    const b = document.createElement('button');
    b.id = 'btnWinLiveCard';
    b.className = 'btn btn-wecom';
    b.textContent = '后台抓取真实审批单';
    b.onclick = () => { switchPage('workbench'); startLiveFetch(); };
    actions.insertBefore(b, actions.firstChild);
  }
  const tip = document.getElementById('bridgeTip');
  if (tip) tip.innerHTML = 'Windows 使用提示：点击上方「后台抓取真实审批单」或工作台顶栏「开始抓取」，程序会在后台逐单读取审批详情文本（限速约 5 秒/单，默认最多 10 单），期间请勿操作企业微信窗口。若客户端弹出安全验证窗口会自动熔断停止。下方截图 OCR 与手动导入仍可直接使用。';
  const folderInput = document.getElementById('impFolder');
  if (folderInput) folderInput.placeholder = '例如 D:\\材料\\某次报销材料（文件夹内所有文件都会纳入核验）';
  setText('doctorTitle', 'Windows 运行环境自检');
  setText('boundaryTitle', 'Windows 端真实企业微信如何接入？');
  setText('boundaryDesc', '当前已支持后台只读采集真实审批列表/详情字段/流程与本地已缓存附件原件（不注入全局键鼠、不复制剪贴板、遇到安全验证自动停止），并接入规则核验与 AI 复核。');
}

async function startLiveFetch() {
  if (state.doctor && !['macOS', 'Windows'].includes(state.doctor.platform)) {
    switchPage('import');
    toast('当前系统请在此页上传截图或导入票据材料进行核验', 6000);
    return;
  }
  if (liveFetchTimer) return;
  const btn = document.getElementById('btnFetchLive');
  const stEl = document.getElementById('fetchStatus');
  const isWin = state.doctor && state.doctor.platform === 'Windows';
  try {
    const st = await api('/api/mac-wecom/status');
    if (!st.running) { toast('请先打开并登录企业微信，再点开始抓取'); return; }
    clearTimeout(liveFetchClearTimer);
    btn.disabled = true;
    btn.textContent = '抓取中…';
    stEl.textContent = isWin ? '后台只读抓取企业微信审批单，请勿操作企业微信界面…' : '正在启动，抓取期间请勿遮挡企业微信窗口…';
    let fcBody = {};
    if (isWin) {
      try {
        const fcv = await api('/api/fetch-config');
        fcBody = { scope: (fcv.config || {}).scope || 'pending_only', max_cards: (fcv.config || {}).max_cards || 10 };
      } catch (e) { fcBody = { scope: 'pending_only', max_cards: 10 }; }
    }
    const res = await postJson('/api/mac-wecom/fetch', isWin ? fcBody : { max_cards: 20 });
    if (isWin) {
      const scopeTxt = fcBody.scope === 'history_done' ? `历史已处理单（最多 ${fcBody.max_cards} 张）` : (fcBody.scope === 'all_status' ? `不限状态单据（最多 ${fcBody.max_cards} 张）` : `审批中新单（最多 ${fcBody.max_cards} 张）`);
      toast(`已开始后台抓取：${scopeTxt}，期间请勿点击企业微信窗口`, 6500);
    }
    pollLiveFetch(res.job_id);
  } catch (e) {
    btn.disabled = false;
    btn.textContent = '开始抓取';
    stEl.textContent = '';
    toast(e.message || '启动抓取失败', 4500);
  }
}

function pollLiveFetch(jobId) {
  clearInterval(liveFetchTimer);
  liveFetchTimer = setInterval(async () => {
    try {
      const st = await api('/api/mac-wecom/fetch/status?job_id=' + encodeURIComponent(jobId));
      const stEl = document.getElementById('fetchStatus');
      const btn = document.getElementById('btnFetchLive');
      if (st.running || !st.done) {
        if (stEl) stEl.textContent = st.message || '抓取中…';
        return;
      }
      clearInterval(liveFetchTimer);
      liveFetchTimer = null;
      if (btn) { btn.disabled = false; btn.textContent = '开始抓取'; }
      if (stEl) {
        stEl.textContent = st.ok ? ((st.count || 0) > 0 ? `已抓取 ${st.count} 张，AI 自动复核中` : (st.message || '最新单据已抓取，无需重复采集')) : (st.message || '未抓到单据');
        liveFetchClearTimer = setTimeout(() => { if (stEl) stEl.textContent = ''; }, 15000);
      }
      if (st.ok && st.run_id && (st.count || 0) > 0) {
        state.runId = st.run_id;
        // 抓历史已处理单时，自动切到「已处理」页签并选中刚抓回的第一条，右侧立即展示核验结果
        if (st.scope && st.scope === 'history_done') {
          state.selectedApprovalId = '';
          state.filter = 'done_list';
          document.querySelectorAll('.fp').forEach(b => b.classList.toggle('active', b.dataset.filter === 'done_list'));
        } else {
          state.selectedApprovalId = '';
        }
        await loadRunsSelect(st.run_id);
        await refreshAll();
      } else if (st.ok) {
        toast((st.message || '本次无新单据需要解析') + '（已记入「运行记录」）', 5600);
        await refreshAll();
      } else {
        toast((st.message || '未抓到审批单') + '（详情见「运行记录」）', 6200);
      }
      if (state.page === 'runs') loadRuns().catch(() => {});
    } catch (e) { /* 短暂网络波动忽略 */ }
  }, 2000);
}

async function resumeLiveFetchIfRunning() {
  try {
    const st = await api('/api/mac-wecom/fetch/status');
    if (st && st.running && st.job_id) {
      document.getElementById('btnFetchLive').disabled = true;
      document.getElementById('btnFetchLive').textContent = '抓取中…';
      document.getElementById('fetchStatus').textContent = st.message || '抓取中…';
      pollLiveFetch(st.job_id);
    }
  } catch (e) { /* 后端尚未升级时静默跳过 */ }
}

async function refreshAll() {
  await Promise.all([loadRunsSelect(), loadApprovals()]);
  const ov = await api('/api/overview?run_id=' + encodeURIComponent(state.runId)).catch(() => ({ run_id: state.runId, counts: {} }));
  renderRunnerAndKpis(ov);
  const curList = await api(_approvalsListQuery()).catch(() => ({ approvals: [] }));
  const items = curList.approvals || [];
  const exists = items.some(a => a.id === state.selectedApprovalId);
  if (!state.selectedApprovalId || !exists) {
    if (items.length) {
      state.selectedApprovalId = items[0].id;
      renderApprovalList(items);
      await loadDetail(items[0].id);
    } else {
      await autoSelectFirst();
    }
  } else {
    await loadDetail(state.selectedApprovalId);
  }
}

function _approvalsListQuery() {
  const isDone = state.filter === 'done_list';
  const apiFilter = isDone ? 'all' : (state.filter === 'exception' ? 'exception' : 'all');
  const params = new URLSearchParams({
    pending_only: isDone ? '0' : '1',
    done_only: isDone ? '1' : '0',
    filter: apiFilter,
    q: state.search || '',
  });
  return '/api/approvals?' + params.toString();
}

async function autoSelectFirst() {
  const res = await api(_approvalsListQuery()).catch(() => ({ approvals: [] }));
  const list = res.approvals || [];
  renderApprovalList(list);
  if (list.length) {
    state.selectedApprovalId = list[0].id;
    renderApprovalList(list);
    await loadDetail(state.selectedApprovalId);
  } else {
    state.selectedApprovalId = '';
    state.detail = null;
    stopAiPolling();
    const tabs = document.getElementById('detailTabs');
    if (tabs) tabs.style.display = 'none';
    document.getElementById('approvalDetailHeader').classList.add('empty-state');
    document.getElementById('approvalDetailHeader').innerHTML = '当前没有待审批的审批中事项';
    document.getElementById('detailBody').innerHTML = '<div class="empty-state" style="padding:50px 20px">所有已抓取的待审事项均已处理完毕。新提交的审批单点击「开始抓取」即可自动出现在这里。</div>';
    document.getElementById('approvalDetailHeader').innerHTML = state.filter === 'done_list' ? '当前没有已处理单据' : '当前没有待审批的审批中事项';
    renderApprovalList([]);
  }
}

async function loadRunsSelect(preferred) {
  const data = await api('/api/runs');
  state.runs = data.runs || [];
  if (preferred) state.runId = preferred;
  const sel = document.getElementById('runSelect');
  if (!state.runId || !state.runs.some(r => r.run_id === state.runId)) state.runId = state.runs.length ? state.runs[0].run_id : '';
  sel.innerHTML = state.runs.length
    ? state.runs.map(r => `<option value="${esc(r.run_id)}" ${r.run_id === state.runId ? 'selected' : ''}>${(r.source_adapter === 'wecom_mac_live' || r.source_adapter === 'wecom_win_live') ? '真实采集' : (r.source_adapter === 'local_import' ? '材料导入' : '模拟批次')} · ${esc((r.started_at || '').replace('T', ' ').slice(5, 16))}</option>`).join('')
    : '<option value="">暂无批次</option>';
  const resumeBtn = document.getElementById('btnResumeRun');
  const currentRun = state.runs.find(r => r.run_id === state.runId);
  resumeBtn.disabled = !!(r => r && r.running)(state.runnerSnap) || !!(currentRun && currentRun.status === 'COMPLETED');
  renderRunsTable();
}

function onRunSelectChange() {
  state.runId = document.getElementById('runSelect').value;
  state.selectedApprovalId = '';
  refreshAll();
}

function renderRunnerAndKpis(ov) {
  const r = ov.runner || {};
  state.runnerSnap = r;
  const phaseEl = document.getElementById('runnerPhase');
  phaseEl.textContent = r.running ? `运行中 · ${r.phase}` : ST_LABEL((ov.run && ov.run.status) || r.phase || '空闲');
  phaseEl.classList.toggle('running', !!r.running);
  document.getElementById('runnerAction').textContent = r.running
    ? `${r.action}${r.current_approval_id ? '（' + r.current_approval_id + '）' : ''}`
    : ((ov.run && ov.run.error_message) || (ov.run && (ov.run.source_adapter === 'wecom_mac_live' || ov.run.source_adapter === 'wecom_win_live') ? '真实企业微信只读采集批次 · 静态归档查看' : '批次已结束，可切换批次查看'));
  document.getElementById('runnerCounter').textContent = r.running ? `${r.processed || 0} / ${r.total || '?'}` : (ov.run && ov.run.ended_at ? `结束于 ${ov.run.ended_at.replace('T', ' ').slice(11, 19)}` : '');
  const pct = r.total ? Math.min(100, Math.round((r.processed || 0) / r.total * 100)) : (r.running ? 8 : (ov.run && ov.run.status === 'COMPLETED' ? 100 : 0));
  document.getElementById('progressBar').style.width = pct + '%';

  document.getElementById('btnStartRun').disabled = !!r.running;
  document.getElementById('btnInterruptRun').disabled = !!r.running;
  const curRun = (state.runs || []).find(x => x.run_id === (state.runId || ov.run_id));
  document.getElementById('btnResumeRun').disabled = !!r.running || !!(curRun && curRun.status === 'COMPLETED');

  const c = ov.counts || {};
  const pipe = c.pipeline || {};
  document.getElementById('kpiTotal').textContent = c.approvals || 0;
  document.getElementById('kpiCleanSub').textContent = `已完成核验 ${pipe.AUDIT_DONE || 0} 条 · 待人工复核 ${pipe.MANUAL_REVIEW || 0} 条`;
  document.getElementById('kpiMismatch').textContent = (c.mismatch || 0) + (c.missing || 0);
  document.getElementById('kpiReview').textContent = c.review || 0;
  document.getElementById('kpiPass').textContent = c.pass || 0;
  document.getElementById('kpiReviewed').textContent = c.reviewed || 0;
  renderSimBanner(r);
}

async function startMockRun(interrupt) {
  try {
    const res = await postJson('/api/run/start', interrupt ? { interrupt_after: 4 } : {});
    state.runId = res.run_id;
    state.selectedApprovalId = '';
    state.lastRunnerRunning = true;
    toast(interrupt ? '已启动「模拟中断演练」：处理前 4 条后自动中断，请稍后点「续跑选中批次」。' : '批次已启动，正在通过模拟适配器逐条采集与核验…');
    await loadRunsSelect(res.run_id);
    await refreshAll();
  } catch (e) { toast(e.message, 4500); }
}

async function resumeSelectedRun() {
  const runId = state.runId || document.getElementById('runSelect').value;
  if (!runId) return toast('请先选择要续跑的批次');
  try {
    const res = await postJson('/api/run/resume', { run_id: runId });
    state.runId = res.run_id;
    state.lastRunnerRunning = true;
    toast('已从最近检查点恢复批次；已验证下载与已完成解析不会重做。');
    await loadRunsSelect(res.run_id);
  } catch (e) { toast(e.message, 4500); }
}

async function downloadReport() {
  const btn = document.getElementById('btnReport');
  const isDone = state.filter === 'done_list';
  const isExc = state.filter === 'exception';
  const params = new URLSearchParams({
    pending_only: isDone ? '0' : '1',
    done_only: isDone ? '1' : '0',
    scope_filter: isExc ? 'exception' : '',
  });
  if (btn) { btn.disabled = true; btn.textContent = '正在导出…'; }
  try {
    const resp = await fetch('/api/report?' + params.toString());
    if (!resp.ok) {
      let msg = `导出失败（HTTP ${resp.status}）`;
      try { const j = await resp.json(); if (j.error) msg = j.error; } catch (e) {}
      throw new Error(msg);
    }
    const blob = await resp.blob();
    if (!blob.size) throw new Error('导出的文件为空');
    let fname = `审批核验报告_${new Date().toISOString().slice(0, 10)}.xlsx`;
    const cd = resp.headers.get('Content-Disposition') || '';
    const m = cd.match(/filename\*=UTF-8''([^;]+)/i);
    if (m) fname = decodeURIComponent(m[1]);
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 3000);
    toast(`已导出 Excel（${isDone ? '已处理' : (isExc ? '金额异常/待确认' : '待处理')}单据）`, 3500);
  } catch (e) {
    toast('导出失败：' + (e.message || e), 4500);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '导出 Excel'; }
  }
}

async function loadApprovals() {
  const data = await api(_approvalsListQuery());
  renderApprovalList(data.approvals || []);
}

// ---------------- 配置中心（右上角配置图标入口：抓取设置 / 定时抓取 / 消息推送与接口） ----------------
async function loadFetchConfigForm() {
  try {
    const v = await api('/api/fetch-config');
    const cfg = v.config || {};
    document.getElementById('fcScopeSelect').value = cfg.scope || 'pending_only';
    document.getElementById('fcMaxCardsInput').value = cfg.max_cards || 10;
  } catch (e) {
    toast('读取抓取设置失败：' + e.message, 4000);
  }
}

async function openSettingsModal(tab) {
  const m = document.getElementById('settingsModal');
  if (!m) return;
  m.style.display = 'flex';
  const gear = document.getElementById('btnSettingsGear');
  if (gear) gear.classList.add('active');
  switchSettingsTab(tab || 'fetch');
  await loadFetchConfigForm();
  await refreshScheduleStatus();
}

function closeSettingsModal() {
  const m = document.getElementById('settingsModal');
  if (m) m.style.display = 'none';
  const gear = document.getElementById('btnSettingsGear');
  if (gear) gear.classList.remove('active');
}

function switchSettingsTab(tab) {
  document.querySelectorAll('.cfg-tab').forEach(b => b.classList.toggle('active', b.dataset.cfgtab === tab));
  document.querySelectorAll('.cfg-pane').forEach(p => p.classList.toggle('active', p.id === 'cfgPane-' + tab));
}

// 兼容旧入口调用
async function openFetchConfigModal() { return openSettingsModal('fetch'); }
function closeFetchConfigModal() { closeSettingsModal(); }

async function saveFetchConfig() {
  const body = {
    scope: document.getElementById('fcScopeSelect').value,
    max_cards: parseInt(document.getElementById('fcMaxCardsInput').value || '10', 10),
  };
  try {
    const r = await postJson('/api/fetch-config', body);
    const cfg = (r && r.config) || body;
    document.getElementById('fcScopeSelect').value = cfg.scope;
    document.getElementById('fcMaxCardsInput').value = cfg.max_cards;
    toast(`抓取设置已保存：${cfg.scope === 'history_done' ? '历史已处理单' : '仅新审批中单'}，上限 ${cfg.max_cards} 张`, 3600);
    closeSettingsModal();
    return true;
  } catch (e) {
    toast('保存失败：' + e.message, 4000);
    return false;
  }
}

async function saveFetchConfigAndStart() {
  const ok = await saveFetchConfig();
  if (ok) { closeSettingsModal(); startLiveFetch(); }
}

function approvalTitle(a) {
  if (a.approval_type === '费用报销') return `${a.applicant}的报销申请`;
  if (a.approval_type === '采购申请') return `${a.applicant}的费用申请`;
  return `${a.applicant}的${a.approval_type || '审批'}`;
}

function fmtAmt(v) {
  const s = String(v ?? '').trim().replace(/[¥元]/g, '');
  if (!/^-?\d+(\.\d+)?$/.test(s)) return esc(v || '-');
  const neg = s.startsWith('-');
  const [intPart, decPart] = s.replace('-', '').split('.');
  const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return (neg ? '-' : '') + grouped + (decPart !== undefined ? '.' + decPart : '');
}

function renderApprovalList(items) {
  const box = document.getElementById('approvalList');
  if (!box) return;
  const rpaId = state.runnerSnap && state.runnerSnap.current_approval_id;
  if (!items.length) {
    const emptyMsg = state.filter === 'done_list'
      ? '暂无已处理单据（可在「抓取设置」选历史单核验）'
      : '无符合条件的审批';
    box.innerHTML = `<div class="empty-state" style="padding:32px 12px;font-size:12.5px">${emptyMsg}</div>`;
    return;
  }
  box.innerHTML = items.map(a => {
    const st = listStateOf(a);
    const isRpa = rpaId && rpaId === a.external_approval_id;
    const stRaw = String(a.submit_time || '').replace('T', ' ');
    const tm = stRaw.match(/(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s+(\d{1,2}:\d{2})/);
    const nowD = new Date();
    const isToday = tm && Number(tm[1]) === nowD.getFullYear() && Number(tm[2]) === nowD.getMonth() + 1 && Number(tm[3]) === nowD.getDate();
    const timeLabel = tm ? (isToday ? tm[4] : `${Number(tm[2])}-${Number(tm[3])} ${tm[4]}`) : '';
    return `<div class="ap-item ${a.id === state.selectedApprovalId ? 'selected' : ''} ${isRpa ? 'rpa-active' : ''}" onclick="selectApproval('${a.id}')">
      <div class="ap-row1">
        <span class="ap-title">${esc(approvalTitle(a))}</span>
        <b class="ap-amt ${st.code === 'red' ? 'red' : ''}">¥${fmtAmt(a.amount)}</b>
      </div>
      <div class="ap-row2">
        <span class="ap-meta"><span class="ap-dept">${esc(a.department || '')}</span>${timeLabel ? `<span class="ap-dot-sep">·</span><span class="ap-time-tag">${esc(timeLabel)}</span>` : ''}</span>
        <span class="ap-status-pill ${st.code}" title="${esc(st.reason || '')}">${esc(st.label)}</span>
      </div>
    </div>`;
  }).join('');
}

function listStateOf(a) {
  if (a.list_status && a.list_status.code) return a.list_status;
  const am = a.amount_status || '';
  if (['PENDING', 'DOWNLOADING', 'DOWNLOAD_VERIFIED', 'EXTRACTION_RUNNING', 'DETAIL_CAPTURED'].includes(a.pipeline_status) && am !== 'PASS' && am !== 'MISMATCH') {
    return { code: 'gray', label: '解析中', reason: '附件解析中' };
  }
  if (am === 'MISMATCH') {
    const diff = a.amount_diff ? `金额差异（差额 ¥${a.amount_diff}）` : '申请金额与核对金额不一致';
    return { code: 'red', label: '金额不一致', reason: diff };
  }
  if (am === 'PASS') return { code: 'green', label: '金额一致', reason: '申请金额与核对金额一致' };
  return { code: 'yellow', label: '待确认', reason: '金额待核对' };
}

function amountListTagHtml(a) {
  const st = a.amount_status || '';
  const warnTag = a.amount_sheet_warning ? `<span class="amt-list-tag warn" title="${esc(a.amount_warning_text || '多工作表可疑脏数据警告，请人工确认')}">多表警告</span>` : '';
  if (st === 'PASS') return '<span class="amt-list-tag ok">金额一致</span>' + warnTag;
  if (st === 'MISMATCH') {
    const diffTxt = a.amount_diff ? ` 差¥${fmtAmt(a.amount_diff)}` : '';
    return `<span class="amt-list-tag bad">不一致${diffTxt}</span>` + warnTag;
  }
  if (st === 'REVIEW' || st === 'ERROR') {
    if (a.amount_receipt_sum && a.amount_diff && Math.abs(Number(a.amount_diff)) >= 0.01) {
      return `<span class="amt-list-tag warn">差¥${fmtAmt(a.amount_diff)}</span>` + warnTag;
    }
    return '<span class="amt-list-tag warn">待核对</span>' + warnTag;
  }
  if (st === 'NOT_APPLICABLE') return '<span class="amt-list-tag muted">金额不适用</span>' + warnTag;
  return `<span class="ap-st-muted">${esc(a.status || '')}</span>`;
}

let searchTimer = null;
function onSearchInput() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { state.search = document.getElementById('approvalSearch').value; loadApprovals(); }, 220);
}
function setFilter(f, btn) {
  state.filter = f;
  document.querySelectorAll('.fp').forEach(b => b.classList.toggle('active', b === btn));
  loadApprovals();
}

async function selectApproval(id) {
  state.selectedApprovalId = id;
  state.detailTab = 'detail';
  document.querySelectorAll('.dtab').forEach(b => b.classList.toggle('active', b.dataset.dtab === 'detail'));
  await loadApprovals();
  await loadDetail(id);
}

function switchDetailTab(tab) {
  state.detailTab = tab;
  document.querySelectorAll('.dtab').forEach(b => b.classList.toggle('active', b.dataset.dtab === tab));
  renderDetailBody();
}

let aiPollTimer = null;
let pureAiTimer = null;
function stopAiPolling() {
  if (aiPollTimer) { clearTimeout(aiPollTimer); aiPollTimer = null; }
  if (pureAiTimer) { clearTimeout(pureAiTimer); pureAiTimer = null; }
}

async function loadDetail(id, silent = false) {
  stopAiPolling();
  try {
    const [d, ai, pure] = await Promise.all([
      api('/api/approvals/' + encodeURIComponent(id)),
      api('/api/approvals/' + encodeURIComponent(id) + '/ai-review').catch(() => null),
      api('/api/approvals/' + encodeURIComponent(id) + '/pure-ai').catch(() => null),
    ]);
    state.detail = d;
    state.savedAiReview = ai && ai.saved && !ai.saved.is_demo ? ai.saved : null;
    state.aiReview = state.savedAiReview;
    state.aiError = '';
    state.aiLoading = false;
    state.aiPending = !!(ai && ai.pending);
    state.pureAi = pure || { saved: null, pending: false, code: {} };
    state.pureAiError = (pure && pure.cross_error) || (pure && pure.job && pure.job.status === 'error' && pure.pending === false && !pure.saved ? (pure.job.error || '') : '');
    if (needPollPure(state.pureAi)) pollPureAi(id);
    if (ai && ai.ai_config) state.aiStatus = ai.ai_config;
    renderDetailHeader();
    renderDetailBody();
    if (ai && ai.ai_config && ai.ai_config.enabled) {
      if (state.aiPending || (!state.aiReview)) startAiPolling(id, 0);
    }
  } catch (e) { if (!silent) toast(e.message); }
}

function startAiPolling(approvalId, attempt) {
  stopAiPolling();
  if (state.selectedApprovalId !== approvalId || attempt > 30) return;
  aiPollTimer = setTimeout(async () => {
    try {
      const data = await api('/api/approvals/' + encodeURIComponent(approvalId) + '/ai-review');
      if (state.selectedApprovalId !== approvalId) return;
      state.aiPending = !!data.pending;
      if (data.ai_config) state.aiStatus = data.ai_config;
      if (data.saved && !data.saved.is_demo) {
        state.aiReview = data.saved;
        state.savedAiReview = data.saved;
        state.aiError = '';
        refreshAiSlotsOnly();
        if (!data.pending) return;
      } else if (!data.pending) {
        // 上次生成失败或尚未入队：触发后台自动补跑并重试，不让用户手动点
        try { await api('/api/approvals/' + encodeURIComponent(approvalId)); } catch (e) {}
        if (attempt < 12) { startAiPolling(approvalId, attempt + 1); return; }
        state.aiError = data.error || '';
        state.aiPending = false;
        refreshAiSlotsOnly();
        return;
      }
      startAiPolling(approvalId, attempt + 1);
    } catch (e) {
      startAiPolling(approvalId, attempt + 1);
    }
  }, 2500);
}

function statusBadge(st) {
  const cls = { MISMATCH: 'badge-danger', MISSING: 'badge-danger', REVIEW: 'badge-warn', ERROR: 'badge-danger', PASS: 'badge-ok', NOT_APPLICABLE: 'badge-gray' }[st] || 'badge-gray';
  const label = { MISMATCH: '明确异常', MISSING: '凭证缺失', REVIEW: '人工复核', ERROR: '系统异常', PASS: '通过 PASS', NOT_APPLICABLE: '不适用' }[st] || st;
  return `<span class="badge ${cls}">${label}</span>`;
}

function renderDetailHeader() {
  const d = state.detail;
  if (!d) return;
  const a = d.approval;
  const shortTitle = approvalTitle(a);
  const st = a.status || '审批中';
  const stCls = st.includes('已通过') ? 'wc-st-ok' : (st.includes('驳回') ? 'wc-st-danger' : 'wc-st-doing');
  const tabs = document.getElementById('detailTabs');
  if (tabs) tabs.style.display = '';
  document.getElementById('approvalDetailHeader').classList.remove('empty-state');
  document.getElementById('approvalDetailHeader').innerHTML = `
    <div class="wc-head-main">
      <div class="wc-avatar-big">${esc((a.applicant || '审').slice(0, 1))}</div>
      <div class="wc-head-text">
        <div class="wc-head-title">${esc(shortTitle)} <span class="wc-status-pill ${stCls}">${esc(st)}</span></div>
        <div class="wc-head-sub">审批编号 ${esc(a.external_approval_id)}</div>
      </div>
    </div>`;
}

function renderDetailBody() {
  const body = document.getElementById('detailBody');
  const d = state.detail;
  if (!d) { body.innerHTML = '<div class="empty-state">请选择左侧审批</div>'; return; }
  state.evidencePool = [];
  state.attPool = [];
  if (state.detailTab === 'detail') body.innerHTML = renderNativeDetail(d);
  else if (state.detailTab === 'findings') { state.detailTab = 'detail'; body.innerHTML = renderNativeDetail(d); }
  else if (state.detailTab === 'tech') body.innerHTML = renderTechTab(d);
  else if (state.detailTab === 'form') body.innerHTML = renderFormTab(d);
  else if (state.detailTab === 'files') body.innerHTML = renderFilesTab(d);
  else if (state.detailTab === 'fields') body.innerHTML = renderFieldsTab(d);
  body.querySelectorAll('.open-local-card-btn').forEach(b => {
    b.onclick = (ev) => { ev.stopPropagation(); openLocalFile(b.dataset.path); };
  });
}

function isArchiveMaterial(name) {
  return /官方导出审批单|审批单详情.*截图|审批单控件树原文/.test(name || '');
}

function fmtNativeSize(n) {
  if (!n) return '';
  if (n < 1024) return n + 'B';
  if (n < 1048576) return (n / 1024).toFixed(2) + 'KB';
  return (n / 1048576).toFixed(2) + 'MB';
}

function fileIconSpec(name, type) {
  const s = ((name || '').split('.').pop() || type || '').toLowerCase();
  if (s === 'pdf') return { cls: 'fi-pdf', txt: 'PDF' };
  if (['xlsx', 'xls', 'csv'].includes(s)) return { cls: 'fi-xls', txt: 'XLS' };
  if (['doc', 'docx'].includes(s)) return { cls: 'fi-doc', txt: 'W' };
  if (['png', 'jpg', 'jpeg', 'tiff', 'webp'].includes(s)) return { cls: 'fi-img', txt: '图' };
  if (['zip', 'rar', '7z'].includes(s)) return { cls: 'fi-zip', txt: s.toUpperCase() };
  return { cls: 'fi-txt', txt: '文' };
}

function renderAttCardHtml(att) {
  const isArchive = /\.(zip|rar|7z)$/i.test(att.source_name || '') || ['zip', 'rar', '7z'].includes(att.detected_type || '');
  const ic = fileIconSpec(att.source_name, att.detected_type);
  if (isArchive) {
    // 压缩包本体：不显示“本机打开”，点击只展开/收起包内文件列表
    const hasChildren = (state._attChildMap && state._attChildMap[att.id] || []).length > 0;
    return `<div class="wc-file-card" style="cursor:${hasChildren ? 'pointer' : 'default'}" title="${hasChildren ? '点击展开/收起压缩包内文件' : '压缩包文件'}" onclick="toggleArchiveChildren('${esc(att.id)}')">
      <div class="file-icon ${ic.cls}">${ic.txt}</div>
      <div class="wc-file-name">${esc(att.source_name)}</div>
      <div class="wc-file-size">${esc(fmtNativeSize(att.size))}</div>
      ${hasChildren ? `<span class="archive-toggle-tip" id="arch-tip-${esc(att.id)}" style="font-size:12px;color:var(--primary)">收起内层文件 ▲</span>` : '<span style="font-size:12px;color:#8f959e">无解析子文件</span>'}
    </div>`;
  }
  const doc = (state.detail && state.detail.documents || []).find(doc => {
    const node = (state.detail.file_tree || []).find(n => n.id === doc.file_node_id);
    return node && node.root_attachment_id === att.id;
  });
  const idx = state.attPool.push({
    source_locator: att.source_name,
    excerpt: `文件大小 ${fmtNativeSize(att.size)} · 下载校验 ${att.download_status}${att.sha256 ? ' · SHA-256 ' + att.sha256.slice(0, 16) + '…' : ''}`,
    file_path: att.storage_path,
    bbox_json: '[]',
    doc_text: doc ? doc.full_text || '' : '',
  }) - 1;
  return `<div class="wc-file-card" title="点击预览：${esc(att.source_name)}" onclick="previewAttachment(${idx})">
    <div class="file-icon ${ic.cls}">${ic.txt}</div>
    <div class="wc-file-name">${esc(att.source_name)}</div>
    <div class="wc-file-size">${esc(fmtNativeSize(att.size))}</div>
  </div>`;
}

function toggleArchiveChildren(attId) {
  const box = document.getElementById('arch-children-' + attId);
  const tip = document.getElementById('arch-tip-' + attId);
  if (!box) return;
  const open = box.style.display !== 'none';
  box.style.display = open ? 'none' : '';
  if (tip) tip.textContent = open ? '展开内层文件 ▼' : '收起内层文件 ▲';
}

function buildNativeFormModel(d) {
  const a = d.approval;
  const extra = a.form_extra || {};
  const skipKeys = new Set(['导入来源', '上游凭证附件名', '附件栏原始值', '已下载原件数', '事由说明', '申请人', '审批编号', '附件', '费用凭证', '总费用金额']);
  const isSkippedField = (k) => skipKeys.has(k) || String(k || '').startsWith('声明附件');
  const kv = {};
  for (const f of d.fields || []) if (!isSkippedField(f.field_key)) kv[f.field_key] = f.raw_value;
  for (const [k, v] of Object.entries(extra)) if (!isSkippedField(k) && kv[k] === undefined) kv[k] = String(v);
  const rawHead = (a.raw_form_text || '').split('截图 OCR 原文')[0];
  for (const line of rawHead.split(/\r?\n/)) {
    const m = line.match(/^([^：:\n]{1,14})[：:]\s*(.*)$/);
    if (m && !isSkippedField(m[1].trim()) && !/^(来源|读取时间|单据标题)/.test(m[1])) kv[m[1].trim()] = m[2].trim();
  }

  const nodeMap = Object.fromEntries((d.file_tree || []).map(n => [n.id, n.relative_path]));
  const formDoc = (d.documents || []).find(doc => {
    const rel = nodeMap[doc.file_node_id] || '';
    return rel.includes('官方导出') || ((doc.full_text || '').includes('申请内容') && (doc.full_text || '').includes(a.external_approval_id));
  });
  const officialText = formDoc ? (formDoc.full_text || '') : '';
  if (!kv['提交时间'] && officialText) {
    const tm = officialText.match(/提交时间\s+([0-9]{4}[\/-][0-9]{1,2}[\/-][0-9]{1,2}\s+[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)/);
    if (tm) kv['提交时间'] = tm[1];
  }
  if (!kv['提交时间'] && a.created_at) kv['提交时间'] = String(a.created_at).replace('T', ' ').slice(0, 16);

  let amountVal = kv['费用金额'] || kv['付款金额'] || kv['总费用金额'] || a.amount || '';
  let upper = '';
  const offAmountM = officialText.match(/费用金额\s+([0-9,\.]+)\s*元（([^）]+)）/);
  const upM = String(amountVal).match(/（([^）]+)）/) || (offAmountM ? [offAmountM[0], offAmountM[2]] : null);
  if (upM && upM[1]) upper = upM[1].replace(/\s+/g, '');
  const numM = String(amountVal).match(/([0-9][0-9,\.]*)/);
  if (numM) amountVal = fmtAmt(numM[1]) + '元';
  else if (officialText) {
    const om = officialText.match(/费用金额\s+([0-9,\.]+)\s*元/);
    if (om) amountVal = fmtAmt(om[1]) + '元';
  }

  const rows = [];
  const pushRow = (label, val, sub, allowWu) => {
    if (val === undefined || val === null || String(val).trim() === '') return;
    if (String(val) === '无' && !allowWu) return;
    rows.push({ label, value: String(val), sub: sub || '' });
  };
  pushRow('审批编号', a.external_approval_id);
  pushRow('提交时间', kv['提交时间']);
  pushRow('所在部门', kv['所在部门'] || a.department);

  if (a.approval_type === '费用报销') {
    pushRow('报销类型', kv['报销类型']);
    pushRow('报销事由', kv['报销事由'] || '无', '', true);
    pushRow('费用类型', kv['费用类型']);
    pushRow('发生时间', kv['发生时间']);
    pushRow('费用金额', amountVal, upper ? '大写：' + upper : '');
    pushRow('费用说明', kv['费用说明'], '', true);
  } else if (a.approval_type === '采购申请') {
    pushRow('费用类型', kv['费用类型']);
    pushRow('申请事由', kv['申请事由']);
    pushRow('费用金额', amountVal, upper ? '大写：' + upper : '');
    pushRow('发生日期', kv['发生日期']);
    pushRow('备注', kv['备注']);
  } else if (kv['付款金额'] || a.approval_type === '付款申请') {
    pushRow('付款金额', amountVal, upper ? '大写：' + upper : '');
    for (const [k, v] of Object.entries(kv)) {
      if (k === '付款金额' || isSkippedField(k) || rows.some(r => r.label === k)) continue;
      if (['提交时间', '所在部门'].includes(k)) continue;
      pushRow(k, v, '', true);
    }
  } else {
    pushRow('金额', amountVal);
    for (const [k, v] of Object.entries(kv)) {
      if (!isSkippedField(k) && !rows.some(r => r.label === k)) pushRow(k, v, '', true);
    }
  }
  const bizAtts = (d.attachments || []).filter(x => !isArchiveMaterial(x.source_name));
  const archAtts = (d.attachments || []).filter(x => isArchiveMaterial(x.source_name));
  return { rows, bizAtts, archAtts };
}

function normalizeFlowForView(flow) {
  if (!flow || !flow.length) return [];
  // 兼容早期采集把整段流程塞进一个 approver 字段的脏数据：在「角色·状态」处切开重新拆行
  const expanded = [];
  const roleMark = '(?:直接部门负责人|部门负责人|审批人|办理人|抄送人|发起人|负责人)\\s*[·•]\\s*(?:已同意|审批中或签|审批中|待审批|未开始)';
  flow.forEach((f, idx) => {
    const rawApp = String(f.approver || '');
    if ((f.approver || '').length > 30 && (f.status || '') === '') {
      const cutRe = new RegExp(roleMark, 'g');
      const marks = [];
      let m;
      while ((m = cutRe.exec(rawApp)) !== null) marks.push(m.index);
      if (marks.length >= 2) {
        marks.forEach((pos, k) => {
          const seg = rawApp.slice(pos, k + 1 < marks.length ? marks[k + 1] : rawApp.length);
          seg.split(/[、,，;；]+/).forEach(p => {
            const s = p.trim();
            if (s) expanded.push({ node_index: expanded.length, _seg: s });
          });
        });
        return;
      }
    }
    expanded.push({ ...f, node_index: idx });
  });
  const out = [];
  let curRole = '审批节点', curStatus = '';
  expanded.forEach(item => {
    if (item._seg !== undefined) {
      const s = item._seg;
      const rm = s.match(/^(直接部门负责人|部门负责人|审批人|办理人|抄送人|发起人|负责人)\s*[·•]\s*(已同意|审批中或签|审批中|待审批|未开始)$/);
      if (rm) { curRole = rm[1]; curStatus = rm[2]; return; }
      const mm = s.match(/^(.+?)\s+(已同意|已通过|审批中)\s*[·•]\s*(\d{1,4}\/\d{1,2}\/\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}\/\d{1,2}\s+\d{1,2}:\d{2})$/);
      if (mm) {
        out.push({ node_name: curRole, approver: mm[1].trim(), status: mm[2], action: mm[2], acted_at: mm[3], comment: '' });
      } else {
        // 形如「已同意·12/30 17:12」的纯状态时间片，补到上一个人名下，不单独作为人名
        const stOnly = s.match(/^(已同意|已通过|审批中|待审批)\s*[·•]\s*(\d{1,4}\/\d{1,2}\/\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}\/\d{1,2}\s+\d{1,2}:\d{2})$/);
        if (stOnly && out.length) {
          out[out.length - 1].acted_at = stOnly[2];
          out[out.length - 1].status = stOnly[1];
          out[out.length - 1].action = stOnly[1];
        } else if (s.length <= 20 && !/^(已同意|已通过|审批中|待审批)/.test(s)) {
          out.push({ node_name: curRole, approver: s, status: curStatus || '待审批', action: curStatus || '待审批', acted_at: '', comment: '' });
        }
      }
      return;
    }
    out.push(item);
  });
  return out;
}

function renderFlowHtml(flow) {
  const list = normalizeFlowForView(flow);
  if (!list.length) return '<div class="muted small" style="padding:8px 0">未采集到流程节点</div>';
  return `<div class="wc-timeline">${list.map((f, i) => {
    const txt = `${f.status || ''} ${f.action || ''}`;
    const done = /已同意|已通过|已完成|已提交|已抄送/.test(txt);
    const doing = !done && /审批中|处理中|办理中/.test(txt);
    const rejected = /驳回|撤回/.test(txt);
    const cls = rejected ? 'tl-rej' : (done ? 'tl-done' : (doing ? 'tl-doing' : 'tl-todo'));
    const stLabel = rejected ? '已驳回' : (done ? (f.node_name === '抄送人' ? '已抄送' : '已同意') : (doing ? (f.action && f.action.includes('或签') ? '审批中 · 或签' : '审批中') : (f.status || '待处理')));
    const timeTxt = String(f.acted_at || '').replace(/^\d{4}[-/年]/, (m) => m);
    const sub = [timeTxt, f.comment || ''].filter(Boolean).join(' · ');
    return `<div class="wc-tl-item ${cls}">
      <div class="wc-tl-rail"><span class="wc-tl-dot"></span>${i < list.length - 1 ? '<span class="wc-tl-line"></span>' : ''}</div>
      <div class="wc-tl-body">
        <div class="wc-tl-top">
          <b class="wc-tl-name">${esc(f.approver || f.node_name || '-')}</b>
          <span class="wc-tl-role">${esc(f.node_name || '审批节点')}</span>
          <span class="wc-tl-status">${esc(stLabel)}</span>
        </div>
        ${sub ? `<div class="wc-tl-sub">${esc(sub)}</div>` : ''}
      </div>
    </div>`;
  }).join('')}</div>`;
}

function renderNativeDetail(d) {
  const m = buildNativeFormModel(d);
  const rowsHtml = m.rows.map(r => {
    const isAmtRow = r.label === '费用金额' || r.label === '付款金额' || r.label === '金额';
    const tag = isAmtRow ? amountInlineTagHtml(d) : '';
    return `<div class="wc-frow"><div class="wc-flabel">${esc(r.label)}</div><div class="wc-fval"><div class="wc-fval-main">${esc(r.value)}${tag}</div>${r.sub ? `<div class="wc-fval-sub">${esc(r.sub)}</div>` : ''}</div></div>`;
  }).join('');
  const attLabel = d.approval.approval_type === '采购申请' ? '费用凭证' : '附件';
  state._attChildMap = {};
  (d.file_tree || []).forEach(n => {
    if (n.depth > 0 && !['zip', 'rar', '7z'].includes(n.format)) {
      (state._attChildMap[n.root_attachment_id] = state._attChildMap[n.root_attachment_id] || []).push(n);
    }
  });
  const bizHtml = m.bizAtts.length ? m.bizAtts.map(a => {
    const card = renderAttCardHtml(a);
    const kids = state._attChildMap[a.id] || [];
    const isArchive = /\.(zip|rar|7z)$/i.test(a.source_name || '') || ['zip', 'rar', '7z'].includes(a.detected_type || '');
    if (!isArchive || !kids.length) return card;
    const kidsHtml = kids.map(n => {
      const idx = state.attPool.push({
        source_locator: n.relative_path,
        excerpt: '',
        file_path: n.storage_path,
        bbox_json: '[]',
        doc_text: (d.documents || []).find(doc => doc.file_node_id === n.id)?.full_text || '',
      }) - 1;
      const dispName = (n.relative_path.split('!/').pop() || n.relative_path).split('/').pop();
      return `<div class="wc-child-row child-preview-row" style="cursor:pointer;padding:6px 10px;border-radius:5px;justify-content:flex-start" title="点击预览：${esc(n.relative_path)}" onclick="previewAttachment(${idx})"><span>${esc(dispName)}</span></div>`;
    }).join('');
    return `${card}<div class="wc-child-box" id="arch-children-${esc(a.id)}" style="margin:4px 0 10px 12px">${kidsHtml}</div>`;
  }).join('') : '<div class="wc-none">无</div>';

  return `<div class="cmp-side-wrap">
      <div class="cmp-side-col">${renderAmountAuditBlock(d)}</div>
      <div class="cmp-side-col" id="pureAiCol">${renderPureAiBlock(d)}</div>
    </div>
    <div id="crossAuditSlot">${renderCrossAuditBlock(d)}</div>
    <div class="wc-form-card" style="margin-top:10px">
      ${rowsHtml}
      <div class="wc-frow wc-frow-att"><div class="wc-flabel">${attLabel}</div><div class="wc-fval">${bizHtml}</div></div>
    </div>
    <div class="wc-section-title flow-title">审批流程</div>
    <div class="wc-flow-flat">${renderFlowHtml(d.flow)}</div>`;
}

function isReviewOpen(r) {
  return r.review_decision && r.review_decision !== '补充说明';
}

const KIND_LABEL_MAP = { invoice: '发票', paper_ticket: '纸质车票', itinerary: '行程单', receipt: '付款凭证', payment_code: '收款码', other: '其他', unknown: '未识别' };

async function runPureAi(force = true) {
  if (!state.detail) return;
  const aid = state.detail.approval.id;
  state.pureAiError = '';
  try {
    await postJson('/api/approvals/' + encodeURIComponent(aid) + '/pure-ai', { force, skip_vision_cache: false });
    state.pureAi = { ...(state.pureAi || {}), pending: true, job: { stage_label: 'AI 正在启动整单解析…' } };
    const el = document.getElementById('pureAiCol');
    if (el) el.innerHTML = renderPureAiBlock(state.detail);
    pollPureAi(aid);
  } catch (e) {
    state.pureAiError = e.message || '启动失败';
    const el = document.getElementById('pureAiCol');
    if (el) el.innerHTML = renderPureAiBlock(state.detail);
  }
}

function needPollPure(st) {
  if (!st) return false;
  if (st.pending || st.cross_pending) return true;
  if (st.saved && !st.cross && !st.cross_error) return true;
  return false;
}

function pollPureAi(aid) {
  if (pureAiTimer) { clearTimeout(pureAiTimer); pureAiTimer = null; }
  pureAiTimer = setTimeout(async () => {
    if (state.selectedApprovalId !== aid) return;
    try {
      const st = await api('/api/approvals/' + encodeURIComponent(aid) + '/pure-ai');
      if (state.selectedApprovalId !== aid) return;
      state.pureAi = st;
      state.pureAiError = st.cross_error || '';
      const el = document.getElementById('pureAiCol');
      if (el && state.detail) el.innerHTML = renderPureAiBlock(state.detail);
      const crossEl = document.getElementById('crossAuditSlot');
      if (crossEl && state.detail) crossEl.innerHTML = renderCrossAuditBlock(state.detail);
      if (needPollPure(st)) pollPureAi(aid);
    } catch (e) {
      pollPureAi(aid);
    }
  }, 2500);
}

function renderCrossAuditBlock(d) {
  const st = state.pureAi || {};
  const c = st.cross;
  const err = state.pureAiError || st.cross_error || '';
  const head = `<div class="cross-head">
      <div class="cross-title">交叉验证结论 <span class="cross-sub">代码线 + 独立AI线 → 最终 AI 仲裁</span></div>
      <div class="amt-head-right">${c ? '<span class="amt-badge ' + (c.result.recommended_verdict==='match'?'ok':(c.result.recommended_verdict==='mismatch'?'bad':'warn')) + '">建议：' + (c.result.recommended_verdict==='match'?(c.result.warning?'通过（带警告）':'通过'):(c.result.recommended_verdict==='mismatch'?'不通过':'待确认')) + '</span><button class="link-btn" onclick="runPureAi(true)">重新生成</button>' : ''}</div>
    </div>`;
  if (st.cross_pending || (!c && st.saved)) {
    const txt = st.cross_pending ? '交叉验证 AI 正在对比代码线与纯 AI 线的结论差异…' : '纯 AI 线已出结果，等待代码核验线结果就绪后自动交叉验证…';
    return `<div class="cross-card">${head}<div class="cross-wait">${txt}</div></div>`;
  }
  if (err && !c) {
    return `<div class="cross-card">${head}<div class="pa-err-line">交叉验证异常：${esc(err)}（可点击右上角「重新解析」）</div></div>`;
  }
  if (!c || !c.result) {
    return `<div class="cross-card">${head}<div class="cross-wait">代码核验与纯 AI 独立解析均完成后，这里会自动给出交叉验证解读（可在上方手动点「立即运行」先跑纯 AI 线）。</div></div>`;
  }
  const r = c.result;
  const agMap = { same: ['两线结论一致', 'ag-same'], minor: ['方向一致·细节有差', 'ag-minor'], conflict: ['两方结论分歧', '（conflict → 见下方分析）', 'ag-conflict'] };
  const agLabel = r.agreement === 'same' ? '两线结论一致' : (r.agreement === 'minor' ? '方向一致·细节有差' : '两线结论分歧');
  const agCls = r.agreement === 'same' ? 'ag-same' : (r.agreement === 'minor' ? 'ag-minor' : 'ag-conflict');
  const sideMap = { code: '更采信代码线', ai: '更采信纯 AI 线', partial: '部分采信·需人工核实', both: '两线一致均可信' };
  const nextHtml = (r.next_actions || []).length ? `<div class="cross-actions">${r.next_actions.map((x, i) => `<div>建议 ${i + 1}：${esc(x)}</div>`).join('')}</div>` : '';
  const crossSw = r.sheet_warning || (state.pureAi && state.pureAi.saved && state.pureAi.saved.result && state.pureAi.saved.result.sheet_warning) || null;
  const crossWarnText = r.multi_sheet_warning || '';
  const crossWarnHtml = crossSw ? sheetWarnBriefHtml(crossSw, { short: true }) : (crossWarnText ? `<div title="${esc(crossWarnText)}" style="margin-top:8px;padding:7px 10px;border:1px solid #f6c56b;background:#fffbef;color:#9a5b00;border-radius:6px;font-size:12.5px;line-height:1.5">⚠ 已按工作表核对并排除疑似历史/脏数据的其他工作表；请人工确认是否删除或属于本次报销。</div>` : '');
  return `<div class="cross-card ${agCls}">
    <div class="cross-head">
      <div class="cross-title">交叉验证结论 <span class="cross-sub">代码线 + 纯 AI 独立线 → 最终 AI 交叉解读</span></div>
      <div class="amt-head-right"><span class="amt-badge ${r.recommended_verdict==='match'?'ok':(r.recommended_verdict==='mismatch'?'bad':'warn')}">建议：${r.recommended_verdict==='match'?(r.warning?'通过（带警告）':'通过'):(r.recommended_verdict==='mismatch'?'不通过':'待确认')}</span><button class="link-btn" onclick="runCrossOnly()">重跑交叉</button></div>
    </div>
    <div class="cross-main-line">
      <span class="c-verdict">${esc(r.summary || '')}</span>
      <span class="c-pill">${esc(agLabel)}</span>
      <span class="c-kv">采信 <b>${r.trusted_amount ? '¥' + fmtAmt(r.trusted_amount) : '-'}</b></span>
      <span class="c-kv">差额 <b class="${r.recommended_verdict==='mismatch'?'red':''}">${r.trusted_diff !== '' && r.trusted_diff !== undefined ? '¥' + fmtAmt(Math.abs(Number(r.trusted_diff))) : '-'}</b></span>
      <span class="c-side">${esc(sideMap[r.trust_side] || '')}</span>
    </div>
    ${crossWarnHtml}
    <details class="cross-more"><summary>查看分歧原因与处理建议</summary>
      ${r.analysis ? `<div class="cross-analysis">${esc(r.analysis)}</div>` : ''}
      ${nextHtml}
      <div class="pa-foot-meta">${esc(c.generated_at || '')}</div>
    </details>
  </div>`;
}

async function runCrossOnly() {
  // 纯 AI 重跑后会自动触发交叉验证；若想只重跑交叉验证，直接重跑一次（复用视觉缓存，较快）
  await runPureAi(true);
}

function renderPureAiBlock(d) {
  const st = state.pureAi || {};
  const saved = st.saved;
  const pending = !!st.pending;
  const code = st.code || {};
  const codeRs = (d.results || []).find(r => r.rule_id === 'AMOUNT_MATCH');
  const codeStatus = code.status || (codeRs ? codeRs.status : '');

  let rightBtn = '';
  if (pending) rightBtn = '<span class="amt-badge warn">AI 解析中…</span>';
  else if (saved) rightBtn = '<button class="link-btn" onclick="runPureAi(true)">重新解析</button>';
  else rightBtn = '<button class="link-btn" style="font-weight:600;font-size:12.5px" onclick="runPureAi(true)">▶ 用 AI 解析</button>';

  const headHtml = `<div class="amt-card-head">
      <div class="amt-card-title">纯 AI 独立解析 <span class="pa-tag">不看代码结论 · 独立读图算账</span></div>
      <div class="amt-head-right">${rightBtn}</div>
    </div>`;

  if (pending) {
    const stage = (st.job && st.job.stage_label) || 'AI 正在独立解析本单…';
    return `<div class="amt-card review">${headHtml}
      <div class="pa-progress-box">
        <div class="pa-spinner"></div>
        <div style="min-width:0">
          <div style="font-weight:600;color:#1f2329;font-size:13.5px">${esc(stage)}</div>
          <div class="muted small" style="margin-top:6px">${st.job && st.job.total ? `票据识读进度：${st.job.done || 0} / ${st.job.total} 张` : '准备票据材料中'}</div>
          <div class="muted small" style="margin-top:4px">纯 AI 自行读图、自行去重、自行计算差额；解析结果出来后与左侧代码结果自动对照。</div>
        </div>
      </div>
    </div>`;
  }

  if (state.pureAiError && !saved) {
    return `<div class="amt-card na">${headHtml}<div class="pa-err-line">${esc(state.pureAiError)}</div><div class="amt-sub-note">请点上方重新发起解析。</div></div>`;
  }

  if (!saved || !saved.result) {
    return `<div class="amt-card na">${headHtml}
      <div class="pa-empty-box">
        <div class="muted small" style="line-height:1.7">本卡片由大模型完全独立解析：只给 AI 提供表单原文、流程与票据原图，<b>不提供代码规则结论、不提供代码提取字段</b>，由 AI 自行分类、去重并计算合计与差额。</div>
        <button class="btn btn-primary btn-sm" style="margin-top:12px" onclick="runPureAi(true)">▶ 立即运行纯 AI 整单解析</button>
      </div>
    </div>`;
  }

  const r = saved.result;
  const pureWarnText = r.multi_sheet_warning || ((r.sheet_warning && r.sheet_warning.message) || '');
  const hasSheetWarn = !!(r.warning && pureWarnText);
  let badgeCls = 'gray', badgeText = '待确认', cardLevel = 'na';
  if (r.verdict === 'match') { badgeCls = 'ok'; badgeText = hasSheetWarn ? '通过（带警告）' : '通过'; cardLevel = 'pass'; }
  else if (r.verdict === 'mismatch') { badgeCls = 'bad'; badgeText = '不通过'; cardLevel = 'fail'; }
  else { badgeCls = 'warn'; badgeText = '待确认'; cardLevel = 'review'; }

  const badgeInHead = headHtml.replace('</div>\n    </div>', `<span class="amt-badge ${badgeCls}">${badgeText}</span></div>\n    </div>`).replace(rightBtn, rightBtn);

  let agreeHtml = '';
  if (codeStatus) {
    const codeKey = codeStatus === 'PASS' ? 'match' : (codeStatus === 'MISMATCH' ? 'mismatch' : 'review');
    const sameDir = codeKey === r.verdict;
    const sameDiff = r.diff !== '' && code.diff !== '' && Math.abs(Number(r.diff) - Number(code.diff)) < 0.01;
    const codeLabel = codeStatus === 'PASS' ? '通过' : (codeStatus === 'MISMATCH' ? '不通过' : '待确认');
    if (sameDir && sameDiff) {
      agreeHtml = '<div class="pa-agree-line agree-ok">✔ 与左侧代码结论一致（定性 & 差额都对得上）</div>';
    } else if (sameDir) {
      agreeHtml = `<div class="pa-agree-line agree-warn">◐ 定性一致（都判「${codeLabel}」），但差额不同：代码差 ¥${esc(code.diff || '-')} vs AI 差 ¥${esc(r.diff || '-')}</div>`;
    } else {
      agreeHtml = `<div class="pa-agree-line agree-diff">⚠ 结论分歧：代码判「${codeLabel}」，纯 AI 判「${badgeText}」</div>`;
    }
  }

  const issuesHtml = (r.issues || []).length
    ? `<div class="pa-issues">${r.issues.slice(0, 3).map(it => `<div class="pa-issue-item"><b>${esc(String(it.title || '').slice(0, 10))}</b><span>${esc(String(it.detail || '').slice(0, 22))}</span></div>`).join('')}</div>`
    : '';

  const basisMap = { payment_flow: '核对依据：私账转账流水与清单互证', mixed: '核对依据：发票+流水混合', none: '核对依据：无有效票据/流水' };
  const basisNote = r.basis_type && r.basis_type !== 'invoice' ? `<div class="pa-basis-note">${esc(basisMap[r.basis_type] || r.basis_type)}${r.payment_flow_total ? `（去重后实际转账流水合计 ¥${fmtAmt(r.payment_flow_total)}${r.list_declared_total ? `，清单自报合计 ¥${fmtAmt(r.list_declared_total)}` : ''}）` : ''}</div>` : '';

  const KIND_MAP2 = { ...KIND_LABEL_MAP, payment_flow: '转账流水', expense_list: '费用清单' };
  const ledgerHtml = (saved.ledger || []).length ? `<details class="amt-tickets">
    <summary>AI 票据识读明细（${saved.ledger.length} 项）<span class="amt-tickets-hint">点击展开</span></summary>
    <div class="amt-tickets-list">${saved.ledger.slice(0, 100).map(it => {
      const line = `<div class="amt-ticket-row">
        <span class="amt-ticket-name" title="${esc(it.name)}">${esc(it.name)}</span>
        <span style="font-size:11px;color:#64748b">${esc(KIND_MAP2[it.doc_kind] || it.doc_kind || '')}${it.payment_payer ? '·' + esc(it.payment_payer) : ''}</span>
        <b>${it.invoice_total ? '¥' + fmtAmt(it.invoice_total) : (it.extra_tickets && it.extra_tickets.length ? it.extra_tickets.map(x => '¥' + fmtAmt(x)).join('+') : '-')}</b>
      </div>`;
      const subs = (it.transactions || []).map(t => `<div class="pa-sub-flow">↳ ${esc(t.date || '')} 付 <b>¥${fmtAmt(t.amount || 0)}</b> 给 ${esc(t.counterparty || '')}${t.note ? '（' + esc(t.note) + '）' : ''} · 单号尾号 ${esc(String(t.trade_no || '').slice(-6))}</div>`).join('');
      return line + subs;
    }).join('')}</div>
  </details>` : '';

  const otherTotalNote = r.receipt_total_raw && r.receipt_total_raw !== r.receipt_total
    ? `<div class="pa-raw-note">（AI 另计未剔除重复票面的全额为 ¥${fmtAmt(r.receipt_total_raw)}）</div>` : '';
  const aiOrigTotal = r.ai_original && r.ai_original.receipt_total ? String(r.ai_original.receipt_total) : '';
  const pureSw = r.sheet_warning || null;
  const pureWarnHtml = hasSheetWarn
    ? (pureSw ? sheetWarnBriefHtml(pureSw, { aiOriginal: aiOrigTotal })
      : `<div title="${esc(pureWarnText)}" style="margin-top:8px;padding:7px 10px;border:1px solid #f6c56b;background:#fffbef;color:#9a5b00;border-radius:6px;font-size:12.5px;line-height:1.5">⚠ 已排除疑似历史/脏数据的其他工作表，请人工确认是否删除或属于本次报销。</div>`)
    : '';

  return `<div class="amt-card ${cardLevel}">
    <div class="amt-card-head">
      <div class="amt-card-title">纯 AI 独立解析 <span class="pa-tag">不看代码结论</span></div>
      <div class="amt-head-right"><span class="amt-badge ${badgeCls}">${badgeText}</span>${rightBtn}</div>
    </div>
    <div class="amt-compare-grid">
      <div class="amt-kv"><span>申请金额</span><b>¥${fmtAmt(r.form_amount || d.approval.amount || '-')}</b></div>
      <div class="amt-kv"><span>票据/流水合计</span><b>${r.receipt_total ? '¥' + fmtAmt(r.receipt_total) : '-'}</b></div>
      <div class="amt-kv diff"><span>差额</span><b class="${r.verdict === 'mismatch' ? 'red' : ''}">${r.diff !== '' && r.diff !== undefined ? '¥' + fmtAmt(Math.abs(Number(r.diff))) : '-'}</b></div>
    </div>
    <div class="pa-summary-line">${esc(String(r.summary || '').slice(0, 60))}</div>
    ${pureWarnHtml}
    <details class="pa-more-fold"><summary>分析依据与风险点（${(r.issues || []).length} 项）<span class="amt-tickets-hint">展开</span></summary>
      ${otherTotalNote}${basisNote}${issuesHtml}${ledgerHtml}
      <div class="pa-foot-meta">模型 ${esc(saved.model || '')} · 耗时 ${((saved.cost_ms || 0) / 1000).toFixed(0)}s</div>
    </details>
  </div>`;
}

function amountInlineTagHtml(d) {
  const rs = (d.results || []).filter(r => r.rule_id === 'AMOUNT_MATCH');
  const r = rs[0];
  if (!r) return '';
  if (r.status === 'PASS') return '<span class="amt-pill ok">✓ 金额一致</span>';
  if (r.status === 'MISMATCH') {
    const diff = (r.comparison || {}).diff;
    return `<span class="amt-pill bad">✕ 金额不一致${diff !== undefined && diff !== '' ? ' · 差 ¥' + fmtAmt(Math.abs(Number(diff))) : ''}</span>`;
  }
  if (r.status === 'REVIEW' || r.status === 'ERROR') return '<span class="amt-pill warn">金额待核对</span>';
  return '';
}

function parseNum(v) {
  if (v === undefined || v === null || v === '') return null;
  const n = Number(String(v).replace(/[¥元,\s]/g, ''));
  return Number.isFinite(n) ? n : null;
}

function sheetWarnBriefHtml(sw, opts = {}) {
  if (!sw || !sw.matched_sheets || !(sw.matched_sheets[0] || {}).name) return '';
  const matched = sw.matched_sheets[0] || {};
  const others = sw.other_sheets || [];
  const briefOthers = others.map(o => {
    const bits = [];
    if (o.non_empty_rows) bits.push(`${o.non_empty_rows} 行`);
    if ((o.explicit_totals || []).length) bits.push(`小计 ¥${fmtAmt(o.explicit_totals[0])}`);
    if (o.image_count) bits.push(`${o.image_count} 张图`);
    return `「${esc(o.name)}」${bits.length ? '（' + bits.join('、') + '）' : ''}`;
  }).join('、');
  const aiNote = opts.aiOriginal && Math.abs(Number(opts.aiOriginal) - Number(matched.total || 0)) >= 0.01
    ? `纯 AI 原全表 ¥${fmtAmt(opts.aiOriginal)} 已按工作表拆分排除。` : '';
  const fullTip = esc(sw.message || '');
  if (opts.short) {
    return `<div title="${fullTip}" style="margin-top:8px;padding:7px 10px;border:1px solid #f6c56b;background:#fffbef;color:#9a5b00;border-radius:6px;font-size:12.5px;line-height:1.5;display:flex;gap:7px;align-items:flex-start">
      <span style="flex:0 0 auto">⚠</span>
      <div style="min-width:0">另一工作表${briefOthers}疑似历史/模板残留/其他报销单的脏数据，未计入本次核对；请人工确认是否删除或属于本次报销。</div>
    </div>`;
  }
  return `<div title="${fullTip}" style="margin-top:9px;padding:8px 10px;border:1px solid #f6c56b;background:#fffbef;color:#9a5b00;border-radius:6px;font-size:12.5px;line-height:1.55;display:flex;gap:7px;align-items:flex-start">
    <span style="flex:0 0 auto">⚠</span>
    <div style="min-width:0">
      <div>按工作表「${esc(matched.name)}」判定 <b>金额一致</b>（¥${esc(matched.total || '')}）；另一工作表${briefOthers}与申请不符，<b>疑似历史/模板残留/其他报销单的脏数据</b>，未计入本次核对。${aiNote ? `<span class="muted">${esc(aiNote)}</span>` : ''}</div>
      <div class="muted" style="font-size:12px;margin-top:2px">请人工确认${others.length > 1 ? '这些工作表' : '该工作表'}是否应删除或属于本次报销。</div>
    </div>
  </div>`;
}

function renderAmountAuditBlock(d) {
  const list = (d.results || []).filter(r => r.rule_id === 'AMOUNT_MATCH');
  if (!list.length) {
    return `<div class="amt-card pending"><div class="amt-card-head"><div class="amt-card-title">金额核对</div><span class="amt-badge gray">未核验</span></div><div class="amt-sub-note">尚未生成金额核对结果</div></div>`;
  }
  // 主结果优先取非「误报/不适用」记录
  const r = list.find(x => !isReviewOpen(x)) || list[0];
  const comp = r.comparison || {};
  const formAmt = parseNum(comp.form_amount ?? comp.budget_amount ?? comp.approval_amount ?? d.approval.amount);
  const otherAmt = parseNum(comp.receipt_sum ?? comp.quote_amount ?? comp.payment_amount ?? comp.list_total);
  const otherLabel = (comp.basis_type === 'logistics_receipt' && comp.receipt_sum !== undefined) ? '物流凭证去重合计' : (comp.receipt_sum !== undefined ? (comp.basis_type === 'partial_invoice_with_list' ? '已附发票合计' : '票据价税合计') : (comp.quote_amount !== undefined ? '报价金额' : (comp.payment_amount !== undefined ? '附件付款金额' : (comp.list_total !== undefined ? '费用清单合计' : '票据合计'))));
  const formLabel = comp.budget_amount !== undefined ? '采购预算' : '申请金额';
  const sheetWarn = comp.sheet_warning && comp.sheet_warning.message ? comp.sheet_warning : null;
  const sheetWarnHtml = sheetWarnBriefHtml(sheetWarn);
  const diffNum = parseNum(comp.diff);
  const diffAbs = diffNum !== null ? Math.abs(diffNum) : (formAmt !== null && otherAmt !== null ? Math.abs(formAmt - otherAmt) : null);
  // 列表实付口径优先时，标签显示「费用清单实付合计」以区分未分摊票面合计
  const otherLabelFixed = (otherLabel === '费用清单合计' && comp.basis_note) ? '费用清单实付合计' : otherLabel;
  const diffDir = (formAmt !== null && otherAmt !== null) ? (formAmt > otherAmt ? '申请金额多报 / 高于票据' : (formAmt < otherAmt ? '申请金额低于票据合计' : '无差额')) : '';

  let level = 'pending';
  let badgeCls = 'gray';
  let badgeText = '待确认';
  if (r.status === 'PASS') { level = 'pass'; badgeCls = 'ok'; badgeText = '通过'; }
  else if (r.status === 'MISMATCH') { level = 'fail'; badgeCls = 'bad'; badgeText = '不通过'; }
  else if (r.status === 'REVIEW' || r.status === 'ERROR') { level = 'review'; badgeCls = 'warn'; badgeText = '待确认'; }
  else { level = 'na'; badgeCls = 'gray'; badgeText = '不适用'; }

  // 差额拆解（不通过/待确认时）+ 票据明细（所有状态都提供，默认折叠，方便人工自行核对）
  let breakdownHtml = '';
  const parts = [];
  if ((level === 'fail' || level === 'review' || level === 'na') && formAmt !== null && otherAmt !== null) {
    parts.push(`<div class="amt-calc-line">申请 ¥${fmtAmt(formAmt.toFixed(2))} − ${otherLabelFixed} ¥${fmtAmt(otherAmt.toFixed(2))} = <b class="${diffAbs && diffAbs >= 0.01 ? 'red' : ''}">¥${fmtAmt((diffAbs || 0).toFixed(2))}</b>${diffDir && diffAbs >= 0.01 ? `<span class="amt-dir">${esc(diffDir)}</span>` : ''}</div>`);
  }
  const cItems = Array.isArray(comp.receipt_items) ? comp.receipt_items : [];
  if (cItems.length) {
    const listHtml = cItems.map(it => `<div class="amt-ticket-row">
      <span class="amt-ticket-name" title="${esc(it.name)}">${esc(it.name)}</span>
      ${it.invoice_no ? `<span class="amt-ticket-no">${esc(it.invoice_no)}</span>` : ''}
      <b>¥${fmtAmt(it.amount)}</b>
    </div>`).join('');
    const hasBasisLabel = cItems.some(it => it.basis_label);
    const detailTitle = hasBasisLabel ? '核对依据明细' : '票据明细';
    parts.push(`<details class="amt-tickets">
      <summary>${detailTitle}（共 ${cItems.length} ${hasBasisLabel ? '项' : '张'}，合计 ¥${fmtAmt((otherAmt ?? 0).toFixed(2))}）${comp.missing_amount_invoice_count > 0 ? ` · 另有 ${comp.missing_amount_invoice_count} 份未识别金额` : ''}<span class="amt-tickets-hint">点击展开全部</span></summary>
      <div class="amt-tickets-list">${listHtml}</div>
    </details>`);
  } else if (level !== 'pass' && (comp.missing_amount_invoice_count > 0 || otherAmt === null)) {
    parts.push(`<div class="amt-sub-note">${otherAmt !== null ? `另有 ${comp.missing_amount_invoice_count} 份票据未识别到价税合计，差额需补识后再核对` : '未识别到票据金额，无法自动比对'}</div>`);
  }
  breakdownHtml = parts.join('');

  const reviewHtml = renderInlineReviewActions(r);
  const reviewedTag = r.review_decision ? `<span class="review-done-inline" style="font-size:12px">已处理：${esc(r.review_decision)}</span>` : '';

  return `<div class="amt-card ${level}" id="amount-card-${esc(r.id)}">
    <div class="amt-card-head">
      <div class="amt-card-title">金额核对</div>
      <div class="amt-head-right">${reviewedTag}<span class="amt-badge ${badgeCls}">${badgeText}</span>${reviewHtml.toggleBtn}</div>
    </div>
    <div class="amt-compare-grid">
      <div class="amt-kv"><span>${formLabel}</span><b>¥${formAmt !== null ? fmtAmt(formAmt.toFixed(2)) : esc(d.approval.amount || '-')}</b></div>
      <div class="amt-kv"><span>${otherLabel}</span><b>${otherAmt !== null ? '¥' + fmtAmt(otherAmt.toFixed(2)) : '未识别'}</b></div>
      <div class="amt-kv diff"><span>差额</span><b class="${level === 'fail' ? 'red' : ''}">${diffAbs !== null ? '¥' + fmtAmt(diffAbs.toFixed(2)) : '待定'}</b></div>
    </div>
    ${sheetWarnHtml}
    ${breakdownHtml}
    ${reviewHtml.box}
  </div>`;
}

function renderInlineReviewActions(r) {
  const isOpen = state.openReviewIds.has(r.id);
  const box = r.status === 'PASS' || r.status === 'NOT_APPLICABLE' ? { toggleBtn: '', box: '' } : {
    toggleBtn: `<button class="link-btn" onclick="toggleReviewEditor('${r.id}')">${r.review_decision ? '修改复核备注' : '复核 / 备注'}</button>`,
    box: `<div class="review-box" id="rvbox_${r.id}" style="${isOpen ? '' : 'display:none'}">
      <textarea class="input" rows="2" placeholder="备注（可选）" id="note_${r.id}">${esc(r.review_note || '')}</textarea>
      <div class="rb-actions">
        <button class="btn btn-sm btn-warn-outline" onclick="submitReview('${r.id}','确认异常')">确认异常</button>
        <button class="btn btn-sm btn-outline" onclick="submitReview('${r.id}','误报/不适用')">误报/不适用</button>
        <button class="btn btn-sm btn-outline" onclick="submitReview('${r.id}','信息不足')">信息不足</button>
        <button class="btn btn-sm btn-outline" onclick="submitReview('${r.id}','补充说明')">保存补充说明</button>
      </div>
    </div>`,
  };
  return box;
}

function renderTechTab(d) {
  return `<div class="tech-wrap">${renderFilesTab(d)}${renderFieldsTab(d)}</div>`;
}

function renderFindings(d) {
  const active = d.results.filter(r => ['MISMATCH', 'MISSING', 'REVIEW', 'ERROR'].includes(r.status));
  const others = d.results.filter(r => !['MISMATCH', 'MISSING', 'REVIEW', 'ERROR'].includes(r.status));
  const invWarns = d.results.filter(r => r.rule_id === 'DUPLICATE_VOUCHER' && r.status === 'REVIEW' && (r.message || '').includes('发票号码'));
  const invWarnHtml = invWarns.length ? `<div style="border:1px solid #f6c56b;background:#fff8e8;color:#9a5b00;border-radius:8px;padding:10px 12px;margin-bottom:10px;font-size:13px;line-height:1.6">
    <b>⚠ 发票号码重复警告（仅警告提示，不阻断流程）</b>
    <div style="margin-top:4px">${invWarns.map(r => `<div>· ${esc((r.message || '').replace(/^【警告】/, ''))}</div>`).join('')}</div>
  </div>` : '';
  return `
    <div id="aiPanel">${renderAiPanelHTML(d)}</div>
    ${invWarnHtml}
    ${active.length ? active.map(renderRuleCard).join('') : '<div class="clean-text">没有待处理的问题</div>'}
    ${others.length ? `<details class="passed-details">
      <summary>已通过 / 不适用（${others.length}）</summary>
      <div class="passed-list">${others.map(r => `<div class="passed-row" title="${esc(r.message)}">
        <b>${esc(RULE_NAMES[r.rule_id] || r.rule_id)}</b><span class="pr-st">${r.status === 'PASS' ? '通过' : '不适用'}</span>
      </div>`).join('')}</div>
    </details>` : ''}`;
}

function renderRuleCard(r) {
  const AMOUNT_KEYS = ['form_amount', 'payment_amount', 'receipt_sum', 'diff', 'quote_amount', 'budget_amount'];
  const compEntries = Object.entries(r.comparison || {}).filter(([k, v]) => AMOUNT_KEYS.includes(k) && v !== '' && v !== null && typeof v !== 'object');
  const compHtml = compEntries.length ? `<div class="fc-comp">${compEntries.map(([k, v]) => `<span class="comp-chip">${esc(COMP_LABELS[k] || k)}：<b>${esc(Array.isArray(v) ? v.join('、') : v)}</b></span>`).join('')}</div>` : '';
  const evHtml = r.evidence && r.evidence.length ? `<div class="ev-inline">${r.evidence.slice(0, 3).map(ev => {
    const idx = state.evidencePool.push(ev) - 1;
    const shortName = String(ev.source_locator || '').split(' · ')[0];
    return `<span class="ev-inline-item" title="${esc(ev.source_locator)}">${esc(shortName)}</span><button class="link-btn" onclick="openEvidence(${idx})">查看证据</button>`;
  }).join('')}</div>` : '';
  const stMap = { MISMATCH: ['差异', 'st-danger'], MISSING: ['缺失', 'st-danger'], REVIEW: ['待确认', 'st-warn'], ERROR: ['异常', 'st-danger'] };
  const [stText, stCls] = stMap[r.status] || [RULE_STATUS_LABEL[r.status] || r.status, 'st-muted'];
  const isOpen = state.openReviewIds.has(r.id);
  const reviewBox = r.status !== 'PASS' && r.status !== 'NOT_APPLICABLE' ? `
    <div class="rc-review-line">
      ${r.review_decision ? `<span class="review-done-inline">已处理：${esc(r.review_decision)}</span>` : ''}
      <button class="link-btn" onclick="toggleReviewEditor('${r.id}')">${r.review_decision ? '修改' : '复核 / 备注'}</button>
    </div>
    <div class="review-box" id="rvbox_${r.id}" style="${isOpen ? '' : 'display:none'}">
      <textarea class="input" rows="2" placeholder="备注（可选）" id="note_${r.id}">${esc(r.review_note || '')}</textarea>
      <div class="rb-actions">
        <button class="btn btn-sm btn-warn-outline" onclick="submitReview('${r.id}','确认异常')">确认异常</button>
        <button class="btn btn-sm btn-outline" onclick="submitReview('${r.id}','误报/不适用')">误报/不适用</button>
        <button class="btn btn-sm btn-outline" onclick="submitReview('${r.id}','信息不足')">信息不足</button>
        <button class="btn btn-sm btn-outline" onclick="submitReview('${r.id}','补充说明')">保存补充说明</button>
      </div>
    </div>` : '';
  return `<div class="finding-card st-${r.status}">
    <div class="rc-head">
      <span class="rc-title">${esc(RULE_NAMES[r.rule_id] || r.rule_id)}</span>
      <span class="rc-st ${stCls}">${esc(stText)}</span>
    </div>
    <div class="fc-msg">${esc(r.message)}</div>
    ${compHtml}${evHtml}${reviewBox}
  </div>`;
}

function toggleReviewEditor(rid) {
  const el = document.getElementById('rvbox_' + rid);
  if (!el) return;
  const show = el.style.display === 'none';
  el.style.display = show ? 'flex' : 'none';
  if (show) state.openReviewIds.add(rid); else state.openReviewIds.delete(rid);
  if (show) { const inp = document.getElementById('note_' + rid); if (inp) inp.focus(); }
}

function renderAiInlineBlock() {
  if (state.aiReview) return renderAiResultCard(state.aiReview, true);
  if (state.aiPending || state.aiLoading) return `<div class="ai-inline-wrap"><div class="ai-inline-pending">AI 正在自动复核本单，完成后自动显示结果…</div></div>`;
  if (state.aiError) return `<div class="ai-inline-wrap"><div class="ai-auto-err">AI 暂未返回结果，将在下次刷新时自动重试。</div></div>`;
  return '';
}

function renderAiResultCard(rec, onDetailTab) {
  const r = rec.result || {};
  const sugs = (r.suggestions || []).slice(0, 3);
  return `<div class="ai-inline-wrap${onDetailTab ? '' : ' review-tab'}">
    <div class="ai-inline-top"><b>AI 复核意见</b></div>
    ${r.summary ? `<div class="ai-sum-line">${esc(r.summary)}</div>` : ''}
    ${sugs.map((s, i) => {
      const shortReason = s.reason && s.reason.length <= 24 ? `：${esc(s.reason)}` : '';
      return `<div class="ai-point-line" ${s.reason && s.reason.length > 24 ? `title="${esc(s.reason)}"` : ''}>
        <span class="ai-point-text">• <b>${esc(s.title || '')}</b>${shortReason}</span>
        ${s.question_for_applicant ? `<button class="link-btn" onclick="copyAiText(${i})">复制追问</button>` : ''}
      </div>`;
    }).join('')}
  </div>`;
}

function refreshAiSlotsOnly() {
  if (!state.detail) return;
  const slot = document.getElementById('aiInlineSlot');
  if (slot) slot.innerHTML = renderAiInlineBlock();
  const box = document.getElementById('aiPanel');
  if (box) box.innerHTML = renderAiPanelHTML(state.detail);
}

function renderAiPanelHTML(d) {
  return renderAiInlineBlock();
}

function refreshAiPanelOnly() {
  refreshAiSlotsOnly();
}

function clearAiError() {
  state.aiError = '';
  refreshAiPanelOnly();
}

function closeAiPreview() {
  state.aiReview = state.savedAiReview || null;
  refreshAiPanelOnly();
}

async function openAiActionModal() {
  if (!state.detail) return toast('请先选择一条审批');
  try { state.aiStatus = await api('/api/ai-assist/status'); } catch (e) { state.aiStatus = null; }
  if (state.aiStatus && state.aiStatus.enabled) {
    switchDetailTab('detail');
    const slot = document.getElementById('aiInlineSlot');
    if (slot) slot.scrollIntoView({ behavior: 'smooth', block: 'center' });
    if (!state.aiReview) await requestAiReview(false);
    return;
  }
  state.modalGuideOpen = false;
  renderAiIntroModal();
  document.getElementById('evidenceModal').style.display = 'flex';
}

function renderAiIntroModal() {
  document.querySelector('#evidenceModal .modal-head h3').textContent = 'AI 辅助复核';
  const guideHtml = state.modalGuideOpen ? `<div class="ai-intro-steps">
    <div>1. 本机安装并启动 Ollama，拉取模型：<code>ollama pull qwen2.5:7b</code>，然后运行 <code>ollama serve</code></div>
    <div>2. 打开项目 <code>config/app.yaml</code>，把 <code>ai_assist.enabled</code> 改为 <code>true</code></div>
    <div>3. 重启本地服务后，再点本单的「AI 辅助复核」</div>
  </div>` : '';
  document.getElementById('evidenceModalBody').innerHTML = `
    <div class="ai-intro-body">
      <p class="ai-intro-p">AI 还没开启。开启后可帮你判断附件单据类型、解释规则口径并起草给申请人的追问；金额比对和规则结论仍由本地代码决定。</p>
      ${state.aiStatus === null ? '<div class="ai-intro-note">当前预览服务未加载新版模型接口，重启预览后可连接真实模型。</div>' : ''}
      <div class="ai-intro-btns">
        <button class="btn btn-primary btn-sm" onclick="previewAiDemoFromModal()">预览建议效果（示例）</button>
        <button class="btn btn-outline btn-sm" onclick="toggleModalAiGuide()">${state.modalGuideOpen ? '收起开启方法' : '查看开启方法'}</button>
      </div>
      ${guideHtml}
    </div>`;
}

function toggleModalAiGuide() {
  state.modalGuideOpen = !state.modalGuideOpen;
  renderAiIntroModal();
}

async function previewAiDemoFromModal() {
  document.getElementById('evidenceModal').style.display = 'none';
  await requestAiReview(true);
}

function toggleAiGuide() {
  state.modalGuideOpen = !state.modalGuideOpen;
}

async function requestAiReview(demo) {
  if (!state.detail) return;
  if (demo) {
    state.aiReview = buildLocalDemoReview(state.detail);
    state.aiError = '';
    switchDetailTab('detail');
    const slot = document.getElementById('aiInlineSlot');
    if (slot) slot.scrollIntoView({ behavior: 'smooth', block: 'center' });
    return;
  }
  if (state.aiStatus && state.aiStatus.enabled === false) {
    openAiActionModal();
    return;
  }
  const reqApprovalId = state.detail.approval.id;
  state.aiLoading = true;
  state.aiError = '';
  switchDetailTab('detail');
  try {
    const res = await postJson('/api/approvals/' + encodeURIComponent(reqApprovalId) + '/ai-review', { demo: false });
    if (state.selectedApprovalId !== reqApprovalId) return;
    state.aiReview = res.saved;
    state.savedAiReview = res.saved;
    if (res.ai_config) state.aiStatus = res.ai_config;
    toast('已生成 AI 建议');
  } catch (e) {
    if (state.selectedApprovalId !== reqApprovalId) return;
    let msg = e.message || 'AI 请求失败';
    if (/404|接口不存在/.test(msg)) msg = '当前预览服务尚未加载模型接口，请重启预览后再试。';
    state.aiError = msg;
  } finally {
    state.aiLoading = false;
    refreshAiPanelOnly();
  }
}

function buildLocalDemoReview(d) {
  const a = d.approval;
  const allText = (d.documents || []).map(x => x.full_text || '').join('\n');
  const hasPayDoc = allText.includes('付款申请单');
  const payDateM = allText.match(/付款日期\s+([0-9\/-]+)/);
  const docs = (d.attachments || []).map(att => {
    const name = att.source_name || '';
    if (name.includes('付款申请单')) {
      const facts = [];
      const pm = allText.match(/付款金额\s+([0-9,.]+元)/);
      if (pm) facts.push(`附件文本层写明「付款金额 ${pm[1]}」`);
      if (allText.includes('先票后款')) facts.push('发票栏约定为「先票后款」，本单附件中未附发票本身');
      if (payDateM) facts.push(`约定付款日期为 ${payDateM[1]}，备注为运费报销`);
      return { file: name, doc_kind: '上游付款申请单（非发票、非报价单）', key_facts: facts };
    }
    if (isArchiveMaterial(name)) {
      return { file: name, doc_kind: '采集留档材料（官方导出表单 / 窗口截图）', key_facts: ['用于留存审批单原貌与审批编号核对，不属于申请人另行上传的报销票据'] };
    }
    return { file: name, doc_kind: '业务附件', key_facts: [] };
  });
  const suggestions = [];
  if (hasPayDoc) {
    suggestions.push({
      title: '确认「付款申请单」能否替代采购报价/清单凭证',
      reason: `审批类型为「${a.approval_type}」，申请人上传的凭证是上游付款申请单 PDF，规则按「报价 / 清单」关键词匹配因此给出缺失提示。`,
      question_for_applicant: '本次采购付款是否允许凭上游已审批的付款申请单作为付款依据？若制度仍要求比价材料，请补充报价单或采购明细清单。',
    });
    if (allText.includes('先票后款')) {
      suggestions.push({
        title: '确认「先票后款」下的发票补交时点与约定账期',
        reason: `附件约定发票方式为「先票后款」${payDateM ? '、付款日期 ' + payDateM[1] : ''}，目前附件里还没有发票文件。`,
        question_for_applicant: `按先票后款约定，请问发票预计何时开具并补充上传？付款是否按${payDateM ? ' ' + payDateM[1] + ' ' : '约定账期'}执行？`,
      });
    }
  }
  if (!suggestions.length) {
    suggestions.push({
      title: '核实无票据报销的业务依据与审批口径',
      reason: '当前规则提示必要凭证缺失或票据金额未识别，模板预览将此类问题归为需要业务背景确认的凭证口径事项。',
      question_for_applicant: '本次报销是否确实无发票？若属于无票报销特批情形，请补充说明依据及对应审批人意见。',
    });
  }
  return {
    approval_id: a.id,
    generated_at: new Date().toISOString(),
    model: '界面样式预览（本地模板生成）',
    is_demo: true,
    result: {
      summary: `示例结论：${hasPayDoc ? '金额一致性已由本地规则精确核对通过；剩余关注点主要是「付款申请单替代报价单」的业务口径与先票后款补票时点，而非金额算错。' : '建议重点核实凭证是否缺失及其业务原因；以下建议仅展示卡片样式。'}`,
      doc_understanding: docs,
      rule_interpretations: [
        { rule_id: 'ATTACHMENT_REQUIRED', interpretation: '规则按配置关键词机械匹配附件名与正文；业务实际使用的单据名称可能叫「付款申请单」而不叫「报价单」，需要判断是制度要求未满足还是关键词口径过窄。' },
        { rule_id: 'AMOUNT_MATCH', interpretation: '金额比对由本地 Decimal 代码计算，AI 不参与也不推翻差额结论。' },
      ],
      suggestions,
    },
  };
}

async function copyAiText(idx) {
  const s = ((state.aiReview || {}).result || {}).suggestions || [];
  const text = s[idx] && s[idx].question_for_applicant;
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    toast('追问话术已复制到剪贴板');
  } catch (e) {
    toast('浏览器限制了自动复制，请手动选中追问文字复制');
  }
}

function fillAiNote(idx) {
  const d = state.detail;
  const s = (((state.aiReview || {}).result || {}).suggestions || [])[idx];
  if (!d || !s) return;
  const target = d.results.find(r => ['MISMATCH', 'MISSING', 'REVIEW', 'ERROR'].includes(r.status) && r.review_decision !== '误报/不适用');
  if (!target) { toast('当前没有待确认的规则提示可挂接备注；可先复制追问话术线下确认。', 4200); return; }
  state.openReviewIds.add(target.id);
  if (state.detailTab !== 'detail') switchDetailTab('detail');
  const box = document.getElementById('rvbox_' + target.id);
  const input = document.getElementById('note_' + target.id);
  if (box) box.style.display = 'flex';
  if (input) {
    input.value = `[AI建议·待核实] ${s.title}：${s.reason}${s.question_for_applicant ? '（拟追问：' + s.question_for_applicant + '）' : ''}`;
    input.scrollIntoView({ behavior: 'smooth', block: 'center' });
    input.focus();
  }
  toast('已填入备注草稿，确认后手动提交');
}

async function submitReview(resultId, decision) {
  const noteEl = document.getElementById('note_' + resultId);
  const note = noteEl ? noteEl.value : '';
  const reviewer = document.getElementById('reviewerName').value || '复核人';
  try {
    await postJson('/api/results/' + resultId + '/review', { decision, note, reviewer });
    toast(`已记录复核结论：${decision}（原始 OCR 与提取字段保持不变）`);
    await loadDetail(state.selectedApprovalId, true);
    await loadApprovals();
    const ov = await api('/api/overview?run_id=' + encodeURIComponent(state.runId));
    renderRunnerAndKpis(ov);
  } catch (e) { toast(e.message); }
}

function renderFormTab(d) {
  const a = d.approval;
  const rows = [
    ['审批编号', a.external_approval_id], ['审批类型', a.approval_type], ['申请人', a.applicant], ['部门', a.department],
    ['表单金额', a.amount], ['币种', a.currency], ['业务审批状态', a.status], ['创建时间', a.created_at], ['更新时间', a.updated_at],
    ...Object.entries(a.form_extra || {}).map(([k, v]) => [k, v]),
  ];
  return `<div class="section-title">表单字段（原始页面可见内容）</div>
    <table class="table"><thead><tr><th style="width:180px">字段</th><th>原始值</th></tr></thead><tbody>${rows.map(([k, v]) => `<tr><td><b>${esc(k)}</b></td><td>${esc(v)}</td></tr>`).join('')}</tbody></table>
    <div class="section-title">审批流程（仅采集界面实际可见节点）</div>
    <div class="flow-timeline">${d.flow.map(f => `<div class="flow-node"><div class="flow-line"></div><div class="flow-dot"></div><div class="flow-content"><b>${esc(f.node_name)}</b> · ${esc(f.approver)} · ${esc(f.action)} <span class="badge badge-gray">${esc(f.status)}</span><div class="flow-sub">${esc(f.acted_at || '未处理')} ${f.comment ? ' · 意见：' + esc(f.comment) : ''}</div></div></div>`).join('')}</div>`;
}

function renderFilesTab(d) {
  const attRows = d.attachments.map(a => `<tr>
    <td>${esc(a.source_name)}</td><td>${fmtSize(a.size)}</td><td>${esc(a.detected_type)}</td>
    <td><span class="badge ${a.download_status === 'VERIFIED' ? 'badge-ok' : 'badge-danger'}">${esc(a.download_status)}</span></td>
    <td>${a.download_count}</td><td class="mono">${esc((a.sha256 || '').slice(0, 20))}…</td>
    <td>${a.storage_path ? `<button class="btn btn-sm btn-outline" onclick="previewFile('${esc(a.storage_path)}')">打开原文件</button>` : '-'}</td></tr>`).join('');
  const treeHtml = d.file_tree.map(n => `<div class="tree-row">
      <span class="tree-icon">${n.format === 'zip' ? '🗜' : n.format === 'png' || n.format === 'jpg' ? '🖼' : '📄'}</span>
      <div style="flex:1;padding-left:${Math.min(n.depth, 8) * 16}px">
        <div>${esc(n.relative_path)}</div>
        <div class="muted small">${n.message || ''}</div>
      </div>
      <div style="display:flex;gap:5px;align-items:center;flex-shrink:0">
        <span class="type-tag">${esc(n.format)}</span>
        <span class="badge ${n.extract_status === 'OK' ? 'badge-ok' : (n.extract_status === 'UNSUPPORTED' || n.extract_status === 'PARTIAL' ? 'badge-warn' : 'badge-danger')}">${esc(n.extract_status)}</span>
        ${n.format === 'zip' ? '' : `<button class="btn btn-sm btn-outline" onclick="previewFile('${esc(n.storage_path)}')">查看</button>`}
      </div>
    </div>`).join('');
  return `<div class="section-title">原始附件（SHA-256 归档校验）</div>
    <table class="table"><thead><tr><th>原附件名</th><th>大小</th><th>真实格式</th><th>下载状态</th><th>下载次数</th><th>SHA-256</th><th>原件</th></tr></thead><tbody>${attRows || '<tr><td colspan="7" class="muted">无附件</td></tr>'}</tbody></table>
    <div class="section-title">Document IR 文件树（容器递归 + Office 内嵌图片展开，共 ${d.file_tree.length} 个节点）</div>
    ${treeHtml || '<div class="muted">暂无解析节点</div>'}`;
}

function renderFieldsTab(d) {
  const frows = d.extracted_fields.map(f => `<tr>
    <td><span class="badge badge-info">${esc(f.field_name)}</span></td><td>${esc(f.raw_value)}</td><td><b>${esc(f.normalized_value)}</b></td>
    <td>${(f.confidence * 100).toFixed(1)}%</td><td class="small muted">${esc(f.file_label)} · ${esc(f.source_locator)}</td></tr>`).join('');
  const docBlocks = d.documents.map(doc => {
    const n = d.file_tree.find(x => x.id === doc.file_node_id);
    return `<details style="margin-bottom:10px;border:1px solid var(--border);border-radius:8px;padding:9px 12px">
      <summary style="cursor:pointer;font-weight:600">${esc(n ? n.relative_path : doc.id)} <span class="muted small">（${esc(doc.parser_id)} · ${doc.ocr_used ? '含 OCR' : '文本层/文档解析'} · ${doc.page_count} 页）</span></summary>
      <pre class="mono" style="white-space:pre-wrap;background:#f8fafc;padding:10px;border-radius:6px;margin-top:8px">${esc(doc.full_text || '（无文本输出）')}</pre>
      ${doc.ir_path ? `<button class="btn btn-sm btn-outline" onclick="previewFile('${esc(doc.ir_path)}')">查看完整 Document IR JSON</button>` : ''}
    </details>`;
  }).join('');
  return `<div class="section-title">提取字段候选（保留原始值与规范化值，不覆盖原始证据）</div>
    <table class="table"><thead><tr><th>字段名</th><th>原始值</th><th>规范化值</th><th>置信度</th><th>证据来源</th></tr></thead><tbody>${frows || '<tr><td colspan="5" class="muted">未提取到结构化字段候选</td></tr>'}</tbody></table>
    <div class="section-title">解析文本原文（Document IR 摘要）</div>${docBlocks}`;
}

function previewFile(path) {
  if (!path) return;
  window.open('/api/file?path=' + encodeURIComponent(path), '_blank');
}

async function loadExcelTablePreview(path) {
  const slot = document.getElementById('excelTablePreviewSlot');
  if (!slot) return;
  try {
    const d = await api('/api/file/excel-html?path=' + encodeURIComponent(path));
    const sheets = d.sheets || [];
    if (!sheets.length) {
      slot.innerHTML = '<div class="muted small">该工作簿内暂无数据。</div>';
      return;
    }
    slot.innerHTML = sheets.map((sh, idx) => `
      <div class="excel-sheet-block" style="${idx > 0 ? 'margin-top:18px' : ''}">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
          <b style="font-size:13px;color:#1d2738">工作表：${esc(sh.title)}</b>
          <span class="muted small">（共 ${sh.row_count} 行 × ${sh.col_count} 列${sh.truncated ? '，仅预览前部分' : ''}）</span>
        </div>
        <div style="max-height:460px;overflow:auto;border:1px solid #d5dce8;border-radius:8px">
          <table style="border-collapse:collapse;font-size:12.5px;min-width:100%;background:#fff">
            <thead><tr style="background:#f1f5f9;position:sticky;top:0;z-index:2">
              ${(sh.headers || []).map(h => `<th style="border:1px solid #d5dce8;padding:6px 10px;font-weight:500;color:#64748b;text-align:center;min-width:60px">${esc(h)}</th>`).join('')}
            </tr></thead>
            <tbody>
              ${(sh.rows || []).map((row, ri) => `<tr>${row.map((cell, ci) => cell.covered ? '' : `<td colspan="${cell.colspan || 1}" rowspan="${cell.rowspan || 1}" style="border:1px solid #e4e8f0;padding:6px 10px;color:#1e293b;${ri === 0 || (cell.rowspan || 1) > 1 || (cell.colspan || 1) > 2 ? 'font-weight:600;background:#fafbfc;' : ''}vertical-align:middle">${esc(cell.v)}</td>`).join('')}</tr>`).join('')}
            </tbody>
          </table>
        </div>
      </div>`).join('');
  } catch (e) {
    slot.innerHTML = '<div style="color:var(--danger)" class="small">表格预览加载失败：' + esc(e.message) + '</div>';
  }
}

async function openLocalFile(path) {
  if (!path) return;
  try {
    await api('/api/file/open-local?path=' + encodeURIComponent(path));
  } catch (e) {
    toast('本机打开失败：' + e.message, 4500);
  }
}

function previewAttachment(idx) {
  const ev = state.attPool[idx];
  if (ev) renderEvidenceIntoModal(ev);
}

function openEvidence(idx) {
  const ev = state.evidencePool[idx];
  if (ev) renderEvidenceIntoModal(ev);
}

function renderEvidenceIntoModal(ev) {
  const box = document.getElementById('evidenceModalBody');
  const fp = ev.file_path || '';
  const dispTitle = (ev.source_locator || fp).split('!/').pop().split(/[\\/]/).pop();
  document.querySelector('#evidenceModal .modal-head h3').textContent = dispTitle || '文件预览';
  const isImg = /\.(png|jpe?g|gif|webp|bmp)$/i.test(fp);
  const isPdf = /\.pdf$/i.test(fp);
  const isOffice = /\.(xlsx?|docx?|pptx?|csv)$/i.test(fp);
  let viewer = '';
  if (isImg) {
    let bbox = [];
    try { bbox = JSON.parse(ev.bbox_json || '[]'); } catch (e) {}
    const overlay = (bbox && bbox.length === 4 && ev.image_width && ev.image_height)
      ? `<div class="bbox-overlay" style="left:${bbox[0] / ev.image_width * 100}%;top:${bbox[1] / ev.image_height * 100}%;width:${(bbox[2] - bbox[0]) / ev.image_width * 100}%;height:${(bbox[3] - bbox[1]) / ev.image_height * 100}%"></div>` : '';
    viewer = `<div class="img-stage"><img src="/api/file?path=${encodeURIComponent(fp)}" alt="证据图像"/>${overlay}</div>`;
  } else if (isPdf) {
    viewer = `<iframe class="pdf-frame" src="/api/file?path=${encodeURIComponent(fp)}"></iframe>`;
  } else if (isOffice) {
    const txt = (ev.doc_text || '').trim();
    viewer = txt
      ? `<div class="small muted" style="margin-top:10px">以下为系统已从该文件提取的正文/表格内容（如需查看原排版，可点下方「用本机默认程序打开」）：</div>
         <pre style="max-height:420px;overflow:auto;background:#f8fafc;border:1px solid var(--border);border-radius:8px;padding:14px;white-space:pre-wrap;word-break:break-word;font-family:inherit;font-size:13px;color:#1e293b">${esc(txt)}</pre>`
      : `<div style="padding:26px;background:#f8fafc;border:1px dashed #cbd5e1;border-radius:10px;text-align:center;margin:10px 0">
          <div style="font-size:15px;font-weight:600;margin-bottom:8px">Office / 表格文件已下载到本地</div>
      <div class="muted small">点击下方「用本机程序打开」可直接调用本机 Excel / WPS / Word 查看原件。</div>
    </div>`;
    const excelBox = `<div id="excelTablePreviewSlot" style="margin:10px 0"><div class="muted small">正在读取 Excel 表格结构…</div></div>`;
    box.innerHTML = `
      <div class="ev-modal-file" style="font-size:13px;color:#334155">${esc(ev.source_locator || fp)}</div>
      ${excelBox}
      <div class="ev-modal-foot" style="display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap">
        <button class="btn btn-primary btn-sm open-local-btn" data-path="${esc(fp)}">用本机默认程序打开</button>
        <button class="btn btn-outline btn-sm open-new-tab-btn" data-path="${esc(fp)}">浏览器新窗口打开</button>
        <a class="btn btn-outline btn-sm" href="/api/file?path=${encodeURIComponent(fp)}&download=1">下载文件</a>
      </div>`;
    box.querySelectorAll('.open-local-btn').forEach(b => { b.onclick = () => openLocalFile(b.dataset.path); });
    box.querySelectorAll('.open-new-tab-btn').forEach(b => { b.onclick = () => previewFile(b.dataset.path); });
    document.getElementById('evidenceModal').style.display = 'flex';
    loadExcelTablePreview(fp);
    return;
  } else {
    viewer = `<div style="padding:26px;background:#f8fafc;border:1px dashed #cbd5e1;border-radius:10px;text-align:center;margin:10px 0">
      <div style="font-size:15px;font-weight:600;margin-bottom:8px">文件已下载到本地</div>
      <div class="muted small">点击下方按钮可用本机默认程序打开，或下载到指定位置。</div>
    </div>`;
  }
  box.innerHTML = `
    <div class="ev-modal-file" style="font-size:13px;color:#334155">${esc(ev.source_locator || fp)}</div>
    ${viewer}
    <div class="ev-modal-foot" style="display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap">
      ${fp ? `<button class="btn btn-primary btn-sm open-local-btn" data-path="${esc(fp)}">用本机默认程序打开</button>
      <button class="btn btn-outline btn-sm open-new-tab-btn" data-path="${esc(fp)}">浏览器新窗口打开</button>
      <a class="btn btn-outline btn-sm" href="/api/file?path=${encodeURIComponent(fp)}&download=1">下载文件</a>` : ''}
    </div>`;
  box.querySelectorAll('.open-local-btn').forEach(b => { b.onclick = () => openLocalFile(b.dataset.path); });
  box.querySelectorAll('.open-new-tab-btn').forEach(b => { b.onclick = () => previewFile(b.dataset.path); });
  document.getElementById('evidenceModal').style.display = 'flex';
}

// ---------------- 模拟企业微信 ----------------
async function loadSimList() {
  const q = encodeURIComponent(document.getElementById('simSearch').value || state.simSearch);
  const data = await api(`/api/sim/list?page=${state.simPage}&size=${state.simSize}&q=${q}`);
  state.simPage = data.page;
  state.simPages = data.pages;
  document.getElementById('simPageInfo').textContent = `共 ${data.total} 条 · 第 ${data.page} / ${data.pages} 页`;
  document.getElementById('btnSimPrev').disabled = data.page <= 1;
  document.getElementById('btnSimNext').disabled = data.page >= data.pages;
  document.getElementById('simTableBody').innerHTML = data.items.map(x => `
    <tr><td><b>${esc(x.approval_id)}</b></td><td>${esc(x.approval_type)}</td><td>${esc(x.applicant)}</td><td>${esc(x.department)}</td>
    <td>¥${esc(x.amount)}</td><td><span class="badge ${x.status === '已通过' ? 'badge-ok' : 'badge-warn'}">${esc(x.status)}</span></td>
    <td>${x.attachment_count} 个</td><td><button class="btn btn-sm btn-link" onclick="openSimDetail('${x.approval_id}')">查看详情</button></td></tr>`).join('');
}
function simPageMove(delta) { state.simPage += delta; loadSimList(); }
function simRefresh() { loadSimList(); }

function renderSimBanner(r) {
  const banner = document.getElementById('simAutomationBanner');
  if (!banner) return;
  if (r && r.running) {
    banner.style.display = 'block';
    banner.textContent = `⚡ 自动化适配器正在串行操作模拟审批列表：${r.action || ''}${r.current_approval_id ? ' · 当前目标 ' + r.current_approval_id : ''}（请避免同时手动点击同一窗口）`;
  } else {
    banner.style.display = 'none';
  }
}

async function openSimDetail(externalId) {
  const item = await api('/api/sim/detail/' + encodeURIComponent(externalId));
  document.getElementById('simModalTitle').textContent = `${item.approval_id} · ${item.approval_type}`;
  const fieldRows = [['审批编号', item.approval_id], ['申请人', item.applicant], ['部门', item.department], ['金额/预算', item.amount], ['审批状态', item.status], ...Object.entries(item.fields || {})];
  document.getElementById('simModalBody').innerHTML = `
    <div class="section-title">审批表单</div>
    <table class="table"><tbody>${fieldRows.map(([k, v]) => `<tr><td style="width:160px"><b>${esc(k)}</b></td><td>${esc(v)}</td></tr>`).join('')}</tbody></table>
    <div class="section-title">审批流程</div>
    <div class="flow-timeline">${(item.flow || []).map(f => `<div class="flow-node"><div class="flow-line"></div><div class="flow-dot"></div><div class="flow-content"><b>${esc(f.node_name)}</b> · ${esc(f.approver)} · ${esc(f.action)}<div class="flow-sub">${esc(f.acted_at)} ${f.comment ? '· ' + esc(f.comment) : ''}</div></div></div>`).join('')}</div>
    <div class="section-title">附件清单（可直接下载合成样本查看）</div>
    ${item.attachments && item.attachments.length ? `<table class="table"><thead><tr><th>文件名</th><th>大小</th><th>下载</th></tr></thead><tbody>${item.attachments.map(a => `<tr><td>${esc(a.name)}</td><td>${fmtSize(a.size)}</td><td><a class="btn btn-sm btn-wecom" href="/api/sim/download?att_id=${encodeURIComponent(a.attachment_id)}">下载样本</a></td></tr>`).join('')}</tbody></table>` : '<div class="muted">该审批无附件</div>'}`;
  document.getElementById('simDetailModal').style.display = 'flex';
}

// ---------------- 本地导入 ----------------
function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

async function submitLocalImport(ev) {
  ev.preventDefault();
  const files = Array.from(document.getElementById('impFiles').files || []);
  const folder = document.getElementById('impFolder').value.trim();
  if (!files.length && !folder) return toast('请至少选择一个文件，或填写本地文件夹路径');
  const btn = document.getElementById('btnImportSubmit');
  btn.disabled = true;
  btn.textContent = '正在读取本机文件…';
  try {
    const payloadFiles = [];
    for (const f of files) {
      if (f.size > 80 * 1024 * 1024) throw new Error(`文件 ${f.name} 超过网页上传 80MB 上限，请改用「本地文件夹路径」方式`);
      payloadFiles.push({ name: f.name, content_base64: await fileToBase64(f) });
    }
    btn.textContent = '正在启动解析核验…';
    const res = await postJson('/api/import/local', {
      approval_type: document.getElementById('impType').value,
      external_approval_id: document.getElementById('impExtId').value,
      applicant: document.getElementById('impApplicant').value,
      department: document.getElementById('impDept').value,
      amount: document.getElementById('impAmount').value,
      status: document.getElementById('impStatus').value,
      note: document.getElementById('impNote').value,
      folder_path: folder,
      files: payloadFiles,
      extra_source_paths: state.formShotPath ? [state.formShotPath] : [],
    });
    state.formShotPath = '';
    document.getElementById('formShotPreview').style.display = 'none';
    toast(`已导入 ${res.file_count} 个文件（审批编号 ${res.approval_external_id}），正在解析与核验…`, 4500);
    state.runId = res.run_id;
    state.selectedApprovalId = '';
    switchPage('workbench');
    await loadRunsSelect(res.run_id);
    await refreshAll();
  } catch (e) {
    toast(e.message, 5000);
  } finally {
    btn.disabled = false;
    btn.textContent = '开始解析与核验';
  }
}

// ---------------- 运行记录与说明 ----------------
const RUN_ACTIVE_STATUSES = ['RUNNING', 'CREATED', 'PROCESSING', 'CONNECTING', 'DISCOVERING'];
const fmtRunDur = (sec) => {
  if (sec === null || sec === undefined) return '—';
  const s = Number(sec) || 0;
  return s >= 60 ? `${Math.floor(s / 60)}分${s % 60}秒` : `${s}秒`;
};
const fmtRunTime = (iso) => (iso || '').replace('T', ' ').slice(5, 19);
const fmtClock = (iso) => (iso || '').replace('T', ' ').slice(11, 19) || '--:--:--';

function runStatusBadgeHtml(status) {
  const cls = status === 'COMPLETED' ? 'badge-ok' : (status === 'FAILED' ? 'badge-danger' : (status === 'PARTIAL' ? 'badge-warn' : (RUN_ACTIVE_STATUSES.includes(status) ? 'badge-info' : 'badge-gray')));
  return `<span class="badge ${cls}">${esc(ST_LABEL(status))}</span>`;
}

function scheduleRunsAutoRefresh() {
  clearTimeout(window.__runsTimer);
  window.__runsTimer = null;
  if (state.page !== 'runs') return;
  if ((state.runs || []).some(r => RUN_ACTIVE_STATUSES.includes(r.status))) {
    window.__runsTimer = setTimeout(() => { if (state.page === 'runs') loadRuns().catch(() => {}); }, 3000);
  }
}

async function loadRuns() {
  const data = await api('/api/runs');
  state.runs = data.runs || [];
  if (state.runs.length) {
    if (!state.execRunId || !state.runs.some(r => r.run_id === state.execRunId)) state.execRunId = state.runs[0].run_id;
  } else {
    state.execRunId = '';
  }
  renderRunsTable();
  if (state.execRunId) await showRunExecution(state.execRunId, true);
  else { const box = document.getElementById('runExecCard'); if (box) box.innerHTML = ''; }
  scheduleRunsAutoRefresh();
}

function renderRunsTable() {
  const tbody = document.getElementById('runsTableBody');
  if (!tbody) return;
  tbody.innerHTML = (state.runs || []).map(r => {
    const srcLabel = r.is_fetch ? '手动点击抓取' : (r.source_adapter === 'local_import' ? '本地材料导入' : ((r.source_adapter === 'wecom_win_live' || r.source_adapter === 'wecom_mac_live') ? '真实企业微信' : '模拟批次'));
    const sel = state.execRunId === r.run_id;
    return `<tr style="${sel ? 'background:#eef5ff' : ''}">
      <td class="mono small" title="${esc(r.run_id)}">${esc(r.run_id)}</td>
      <td class="small">${esc(srcLabel)}</td>
      <td>${runStatusBadgeHtml(r.status)}</td>
      <td class="small" title="结束时间：${esc((r.ended_at || '').replace('T', ' ').slice(0, 19) || '-')}">${esc(fmtRunTime(r.started_at))}</td>
      <td class="small">${esc(fmtRunDur(r.duration_sec))}</td>
      <td class="small" style="max-width:360px">${esc(r.note || '-')}</td>
      <td style="white-space:nowrap">
        <button class="btn btn-sm ${sel ? 'btn-primary' : 'btn-outline'}" onclick="showRunExecution('${r.run_id}').catch(e=>toast(e.message))">过程详情</button>
        ${(!r.is_fetch || (r.summary && r.summary.new_collected > 0)) ? `<button class="btn btn-sm btn-outline" onclick="viewRun('${r.run_id}')">工作台</button>` : ''}
        ${r.resumable ? `<button class="btn btn-sm btn-secondary" onclick="resumeRunById('${r.run_id}')">续跑</button>` : ''}
        ${r.has_report ? `<button class="btn btn-sm btn-outline" onclick="window.open('/api/report?run_id=${encodeURIComponent(r.run_id)}')">Excel</button>` : ''}
      </td></tr>`;
  }).join('') || '<tr><td colspan="7" class="muted">暂无运行记录（点击工作台「开始抓取」即会生成第一条执行记录）</td></tr>';
}

async function showRunExecution(runId, silent = false) {
  if (!runId) return;
  state.execRunId = runId;
  const box = document.getElementById('runExecCard');
  if (!box) return;
  const oldTl = document.getElementById('execTimelineBox');
  const prevScroll = silent && oldTl ? oldTl.scrollTop : 0;
  const stepsEl = document.getElementById('execStepsDetails');
  const stepsOpen = !!(stepsEl && stepsEl.open);
  const d = await api('/api/runs/' + encodeURIComponent(runId) + '/execution');
  if (state.execRunId !== runId) return;
  renderRunsTable();
  const r = d.run || {};
  const s = r.summary || {};
  const events = d.events || [];
  const items = d.items || [];
  const steps = d.steps || [];
  const EV_TAG = { FETCH_CLICK: '触发', FETCH_START: '启动', FETCH_PROGRESS: '采集过程', FETCH_DONE: '完成', FETCH_FAIL: '失败', MANUAL_REVIEW: '人工复核' };
  const AM_LABEL = { PASS: ['金额一致', 'badge-ok'], MISMATCH: ['金额不一致', 'badge-danger'], REVIEW: ['待核对', 'badge-warn'], NOT_APPLICABLE: ['金额不适用', 'badge-gray'] };
  const chip = (label, val) => val === undefined || val === null ? '' : `<span style="background:#f1f5f9;border-radius:6px;padding:4px 10px;font-size:12.5px">${esc(label)}：<b>${esc(val)}</b></span>`;
  const timelineHtml = events.length ? events.map(e => {
    const color = e.level === 'ERROR' ? 'color:var(--danger)' : (e.level === 'WARN' ? 'color:#b45309' : '');
    return `<div style="display:flex;gap:8px;align-items:flex-start;padding:3px 0;border-bottom:1px dashed #eef2f6;${color}">
      <span class="mono muted" style="white-space:nowrap;font-size:12px">${esc(fmtClock(e.time))}</span>
      <span style="white-space:nowrap;font-size:11.5px;background:#e2e8f0;border-radius:4px;padding:0 5px;color:#334155">${esc(EV_TAG[e.event_type] || '核验/流水线')}</span>
      <span style="flex:1;line-height:1.45">${esc(e.message)}</span>
    </div>`;
  }).join('') : '<div class="muted small">暂无过程日志</div>';

  const itemsHtml = items.length ? `<table class="table" style="margin-top:6px">
    <thead><tr><th>审批编号</th><th>类型</th><th>申请人</th><th>申请金额</th><th>附件原件</th><th>金额核对</th><th>操作</th></tr></thead>
    <tbody>${items.map(it => {
      const am = AM_LABEL[it.amount_status] || ['未核对', 'badge-gray'];
      return `<tr>
        <td class="mono small">${esc(it.external_approval_id)}</td>
        <td class="small">${esc(it.approval_type || '')}</td>
        <td class="small">${esc(it.applicant || '')}</td>
        <td class="small">¥${esc(it.amount || '0')}</td>
        <td class="small">${it.att_verified}/${it.att_total}</td>
        <td><span class="badge ${am[1]}">${am[0]}</span></td>
        <td><button class="btn btn-sm btn-outline" onclick="openRunItemApproval('${esc(r.run_id)}','${esc(it.id)}')">查看单据</button></td>
      </tr>`;
    }).join('')}</tbody></table>` : `<div class="muted small" style="margin-top:6px">${r.is_fetch ? '本次没有新入库单据（增量查重后无新增，或尚未进入采集阶段）。' : '该批次未关联单据。'}</div>`;

  box.innerHTML = `<div class="card" style="border-color:#c9dcfb">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:10px">
      <div>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <b style="font-size:15.5px">执行过程详情</b>
          ${runStatusBadgeHtml(r.status)}
          <span class="mono small muted">${esc(r.run_id)}</span>
        </div>
        <div class="small muted" style="margin-top:5px">开始：${esc((r.started_at || '').replace('T', ' ').slice(0, 19))}　结束：${esc((r.ended_at || '').replace('T', ' ').slice(0, 19) || (RUN_ACTIVE_STATUSES.includes(r.status) ? '进行中…' : '-'))}　总耗时：${esc(fmtRunDur(r.duration_sec))}</div>
      </div>
      <div style="display:flex;gap:8px">
        ${r.has_report ? `<button class="btn btn-sm btn-outline" onclick="window.open('/api/report?run_id=${encodeURIComponent(r.run_id)}')">下载 Excel 报告</button>` : ''}
        ${(items.length || r.has_report) ? `<button class="btn btn-sm btn-outline" onclick="viewRun('${r.run_id}')">在工作台打开本批</button>` : ''}
      </div>
    </div>
    ${r.error_message ? `<div style="margin-top:10px;padding:8px 12px;border-radius:6px;background:#fef2f2;color:var(--danger);font-size:13px">未完成原因：${esc(r.error_message)}</div>` : ''}
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px">
      ${chip('触发方式', r.trigger === 'scheduled_fetch' ? '定时自动抓取' : (r.trigger === 'scheduled_manual' ? '定时任务「立即执行」' : (r.is_fetch ? '手动点击「开始抓取」' : (r.trigger || '手动'))))}
      ${s.max_cards !== undefined ? chip('单次新采上限', s.max_cards + ' 张') : ''}
      ${s.official_pending_total ? chip('官方待办总数', s.official_pending_total + ' 张') : ''}
      ${s.seen_pending_count !== undefined ? chip('本次检查待办', s.seen_pending_count + ' 张') : ''}
      ${s.new_collected !== undefined ? chip('新采集入库', s.new_collected + ' 张') : ''}
      ${s.skipped_non_pending ? chip('跳过非审批中', s.skipped_non_pending + ' 张') : ''}
      ${s.synced_status_count ? chip('同步完结状态', s.synced_status_count + ' 张') : ''}
      ${s.inactive_marked ? chip('归档完结旧单', s.inactive_marked + ' 张') : ''}
      ${s.review_findings !== undefined ? chip('核验待复核项', s.review_findings) : ''}
      ${s.mismatch_or_missing_findings !== undefined ? chip('异常/缺失项', s.mismatch_or_missing_findings) : ''}
    </div>
    <div style="margin-top:14px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
        <b style="font-size:13.5px">完整执行过程（按时间顺序，共 ${events.length} 条）</b>
        ${RUN_ACTIVE_STATUSES.includes(r.status) ? '<span class="small" style="color:var(--info)">● 正在实时记录，每 3 秒自动刷新</span>' : ''}
      </div>
      <div id="execTimelineBox" style="max-height:330px;overflow:auto;background:#f8fafc;border:1px solid var(--border);border-radius:8px;padding:8px 12px;font-size:12.5px">${timelineHtml}</div>
    </div>
    <div style="margin-top:14px">
      <b style="font-size:13.5px">本次入库/关联单据（共 ${items.length} 张）</b>
      ${itemsHtml}
    </div>
    ${steps.length ? `<details id="execStepsDetails" ${stepsOpen ? 'open' : ''} style="margin-top:12px">
      <summary style="cursor:pointer;font-size:12.5px;color:#475569">查看内部核验流水线步骤明细（${steps.length} 条）</summary>
      <table class="table" style="margin-top:6px;font-size:12px">
        <thead><tr><th>步骤</th><th>状态</th><th>开始</th><th>结束</th><th>说明</th></tr></thead>
        <tbody>${steps.map(st => `<tr><td class="mono">${esc(st.step_name)}</td><td>${esc(st.status)}</td><td>${esc(fmtClock(st.started_at))}</td><td>${esc(fmtClock(st.ended_at))}</td><td class="small muted">${esc(st.error_message || '')}</td></tr>`).join('')}</tbody>
      </table>
    </details>` : ''}
  </div>`;
  const tl = document.getElementById('execTimelineBox');
  if (tl) tl.scrollTop = silent ? prevScroll : tl.scrollHeight;
}

async function openRunItemApproval(runId, pk) {
  state.runId = runId;
  state.selectedApprovalId = pk;
  switchPage('workbench');
  await loadRunsSelect(runId);
  await selectApproval(pk);
}

async function viewRun(runId) {
  state.runId = runId;
  state.selectedApprovalId = '';
  switchPage('workbench');
  await refreshAll();
}

// ---------------- 数据清理（先预览后删除） ----------------
let cleanupState = { items: [], runs: [], selected: new Set(), previewDone: false };

const SRC_SHORT_LABEL = (s) => {
  if (s === 'wecom_win_live' || s === 'wecom_mac_live') return '真实企业微信';
  if (s === 'local_import') return '材料导入';
  if (s === 'mock_wecom') return '模拟单';
  return s || '-';
};

async function openCleanupModal() {
  document.getElementById('cleanupModal').style.display = 'flex';
  // 加载当前数据目录到设置框
  api('/api/data-dir').then(d => {
    const cur = document.getElementById('dataDirCurrentPath');
    const inp = document.getElementById('dataDirInput');
    if (cur) cur.textContent = '当前：' + d.data_dir;
    if (inp && document.activeElement !== inp) inp.value = d.data_dir;
  }).catch(() => {});
  document.getElementById('cleanupPreviewBox').textContent = '正在加载本地审批数据…';
  document.getElementById('btnCleanupExec').disabled = true;
  cleanupState.selected.clear();
  cleanupState.previewDone = false;
  try {
    const d = await api('/api/cleanup/overview');
    cleanupState.items = d.approvals || [];
    cleanupState.runs = d.runs || [];
    const ds = d.dir_sizes || {};
    const dirLabels = { raw: '归档原件', extracted: '解析产物', quarantine: '隔离文件', ai_reviews: 'AI复核缓存', ai_full_parse: '纯AI/交叉验证', compare_cache: '视觉比对缓存', reports: 'Excel报告', mac_bridge: '抓取留档' };
    document.getElementById('cleanupDiskSummary').innerHTML =
      `本地共 ${cleanupState.items.length} 张审批记录。主要目录占用：` +
      Object.keys(dirLabels).map(k => `${dirLabels[k]} ${fmtSize(ds[k] || 0)}`).join(' · ') +
      `（数据库文件 ${fmtSize(d.db_file_size || 0)}）`;
    renderCleanupList();
    updateCleanupPreviewBox('勾选后点击「预览将清理的内容」，确认无误后再执行删除。');
  } catch (e) {
    updateCleanupPreviewBox('加载失败：' + e.message, true);
  }
}

function closeCleanupModal() {
  document.getElementById('cleanupModal').style.display = 'none';
}

// ---------------- API 接口设置弹窗 ----------------

// ---------------- 定时自动抓取设置 ----------------
const WEEKDAY_SHORT = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
let scMode = 'daily';
let scTimes = ['09:00'];
let scModalOpen = false;

function applyScheduleStatus(v) {
  const cfg = (v && v.config) || {};
  const running = !!(v && v.running_job);
  const badge = document.getElementById('scheduleBadge');
  const gear = document.getElementById('btnSettingsGear');
  if (badge) {
    badge.className = 'settings-gear-badge ' + (running ? 'running' : (cfg.enabled ? 'on' : 'off'));
    badge.title = running ? '定时抓取执行中' : (cfg.enabled ? '定时抓取已开启' : '定时抓取未开启');
  }
  if (gear) {
    gear.classList.toggle('schedule-on', !!cfg.enabled);
    gear.title = '配置 · 定时抓取' + (running ? '执行中' : (cfg.enabled ? '已开启' : '未开启')) + (cfg.enabled && v && v.summary ? '（' + v.summary + '）' : '');
  }
  const state = document.getElementById('cfgScheduleState');
  const sub = document.getElementById('cfgScheduleSub');
  if (state) {
    state.textContent = running ? '执行中' : (cfg.enabled ? '已开启' : '未开启');
    state.className = 'cfg-state ' + (running ? 'running' : (cfg.enabled ? 'on' : 'off'));
  }
  if (sub) sub.textContent = cfg.enabled ? (v.summary || '已开启，将按计划自动抓取新审批') : '开启后，本地服务会按设定时间自动抓取新审批并完成核验';
  return { cfg, running };
}

async function refreshScheduleStatus() {
  try {
    const v = await api('/api/schedule');
    applyScheduleStatus(v);
    // 若服务端正在跑定时抓取而本地没在轮询，同步按钮状态
    if (v.running_job && !liveFetchTimer) {
      pollLiveFetch(v.running_job);
      const btn = document.getElementById('btnFetchLive');
      if (btn) { btn.disabled = true; btn.textContent = '抓取中…'; }
    }
  } catch (e) { /* 服务重启中忽略 */ }
}

async function pollSchedulePill() {
  await refreshScheduleStatus();
}

async function openScheduleModal() {
  document.getElementById('scheduleModal').style.display = 'flex';
  scModalOpen = true;
  await loadScheduleView();
}

function closeScheduleModal() {
  document.getElementById('scheduleModal').style.display = 'none';
  scModalOpen = false;
}

async function loadScheduleView(keepInputs) {
  try {
    const v = await api('/api/schedule');
    const cfg = v.config || {};
    if (!keepInputs) {
      document.getElementById('scEnabledInput').checked = !!cfg.enabled;
      document.getElementById('scMaxCardsInput').value = cfg.max_cards || 10;
      if (document.getElementById('scScopeSelect')) document.getElementById('scScopeSelect').value = cfg.scope || 'pending_only';
      document.getElementById('scIntervalInput').value = cfg.interval_minutes || 60;
      scMode = cfg.mode || 'daily';
      scTimes = Array.isArray(cfg.times) && cfg.times.length ? [...cfg.times] : ['09:00'];
      document.querySelectorAll('.sc-wd-cb').forEach(cb => {
        cb.checked = (cfg.weekdays || []).map(Number).includes(Number(cb.value));
      });
      renderScheduleModeUI();
    }
    renderScheduleSummaryText(v);
    renderScheduleHistory(v.history || []);
  } catch (e) {
    toast('加载定时配置失败：' + e.message, 4200);
  }
}

function renderScheduleModeUI() {
  document.querySelectorAll('.sc-mode-btn').forEach(b => b.classList.toggle('active', b.dataset.scmode === scMode));
  document.getElementById('scTimesRow').style.display = scMode === 'interval' ? 'none' : '';
  document.getElementById('scWeekdaysRow').style.display = scMode === 'weekly' ? '' : 'none';
  document.getElementById('scIntervalRow').style.display = scMode === 'interval' ? '' : 'none';
  renderTimeChips();
  previewScheduleSummary();
}

function renderTimeChips() {
  const box = document.getElementById('scTimeChips');
  box.innerHTML = scTimes.map(t => `<span class="sc-time-chip">${esc(t)}<button type="button" title="删除该时间点" onclick="removeScheduleTime('${esc(t)}')">×</button></span>`).join('');
}

function addScheduleTime() {
  const v = document.getElementById('scTimeInput').value;
  if (!/^\d{2}:\d{2}$/.test(v || '')) return toast('请选择有效的执行时间');
  if (scTimes.includes(v)) return toast('该时间点已添加');
  scTimes = [...scTimes, v].sort();
  renderTimeChips();
  previewScheduleSummary();
}

function removeScheduleTime(t) {
  scTimes = scTimes.filter(x => x !== t);
  renderTimeChips();
  previewScheduleSummary();
}

function setScheduleMode(mode) {
  scMode = mode;
  renderScheduleModeUI();
}

function setIntervalQuick(min) {
  document.getElementById('scIntervalInput').value = min;
  previewScheduleSummary();
}

function currentScheduleSummaryLocal() {
  const enabled = document.getElementById('scEnabledInput').checked;
  if (!enabled) return { summary: '未开启定时抓取', nextText: '开启后点击「保存并生效」，本地服务会按设定时间自动执行' };
  let s = '';
  if (scMode === 'interval') {
    const m = parseInt(document.getElementById('scIntervalInput').value || '60', 10);
    s = m % 60 === 0 ? `每隔 ${m / 60} 小时执行一次` : `每隔 ${m} 分钟执行一次`;
  } else if (scMode === 'weekly') {
    const wds = [...document.querySelectorAll('.sc-wd-cb:checked')].map(c => WEEKDAY_SHORT[Number(c.value)]);
    s = wds.length ? `每${wds.join('、')} ${scTimes.join('、') || '（未选时间）'}` : '每周（请先勾选星期）';
  } else {
    s = `每天 ${scTimes.length ? scTimes.join('、') : '（未选时间点）'}`;
  }
  return { summary: s, nextText: '保存后立即按新计划生效；到点自动抓取新单并执行规则核验与 AI 复核' };
}

function previewScheduleSummary() {
  const p = currentScheduleSummaryLocal();
  document.getElementById('scSummaryText').textContent = p.summary;
  document.getElementById('scNextRunText').textContent = p.nextText;
}

function renderScheduleSummaryText(v) {
  document.getElementById('scSummaryText').textContent = v.summary || '未开启定时抓取';
  if (v.config && v.config.enabled) {
    const sec = v.next_run_in_sec;
    let cd = '';
    if (sec !== null && sec !== undefined) {
      if (sec < 3600) cd = `（约 ${Math.max(1, Math.ceil(sec / 60))} 分钟后）`;
      else if (sec < 86400) cd = `（约 ${(sec / 3600).toFixed(1)} 小时后）`;
    }
    document.getElementById('scNextRunText').textContent = v.next_run_at ? `下次预计执行：${v.next_run_at} ${cd}` : '计划已开启（正在计算下次执行时间）';
  } else {
    document.getElementById('scNextRunText').textContent = '开启后点击「保存并生效」，本地服务会按设定时间自动执行';
  }
}

function renderScheduleHistory(items) {
  const box = document.getElementById('scHistoryList');
  if (!items.length) {
    box.innerHTML = '<div class="small muted" style="padding:6px 0">暂无执行记录</div>';
    return;
  }
  const colorMap = { OK: '#16a34a', ERROR: '#e0342f', SKIPPED: '#d97706', DEFERRED: '#d97706', RUNNING: '#0082ef' };
  const labelMap = { OK: '成功', ERROR: '失败/异常', SKIPPED: '已跳过', DEFERRED: '已顺延', RUNNING: '执行中' };
  box.innerHTML = items.slice(0, 10).map(it => `
    <div class="sc-history-row">
      <span class="sc-h-time">${esc(it.time || '')}</span>
      <span class="sc-h-status" style="color:${colorMap[it.status] || '#64748b'}">${labelMap[it.status] || esc(it.status)}</span>
      <span class="sc-h-msg" title="${esc(it.message || '')}">${esc(it.message || '')}</span>
    </div>`).join('');
}

async function saveScheduleSettings(silent) {
  const enabled = document.getElementById('scEnabledInput').checked;
  const body = {
    enabled,
    mode: scMode,
    times: scTimes,
    interval_minutes: parseInt(document.getElementById('scIntervalInput').value || '60', 10),
    weekdays: [...document.querySelectorAll('.sc-wd-cb:checked')].map(c => Number(c.value)),
    max_cards: parseInt(document.getElementById('scMaxCardsInput').value || '10', 10),
    scope: document.getElementById('scScopeSelect') ? document.getElementById('scScopeSelect').value : 'pending_only',
  };
  try {
    const v = await postJson('/api/schedule', body);
    renderScheduleSummaryText(v);
    renderScheduleHistory(v.history || []);
    pollSchedulePill();
    if (!silent) {
      toast(enabled ? `定时任务已开启：${v.summary}` : '定时任务已保存（当前为关闭状态）', 4200);
      closeScheduleModal();
      closeSettingsModal();
    }
    return true;
  } catch (e) {
    toast('保存定时设置失败：' + e.message, 4800);
    return false;
  }
}

// ---------------- 完成后消息推送设置 ----------------
let aibotQrPollTimer = null;
let aibotSavedTarget = '';

async function openNotifyModal() {
  closeScheduleModal();
  document.getElementById('notifyModal').style.display = 'flex';
  document.getElementById('ntTestResult').textContent = '';
  try {
    const n = await api('/api/notify');
    document.getElementById('ntEnabledInput').checked = !!n.enabled;
    const savedCh = n.channel && n.channel !== 'auto' ? n.channel : 'wecom_aibot';
    aibotSavedTarget = n.webhook_url || '';
    document.getElementById('ntChannelSelect').value = savedCh;
    document.getElementById('ntOnScheduledInput').checked = n.on_scheduled !== false;
    document.getElementById('ntOnManualInput').checked = !!n.on_manual;
    document.getElementById('ntNotifySkippedInput').checked = n.notify_skipped !== false;
    document.getElementById('ntOnlyIssuesInput').checked = !!n.only_when_issues;
    document.getElementById('ntMentionInput').value = n.mention_mobiles || '';
    const input = document.getElementById('ntWebhookInput');
    input.value = n.channel === 'wecom_aibot' ? '' : '';
    document.getElementById('ntSavedUrlHint').textContent = n.webhook_url && n.channel !== 'wecom_aibot'
      ? `当前保存地址：${n.webhook_masked || n.webhook_url}`
      : '尚未保存 Webhook 地址';
    renderNotifyPlaceholder();
  } catch (e) {
    toast('加载消息推送配置失败：' + e.message, 4200);
  }
}

function closeNotifyModal() {
  document.getElementById('notifyModal').style.display = 'none';
  if (aibotQrPollTimer) { clearInterval(aibotQrPollTimer); aibotQrPollTimer = null; }
  pollSchedulePill();
}

async function refreshAibotAuthState() {
  const stEl = document.getElementById('ntAibotStateText');
  try {
    const s = await api('/api/notify/aibot-status');
    if (!s.installed) {
      stEl.textContent = '✕ 缺少 wecom-cli 运行组件';
      stEl.style.color = '#e0342f';
      return null;
    }
    if (s.authorized) {
      stEl.textContent = '✔ 机器人已授权（可直接发测试消息）';
      stEl.style.color = '#16a34a';
    } else {
      stEl.textContent = '未授权 · 点击「扫码授权机器人」后用手机企微扫码';
      stEl.style.color = '#d97706';
    }
    if (s.qr && s.qr.running) {
      renderAibotQrBox(s.qr);
    } else if (s.qr && s.qr.authorized && document.getElementById('ntAibotQrBox').style.display !== 'none') {
      renderAibotQrBox(s.qr);
      stopAibotQrPolling(true);
    }
    return s;
  } catch (e) {
    stEl.textContent = '授权状态查询失败：' + e.message;
    stEl.style.color = '#e0342f';
    return null;
  }
}

function renderAibotQrBox(qr) {
  const box = document.getElementById('ntAibotQrBox');
  const img = document.getElementById('ntAibotQrImg');
  const msg = document.getElementById('ntAibotQrMsg');
  const btnCancel = document.getElementById('btnAibotQrCancel');
  box.style.display = '';
  btnCancel.style.display = qr.running ? '' : 'none';
  if (qr.has_qr_png) {
    const src = `/api/notify/aibot-qr.png?t=${Date.now()}`;
    if (img.getAttribute('src') !== src) img.src = src;
    img.style.display = '';
  }
  if (qr.authorized) {
    msg.textContent = '✔ 扫码授权成功！现在可以点下方「发送测试消息」验证，或勾选总开关保存。';
    msg.style.color = '#16a34a';
  } else if (qr.error) {
    msg.textContent = qr.error;
    msg.style.color = '#e0342f';
  } else if (qr.running) {
    msg.textContent = '请用手机「企业微信」App 扫描上方二维码完成授权（页面会自动识别结果）';
    msg.style.color = '#475569';
  }
}

function startAibotQrPolling() {
  if (aibotQrPollTimer) clearInterval(aibotQrPollTimer);
  aibotQrPollTimer = setInterval(refreshAibotAuthState, 2000);
}

function stopAibotQrPolling(keepBox) {
  if (aibotQrPollTimer) { clearInterval(aibotQrPollTimer); aibotQrPollTimer = null; }
  document.getElementById('btnAibotQrCancel').style.display = 'none';
  if (!keepBox) document.getElementById('ntAibotQrBox').style.display = 'none';
}

async function startAibotQrAuth() {
  const btn = document.getElementById('btnAibotQrStart');
  btn.disabled = true;
  btn.textContent = '正在生成二维码…';
  document.getElementById('ntAibotQrBox').style.display = '';
  document.getElementById('ntAibotQrMsg').textContent = '正在向企业微信服务器申请二维码…';
  try {
    const r = await postJson('/api/notify/aibot-qr-start', {});
    if (!r.ok) {
      toast(r.message || '二维码生成失败', 4500);
      document.getElementById('ntAibotQrMsg').textContent = r.message || '二维码生成失败';
    } else {
      renderAibotQrBox(r);
      startAibotQrPolling();
    }
  } catch (e) {
    toast('启动扫码失败：' + e.message, 4500);
  } finally {
    btn.disabled = false;
    btn.textContent = '扫码授权机器人';
  }
}

async function cancelAibotQrAuth() {
  try { await postJson('/api/notify/aibot-qr-cancel', {}); } catch (e) {}
  stopAibotQrPolling(false);
  refreshAibotAuthState();
}

async function refreshAibotSessions() {
  try {
    const r = await api('/api/notify/aibot-sessions');
    if (!r.ok) { toast(r.message || '获取会话列表失败', 4200); return; }
    const sel = document.getElementById('ntAibotTarget');
    sel.innerHTML = '<option value="">我自己（授权人企业微信私聊）</option>' + (r.sessions || []).map(s => {
      const tag = s.chat_type === 'group' ? '[群聊]' : '[单聊]';
      return `<option value="${esc(s.chat_id)}">${tag} ${esc(s.chat_name)}（${esc(s.last_msg_time || '')}）</option>`;
    }).join('');
    if (aibotSavedTarget && !sel.querySelector(`option[value="${CSS.escape(aibotSavedTarget)}"]`)) {
      const opt = document.createElement('option');
      opt.value = aibotSavedTarget;
      opt.textContent = '已保存的目标会话';
      sel.appendChild(opt);
    }
    if (aibotSavedTarget) sel.value = aibotSavedTarget;
    toast(`已获取 ${(r.sessions || []).length} 个最近会话，可在下拉框中选择`, 3200);
  } catch (e) {
    toast('获取会话失败：' + e.message, 4200);
  }
}

function renderNotifyPlaceholder() {
  const ch = document.getElementById('ntChannelSelect').value;
  const examples = {
    auto: '粘贴企微群机器人 Webhook 链接，或直接只粘贴 key（一串 UUID）',
    wecom_aibot: '',
    wecom: '粘贴完整 Webhook 链接，或直接只粘贴 key：例如 9a8b7c6d-1234-5678-9012-abcdef123456',
    pushplus: '粘贴 PushPlus 个人 token（在 pushplus.plus 微信扫码登录后复制），无需建群',
    wxpusher: '粘贴 WxPusher SPT（形如 SPT_xxxxx），可在 wxpusher.zjiecode.com 微信扫码获取',
    feishu: 'https://open.feishu.cn/open-apis/bot/v2/hook/...',
    dingtalk: 'https://oapi.dingtalk.com/robot/send?access_token=...',
    custom: 'https://你的服务地址/api/notify-hook',
  };
  const input = document.getElementById('ntWebhookInput');
  input.placeholder = examples[ch] || examples.auto;
  const isWxBot = ch === 'wecom' || ch === 'auto';
  const isAibot = ch === 'wecom_aibot';
  document.getElementById('ntMentionRow').style.display = isWxBot ? '' : 'none';
  input.parentElement.parentElement.style.display = isAibot ? 'none' : '';
  document.getElementById('ntAibotPanel').style.display = isAibot ? '' : 'none';
  document.getElementById('ntUrlLabel').textContent = ch === 'pushplus' || ch === 'wxpusher' ? 'Token / SPT' : 'Webhook / key';

  if (isAibot) {
    refreshAibotAuthState();
    const sel = document.getElementById('ntAibotTarget');
    if (aibotSavedTarget) {
      let opt = sel.querySelector('option[value="__saved__"]');
      if (!opt) {
        opt = document.createElement('option');
        opt.value = '__saved__';
        opt.dataset.real = aibotSavedTarget;
        sel.appendChild(opt);
      }
      opt.value = aibotSavedTarget;
      opt.textContent = '当前已选目标会话（点「选择最近会话」刷新列表）';
      sel.value = aibotSavedTarget;
    }
  } else {
    stopAibotQrPolling(false);
  }

  const guide = document.getElementById('ntGuideBox');
  if (isAibot) {
    guide.innerHTML = '<b>方式二（推荐）：推到你自己的企业微信私聊 · 免建群 · 腾讯官方通道</b><br/>1. 点下方「<b>扫码授权机器人</b>」，用手机企业微信 App 扫码绑定官方智能机器人；<br/>2. 扫码完成后直接点「<b>发送测试消息</b>」验证（会发到你和机器人的企微私聊里）；<br/>3. 确认收到后勾选「启用完成消息推送」并点「保存并生效」。<br/><span style="font-size:11.5px;color:#475569">说明：走的是企业微信官方智能机器人接口（wecom-cli），不经过第三方平台、不需要建群或群管理员权限。凭据仅保存在你本机。</span>';
  } else if (ch === 'pushplus') {
    guide.innerHTML = '<b>推到你个人微信（不用建群、不用管理员权限）</b><br/>1. 微信扫码访问 <b>pushplus.plus</b> 关注「pushplus推送加」公众号并登录<br/>2. 在个人中心复制你的 <b>token</b>（一串 32 位字符）粘贴到下方即可';
  } else if (ch === 'wxpusher') {
    guide.innerHTML = '<b>推到你个人微信（WxPusher 极简 SPT 模式）</b><br/>1. 微信扫码打开 <b>wxpusher.zjiecode.com</b> 获取个人极简推送令牌 SPT<br/>2. 将 <b>SPT_</b> 开头的令牌粘贴到下方即可';
  } else {
    guide.innerHTML = '<b>方式一（路径A）：推到企业微信群</b> · <span style="color:#188038;font-weight:600">普通员工即可用，无需企业管理员</span><br/><b>改名提示：</b>企微 v4.1.41 起「群机器人」已改名为「<b>消息推送</b>」。<br/><b>最稳操作：</b>① 自己先拉 1 位同事建个内部群，再把同事移出（剩你自己当群主）；② 进这个群点右上角「…」→「<b>消息推送</b>」→「添加」→ 新建；③ 点它进详情复制「<b>Webhook 地址</b>」粘贴到下方。<br/><span style="font-size:11.5px;color:#7a5b1e">若在别人群里找不到该菜单：多为外部群或群主开了「仅群主管理」，自建内部群即可解决。</span>';
  }
}

async function testNotifyWebhook() {
  const btn = document.getElementById('btnTestNotify');
  const resEl = document.getElementById('ntTestResult');
  const url = document.getElementById('ntWebhookInput').value.trim();
  const channel = document.getElementById('ntChannelSelect').value;
  const mention = document.getElementById('ntMentionInput').value.trim();
  const targetId = channel === 'wecom_aibot' ? document.getElementById('ntAibotTarget').value : url;
  try {
    btn.disabled = true;
    btn.textContent = '发送中…';
    resEl.style.color = '#475569';
    resEl.textContent = channel === 'wecom_aibot' ? '正在通过企业微信智能机器人发送测试消息…' : '正在向机器人发送测试消息…';
    const r = await postJson('/api/notify/test', { webhook_url: targetId, channel, mention_mobiles: mention });
    resEl.style.color = r.ok ? '#16a34a' : '#e0342f';
    resEl.textContent = (r.ok ? '✔ ' : '✕ ') + (r.message || '');
  } catch (e) {
    resEl.style.color = '#e0342f';
    resEl.textContent = '✕ ' + (e.message || '测试失败');
  } finally {
    btn.disabled = false;
    btn.textContent = '发送测试消息';
  }
}

async function saveNotifySettings() {
  const channel = document.getElementById('ntChannelSelect').value;
  const body = {
    enabled: document.getElementById('ntEnabledInput').checked,
    channel,
    on_scheduled: document.getElementById('ntOnScheduledInput').checked,
    on_manual: document.getElementById('ntOnManualInput').checked,
    notify_skipped: document.getElementById('ntNotifySkippedInput').checked,
    only_when_issues: document.getElementById('ntOnlyIssuesInput').checked,
    mention_mobiles: document.getElementById('ntMentionInput').value.trim(),
  };
  if (channel === 'wecom_aibot') {
    body.webhook_url = document.getElementById('ntAibotTarget').value || '';
    body.clear_url = !body.webhook_url;
  } else {
    const url = document.getElementById('ntWebhookInput').value.trim();
    if (url) body.webhook_url = url;
  }
  try {
    await postJson('/api/notify', body);
    toast('消息推送设置已保存并生效', 3500);
    closeNotifyModal();
  } catch (e) {
    toast('保存失败：' + e.message, 4500);
  }
}

async function runScheduleNow() {
  const ok = await saveScheduleSettings(true);
  if (!ok) return;
  const btn = document.getElementById('btnScheduleRunNow');
  try {
    btn.disabled = true;
    btn.textContent = '正在启动…';
    const res = await postJson('/api/schedule/run-now', {});
    await loadScheduleView(true);
    pollSchedulePill();
    if (res.started && res.job_id) {
      toast('已启动一轮抓取，可在工作台查看进度（定时计划保持不变）', 5000);
      closeScheduleModal();
      switchPage('workbench');
      const fbtn = document.getElementById('btnFetchLive');
      if (fbtn) { fbtn.disabled = true; fbtn.textContent = '抓取中…'; }
      pollLiveFetch(res.job_id);
    } else if (res.deferred) {
      toast(res.message || '当前有任务在跑，已安排稍后自动重试', 5000);
    } else {
      toast(res.message || '本次未启动', 5200);
    }
  } catch (e) {
    toast('执行失败：' + e.message, 4500);
  } finally {
    btn.disabled = false;
    btn.textContent = '立即执行一次';
  }
}
let aiPresetsCache = [];
let aiCurrentMaskedKey = '';

function renderTokenUsageBox(tu) {
  const box = document.getElementById('aiTokenUsageBox');
  if (!box) return;
  const fmt = (n) => {
    const x = Number(n || 0);
    return x >= 1000000 ? (x / 1000000).toFixed(2) + 'M' : (x >= 1000 ? (x / 1000).toFixed(1) + 'k' : String(x));
  };
  const t = tu.today || {}, a = tu.total || {};
  const srcNames = { vision_compare: '识图', pure_ai_summary: '纯AI汇总', cross_review: '交叉验证', vision_ocr: '视觉OCR', review: 'AI复核', test: '连接测试' };
  const srcParts = (tu.by_source || []).slice(0, 4).map(([k, v]) => `${srcNames[k] || k} ${fmt(v.total)}`).join(' · ');
  box.innerHTML = `<div class="ai-token-row">
    <span>今日消耗：<b>${fmt(t.total)}</b> Token</span>
    <span style="color:#6b7280;font-size:12px">（入 ${fmt(t.prompt)} / 出 ${fmt(t.completion)}，${t.calls || 0} 次调用）</span>
    <span style="margin-left:auto">累计：<b>${fmt(a.total)}</b> Token</span>
  </div>` + (srcParts ? `<div class="ai-token-src">主要来源：${esc(srcParts)}（按平台返回 usage 统计）</div>` : '');
}

async function openAiSettingsModal() {
  document.getElementById('aiSettingsModal').style.display = 'flex';
  document.getElementById('aiTestResult').textContent = '';
  try {
    const s = await api('/api/ai-settings');
    renderTokenUsageBox(s.token_usage || {});
    aiPresetsCache = s.presets || [];
    const sel = document.getElementById('aiPresetSelect');
    sel.innerHTML = aiPresetsCache.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
    document.getElementById('aiEnabledInput').checked = !!s.enabled;
    document.getElementById('aiBaseUrlInput').value = s.base_url || '';
    document.getElementById('aiModelInput').value = s.model || '';
    document.getElementById('aiTimeoutInput').value = s.timeout_sec || 90;
    document.getElementById('aiVisionFallbackInput').checked = s.vision_fallback !== false;
    document.getElementById('aiGpuInput').value = (s.use_gpu === 'auto' || s.use_gpu === undefined) ? 'auto' : String(s.use_gpu);
    const gs = s.gpu_status || {};
    const hintEl = document.getElementById('aiGpuHint');
    if (hintEl) {
      hintEl.textContent = gs.note || '';
      hintEl.style.color = gs.installed ? '#16a34a' : '#d97706';
    }
    aiCurrentMaskedKey = s.has_api_key ? (s.api_key_masked || '已配置密钥') : '';
    document.getElementById('aiApiKeyInput').value = '';
    document.getElementById('aiApiKeyInput').placeholder = s.has_api_key
      ? `已配置（${aiCurrentMaskedKey}），留空表示不修改`
      : '输入 API Key（本地 Ollama 等免密钥平台可留空）';
    // 尝试匹配预设选中项
    const matchPreset = aiPresetsCache.find(p => p.base_url && p.base_url.replace(/\/+$/, '') === (s.base_url || '').replace(/\/+$/, ''));
    sel.value = matchPreset ? matchPreset.id : 'custom';
    document.getElementById('aiPresetHint').textContent = matchPreset ? (matchPreset.hint || '') : '';
  } catch (e) {
    toast('加载 API 设置失败：' + e.message, 4000);
  }
}

function closeAiSettingsModal() {
  document.getElementById('aiSettingsModal').style.display = 'none';
}

function applyAiPreset() {
  const id = document.getElementById('aiPresetSelect').value;
  const p = aiPresetsCache.find(x => x.id === id);
  document.getElementById('aiPresetHint').textContent = p ? (p.hint || '') : '';
  if (p && p.base_url) {
    document.getElementById('aiBaseUrlInput').value = p.base_url;
    document.getElementById('aiModelInput').value = p.model || '';
    if (id === 'ollama') document.getElementById('aiEnabledInput').checked = true;
  }
}

async function testAiConnection() {
  const btn = document.getElementById('btnTestAiConn');
  const box = document.getElementById('aiTestResult');
  btn.disabled = true;
  btn.textContent = '正在测试连接…';
  box.style.color = '#475569';
  box.textContent = '正在向模型接口发送测试请求，请稍候…';
  try {
    const res = await postJson('/api/ai-settings/test', {
      base_url: document.getElementById('aiBaseUrlInput').value.trim(),
      model: document.getElementById('aiModelInput').value.trim(),
      api_key: document.getElementById('aiApiKeyInput').value.trim(),
      timeout_sec: parseInt(document.getElementById('aiTimeoutInput').value || '60', 10),
    });
    box.style.color = '#16a34a';
    box.textContent = '✓ ' + (res.message || '连接成功');
  } catch (e) {
    box.style.color = '#dc2626';
    box.textContent = '✗ 测试失败：' + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = '测试连接';
  }
}

async function saveAiSettings() {
  const btn = document.getElementById('btnSaveAiSettings');
  btn.disabled = true;
  btn.textContent = '保存中…';
  try {
    const res = await postJson('/api/ai-settings', {
      enabled: document.getElementById('aiEnabledInput').checked,
      base_url: document.getElementById('aiBaseUrlInput').value.trim(),
      api_key: document.getElementById('aiApiKeyInput').value.trim(),
      model: document.getElementById('aiModelInput').value.trim(),
      timeout_sec: parseInt(document.getElementById('aiTimeoutInput').value || '90', 10),
      vision_fallback: document.getElementById('aiVisionFallbackInput').checked,
      use_gpu: document.getElementById('aiGpuInput') ? document.getElementById('aiGpuInput').value : 'auto',
    });
    toast(res.message || 'AI 接口设置已保存', 4500);
    closeAiSettingsModal();
    // 重新加载当前单据详情并触发 AI 复核（若已启用）
    try { state.aiStatus = await api('/api/ai-assist/status'); } catch (e) {}
    if (state.selectedApprovalId) {
      await loadDetail(state.selectedApprovalId);
      if (state.aiStatus && state.aiStatus.enabled && !state.aiReview) {
        requestAiReview(false);
      }
    }
  } catch (e) {
    toast('保存失败：' + e.message, 5000);
  } finally {
    btn.disabled = false;
    btn.textContent = '保存并生效';
  }
}

async function submitChangeDataDir() {
  const inp = document.getElementById('dataDirInput');
  const newDir = (inp.value || '').trim();
  const migrate = document.getElementById('dataDirMigrate').checked;
  if (!newDir) { toast('请填写新的数据保存目录绝对路径', 3500); return; }
  const tip = migrate
    ? `确定将当前所有审批数据、附件和数据库复制并迁移到：\n${newDir}\n\n迁移后新抓取和后续数据都会保存到新目录（旧目录原文件保留不删）。`
    : `确定只切换数据读写位置到（不复制旧数据）：\n${newDir}`;
  if (!window.confirm(tip)) return;
  const btn = document.getElementById('btnChangeDataDir');
  btn.disabled = true;
  btn.textContent = '正在处理…';
  try {
    const res = await postJson('/api/data-dir', { data_dir: newDir, migrate });
    toast(res.message || '数据目录已切换', 6000);
    document.getElementById('dataDirCurrentPath').textContent = '当前：' + res.data_dir;
    // 重新加载新目录下的运行记录和审批列表
    state.runId = '';
    state.selectedApprovalId = '';
    closeCleanupModal();
    await loadRunsSelect();
    await refreshAll();
  } catch (e) {
    toast('切换失败：' + e.message, 6000);
  } finally {
    btn.disabled = false;
    btn.textContent = '保存并切换';
  }
}

function updateCleanupPreviewBox(html, isErr) {
  const box = document.getElementById('cleanupPreviewBox');
  box.innerHTML = html;
  box.style.color = isErr ? 'var(--danger)' : (cleanupState.previewDone ? 'var(--text)' : 'var(--muted)');
}

function getFilteredCleanupItems() {
  const kw = (document.getElementById('cleanupSearch').value || '').trim().toLowerCase();
  const src = document.getElementById('cleanupSourceFilter').value;
  return cleanupState.items.filter(a => {
    if (src && a.source_app !== src) return false;
    if (kw && !(a.external_approval_id || '').toLowerCase().includes(kw) && !(a.applicant || '').toLowerCase().includes(kw)) return false;
    return true;
  });
}

function renderCleanupList() {
  const tbody = document.getElementById('cleanupTableBody');
  const list = getFilteredCleanupItems();
  tbody.innerHTML = list.map(a => `
    <tr>
      <td><input type="checkbox" ${cleanupState.selected.has(a.id) ? 'checked' : ''} onchange="toggleCleanupItem('${esc(a.id)}', this.checked)" /></td>
      <td class="mono small">${esc(a.external_approval_id)}</td>
      <td class="small">${esc(a.approval_type || '')} · ${esc(a.applicant || '')}</td>
      <td><span class="badge ${a.source_app === 'mock_wecom' ? 'badge-gray' : 'badge-info'}">${SRC_SHORT_LABEL(a.source_app)}</span></td>
      <td class="small">${a.result_count} 条${a.issue_count ? ` <span style="color:var(--danger)">(${a.issue_count}异常/待复核)</span>` : ' <span style="color:var(--ok)">(通过)</span>'}</td>
      <td class="small muted">${esc((a.updated_at || a.created_at || '').replace('T', ' ').slice(0, 19))}</td>
    </tr>`).join('') || '<tr><td colspan="6" class="muted" style="text-align:center;padding:20px">没有匹配的审批记录</td></tr>';
}

function invalidateCleanupPreview() {
  cleanupState.previewDone = false;
  document.getElementById('btnCleanupExec').disabled = true;
}

function toggleCleanupItem(id, checked) {
  if (checked) cleanupState.selected.add(id); else cleanupState.selected.delete(id);
  invalidateCleanupPreview();
  updateCleanupPreviewBox(`已勾选 ${cleanupState.selected.size} 张单据，点击「预览将清理的内容」查看具体删除明细。`);
}

function cleanupSelectVisible(on) {
  getFilteredCleanupItems().forEach(a => { if (on) cleanupState.selected.add(a.id); else cleanupState.selected.delete(a.id); });
  renderCleanupList();
  invalidateCleanupPreview();
  updateCleanupPreviewBox(`已勾选 ${cleanupState.selected.size} 张单据，点击「预览将清理的内容」。`);
}

function clearCleanupSelection() {
  cleanupState.selected.clear();
  renderCleanupList();
  invalidateCleanupPreview();
  updateCleanupPreviewBox('已清空勾选。');
}

function cleanupSelectMock() {
  cleanupState.items.filter(a => a.source_app === 'mock_wecom').forEach(a => cleanupState.selected.add(a.id));
  renderCleanupList();
  invalidateCleanupPreview();
  updateCleanupPreviewBox(`已选中全部模拟单据（${cleanupState.selected.size} 张），点击「预览将清理的内容」。`);
}

async function previewCleanupSelection() {
  if (!cleanupState.selected.size) { toast('请先勾选要清理的审批单', 3000); return; }
  document.getElementById('btnCleanupPreview').disabled = true;
  try {
    const p = await postJson('/api/cleanup/preview', { approval_ids: Array.from(cleanupState.selected) });
    cleanupState.previewDone = true;
    const c = p.counts || {};
    const fs = p.fs || {};
    const cats = Object.entries(fs.category_bytes || {})
      .sort((a, b) => b[1] - a[1])
      .map(([k, v]) => `<span style="display:inline-block;background:#f1f5f9;border-radius:5px;padding:2px 7px;margin:2px 4px 2px 0">${esc(k)} ${fmtSize(v)}</span>`).join('');
    const extSample = (p.approvals || []).slice(0, 8).map(a => esc(a.external_approval_id)).join('、') + (c.approvals > 8 ? ` 等 ${c.approvals} 张` : '');
    const samplePaths = (fs.samples || []).slice(0, 8).map(s => `<div class="mono" style="font-size:11px;color:#475569">${s.is_dir ? '📁' : '📄'} data/${esc(s.path)}（${esc(s.category)}）</div>`).join('');
    updateCleanupPreviewBox(`
      <b style="color:var(--danger)">即将删除以下内容（请核对）：</b><br/>
      1. <b>${c.approvals} 张审批单</b>：${extSample}<br/>
      2. 审核结论 <b>${c.audit_results}</b> 条、证据定位 ${c.audit_evidence} 条、人工复核记录 ${c.review_history} 条、关联步骤记录 ${c.task_steps} 条${c.task_runs ? `、空批次记录 ${c.task_runs} 个` : ''}。<br/>
      3. 本地文件：共 <b>${fs.top_entries}</b> 个目录/文件项，预计释放 <b>${fmtSize(fs.total_bytes || 0)}</b> 磁盘空间：<br/>
      <div style="margin:4px 0">${cats || '<span class="muted">无关联磁盘文件</span>'}</div>
      <div style="max-height:110px;overflow-y:auto;background:#fafbfc;border:1px solid var(--border);border-radius:6px;padding:6px 8px;margin-top:4px">${samplePaths}</div>
      <div style="margin-top:4px;color:var(--muted)">不会删除数据库文件本身，也不会触碰企业微信客户端缓存。</div>
    `);
    document.getElementById('btnCleanupExec').disabled = false;
  } catch (e) {
    updateCleanupPreviewBox('预览失败：' + e.message, true);
  } finally {
    document.getElementById('btnCleanupPreview').disabled = false;
  }
}

async function executeCleanupSelection() {
  if (!cleanupState.previewDone || !cleanupState.selected.size) return;
  if (!confirm(`确认删除已勾选的 ${cleanupState.selected.size} 张审批单及其审核结果和本地文件吗？此操作不可恢复（不影响企业微信原始单据）。`)) return;
  const btn = document.getElementById('btnCleanupExec');
  btn.disabled = true;
  try {
    const res = await postJson('/api/cleanup/execute', { approval_ids: Array.from(cleanupState.selected) });
    toast(res.message || '清理完成', 6000);
    cleanupState.selected.clear();
    cleanupState.previewDone = false;
    await openCleanupModal();
    updateCleanupPreviewBox('✅ ' + esc(res.message || '清理完成'), false);
    // 刷新当前批次与列表，避免选中已删除的单据或空批次
    state.selectedApprovalId = '';
    await loadRunsSelect();
    await refreshAll();
    document.getElementById('cleanupModal').style.display = 'flex';
  } catch (e) {
    toast('清理失败：' + e.message, 5000);
    btn.disabled = false;
  }
}
async function resumeRunById(runId) {
  state.runId = runId;
  await resumeSelectedRun();
}

function renderDoctor(doc) {
  if (!doc) return;
  const row = (k, ok, detail) => `<div class="doctor-row"><span>${esc(k)}</span><span>${ok === null ? esc(detail) : `<b style="color:${ok ? '#248a52' : '#d9483b'}">${ok ? '可用' : '缺失'}</b> <span class="muted small">${esc(detail || '')}</span>`}</span></div>`;
  document.getElementById('doctorInfo').innerHTML =
    row('RapidOCR 中文识别引擎', doc.rapidocr_ok !== false, '内置 PP-OCRv4 模型，本机离线识别') +
    row('扫描 PDF 渲染器 pdftoppm', doc.pdftoppm_ok, '本机 Poppler') +
    row(`${doc.platform || 'Mac'} 企业微信客户端`, null, doc.wecom_pc_installed ? '已安装' : '未安装或未检测到') +
    `<div class="doctor-row"><span>本地数据目录</span><span class="mono small">${esc(doc.data_dir)}</span></div>`;
}

// ---------------- Mac 真实企业微信桥接 ----------------
async function refreshMacStatus() {
  const box = document.getElementById('macWecomStatusBadges');
  if (!box) return;
  try {
    const st = await api('/api/mac-wecom/status');
    state.macStatus = st;
    const b = (ok, textOk, textNo) => `<span class="badge ${ok ? 'badge-ok' : 'badge-warn'}">${ok ? textOk : textNo}</span>`;
    if (st.platform === 'Windows') {
      box.innerHTML = [
        b(st.installed, st.version ? `已安装 v${esc(st.version)}` : '已安装客户端', '未检测到客户端'),
        b(st.running, `运行中 PID ${st.pids.join(',')}（窗口 ${st.windows.length} 个）`, '客户端未运行'),
      ].join('') + `<span class="badge badge-ok">支持后台只读抓取 + 窗口截图 OCR</span><span class="muted small" style="align-self:center">后台只读采集不抢前台、不动剪贴板；遇到安全验证窗口会自动停止，全程只读不审批。</span>`;
      return;
    }
    box.innerHTML = [
      b(st.installed, `已安装 v${esc(st.version)}`, '未安装客户端'),
      b(st.running, `运行中 PID ${st.pids.join(',')}（窗口 ${st.windows.length} 个）`, '客户端未运行'),
      b(st.ax_trusted, '辅助功能已授权', '辅助功能未授权'),
      b(st.screen_trusted, '屏幕录制已授权', '屏幕录制未授权（可直接截图上传）'),
    ].join('') + `<span class="muted small" style="align-self:center">权限授予对象：双击启动脚本为「终端」；Kimi 内运行则为 Kimi/Python。授权后需重启本地服务生效。</span>`;
  } catch (e) {
    box.innerHTML = `<span class="badge badge-danger">状态读取失败：${esc(e.message)}</span>`;
  }
}

async function macPermission(kind) {
  try {
    const res = await postJson('/api/mac-wecom/permission', { kind });
    toast(res.message, 6000);
    await refreshMacStatus();
  } catch (e) { toast(e.message, 5000); }
}

async function captureWecomOcr() {
  toast('正在截取企业微信主窗口并在本地 OCR（不会上传图片）…', 6000);
  try {
    const res = await postJson('/api/mac-wecom/capture-ocr', {});
    showFormShotPreview(res, '企业微信窗口实时截取');
  } catch (e) {
    toast(e.message, 7000);
  }
}

async function uploadFormShotOcr(input) {
  const file = input.files && input.files[0];
  if (!file) return;
  try {
    const b64 = await fileToBase64(file);
    toast('正在本地识别审批单截图…');
    const res = await postJson('/api/mac-wecom/ocr-upload', { content_base64: b64, name: file.name });
    showFormShotPreview(res, file.name);
  } catch (e) { toast(e.message, 5000); }
  input.value = '';
}

function showFormShotPreview(res, label) {
  state.formShotPath = res.image_path;
  state.formHints = res.hints || {};
  const box = document.getElementById('formShotPreview');
  const hintsText = Object.keys(state.formHints).length
    ? Object.entries(state.formHints).map(([k, v]) => `${k}=${esc(v)}`).join(' · ')
    : '（未自动猜出明确字段，可手动填写下方表单；OCR 全文仍作为证据归档）';
  box.style.display = 'block';
  box.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
      <div><b>本地 OCR 完成（${esc(label)}）</b> · 平均置信度 ${(res.mean_confidence * 100).toFixed(1)}%</div>
      <button class="btn btn-sm btn-primary" onclick="applyFormHints()">将识别字段填入下方表单</button>
    </div>
    <div class="small" style="margin-top:8px">自动识别候选：${hintsText}</div>
    <pre>${esc(res.ocr_text || '（未识别到文字，建议放大截图或提高对比度）')}</pre>
    <div class="muted small">确认无误后点击上方按钮回填；提交导入时这张审批单截图也会作为表单证据附件一起归档核验。</div>`;
  box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function applyFormHints() {
  const h = state.formHints || {};
  if (h.approval_type) document.getElementById('impType').value = h.approval_type;
  if (h.amount) document.getElementById('impAmount').value = h.amount;
  if (h.external_approval_id) document.getElementById('impExtId').value = h.external_approval_id;
  if (h.applicant) document.getElementById('impApplicant').value = h.applicant;
  if (h.department) document.getElementById('impDept').value = h.department;
  toast('已回填可识别字段，请人工核对金额与编号后，在下方选择发票附件并提交。', 4500);
  document.getElementById('impAmount').scrollIntoView({ behavior: 'smooth', block: 'center' });
}

async function dumpAxTree() {
  try {
    const res = await postJson('/api/mac-wecom/dump-ax', {});
    toast(`控件树导出成功：${res.node_count} 个节点${res.truncated ? '（已达上限截断）' : ''}。文件保存在本地 diagnostics 目录。`, 6000);
    previewFile(res.path);
  } catch (e) {
    toast(e.message, 8000);
  }
}

init().catch(e => toast('初始化失败：' + e.message, 8000));
