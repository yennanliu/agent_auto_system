// Applications page: what the apply automations reached, by status and channel
// (GET /api/applications — the read model built by src/jobapply/tracker.py).

import { TYPE_META, AUTO_CATALOG } from './catalog.js';
import { escHtml, showToast } from './helpers.js';
import { CURRENT_USER } from './auth.js';

const PAGE_SIZE = 50;

// [value sent as ?status=, label]. 'attention' is the server's "needs you" group.
const TABS = [
  ['', 'All'], ['attention', 'Needs you'], ['applied', 'Applied'], ['pending', 'Unconfirmed'],
  ['manual', 'Apply manually'], ['needs_answer', 'Needs an answer'], ['failed', 'Failed'],
  ['drafted', 'Drafted'], ['dry_run', 'Dry run'], ['not_received', 'Not received'],
];
const STATUS_LABEL = Object.fromEntries(TABS);
const STATUS_BADGE = {
  applied: 'badge-success', failed: 'badge-failed',
  pending: 'badge-queued', manual: 'badge-queued', needs_answer: 'badge-queued',
};

// Module state: reassigned here only (imported bindings are read-only).
let filter = { status: '', channel: '', q: '', offset: 0 };
let lastTotal = 0;

const el = (id) => document.getElementById(id);

export async function loadApplicationsPage() {
  const tbody = el('apps-tbody');
  el('apps-sync-btn').hidden = !(CURRENT_USER && CURRENT_USER.is_admin);
  const params = new URLSearchParams({ limit: PAGE_SIZE, offset: filter.offset });
  for (const key of ['status', 'channel', 'q']) if (filter[key]) params.set(key, filter[key]);
  try {
    const resp = await fetch(`/api/applications?${params}`);
    if (!resp.ok) throw new Error('Failed to load applications');
    render(await resp.json());
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-state">${escHtml(err.message)}</td></tr>`;
  }
}

// Channels with a chip in TYPE_META get it; the rest (manifest-driven types) fall
// back to their catalog name, then to the raw job type.
function channelName(channel) {
  const meta = TYPE_META[channel];
  return meta ? meta.chip : ((AUTO_CATALOG[channel] || {}).name || channel);
}

function channelLabel(channel) {
  const meta = TYPE_META[channel];
  return meta ? `<span class="type-chip ${meta.cls}">${escHtml(meta.chip)}</span>` : escHtml(channelName(channel));
}

function render(data) {
  lastTotal = data.total;
  renderTabs(data);
  renderChannels(data.channels || []);
  const tbody = el('apps-tbody');
  if (!data.items.length) {
    const none = filter.status || filter.channel || filter.q;
    tbody.innerHTML = `<tr><td colspan="6" class="empty-state">${none
      ? 'Nothing matches these filters.'
      : 'No applications recorded yet. They appear here as apply runs finish.'}</td></tr>`;
  } else {
    tbody.innerHTML = data.items.map(row).join('');
  }
  const shown = data.items.length;
  el('apps-pagination').classList.toggle('hidden', data.total <= PAGE_SIZE);
  el('apps-prev-btn').disabled = filter.offset === 0;
  el('apps-next-btn').disabled = filter.offset + shown >= data.total;
  el('apps-page-info').textContent = shown
    ? `${filter.offset + 1}–${filter.offset + shown} of ${data.total}` : '';
}

function row(a) {
  const title = escHtml(a.title);
  // Only http(s) links become anchors: the URL comes from a scraped page.
  const link = /^https?:\/\//i.test(a.url || '')
    ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener noreferrer">${title}</a>` : title;
  const also = a.cross_channel
    ? ' <span class="muted" title="The same company and title was reached on another channel too">· also elsewhere</span>' : '';
  const when = a.updated_at ? new Date(a.updated_at).toLocaleDateString() : '';
  return `<tr>
    <td>${escHtml(a.company) || '<span class="muted">—</span>'}</td>
    <td>${link}${a.location ? ` <span class="muted">${escHtml(a.location)}</span>` : ''}${also}</td>
    <td>${channelLabel(a.channel)}</td>
    <td><span class="badge ${STATUS_BADGE[a.status] || ''}">${escHtml(STATUS_LABEL[a.status] || a.status)}</span></td>
    <td class="app-why">${escHtml(a.reason)}</td>
    <td>${escHtml(when)}</td>
  </tr>`;
}

function renderTabs(data) {
  const counts = data.counts || {};
  const all = Object.values(counts).reduce((sum, n) => sum + n, 0);
  el('apps-tabs').innerHTML = TABS.map(([value, label]) => {
    const n = value === '' ? all : value === 'attention' ? data.attention : (counts[value] || 0);
    const active = value === filter.status ? ' active' : '';
    return `<button class="btn btn-ghost btn-sm${active}" data-app-status="${value}">${label}<span class="count">${n}</span></button>`;
  }).join('');
}

function renderChannels(channels) {
  const select = el('apps-channel');
  const wanted = ['', ...channels];
  if ([...select.options].map(o => o.value).join() === wanted.join()) return;
  select.innerHTML = '<option value="">All</option>' + channels.map(c =>
    `<option value="${escHtml(c)}">${escHtml(channelName(c))}</option>`).join('');
  select.value = filter.channel;
}

function setFilter(change) {
  filter = { ...filter, offset: 0, ...change };
  loadApplicationsPage();
}

async function syncApplications() {
  const btn = el('apps-sync-btn');
  btn.disabled = true;
  try {
    const resp = await fetch('/api/applications/sync', { method: 'POST' });
    if (!resp.ok) throw new Error('Sync failed');
    const c = await resp.json();
    showToast(`Synced: ${c.from_runs} from ${c.runs} runs, ${c.from_ledgers} from ledgers`, 'success');
    loadApplicationsPage();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    btn.disabled = false;
  }
}

let searchTimer = null;

el('apps-refresh-btn').addEventListener('click', loadApplicationsPage);
el('apps-sync-btn').addEventListener('click', syncApplications);
el('apps-tabs').addEventListener('click', (e) => {
  const tab = e.target.closest('[data-app-status]');
  if (tab) setFilter({ status: tab.dataset.appStatus });
});
el('apps-channel').addEventListener('change', (e) => setFilter({ channel: e.target.value }));
el('apps-search').addEventListener('input', (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  searchTimer = setTimeout(() => setFilter({ q }), 250);
});
el('apps-prev-btn').addEventListener('click', () =>
  setFilter({ offset: Math.max(0, filter.offset - PAGE_SIZE) }));
el('apps-next-btn').addEventListener('click', () => {
  if (filter.offset + PAGE_SIZE < lastTotal) setFilter({ offset: filter.offset + PAGE_SIZE });
});
