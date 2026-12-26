<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue';
import { useTheme } from 'vuetify';
import { apiGet, apiPost, onBridgeContext, waitBridgeReady } from './bridge';

const theme = useTheme();
const tab = ref('rules');
const loading = ref(true);
const refreshing = ref(false);
const bridgeError = ref('');
let offContext = () => {};

const state = reactive({
  plugin: 'astrbot_plugin_update_watcher',
  version: '3.0.0',
  configured: {},
  presets: [],
  subscriptions: [],
  delivery_states: [],
  history: [],
  rule_sources: [],
  feed_sources: [],
});

const snackbar = reactive({ show: false, color: 'success', text: '' });
function notify(text, color = 'success') {
  snackbar.text = text;
  snackbar.color = color;
  snackbar.show = true;
}

const sourceLabels = {
  ftc_rules: 'FTC 规则更新',
  frc_rules: 'FRC 规则更新',
  rss: 'RSS / Atom',
  github_releases: 'GitHub Releases',
  json_feed: 'JSON Feed',
  webpage: '网页变更',
  ftc_gm: 'FTC 旧版（已移除）',
};
const sourceColors = {
  ftc_rules: 'green',
  frc_rules: 'orange',
  rss: 'indigo',
  github_releases: 'purple',
  json_feed: 'cyan',
  webpage: 'teal',
  ftc_gm: 'grey',
};
const sourceOptions = [
  { title: 'FTC 规则版本更新（官方 HTML）', value: 'ftc_rules' },
  { title: 'FRC 规则版本更新（HTML 优先 / PDF 回退）', value: 'frc_rules' },
  { title: 'RSS / Atom', value: 'rss' },
  { title: 'GitHub Releases', value: 'github_releases' },
  { title: 'JSON Feed (1.0/1.1)', value: 'json_feed' },
  { title: '网页变更（CSS 选择器）', value: 'webpage' },
];
const cardColors = {
  blue: '#3370ff', orange: '#ff8800', indigo: '#5b5fc7', green: '#00a870',
  red: '#f54a45', turquoise: '#00b8a9', wathet: '#5bc0de', violet: '#7c4dff', grey: '#8f959e',
};

const activeSubs = computed(() => state.subscriptions.filter((s) => s.enabled).length);
const trippedCount = computed(() => state.delivery_states.filter((d) => d.tripped).length);

async function loadState() {
  refreshing.value = true;
  try {
    const data = await apiGet('state');
    state.plugin = data.plugin || state.plugin;
    state.version = data.version || state.version;
    state.configured = data.configured || {};
    state.presets = data.presets || [];
    state.subscriptions = data.subscriptions || [];
    state.delivery_states = data.delivery_states || [];
    state.history = data.history || [];
    state.rule_sources = data.rule_sources || [];
    state.feed_sources = data.feed_sources || [];
    bridgeError.value = '';
  } catch (error) {
    bridgeError.value = error?.message || String(error);
  } finally {
    loading.value = false;
    refreshing.value = false;
  }
}

function fmtTs(ts) {
  if (!ts) return '从未';
  const d = new Date(Number(ts) * 1000);
  return Number.isNaN(d.getTime()) ? '未知' : d.toLocaleString('zh-CN', { hour12: false });
}

function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

const editDialog = reactive({
  open: false, isNew: true, saving: false,
  form: {
    id: null, source_type: 'ftc_rules', url: '', name: '', css_selector: '',
    umo: '', include_keywords: '', exclude_keywords: '', poll_interval_minutes: '',
    summary_enabled: true, enabled: true,
  },
});

function openNew() {
  Object.assign(editDialog, {
    open: true, isNew: true,
    form: {
      id: null, source_type: 'ftc_rules', url: '', name: '', css_selector: '',
      umo: '', include_keywords: '', exclude_keywords: '', poll_interval_minutes: '',
      summary_enabled: true, enabled: true,
    },
  });
}

function applyPreset(preset) {
  editDialog.form.source_type = preset.source_type;
  editDialog.form.url = preset.url || '';
  editDialog.form.name = preset.name || '';
  if (preset.source_type !== 'webpage') editDialog.form.css_selector = '';
}

function openEdit(sub) {
  Object.assign(editDialog, {
    open: true, isNew: false,
    form: {
      id: sub.id,
      source_type: sub.source_type,
      url: sub.url,
      name: sub.name || '',
      css_selector: sub.css_selector || '',
      umo: sub.umo_masked || '',
      include_keywords: (sub.include_keywords || []).join(', '),
      exclude_keywords: (sub.exclude_keywords || []).join(', '),
      poll_interval_minutes: sub.poll_interval_minutes ? String(sub.poll_interval_minutes) : '',
      summary_enabled: !!sub.summary_enabled,
      enabled: !!sub.enabled,
    },
  });
}

function onTypeChange() {
  if (['ftc_rules', 'frc_rules'].includes(editDialog.form.source_type)) {
    editDialog.form.url = '';
    editDialog.form.css_selector = '';
  } else if (editDialog.form.source_type !== 'webpage') {
    editDialog.form.css_selector = '';
  }
}

async function saveSubscription() {
  const f = editDialog.form;
  if (!['ftc_rules', 'frc_rules', 'github_releases'].includes(f.source_type) && !/^https?:\/\//i.test(f.url || '')) {
    notify('请填写 http(s) 开头的 URL', 'error');
    return;
  }
  if (f.source_type === 'github_releases' && !(f.url || '').trim()) {
    notify('请填写 owner/repo 或 GitHub 仓库 URL', 'error');
    return;
  }
  if (editDialog.isNew && (!f.umo || f.umo.split(':').length < 3)) {
    notify('UMO 格式应类似 aiocqhttp:GroupMessage:123456', 'error');
    return;
  }
  editDialog.saving = true;
  try {
    const payload = {
      id: f.id,
      source_type: f.source_type,
      url: ['ftc_rules', 'frc_rules'].includes(f.source_type) ? '' : (f.url || ''),
      name: f.name || '',
      css_selector: f.source_type === 'webpage' ? (f.css_selector || '') : '',
      umo: editDialog.isNew ? (f.umo || '') : '',
      include_keywords: f.include_keywords || '',
      exclude_keywords: f.exclude_keywords || '',
      poll_interval_minutes: (f.poll_interval_minutes || '').trim() ? Number(f.poll_interval_minutes) : null,
      summary_enabled: !!f.summary_enabled,
      enabled: !!f.enabled,
    };
    await apiPost('subscriptions/save', payload);
    editDialog.open = false;
    notify(editDialog.isNew ? '已新增订阅' : '已保存订阅');
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    editDialog.saving = false;
  }
}

const deleteDialog = reactive({ open: false, sub: null, deleting: false });
function askDelete(sub) { deleteDialog.sub = sub; deleteDialog.open = true; }
async function confirmDelete() {
  if (!deleteDialog.sub) return;
  deleteDialog.deleting = true;
  try {
    await apiPost('subscriptions/delete', { id: deleteDialog.sub.id });
    deleteDialog.open = false;
    notify(`已删除订阅 #${deleteDialog.sub.id}`);
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    deleteDialog.deleting = false;
  }
}

async function toggleField(sub, field) {
  const value = !sub[field];
  try {
    await apiPost('subscriptions/toggle', { id: sub.id, field, value });
    sub[field] = value;
    notify(`${field === 'enabled' ? '启停状态' : '摘要开关'}已更新`);
  } catch (error) {
    notify(error?.message || String(error), 'error');
  }
}

const busyId = ref(null);
async function triggerSub(sub) {
  busyId.value = sub.id;
  try {
    const res = await apiPost('trigger', { id: sub.id });
    const st = res.stats || {};
    notify(`检查完成：新推送 ${st.sent_items || 0} 条，过滤 ${st.filtered_items || 0} 条，失败 ${st.failed_sends || 0} 条`, (st.errors && st.errors.length) ? 'warning' : 'success');
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    busyId.value = null;
  }
}

const busyFeedKey = ref('');
async function triggerFeedSource(fs) {
  busyFeedKey.value = fs.source_key;
  try {
    const res = await apiPost('trigger', { source_key: fs.source_key });
    const st = res.stats || {};
    notify(`${fs.name} 检查完成：基线 ${st.seeded_items || 0} 条，新推送 ${st.sent_items || 0} 条，过滤 ${st.filtered_items || 0} 条，失败 ${st.failed_sends || 0} 条`, (st.errors && st.errors.length) ? 'warning' : 'success');
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    busyFeedKey.value = '';
  }
}

function editFeedSource(fs) {
  const sub = state.subscriptions.find((s) => s.id === fs.primary_sub_id);
  if (sub) {
    openEdit(sub);
  } else {
    tab.value = 'subs';
  }
}

const feedHistoryDlg = reactive({
  open: false,
  loading: false,
  analyzingId: '',
  comparing: false,
  source: null,
  query: '',
  items: [],
  selectedIds: [],
  compareReport: '',
  compareUsedAi: false,
  compareCount: 0,
  error: '',
});

async function loadFeedHistory() {
  if (!feedHistoryDlg.source) return;
  feedHistoryDlg.loading = true;
  feedHistoryDlg.error = '';
  try {
    const res = await apiGet('feed_history', {
      source_key: feedHistoryDlg.source.source_key,
      query: (feedHistoryDlg.query || '').trim(),
      limit: 80,
    });
    feedHistoryDlg.items = res.items || [];
    const valid = new Set(feedHistoryDlg.items.map((it) => it.item_id));
    feedHistoryDlg.selectedIds = feedHistoryDlg.selectedIds.filter((id) => valid.has(id));
  } catch (error) {
    feedHistoryDlg.error = error?.message || String(error);
  } finally {
    feedHistoryDlg.loading = false;
  }
}

async function openFeedHistory(fs) {
  feedHistoryDlg.source = fs;
  feedHistoryDlg.query = '';
  feedHistoryDlg.items = [];
  feedHistoryDlg.selectedIds = [];
  feedHistoryDlg.compareReport = '';
  feedHistoryDlg.compareUsedAi = false;
  feedHistoryDlg.compareCount = 0;
  feedHistoryDlg.error = '';
  feedHistoryDlg.open = true;
  await loadFeedHistory();
}

function toggleSelectFeedItem(itemId) {
  const idx = feedHistoryDlg.selectedIds.indexOf(itemId);
  if (idx >= 0) {
    feedHistoryDlg.selectedIds.splice(idx, 1);
  } else {
    feedHistoryDlg.selectedIds.push(itemId);
  }
}

async function analyzeFeedItem(item, force = false) {
  if (!feedHistoryDlg.source) return;
  feedHistoryDlg.analyzingId = item.item_id;
  try {
    const res = await apiPost('feed_analyze_item', {
      source_key: feedHistoryDlg.source.source_key,
      item_id: item.item_id,
      force: !!force,
    });
    if (res.item) {
      const idx = feedHistoryDlg.items.findIndex((x) => x.item_id === item.item_id);
      if (idx >= 0) feedHistoryDlg.items[idx] = res.item;
    }
    notify(res.cached ? '已加载本地缓存 AI 摘要' : '已完成 AI 摘要并落库缓存');
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    feedHistoryDlg.analyzingId = '';
  }
}

async function runFeedCompare(useSelected = true) {
  if (!feedHistoryDlg.source) return;
  feedHistoryDlg.comparing = true;
  feedHistoryDlg.error = '';
  try {
    const body = {
      source_key: feedHistoryDlg.source.source_key,
      focus_query: (feedHistoryDlg.query || '').trim(),
    };
    if (useSelected && feedHistoryDlg.selectedIds.length >= 2) {
      body.item_ids = [...feedHistoryDlg.selectedIds];
    } else {
      body.recent_count = 5;
    }
    const res = await apiPost('feed_compare', body);
    feedHistoryDlg.compareReport = res.report || '';
    feedHistoryDlg.compareUsedAi = !!res.used_ai;
    feedHistoryDlg.compareCount = res.item_count || 0;
    notify(`已生成 ${feedHistoryDlg.compareCount} 条目的演进对比报告`);
  } catch (error) {
    feedHistoryDlg.error = error?.message || String(error);
    notify(feedHistoryDlg.error, 'error');
  } finally {
    feedHistoryDlg.comparing = false;
  }
}

async function copyCompareReport() {
  if (!feedHistoryDlg.compareReport) return;
  try {
    await navigator.clipboard.writeText(feedHistoryDlg.compareReport);
    notify('已复制对比报告到剪贴板');
  } catch {
    notify('浏览器限制自动复制，请手动全选复制', 'warning');
  }
}

const storage = reactive({
  loading: false,
  error: '',
  seen_retention_days: 90,
  total_bytes: 0,
  db: null,
  rules: null,
  pruneDays: 90,
});

async function loadStorage() {
  storage.loading = true;
  storage.error = '';
  try {
    const res = await apiGet('storage');
    storage.seen_retention_days = res.seen_retention_days || 90;
    if (!storage.pruneDays) storage.pruneDays = storage.seen_retention_days;
    storage.total_bytes = res.total_bytes || 0;
    storage.db = res.db || null;
    storage.rules = res.rules || null;
  } catch (error) {
    storage.error = error?.message || String(error);
  } finally {
    storage.loading = false;
  }
}

const storageConfirm = reactive({
  open: false,
  busy: false,
  title: '',
  detail: '',
  endpoint: 'storage/action',
  payload: {},
  successText: '',
});

function askStorageAction({ title, detail, endpoint = 'storage/action', payload = {}, successText = '存储维护操作已完成' }) {
  storageConfirm.title = title;
  storageConfirm.detail = detail;
  storageConfirm.endpoint = endpoint;
  storageConfirm.payload = JSON.parse(JSON.stringify(payload));
  storageConfirm.successText = successText;
  storageConfirm.open = true;
}

async function runStorageConfirm() {
  storageConfirm.busy = true;
  try {
    const res = await apiPost(storageConfirm.endpoint, JSON.parse(JSON.stringify(storageConfirm.payload)));
    storageConfirm.open = false;
    let extra = '';
    if (res.action === 'vacuum') {
      extra = `（回收 ${fmtBytes(res.reclaimed_bytes || 0)}，当前 ${fmtBytes(res.bytes_after || 0)}）`;
    } else if (typeof res.cleared === 'number') {
      extra = `（清理 ${res.cleared} 条）`;
    } else if (typeof res.deleted === 'number') {
      extra = `（移除 ${res.deleted} 条）`;
    } else if (typeof res.seen_deleted === 'number') {
      extra = `（移除历史 ${res.seen_deleted} 条、投递记录 ${res.delivered_deleted || 0} 条）`;
    } else if (res.action === 'clean_orphans') {
      extra = `（历史 ${res.seen_items || 0} / 快照 ${res.source_snapshots || 0} / 状态 ${res.source_fetch_state || 0}）`;
    } else if (res.action === 'reset_source_baseline') {
      extra = `（已重置 ${res.subscriptions_reset || 0} 项订阅，下次轮询将静默重建基线）`;
    }
    notify(`${storageConfirm.successText}${extra}`);
    await Promise.all([loadStorage(), loadState()]);
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    storageConfirm.busy = false;
  }
}

async function refreshAll() {
  await loadState();
  if (tab.value === 'storage') {
    await loadStorage();
  }
}

const busyRuleKey = ref('');
async function triggerRuleSource(rs) {
  busyRuleKey.value = `check:${rs.key}`;
  try {
    const res = await apiPost('trigger', { source_key: rs.key });
    const st = res.stats || {};
    notify(`${rs.label} 检查完成：新基线 ${st.rule_baselines || 0}，差异 ${st.rule_updates_detected || 0}，推送 ${st.rule_notifications_sent || 0}`, (st.errors && st.errors.length) ? 'warning' : 'success');
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    busyRuleKey.value = '';
  }
}

async function backfillRuleSource(rs) {
  busyRuleKey.value = `backfill:${rs.key}`;
  try {
    const res = await apiPost('rule_backfill', { source_key: rs.key, with_ai: false });
    notify(`${rs.label} 往期 TU 回溯完成：新增归档 ${res.archived || 0} 期，跳过已有 ${res.skipped || 0} 期，失败 ${res.failed || 0} 期`, res.failed ? 'warning' : 'success');
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    busyRuleKey.value = '';
  }
}

const preview = reactive({ open: false, loading: false, subName: '', text: '', card: null, empty: false, message: '' });
async function openPreview(sub) {
  preview.open = true; preview.loading = true; preview.card = null; preview.text = ''; preview.empty = false; preview.message = '';
  preview.subName = sub.name || sub.source_key;
  try {
    const res = await apiPost('preview', { id: sub.id });
    preview.card = res.card || null;
    preview.text = res.text || '';
    preview.empty = !!res.empty;
    preview.message = res.message || '';
  } catch (error) {
    preview.message = error?.message || String(error);
    preview.empty = true;
  } finally {
    preview.loading = false;
  }
}
const previewElements = computed(() => preview.card?.body?.elements || []);
const previewTemplate = computed(() => preview.card?.header?.template || 'blue');
const previewColor = computed(() => cardColors[previewTemplate.value] || cardColors.blue);
function buttonColumns(el) {
  return (el?.columns || []).flatMap((c) => (c.elements || []).filter((e) => e.tag === 'button'));
}

const ruleDiff = reactive({ open: false, loading: false, title: '', markdown: '', found: false, mode: 'diff', pdfUrl: '', message: '' });
async function openRuleDiff(rs, filename = '', season = '') {
  ruleDiff.open = true; ruleDiff.loading = true;
  ruleDiff.title = filename ? `${rs.label} (${filename})` : (season ? `${rs.label} · ${season}` : rs.label);
  ruleDiff.markdown = ''; ruleDiff.found = false; ruleDiff.mode = 'diff'; ruleDiff.pdfUrl = ''; ruleDiff.message = '';
  try {
    const params = { source_key: rs.key };
    if (filename) params.filename = filename;
    if (season) params.season = season;
    const res = await apiGet('rule_diff', params);
    ruleDiff.found = !!res.found;
    ruleDiff.mode = res.mode || 'diff';
    ruleDiff.pdfUrl = res.pdf_url || '';
    if (res.filename && !filename) ruleDiff.title = `${rs.label} · ${res.filename}`;
    ruleDiff.markdown = res.markdown || '';
    ruleDiff.message = res.found ? '' : '还没有可查看的规则差异或官方 TU 归档（可先点「回溯往期 TU」补齐）。';
  } catch (error) {
    ruleDiff.message = error?.message || String(error);
  } finally {
    ruleDiff.loading = false;
  }
}

const timelineDlg = reactive({
  open: false, loading: false, analyzingVer: '', deletingSeason: false, source: null,
  season: '', seasons: [], query: '', timeline: [], hits: [], history_versions: [], error: '',
});

const seasonSelectItems = computed(() => [
  { title: '当前赛季', value: '' },
  ...(timelineDlg.seasons || []).map((s) => ({
    title: `旧赛季 · ${s.season}（归档 ${s.tu_archive_count || 0} 期 / 差异 ${s.diff_count || 0} 份）`,
    value: s.season,
  })),
]);

async function loadTimeline() {
  if (!timelineDlg.source) return;
  timelineDlg.loading = true;
  timelineDlg.error = '';
  try {
    const params = {
      source_key: timelineDlg.source.key,
      query: (timelineDlg.query || '').trim(),
    };
    if (timelineDlg.season) params.season = timelineDlg.season;
    const res = await apiGet('rule_timeline', params);
    timelineDlg.seasons = res.seasons || [];
    timelineDlg.timeline = res.timeline || [];
    timelineDlg.hits = res.hits || [];
    timelineDlg.history_versions = res.history_versions || [];
  } catch (error) {
    timelineDlg.error = error?.message || String(error);
  } finally {
    timelineDlg.loading = false;
  }
}

async function openTimeline(rs) {
  timelineDlg.source = rs;
  timelineDlg.season = '';
  timelineDlg.seasons = rs.seasons || [];
  timelineDlg.query = '';
  timelineDlg.open = true;
  await loadTimeline();
}

async function deleteArchivedSeason() {
  if (!timelineDlg.source || !timelineDlg.season) return;
  timelineDlg.deletingSeason = true;
  try {
    const target = timelineDlg.season;
    await apiPost('rule_season_delete', { source_key: timelineDlg.source.key, season: target });
    notify(`已删除旧赛季归档：${target}`);
    timelineDlg.season = '';
    await loadTimeline();
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    timelineDlg.deletingSeason = false;
  }
}

async function analyzeTu(version) {
  if (!timelineDlg.source) return;
  timelineDlg.analyzingVer = version;
  try {
    await apiPost('rule_analyze_tu', { source_key: timelineDlg.source.key, version });
    notify(`已完成 ${version} 摘要分析并缓存`);
    await loadTimeline();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  } finally {
    timelineDlg.analyzingVer = '';
  }
}

async function resetSub(sub) {
  try {
    const res = await apiPost('reset', { id: sub.id });
    notify(`已复位该目标熔断状态（清理 ${res.reset || 0} 条）`);
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  }
}
async function resetAll() {
  try {
    const res = await apiPost('reset', { all: true });
    notify(`已复位全部熔断状态（清理 ${res.reset || 0} 条）`);
    await loadState();
  } catch (error) {
    notify(error?.message || String(error), 'error');
  }
}

function syncThemeFromContext(ctx) {
  const isDark = typeof ctx?.isDark === 'boolean' ? ctx.isDark : document.documentElement.getAttribute('data-theme') === 'dark';
  const targetName = isDark ? 'astrbotDark' : 'astrbotLight';
  theme.global.name.value = targetName;
  const target = theme.themes.value[targetName];
  if (!target) return;
  const style = getComputedStyle(document.documentElement);
  const readVar = (name) => style.getPropertyValue(`--astrbot-color-${name}`).trim();
  const c = ctx?.themeColors || {};
  const primary = c.primary || readVar('primary');
  const secondary = c.secondary || readVar('secondary');
  const background = c.background || readVar('background');
  const surface = c.surface || readVar('surface');
  const error = c.error || readVar('error');
  if (primary) target.colors.primary = primary;
  if (secondary) target.colors.secondary = secondary;
  if (background) target.colors.background = background;
  if (surface) target.colors.surface = surface;
  if (error) target.colors.error = error;
}

onMounted(async () => {
  offContext = onBridgeContext(syncThemeFromContext);
  try {
    const ctx = await waitBridgeReady();
    if (ctx) syncThemeFromContext(ctx);
  } catch {
    // bridge context is optional
  }
  await loadState();
});
onBeforeUnmount(() => offContext());
</script>

<template>
  <v-app>
    <v-main>
      <v-container fluid class="pa-4 pa-md-6" style="max-width: 1440px">
        <div class="d-flex flex-wrap align-center ga-3 mb-4">
          <div>
            <div class="text-h5 font-weight-bold">更新监控控制台 <v-chip size="x-small" color="primary" variant="tonal" class="ml-1">v{{ state.version }}</v-chip></div>
            <div class="text-caption text-medium-emphasis">FTC / FRC 官方 HTML 规则演变对比、往期 TU 回溯 · RSS / GitHub Releases / JSON Feed / 网页监控</div>
          </div>
          <v-spacer />
          <v-chip color="primary" variant="tonal" size="small">订阅 {{ state.subscriptions.length }} · 启用 {{ activeSubs }}</v-chip>
          <v-chip v-if="state.configured.quiet_hours_enabled" :color="state.configured.in_quiet_hours ? 'indigo' : 'grey'" variant="tonal" size="small">
            免打扰 {{ state.configured.quiet_hours_start }}–{{ state.configured.quiet_hours_end }}
            <span v-if="state.configured.quiet_queue_count"> · 暂存 {{ state.configured.quiet_queue_count }}</span>
          </v-chip>
          <v-chip v-if="trippedCount" color="error" variant="tonal" size="small">熔断 {{ trippedCount }}</v-chip>
          <v-btn variant="tonal" prepend-icon="mdi-refresh" :loading="refreshing || storage.loading" @click="refreshAll">刷新</v-btn>
          <v-btn color="primary" prepend-icon="mdi-plus" @click="openNew">新增订阅</v-btn>
        </div>

        <v-alert v-if="bridgeError" type="error" variant="tonal" class="mb-4" :text="bridgeError" />
        <v-progress-linear v-if="loading" indeterminate color="primary" class="mb-4" />

        <v-tabs v-model="tab" color="primary" class="mb-3" @update:model-value="(v) => { if (v === 'storage') loadStorage(); }">
          <v-tab value="rules"><v-icon start>mdi-view-dashboard-outline</v-icon>监控总览</v-tab>
          <v-tab value="subs"><v-icon start>mdi-rss</v-icon>订阅管理</v-tab>
          <v-tab value="health"><v-icon start>mdi-heart-pulse</v-icon>投递状态与历史</v-tab>
          <v-tab value="storage"><v-icon start>mdi-database-cog-outline</v-icon>本地存储</v-tab>
        </v-tabs>

        <v-window v-model="tab">
          <v-window-item value="rules">
            <v-alert type="info" variant="tonal" class="mb-4" text="FTC 抓取官方 HTML（cm-html），FRC 优先探测 HTML 并在缺失或滞后时自动回退 PDF。跨格式切换与首次基线均静默；赛季中途可点「回溯往期 TU」一键归档历史 Team Update（默认不刷群、不批量调 AI）。" />
            <v-row dense>
              <v-col v-for="rs in state.rule_sources" :key="rs.key" cols="12" md="6">
                <v-card>
                  <v-card-text>
                    <div class="d-flex flex-wrap align-center ga-2 mb-2">
                      <div class="text-h6">{{ rs.label }}</div>
                      <v-chip size="x-small" :color="rs.enabled ? 'success' : 'grey'" variant="tonal">{{ rs.enabled ? '已启用' : '已关闭' }}</v-chip>
                      <v-chip v-if="rs.current_format" size="x-small" :color="rs.current_format === 'html' ? 'teal' : 'amber'" variant="flat">{{ rs.current_format.toUpperCase() }}</v-chip>
                    </div>
                    <div class="d-flex flex-wrap ga-2 mb-3">
                      <v-chip size="small" variant="tonal" color="primary">当前版：{{ rs.current_version || '尚无基线' }}</v-chip>
                      <v-chip size="small" variant="tonal">
                        {{ rs.previous_version ? `上一版：${rs.previous_version}` : (rs.current_version ? '基线版（待下期更新）' : '上一版：无') }}
                      </v-chip>
                      <v-chip size="small" variant="tonal" color="secondary">差异 {{ rs.diff_count || 0 }} 份 · 已归档 {{ rs.tu_archive_count || 0 }} 期</v-chip>
                      <v-chip v-if="rs.seasons?.length" size="small" variant="outlined">旧赛季 {{ rs.seasons.length }}</v-chip>
                      <v-chip v-if="rs.pending_version" size="small" variant="tonal" color="warning">待投递：{{ rs.pending_from_version }} → {{ rs.pending_version }}</v-chip>
                    </div>
                    <div class="d-flex flex-wrap ga-2 mb-2">
                      <v-btn size="small" variant="tonal" prepend-icon="mdi-timeline-text-outline" @click="openTimeline(rs)">时间线与规则搜索</v-btn>
                      <v-btn size="small" variant="tonal" prepend-icon="mdi-file-compare" @click="openRuleDiff(rs)">最近差异</v-btn>
                      <v-btn size="small" variant="tonal" color="secondary" prepend-icon="mdi-history" :loading="busyRuleKey === `backfill:${rs.key}`" @click="backfillRuleSource(rs)">回溯往期 TU</v-btn>
                      <v-btn size="small" variant="tonal" color="primary" prepend-icon="mdi-play" :loading="busyRuleKey === `check:${rs.key}`" @click="triggerRuleSource(rs)">立即检查</v-btn>
                    </div>
                    <div class="d-flex flex-wrap align-center ga-3 text-caption text-medium-emphasis">
                      <span>上次检查：{{ fmtTs(rs.last_checked_at) }}</span>
                      <a v-if="rs.manual_url" :href="rs.manual_url" target="_blank" rel="noopener noreferrer">新版手册</a>
                      <a v-if="rs.tu_pdf_url" :href="rs.tu_pdf_url" target="_blank" rel="noopener noreferrer">当期官方 TU PDF</a>
                    </div>
                    <div v-if="rs.last_error" class="text-caption text-error mt-1">{{ rs.last_error }}</div>
                  </v-card-text>
                </v-card>
              </v-col>
            </v-row>

            <div class="d-flex align-center ga-2 mt-6 mb-3">
              <div class="text-subtitle-1 font-weight-bold">其他监控源</div>
              <v-chip size="x-small" variant="tonal" color="primary">{{ state.feed_sources.length }} 项</v-chip>
              <span class="text-caption text-medium-emphasis">GitHub Releases / RSS / JSON Feed / 网页变更</span>
            </div>
            <v-alert v-if="!state.feed_sources.length" type="info" variant="tonal" density="compact" text="暂未添加其他监控源，点击右上角「新增订阅」可添加 GitHub Releases、RSS、JSON Feed 或网页监控。" />
            <v-row v-else dense>
              <v-col v-for="fs in state.feed_sources" :key="fs.source_key" cols="12" md="6">
                <v-card>
                  <v-card-text>
                    <div class="d-flex flex-wrap align-center ga-2 mb-2">
                      <div class="text-h6">{{ fs.name }}</div>
                      <v-chip size="x-small" :color="fs.enabled ? 'success' : 'grey'" variant="tonal">{{ fs.enabled ? '已启用' : '已关闭' }}</v-chip>
                      <v-chip size="x-small" :color="sourceColors[fs.source_type] || 'grey'" variant="flat">{{ sourceLabels[fs.source_type] || fs.source_type }}</v-chip>
                    </div>
                    <div class="d-flex flex-wrap ga-2 mb-3">
                      <v-chip size="small" variant="tonal" color="primary">
                        {{ fs.latest_item?.version ? `最新：${fs.latest_item.version}` : (fs.latest_item ? '已抓取最新条目' : '待首次检查') }}
                      </v-chip>
                      <v-chip size="small" variant="tonal" :color="fs.baseline_seeded ? 'success' : 'warning'">
                        {{ fs.baseline_seeded ? '已建基线' : '待建基线' }}
                      </v-chip>
                      <v-chip size="small" variant="tonal" color="secondary">
                        历史 {{ fs.item_count || 0 }} 条 · AI 摘要 {{ fs.ai_cache_count || 0 }} 条 · 订阅 {{ fs.enabled_sub_count }} / {{ fs.sub_count }}
                      </v-chip>
                      <v-chip v-if="fs.css_selector" size="small" variant="outlined">选择器：{{ fs.css_selector }}</v-chip>
                    </div>
                    <div v-if="fs.latest_item" class="text-body-2 mb-3 text-truncate" :title="fs.latest_item.title">
                      <span class="text-medium-emphasis">最新条目：</span>
                      <a v-if="fs.latest_item.url" :href="fs.latest_item.url" target="_blank" rel="noopener noreferrer">{{ fs.latest_item.title || fs.latest_item.url }}</a>
                      <span v-else>{{ fs.latest_item.title }}</span>
                      <span v-if="fs.latest_item.published_at" class="text-caption text-medium-emphasis ml-2">{{ fs.latest_item.published_at }}</span>
                    </div>
                    <div class="d-flex flex-wrap ga-2 mb-2">
                      <v-btn size="small" variant="tonal" prepend-icon="mdi-timeline-text-outline" @click="openFeedHistory(fs)">历史与 AI 分析</v-btn>
                      <v-btn size="small" variant="tonal" prepend-icon="mdi-card-text-outline" @click="openPreview({ id: fs.primary_sub_id, name: fs.name, source_key: fs.source_key })">预览飞书卡片</v-btn>
                      <v-btn size="small" variant="tonal" color="primary" prepend-icon="mdi-play" :loading="busyFeedKey === fs.source_key" @click="triggerFeedSource(fs)">立即检查</v-btn>
                      <v-btn size="small" variant="tonal" prepend-icon="mdi-pencil-outline" @click="editFeedSource(fs)">编辑订阅</v-btn>
                    </div>
                    <div class="d-flex flex-wrap align-center ga-3 text-caption text-medium-emphasis">
                      <span>上次检查：{{ fmtTs(fs.last_checked_at) }}</span>
                      <a v-if="fs.url" :href="fs.url" target="_blank" rel="noopener noreferrer" class="text-truncate" style="max-width: 340px">{{ fs.url }}</a>
                    </div>
                    <div v-if="fs.last_error" class="text-caption text-error mt-1">{{ fs.last_error }}</div>
                  </v-card-text>
                </v-card>
              </v-col>
            </v-row>
          </v-window-item>

          <v-window-item value="subs">
            <v-card>
              <v-table density="comfortable" hover>
                <thead>
                  <tr>
                    <th style="width: 56px">#</th>
                    <th>名称 / 来源 / 过滤</th>
                    <th>目标（脱敏）</th>
                    <th>启用</th>
                    <th>LLM 摘要</th>
                    <th>状态</th>
                    <th style="min-width: 240px">操作</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="!state.subscriptions.length">
                    <td colspan="7" class="text-center text-medium-emphasis py-8">还没有订阅，点击右上角「新增订阅」。</td>
                  </tr>
                  <tr v-for="sub in state.subscriptions" :key="sub.id">
                    <td>{{ sub.id }}</td>
                    <td style="min-width: 240px">
                      <div class="font-weight-medium">{{ sub.name || sub.source_key }}</div>
                      <div class="d-flex flex-wrap ga-1 my-1">
                        <v-chip size="x-small" :color="sourceColors[sub.source_type] || 'grey'" variant="tonal">{{ sourceLabels[sub.source_type] || sub.source_type }}</v-chip>
                        <v-chip v-if="sub.poll_interval_minutes" size="x-small" variant="outlined">间隔 {{ sub.poll_interval_minutes }}m</v-chip>
                        <v-chip v-if="sub.include_keywords?.length" size="x-small" color="success" variant="outlined">白名单 {{ sub.include_keywords.length }}</v-chip>
                        <v-chip v-if="sub.exclude_keywords?.length" size="x-small" color="error" variant="outlined">黑名单 {{ sub.exclude_keywords.length }}</v-chip>
                      </div>
                      <div class="text-caption text-medium-emphasis text-truncate" style="max-width: 360px" :title="sub.url">{{ sub.url }}</div>
                      <div v-if="sub.css_selector" class="text-caption">选择器：<code>{{ sub.css_selector }}</code></div>
                    </td>
                    <td class="text-caption">{{ sub.umo_masked }}</td>
                    <td><v-switch :model-value="sub.enabled" color="primary" density="compact" hide-details @update:model-value="toggleField(sub, 'enabled')" /></td>
                    <td><v-switch :model-value="sub.summary_enabled" color="primary" density="compact" hide-details @update:model-value="toggleField(sub, 'summary_enabled')" /></td>
                    <td style="min-width: 170px">
                      <v-chip size="x-small" :color="sub.baseline_seeded ? 'success' : 'warning'" variant="tonal">{{ sub.baseline_seeded ? '已建基线' : '待建基线' }}</v-chip>
                      <div class="text-caption mt-1">上次：{{ fmtTs(sub.last_checked_at) }}</div>
                      <div v-if="sub.last_error" class="text-caption text-error text-truncate" style="max-width: 220px" :title="sub.last_error">{{ sub.last_error }}</div>
                    </td>
                    <td>
                      <v-btn size="small" variant="text" icon="mdi-pencil" title="编辑" :disabled="sub.source_type === 'ftc_gm'" @click="openEdit(sub)" />
                      <v-btn size="small" variant="text" icon="mdi-eye-outline" title="预览飞书卡片" :disabled="sub.source_type === 'ftc_gm'" @click="openPreview(sub)" />
                      <v-btn size="small" variant="text" icon="mdi-play" title="立即检查并推送" :loading="busyId === sub.id" :disabled="sub.source_type === 'ftc_gm'" @click="triggerSub(sub)" />
                      <v-btn size="small" variant="text" icon="mdi-lock-reset" title="复位该目标熔断/退避" @click="resetSub(sub)" />
                      <v-btn size="small" variant="text" color="error" icon="mdi-delete-outline" title="删除" @click="askDelete(sub)" />
                    </td>
                  </tr>
                </tbody>
              </v-table>
            </v-card>
          </v-window-item>

          <v-window-item value="health">
            <v-card class="mb-4">
              <v-card-title class="d-flex align-center">投递熔断 / 退避状态<v-spacer /><v-btn size="small" variant="tonal" color="warning" @click="resetAll">全部复位</v-btn></v-card-title>
              <v-card-text>
                <div v-if="!state.delivery_states.length" class="text-medium-emphasis">暂无失败记录，所有目标投递正常。</div>
                <v-row v-else dense>
                  <v-col v-for="ds in state.delivery_states" :key="ds.target_masked" cols="12" md="6">
                    <v-card variant="tonal" :color="ds.tripped ? 'error' : (ds.backoff_until * 1000 > Date.now() ? 'warning' : 'success')">
                      <v-card-text>
                        <div class="font-weight-medium">{{ ds.target_masked }}</div>
                        <div class="text-caption">连续失败 {{ ds.consecutive_failures }} 次 · {{ ds.tripped ? '已熔断' : (ds.backoff_until * 1000 > Date.now() ? `退避至 ${fmtTs(ds.backoff_until)}` : '正常') }}</div>
                        <div v-if="ds.last_error" class="text-caption mt-1">{{ ds.last_error }}</div>
                      </v-card-text>
                    </v-card>
                  </v-col>
                </v-row>
              </v-card-text>
            </v-card>

            <v-card>
              <v-card-title>最近投递历史</v-card-title>
              <v-table density="compact">
                <thead><tr><th>投递时间</th><th>订阅</th><th>来源</th><th>标题</th><th>链接</th></tr></thead>
                <tbody>
                  <tr v-if="!state.history.length"><td colspan="5" class="text-center text-medium-emphasis py-6">暂无投递记录。</td></tr>
                  <tr v-for="(row, idx) in state.history" :key="idx">
                    <td class="text-no-wrap">{{ fmtTs(row.delivered_at) }}</td>
                    <td>{{ row.sub_name }}<div class="text-caption text-medium-emphasis">{{ row.umo_masked }}</div></td>
                    <td><v-chip size="x-small" variant="tonal" :color="sourceColors[row.source_type] || 'grey'">{{ sourceLabels[row.source_type] || row.source_type }}</v-chip></td>
                    <td>{{ row.title || row.item_id }}</td>
                    <td><a v-if="row.url" :href="row.url" target="_blank" rel="noopener noreferrer">打开</a></td>
                  </tr>
                </tbody>
              </v-table>
            </v-card>
          </v-window-item>

          <v-window-item value="storage">
            <v-alert v-if="storage.error" type="error" variant="tonal" class="mb-4" :text="storage.error" />
            <v-progress-linear v-if="storage.loading" indeterminate color="primary" class="mb-4" />
            <v-alert type="info" variant="tonal" density="compact" class="mb-4" text="此处所有清理与维护操作均带二次确认，绝不会删除生效中的订阅配置或当前赛季 FTC/FRC 规则基线；重置单个非规则源基线后，下次检查会静默重建基线，不会向群里刷屏。" />

            <v-row v-if="storage.db && storage.rules" dense class="mb-4">
              <v-col cols="12" sm="6" md="3">
                <v-card variant="tonal" color="primary">
                  <v-card-text>
                    <div class="text-caption">本地存储总占用</div>
                    <div class="text-h5 font-weight-bold">{{ fmtBytes(storage.total_bytes) }}</div>
                    <div class="text-caption mt-1">DB + 规则引擎文件</div>
                  </v-card-text>
                </v-card>
              </v-col>
              <v-col cols="12" sm="6" md="3">
                <v-card variant="tonal">
                  <v-card-text>
                    <div class="text-caption">SQLite 数据库（{{ storage.db.db_filename }}）</div>
                    <div class="text-h5 font-weight-bold">{{ fmtBytes(storage.db.db_bytes) }}</div>
                    <div class="text-caption mt-1">历史条目 {{ storage.db.counts.seen_items }} · AI 缓存 {{ storage.db.counts.seen_items_with_ai }}</div>
                  </v-card-text>
                </v-card>
              </v-col>
              <v-col cols="12" sm="6" md="3">
                <v-card variant="tonal">
                  <v-card-text>
                    <div class="text-caption">规则引擎目录（rule_versions）</div>
                    <div class="text-h5 font-weight-bold">{{ fmtBytes(storage.rules.total_bytes) }}</div>
                    <div class="text-caption mt-1">{{ storage.rules.total_files }} 个文件 · TU AI 缓存 {{ storage.rules.total_tu_ai_cache }} 期</div>
                  </v-card-text>
                </v-card>
              </v-col>
              <v-col cols="12" sm="6" md="3">
                <v-card variant="tonal" :color="storage.db.orphan_source_count ? 'warning' : 'success'">
                  <v-card-text>
                    <div class="text-caption">待维护项</div>
                    <div class="text-h5 font-weight-bold">孤儿源 {{ storage.db.orphan_source_count }}</div>
                    <div class="text-caption mt-1">静默暂存队列 {{ storage.db.counts.quiet_queue }} 条 · 自动保留 {{ storage.seen_retention_days }} 天</div>
                  </v-card-text>
                </v-card>
              </v-col>
            </v-row>

            <v-card v-if="storage.db" class="mb-4">
              <v-card-title class="text-subtitle-1 font-weight-bold">全局安全维护</v-card-title>
              <v-card-text>
                <div class="d-flex flex-wrap align-center ga-2">
                  <v-btn
                    size="small"
                    variant="tonal"
                    prepend-icon="mdi-auto-fix"
                    :disabled="!storage.db.counts.seen_items_with_ai"
                    @click="askStorageAction({
                      title: '清空全部非规则源 AI 摘要缓存',
                      detail: `将清空 ${storage.db.counts.seen_items_with_ai} 条已缓存的非规则源 AI 摘要（保留全部历史条目与原文摘录，后续仍可按需重新生成）。`,
                      payload: { action: 'clear_feed_ai_cache' },
                      successText: '已清空非规则源 AI 摘要缓存',
                    })"
                  >清非规则 AI 缓存 ({{ storage.db.counts.seen_items_with_ai }})</v-btn>
                  <v-btn
                    size="small"
                    variant="tonal"
                    prepend-icon="mdi-book-remove-outline"
                    :disabled="!storage.rules?.total_tu_ai_cache"
                    @click="askStorageAction({
                      title: '清空全部规则 TU AI 摘要缓存',
                      detail: `将清空 ${storage.rules?.total_tu_ai_cache || 0} 期归档 Team Update 的 AI 摘要缓存（保留全部官方 TU 原文与当前规则基线）。`,
                      payload: { action: 'clear_rule_ai_cache' },
                      successText: '已清空规则 TU AI 缓存',
                    })"
                  >清规则 TU AI 缓存 ({{ storage.rules?.total_tu_ai_cache || 0 }})</v-btn>
                  <v-btn
                    size="small"
                    variant="tonal"
                    color="warning"
                    prepend-icon="mdi-broom"
                    :disabled="!storage.db.orphan_source_count"
                    @click="askStorageAction({
                      title: '清理孤儿监控源缓存',
                      detail: `检测到 ${storage.db.orphan_source_count} 个已删除订阅遗留的监控源缓存（seen_items / 快照 / 抓取头），确认后将全部清理，不影响任何生效订阅。`,
                      payload: { action: 'clean_orphans' },
                      successText: '已清理孤儿源缓存',
                    })"
                  >清理孤儿源 ({{ storage.db.orphan_source_count }})</v-btn>
                  <v-btn
                    size="small"
                    variant="tonal"
                    prepend-icon="mdi-bell-sleep-outline"
                    :disabled="!storage.db.counts.quiet_queue"
                    @click="askStorageAction({
                      title: '清空静默暂存队列',
                      detail: `将移除当前暂存的 ${storage.db.counts.quiet_queue} 条免打扰待补发记录。`,
                      payload: { action: 'clear_quiet_queue' },
                      successText: '已清空静默队列',
                    })"
                  >清空静默队列 ({{ storage.db.counts.quiet_queue }})</v-btn>
                  <v-btn
                    size="small"
                    variant="tonal"
                    color="primary"
                    prepend-icon="mdi-database-refresh-outline"
                    @click="askStorageAction({
                      title: 'SQLite VACUUM 回收磁盘空间',
                      detail: '将执行 WAL checkpoint 与 VACUUM 压缩整理数据库文件，不会删除任何业务数据。',
                      payload: { action: 'vacuum' },
                      successText: 'SQLite 空间回收完成',
                    })"
                  >VACUUM 回收空间</v-btn>
                </div>
                <div class="d-flex flex-wrap align-center ga-2 mt-3">
                  <v-text-field
                    v-model.number="storage.pruneDays"
                    label="清理早于 N 天的历史条目"
                    type="number"
                    min="1"
                    max="3650"
                    density="compact"
                    hide-details
                    style="max-width: 210px"
                  />
                  <v-btn
                    size="small"
                    variant="tonal"
                    color="warning"
                    prepend-icon="mdi-calendar-remove-outline"
                    @click="askStorageAction({
                      title: `清理早于 ${storage.pruneDays || 90} 天的历史条目`,
                      detail: `将删除 seen_items 与 sub_delivered 中超过 ${storage.pruneDays || 90} 天的旧记录，不影响当前订阅配置与规则基线。`,
                      payload: { action: 'prune_seen_items', days: Number(storage.pruneDays || 90) },
                      successText: '过期历史清理完成',
                    })"
                  >执行按天清理</v-btn>
                </div>
              </v-card-text>
            </v-card>

            <v-card v-if="storage.db" class="mb-4">
              <v-card-title class="text-subtitle-1 font-weight-bold">按监控源存储明细（SQLite）</v-card-title>
              <v-table density="compact" hover>
                <thead>
                  <tr>
                    <th>监控源</th>
                    <th>状态</th>
                    <th>历史条目</th>
                    <th>AI 缓存</th>
                    <th>最近入库</th>
                    <th>维护操作</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="!storage.db.per_source?.length">
                    <td colspan="6" class="text-center text-medium-emphasis py-6">暂无本地监控源数据。</td>
                  </tr>
                  <tr v-for="row in storage.db.per_source" :key="row.source_key">
                    <td>
                      <div class="font-weight-medium">{{ row.name }}</div>
                      <div class="text-caption text-medium-emphasis text-truncate" style="max-width: 340px" :title="row.source_key">{{ row.source_key }}</div>
                    </td>
                    <td>
                      <v-chip v-if="row.is_orphan" size="x-small" color="warning" variant="tonal">孤儿缓存</v-chip>
                      <v-chip v-else size="x-small" :color="sourceColors[row.source_type] || 'grey'" variant="tonal">
                        {{ sourceLabels[row.source_type] || row.source_type }} · 订阅 {{ row.sub_count }}
                      </v-chip>
                    </td>
                    <td>{{ row.seen_count }}</td>
                    <td>{{ row.ai_cache_count }}</td>
                    <td class="text-caption text-no-wrap">{{ fmtTs(row.latest_seen_at) }}</td>
                    <td class="text-no-wrap">
                      <v-btn
                        size="x-small"
                        variant="text"
                        :disabled="!row.ai_cache_count"
                        @click="askStorageAction({
                          title: `清空「${row.name}」AI 摘要缓存`,
                          detail: `仅清空该源下 ${row.ai_cache_count} 条 AI 摘要缓存，保留全部历史条目。`,
                          payload: { action: 'clear_feed_ai_cache', source_key: row.source_key },
                          successText: `已清空「${row.name}」AI 缓存`,
                        })"
                      >清 AI</v-btn>
                      <v-btn
                        size="x-small"
                        variant="text"
                        :disabled="row.seen_count <= 20"
                        @click="askStorageAction({
                          title: `裁剪「${row.name}」历史条目`,
                          detail: `当前有 ${row.seen_count} 条历史记录，确认后仅保留最新 20 条，释放多余空间。`,
                          payload: { action: 'trim_source_items', source_key: row.source_key, keep_latest: 20 },
                          successText: `已裁剪「${row.name}」历史`,
                        })"
                      >仅留20条</v-btn>
                      <v-btn
                        v-if="!row.is_orphan && !['ftc_rules', 'frc_rules'].includes(row.source_type)"
                        size="x-small"
                        variant="text"
                        color="warning"
                        @click="askStorageAction({
                          title: `重置「${row.name}」基线与抓取状态`,
                          detail: '将清除该源的 ETag/哈希、快照与已投递游标，并标记为待建基线；下次检查将按静默基线重建，不会向群里刷屏。',
                          payload: { action: 'reset_source_baseline', source_key: row.source_key },
                          successText: `已重置「${row.name}」基线`,
                        })"
                      >重置基线</v-btn>
                    </td>
                  </tr>
                </tbody>
              </v-table>
            </v-card>

            <v-card v-if="storage.rules">
              <v-card-title class="text-subtitle-1 font-weight-bold">规则引擎文件存储（rule_versions）</v-card-title>
              <v-card-text>
                <v-row dense>
                  <v-col v-for="rs in storage.rules.sources" :key="rs.source_key" cols="12" md="6">
                    <v-card variant="outlined">
                      <v-card-text>
                        <div class="d-flex flex-wrap align-center ga-2 mb-2">
                          <div class="font-weight-bold">{{ rs.label }}</div>
                          <v-chip size="x-small" color="success" variant="tonal">受保护当前基线：{{ rs.current_version || '无' }}</v-chip>
                          <v-spacer />
                          <span class="text-caption font-weight-medium">{{ fmtBytes(rs.total_bytes) }}（{{ rs.total_files }} 文件）</span>
                        </div>
                        <div class="text-caption text-medium-emphasis mb-2">
                          历史快照 {{ rs.history_files }} 文件 ({{ fmtBytes(rs.history_bytes) }}) ·
                          差异报告 {{ rs.diff_files }} 文件 ({{ fmtBytes(rs.diff_bytes) }}) ·
                          TU 归档 {{ rs.tu_archive_count }} 期 ({{ fmtBytes(rs.tu_archive_bytes) }}，含 AI 摘要 {{ rs.tu_ai_cache_count }} 期)
                        </div>
                        <div class="d-flex flex-wrap ga-2 mb-2">
                          <v-btn
                            size="x-small"
                            variant="tonal"
                            :disabled="!rs.tu_ai_cache_count"
                            @click="askStorageAction({
                              title: `清空 ${rs.label} 的 TU AI 摘要缓存`,
                              detail: `将清空 ${rs.tu_ai_cache_count} 期归档 TU 的 AI 摘要缓存（保留官方 TU 原文与当前规则基线）。`,
                              payload: { action: 'clear_rule_ai_cache', source_key: rs.source_key },
                              successText: `已清空 ${rs.label} TU AI 缓存`,
                            })"
                          >清 TU AI 缓存 ({{ rs.tu_ai_cache_count }})</v-btn>
                        </div>
                        <div v-if="rs.seasons?.length" class="mt-2">
                          <div class="text-caption font-weight-medium mb-1">已归档旧赛季：</div>
                          <div v-for="s in rs.seasons" :key="s.season" class="d-flex align-center ga-2 py-1">
                            <v-chip size="x-small" variant="outlined">{{ s.season }}</v-chip>
                            <span class="text-caption text-medium-emphasis">TU {{ s.tu_archive_count }} 期 / 差异 {{ s.diff_count }} 份 · {{ fmtBytes(s.bytes) }}</span>
                            <v-spacer />
                            <v-btn
                              size="x-small"
                              variant="text"
                              color="error"
                              @click="askStorageAction({
                                title: `删除旧赛季归档：${s.season}`,
                                detail: `将永久删除 ${rs.label} 下已归档的旧赛季目录「${s.season}」（${fmtBytes(s.bytes)}），不影响当前赛季数据。`,
                                endpoint: 'rule_season_delete',
                                payload: { source_key: rs.source_key, season: s.season },
                                successText: `已删除旧赛季归档 ${s.season}`,
                              })"
                            >删除</v-btn>
                          </div>
                        </div>
                      </v-card-text>
                    </v-card>
                  </v-col>
                </v-row>
              </v-card-text>
            </v-card>
          </v-window-item>
        </v-window>
      </v-container>

      <v-dialog v-model="editDialog.open" max-width="720">
        <v-card :title="editDialog.isNew ? '新增订阅' : `编辑订阅 #${editDialog.form.id}`">
          <v-card-text>
            <div v-if="editDialog.isNew && state.presets.length" class="mb-3">
              <div class="text-caption text-medium-emphasis mb-1">快捷预设（点击一键填充）：</div>
              <div class="d-flex flex-wrap ga-1">
                <v-chip v-for="p in state.presets" :key="p.label" size="small" variant="tonal" color="primary" @click="applyPreset(p)">{{ p.label }}</v-chip>
              </div>
            </div>
            <v-select v-model="editDialog.form.source_type" :items="sourceOptions" item-title="title" item-value="value" label="订阅类型" :disabled="!editDialog.isNew" @update:model-value="onTypeChange" />
            <v-text-field v-model="editDialog.form.name" label="名称（可选）" placeholder="例如：FTC 官方论坛 / WPILib 发版" />
            <v-text-field v-if="!['ftc_rules', 'frc_rules'].includes(editDialog.form.source_type)" v-model="editDialog.form.url" :label="editDialog.form.source_type === 'github_releases' ? 'GitHub 仓库（owner/repo 或 URL）' : 'URL'" :placeholder="editDialog.form.source_type === 'github_releases' ? 'FIRST-Tech-Challenge/FtcRobotController' : 'https://example.com/feed.xml'" />
            <v-alert v-else-if="editDialog.form.source_type === 'ftc_rules'" type="info" variant="tonal" density="compact" class="mb-3" text="FTC Competition Manual 官方 HTML 入口由插件自动发现，无需填写 URL。" />
            <v-alert v-else type="info" variant="tonal" density="compact" class="mb-3" text="FRC Game Manual 由插件自动探测 HTML 并在滞后/缺失时回退 PDF，无需填写 URL。" />
            <v-text-field v-if="editDialog.form.source_type === 'webpage'" v-model="editDialog.form.css_selector" label="CSS 选择器（可选）" placeholder=".news-list 或 #content" />
            <v-text-field v-if="editDialog.isNew" v-model="editDialog.form.umo" label="目标 UMO" placeholder="例如 aiocqhttp:GroupMessage:123456 或 lark:GroupMessage:oc_xxx" />
            <div v-else class="text-caption text-medium-emphasis mb-2">目标（只读）：{{ editDialog.form.umo }}</div>
            <template v-if="!['ftc_rules', 'frc_rules'].includes(editDialog.form.source_type)">
              <v-row dense>
                <v-col cols="12" md="6">
                  <v-text-field v-model="editDialog.form.include_keywords" label="关键词白名单（逗号分隔，留空不过滤）" placeholder="rules, inspection, SDK" density="compact" />
                </v-col>
                <v-col cols="12" md="6">
                  <v-text-field v-model="editDialog.form.exclude_keywords" label="关键词黑名单（命中则跳过）" placeholder="广告, 水贴" density="compact" />
                </v-col>
              </v-row>
              <v-text-field v-model="editDialog.form.poll_interval_minutes" label="独立轮询间隔（分钟，5–1440，留空继承全局）" type="number" min="5" max="1440" density="compact" />
            </template>
            <div class="d-flex ga-6">
              <v-switch v-model="editDialog.form.enabled" label="启用" color="primary" hide-details />
              <v-switch v-model="editDialog.form.summary_enabled" label="使用 LLM 摘要" color="primary" hide-details />
            </div>
          </v-card-text>
          <v-card-actions>
            <v-spacer />
            <v-btn variant="text" @click="editDialog.open = false">取消</v-btn>
            <v-btn color="primary" :loading="editDialog.saving" @click="saveSubscription">保存</v-btn>
          </v-card-actions>
        </v-card>
      </v-dialog>

      <v-dialog v-model="deleteDialog.open" max-width="440">
        <v-card title="删除订阅">
          <v-card-text>确定删除订阅 <strong>#{{ deleteDialog.sub?.id }} {{ deleteDialog.sub?.name }}</strong>？其去重投递记录会一并删除。</v-card-text>
          <v-card-actions><v-spacer /><v-btn variant="text" @click="deleteDialog.open = false">取消</v-btn><v-btn color="error" :loading="deleteDialog.deleting" @click="confirmDelete">删除</v-btn></v-card-actions>
        </v-card>
      </v-dialog>

      <v-dialog v-model="timelineDlg.open" max-width="920">
        <v-card :title="`规则演变时间线与检索 · ${timelineDlg.source?.label || ''}`">
          <v-card-text>
            <div v-if="timelineDlg.seasons.length" class="d-flex flex-wrap align-center ga-2 mb-3">
              <v-select
                v-model="timelineDlg.season"
                :items="seasonSelectItems"
                label="查看赛季"
                density="compact"
                hide-details
                style="max-width: 360px"
                @update:model-value="loadTimeline"
              />
              <v-btn
                v-if="timelineDlg.season"
                size="small"
                variant="tonal"
                color="error"
                prepend-icon="mdi-delete-outline"
                :loading="timelineDlg.deletingSeason"
                @click="deleteArchivedSeason"
              >删除该旧赛季归档</v-btn>
            </div>
            <v-alert v-if="timelineDlg.season" type="info" variant="tonal" density="compact" class="mb-3" :text="`当前为已归档旧赛季（${timelineDlg.season}）只读视图，不影响当前赛季推送与检索。`" />
            <div class="d-flex ga-2 mb-3">
              <v-text-field v-model="timelineDlg.query" label="按规则编号或 TU 期次搜索（如 G101、R101、TU15）" density="compact" hide-details clearable @keyup.enter="loadTimeline" />
              <v-btn color="primary" prepend-icon="mdi-magnify" :loading="timelineDlg.loading" @click="loadTimeline">检索</v-btn>
            </div>
            <v-alert v-if="timelineDlg.error" type="error" variant="tonal" class="mb-3" :text="timelineDlg.error" />
            <v-progress-linear v-if="timelineDlg.loading" indeterminate color="primary" class="mb-3" />

            <template v-if="timelineDlg.query && timelineDlg.query.trim()">
              <div class="text-subtitle-2 mb-2">检索命中（{{ timelineDlg.hits.length }} 条）</div>
              <v-alert v-if="!timelineDlg.hits.length" type="info" variant="tonal" text="未找到匹配的规则变动或归档 TU 记录。" />
              <v-card v-for="(h, idx) in timelineDlg.hits" :key="idx" variant="tonal" class="mb-2">
                <v-card-text class="py-2">
                  <div class="d-flex align-center ga-2 mb-1">
                    <v-chip size="x-small" :color="h.kind === 'diff' ? 'primary' : 'secondary'">{{ h.version }}</v-chip>
                    <span class="font-weight-medium">{{ h.title }}</span>
                    <v-spacer />
                    <a v-if="h.pdf_url" :href="h.pdf_url" target="_blank" rel="noopener noreferrer" class="text-caption">官方 TU PDF</a>
                  </div>
                  <div v-if="h.old" class="text-caption text-medium-emphasis">旧：{{ h.old }}</div>
                  <div v-if="h.new" class="text-caption">新：{{ h.new }}</div>
                  <div v-if="h.excerpt" class="text-caption">{{ h.excerpt }}</div>
                </v-card-text>
              </v-card>
            </template>

            <template v-else>
              <div class="text-subtitle-2 mb-2">版本演变时间线（{{ timelineDlg.timeline.length }} 条）</div>
              <v-alert v-if="!timelineDlg.timeline.length" type="info" variant="tonal" text="暂无历史记录，可点击外层卡片上的「回溯往期 TU」一键补齐本赛季全部官方 Team Update。" />
              <v-card v-for="(item, idx) in timelineDlg.timeline" :key="idx" variant="outlined" class="mb-2">
                <v-card-text class="py-2">
                  <div class="d-flex flex-wrap align-center ga-2 mb-1">
                    <v-chip size="small" :color="item.kind === 'diff' ? 'primary' : 'secondary'" variant="tonal">
                      {{ item.kind === 'diff' ? `${item.from_version} → ${item.version}` : `${item.version} 归档 TU` }}
                    </v-chip>
                    <template v-if="item.kind === 'diff'">
                      <v-chip size="x-small" color="success" variant="tonal">+{{ item.counts?.added || 0 }}</v-chip>
                      <v-chip size="x-small" color="info" variant="tonal">~{{ item.counts?.modified || 0 }}</v-chip>
                      <v-chip size="x-small" color="error" variant="tonal">-{{ item.counts?.removed || 0 }}</v-chip>
                    </template>
                    <v-chip v-else-if="item.from_combined" size="x-small" variant="outlined">Combined 切分</v-chip>
                    <v-chip v-if="item.is_no_change" size="x-small" color="grey" variant="tonal">官方无变更 (N/A)</v-chip>
                    <v-spacer />
                    <v-btn v-if="item.kind === 'diff'" size="x-small" variant="tonal" @click="openRuleDiff(timelineDlg.source, item.diff_filename, timelineDlg.season)">查看完整差异</v-btn>
                    <template v-else>
                      <v-btn
                        v-if="!timelineDlg.season"
                        size="x-small"
                        :variant="item.is_no_change ? 'text' : 'tonal'"
                        :color="item.is_no_change ? 'grey' : 'primary'"
                        :loading="timelineDlg.analyzingVer === item.version"
                        @click="analyzeTu(item.version)"
                      >{{ item.has_ai_summary ? '重新 AI 分析' : 'AI 分析' }}</v-btn>
                      <v-btn v-if="item.pdf_url" size="x-small" variant="text" :href="item.pdf_url" target="_blank" rel="noopener noreferrer">PDF</v-btn>
                    </template>
                  </div>
                  <div v-if="item.rule_ids?.length" class="text-caption text-medium-emphasis mb-1">涉及规则：{{ item.rule_ids.join(', ') }}</div>
                  <pre v-if="item.ai_summary" class="preview-pre mt-1">{{ item.ai_summary }}</pre>
                  <div v-else-if="item.excerpt" class="text-caption text-medium-emphasis">{{ item.excerpt }}</div>
                </v-card-text>
              </v-card>
            </template>
          </v-card-text>
          <v-card-actions><v-spacer /><v-btn variant="text" @click="timelineDlg.open = false">关闭</v-btn></v-card-actions>
        </v-card>
      </v-dialog>

      <v-dialog v-model="ruleDiff.open" max-width="860">
        <v-card :title="`规则差异报告 · ${ruleDiff.title}`">
          <v-card-text>
            <div v-if="ruleDiff.found && ruleDiff.mode === 'official_tu'" class="d-flex align-center ga-2 mb-2">
              <v-chip size="x-small" color="secondary" variant="tonal">官方当期 TU 兜底视图</v-chip>
              <span class="text-caption text-medium-emphasis">当前尚未有前后两版全本对比，自动展示最新已归档官方 Team Update。</span>
              <v-spacer />
              <a v-if="ruleDiff.pdfUrl" :href="ruleDiff.pdfUrl" target="_blank" rel="noopener noreferrer" class="text-caption">打开官方 PDF</a>
            </div>
            <v-progress-linear v-if="ruleDiff.loading" indeterminate color="primary" class="mb-3" />
            <v-alert v-else-if="!ruleDiff.found" type="info" variant="tonal" :text="ruleDiff.message || '还没有可查看的规则差异报告'" />
            <pre v-else class="preview-pre">{{ ruleDiff.markdown }}</pre>
          </v-card-text>
          <v-card-actions><v-spacer /><v-btn variant="text" @click="ruleDiff.open = false">关闭</v-btn></v-card-actions>
        </v-card>
      </v-dialog>

      <v-dialog v-model="preview.open" max-width="780">
        <v-card :title="`飞书卡片预览 · ${preview.subName}`">
          <v-card-text>
            <v-progress-linear v-if="preview.loading" indeterminate color="primary" class="mb-4" />
            <v-alert v-else-if="preview.empty" type="info" variant="tonal" :text="preview.message || '暂无可预览条目'" />
            <template v-else-if="preview.card">
              <div class="rounded-lg overflow-hidden" style="border: 1px solid rgba(128,128,128,.35)">
                <div :style="{ background: previewColor }" class="pa-3 text-white">
                  <div class="font-weight-bold">{{ preview.card.header?.title?.content }}</div>
                  <div v-if="preview.card.header?.subtitle?.content" class="text-caption mt-1">{{ preview.card.header.subtitle.content }}</div>
                  <div v-if="preview.card.header?.text_tag_list?.length" class="d-flex flex-wrap ga-1 mt-2">
                    <v-chip v-for="tag in preview.card.header.text_tag_list" :key="tag.text?.content" size="x-small" variant="flat" color="white" class="text-primary">{{ tag.text?.content }}</v-chip>
                  </div>
                </div>
                <div class="pa-4">
                  <template v-for="(el, idx) in previewElements" :key="idx">
                    <div v-if="el.tag === 'img'" class="text-caption text-medium-emphasis mb-2">🖼 封面图（img_key: {{ el.img_key }}）</div>
                    <div v-else-if="el.tag === 'markdown'" class="preview-markdown mb-3">{{ el.content }}</div>
                    <div v-else-if="el.tag === 'column_set'" class="d-flex flex-wrap ga-2 mb-2">
                      <v-btn v-for="(btn, bidx) in buttonColumns(el)" :key="bidx" size="small" class="text-none" :color="btn.type === 'primary' ? 'primary' : 'secondary'" :variant="btn.type === 'primary' ? 'flat' : 'tonal'" :href="btn.behaviors?.[0]?.default_url" target="_blank" rel="noopener noreferrer">{{ btn.text?.content }}</v-btn>
                    </div>
                  </template>
                </div>
              </div>
              <v-expansion-panels class="mt-4" variant="accordion">
                <v-expansion-panel title="纯文本回退内容"><v-expansion-panel-text><pre class="preview-pre">{{ preview.text }}</pre></v-expansion-panel-text></v-expansion-panel>
                <v-expansion-panel title="卡片 JSON 2.0 源码"><v-expansion-panel-text><pre class="preview-pre">{{ JSON.stringify(preview.card, null, 2) }}</pre></v-expansion-panel-text></v-expansion-panel>
              </v-expansion-panels>
            </template>
          </v-card-text>
          <v-card-actions><v-spacer /><v-btn variant="text" @click="preview.open = false">关闭</v-btn></v-card-actions>
        </v-card>
      </v-dialog>

      <v-dialog v-model="feedHistoryDlg.open" max-width="960">
        <v-card :title="`历史时间线与 AI 分析 · ${feedHistoryDlg.source?.name || ''}`">
          <v-card-text>
            <div class="d-flex flex-wrap align-center ga-2 mb-3">
              <v-text-field
                v-model="feedHistoryDlg.query"
                label="按标题、版本号、摘要或正文关键词搜索"
                density="compact"
                hide-details
                clearable
                style="min-width: 260px"
                @keyup.enter="loadFeedHistory"
              />
              <v-btn color="primary" prepend-icon="mdi-magnify" :loading="feedHistoryDlg.loading" @click="loadFeedHistory">检索</v-btn>
              <v-btn
                variant="tonal"
                color="secondary"
                prepend-icon="mdi-compare-horizontal"
                :disabled="feedHistoryDlg.selectedIds.length < 2"
                :loading="feedHistoryDlg.comparing"
                @click="runFeedCompare(true)"
              >对比选中项 ({{ feedHistoryDlg.selectedIds.length }})</v-btn>
              <v-btn
                variant="tonal"
                prepend-icon="mdi-chart-timeline-variant"
                :disabled="!feedHistoryDlg.items.length"
                :loading="feedHistoryDlg.comparing"
                @click="runFeedCompare(false)"
              >总结最近 5 条演进</v-btn>
            </div>
            <v-alert v-if="feedHistoryDlg.error" type="error" variant="tonal" class="mb-3" :text="feedHistoryDlg.error" />
            <v-progress-linear v-if="feedHistoryDlg.loading || feedHistoryDlg.comparing" indeterminate color="primary" class="mb-3" />

            <v-card v-if="feedHistoryDlg.compareReport" variant="tonal" color="primary" class="mb-4">
              <v-card-title class="d-flex align-center text-subtitle-2">
                <span>多条目演进对比报告（{{ feedHistoryDlg.compareCount }} 条 · {{ feedHistoryDlg.compareUsedAi ? 'AI 生成' : '结构化整理' }}）</span>
                <v-spacer />
                <v-btn size="x-small" variant="tonal" prepend-icon="mdi-content-copy" class="mr-1" @click="copyCompareReport">复制报告</v-btn>
                <v-btn size="x-small" variant="text" @click="feedHistoryDlg.compareReport = ''">收起</v-btn>
              </v-card-title>
              <v-card-text><pre class="preview-pre">{{ feedHistoryDlg.compareReport }}</pre></v-card-text>
            </v-card>

            <v-alert v-if="!feedHistoryDlg.loading && !feedHistoryDlg.items.length" type="info" variant="tonal" text="该监控源暂无本地历史记录，请先在卡片上点击「立即检查」抓取基线条目。" />
            <v-card v-for="item in feedHistoryDlg.items" :key="item.item_id" variant="outlined" class="mb-2">
              <v-card-text class="py-2">
                <div class="d-flex flex-wrap align-center ga-2 mb-1">
                  <v-checkbox-btn
                    :model-value="feedHistoryDlg.selectedIds.includes(item.item_id)"
                    density="compact"
                    @update:model-value="toggleSelectFeedItem(item.item_id)"
                  />
                  <v-chip v-if="item.version" size="x-small" color="primary" variant="tonal">{{ item.version }}</v-chip>
                  <a v-if="item.url" :href="item.url" target="_blank" rel="noopener noreferrer" class="font-weight-medium">{{ item.title || item.item_id }}</a>
                  <span v-else class="font-weight-medium">{{ item.title || item.item_id }}</span>
                  <span v-if="item.published_at" class="text-caption text-medium-emphasis">{{ item.published_at }}</span>
                  <v-chip v-if="item.ai_summary" size="x-small" color="success" variant="tonal">{{ item.ai_summary_used_ai ? '已缓存 AI 摘要' : '已缓存摘要' }}</v-chip>
                  <v-spacer />
                  <v-btn
                    size="x-small"
                    variant="tonal"
                    color="primary"
                    :loading="feedHistoryDlg.analyzingId === item.item_id"
                    @click="analyzeFeedItem(item, !!item.ai_summary)"
                  >{{ item.ai_summary ? '重新 AI 摘要' : 'AI 摘要' }}</v-btn>
                </div>
                <pre v-if="item.ai_summary" class="preview-pre mt-1">{{ item.ai_summary }}</pre>
                <div v-else-if="item.excerpt" class="text-caption text-medium-emphasis">{{ item.excerpt }}</div>
              </v-card-text>
            </v-card>
          </v-card-text>
          <v-card-actions><v-spacer /><v-btn variant="text" @click="feedHistoryDlg.open = false">关闭</v-btn></v-card-actions>
        </v-card>
      </v-dialog>

      <v-dialog v-model="storageConfirm.open" max-width="500">
        <v-card :title="storageConfirm.title">
          <v-card-text>{{ storageConfirm.detail }}</v-card-text>
          <v-card-actions>
            <v-spacer />
            <v-btn variant="text" @click="storageConfirm.open = false">取消</v-btn>
            <v-btn color="warning" :loading="storageConfirm.busy" @click="runStorageConfirm">确认执行</v-btn>
          </v-card-actions>
        </v-card>
      </v-dialog>

      <v-snackbar v-model="snackbar.show" :color="snackbar.color" location="bottom right">{{ snackbar.text }}</v-snackbar>
    </v-main>
  </v-app>
</template>

<style scoped>
.preview-markdown { white-space: pre-wrap; line-height: 1.6; }
.preview-pre { white-space: pre-wrap; word-break: break-word; font-size: 12px; margin: 0; }
</style>
