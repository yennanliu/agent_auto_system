// Applications page (ui/js/applications.js): status tabs, channel + search
// filters, paging, the admin-only sync button and safe rendering of scraped text.
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { setupDom, importUi, flush, click, setValue, $ } from './harness.js';

const XSS = '<img src=x onerror=alert(1)>';

let payload;
const { fetchMock } = setupDom({
  routes: [
    ['GET', '/api/applications', () => payload],
    ['POST', '/api/applications/sync', () => ({ runs: 3, from_runs: 7, from_ledgers: 2 })],
  ],
});

const { loadApplicationsPage } = await importUi('applications.js');
const { onAuthenticated } = await importUi('auth.js');

const item = (over = {}) => ({
  id: 1, channel: 'ats_apply', company: 'Acme', title: 'Backend Engineer', location: 'Berlin',
  url: 'https://jobs.example/1', status: 'applied', reason: '', updated_at: '2026-12-20T10:00:00',
  cross_channel: false, ...over,
});
const page = (items, over = {}) => ({
  items, total: items.length,
  counts: { applied: 5, pending: 1, drafted: 0, manual: 2, needs_answer: 3, failed: 1, dry_run: 0 },
  attention: 7, channels: ['ats_apply', 'linkedin_apply'], ...over,
});

const calls = () => fetchMock.callsTo('/api/applications', 'GET');
const lastQuery = () => calls().at(-1).url.searchParams;
const rows = () => [...$('apps-tbody').querySelectorAll('tr')];
const tab = (status) => $('apps-tabs').querySelector(`[data-app-status="${status}"]`);

beforeEach(async () => {
  payload = page([item()]);
  // Back to the unfiltered first page, whatever the previous test left.
  click(tab('') || $('apps-refresh-btn'));
  setValue('#apps-channel', '');
  await flush();
  fetchMock.reset();
});

test('renders a row per application with a link, status badge and channel chip', async () => {
  payload = page([item({ channel: 'linkedin_apply' }),
    item({ id: 2, status: 'needs_answer', reason: 'Visa?', cross_channel: true })]);
  await loadApplicationsPage();

  assert.equal(rows().length, 2);
  const [company, title, channel, status] = rows()[0].querySelectorAll('td');
  assert.equal(company.textContent, 'Acme');
  assert.equal(title.querySelector('a').getAttribute('href'), 'https://jobs.example/1');
  assert.equal(title.querySelector('a').getAttribute('rel'), 'noopener noreferrer');
  assert.ok(title.textContent.includes('Berlin'));
  assert.equal(channel.querySelector('.type-chip').textContent, 'LINKEDIN');
  assert.ok(status.querySelector('.badge').classList.contains('badge-success'));
  assert.equal(status.textContent, 'Applied');

  const second = rows()[1];
  assert.equal(second.querySelectorAll('td')[2].textContent, 'ats_apply');  // no chip: raw type
  assert.ok(second.textContent.includes('also elsewhere'));
  assert.equal(second.querySelector('.app-why').textContent, 'Visa?');
  assert.equal(second.querySelector('.badge').textContent, 'Needs an answer');
});

test('tabs show counts: All is the sum, Needs you is the server figure', async () => {
  await loadApplicationsPage();
  assert.equal(tab('').querySelector('.count').textContent, '12');
  assert.equal(tab('attention').querySelector('.count').textContent, '7');
  assert.equal(tab('manual').querySelector('.count').textContent, '2');
  assert.ok(tab('').classList.contains('active'));
});

test('clicking a tab filters by status and marks it active', async () => {
  await loadApplicationsPage();
  click(tab('attention'));
  await flush();
  assert.equal(lastQuery().get('status'), 'attention');
  assert.ok(tab('attention').classList.contains('active'));
  assert.ok(!tab('').classList.contains('active'));
});

test('channel select is filled from the response and filters', async () => {
  await loadApplicationsPage();
  const options = [...$('apps-channel').options].map(o => o.value);
  assert.deepEqual(options, ['', 'ats_apply', 'linkedin_apply']);
  setValue('#apps-channel', 'linkedin_apply');
  await flush();
  assert.equal(lastQuery().get('channel'), 'linkedin_apply');
  assert.equal($('apps-channel').value, 'linkedin_apply');
});

test('search is debounced into one request', async (t) => {
  await loadApplicationsPage();
  fetchMock.reset();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  setValue('#apps-search', 'ac');
  t.mock.timers.tick(200);
  setValue('#apps-search', 'acme');
  t.mock.timers.tick(249);
  assert.equal(calls().length, 0);
  t.mock.timers.tick(1);
  await flush();
  assert.equal(calls().length, 1);
  assert.equal(lastQuery().get('q'), 'acme');
  setValue('#apps-search', '');
  t.mock.timers.tick(250);
  await flush();
  assert.equal(lastQuery().get('q'), null);
});

test('paging: Next advances the offset, Prev is disabled on the first page', async () => {
  payload = page(Array.from({ length: 50 }, (_, i) => item({ id: i })), { total: 120 });
  await loadApplicationsPage();
  assert.ok(!$('apps-pagination').classList.contains('hidden'));
  assert.ok($('apps-prev-btn').disabled);
  assert.equal($('apps-page-info').textContent, '1–50 of 120');

  click('#apps-next-btn');
  await flush();
  assert.equal(lastQuery().get('offset'), '50');
  assert.ok(!$('apps-prev-btn').disabled);
  click('#apps-prev-btn');
  await flush();
  assert.equal(lastQuery().get('offset'), '0');
});

test('pager is hidden when everything fits on one page', async () => {
  await loadApplicationsPage();
  assert.ok($('apps-pagination').classList.contains('hidden'));
});

test('empty states differ for "nothing yet" and "nothing matches"', async () => {
  payload = page([], { counts: {}, attention: 0, channels: [] });
  await loadApplicationsPage();
  assert.ok($('apps-tbody').textContent.includes('No applications recorded yet'));
  click(tab('failed'));
  await flush();
  assert.ok($('apps-tbody').textContent.includes('Nothing matches'));
});

test('scraped text is escaped and a non-http URL is not made a link', async () => {
  payload = page([item({ company: XSS, title: XSS, reason: XSS, location: XSS, url: 'javascript:alert(1)' })]);
  await loadApplicationsPage();
  assert.equal($('apps-tbody').querySelector('img'), null);
  assert.equal($('apps-tbody').querySelector('a'), null);
  assert.ok(rows()[0].textContent.includes(XSS));
});

test('a failed request shows the error in the table', async () => {
  fetchMock.on('GET', '/api/applications', () => 500);
  await loadApplicationsPage();
  assert.ok($('apps-tbody').textContent.includes('Failed to load applications'));
  fetchMock.on('GET', '/api/applications', () => payload);
});

test('sync button is admin-only, posts, toasts the counts and reloads', async () => {
  await loadApplicationsPage();
  assert.ok($('apps-sync-btn').hidden);

  onAuthenticated({ username: 'root', is_admin: true });
  await loadApplicationsPage();
  assert.ok(!$('apps-sync-btn').hidden);
  fetchMock.reset();
  click('#apps-sync-btn');
  await flush();
  assert.equal(fetchMock.callsTo('/api/applications/sync', 'POST').length, 1);
  assert.ok($('toast-banner').textContent.includes('7 from 3 runs'));
  assert.equal(calls().length, 1);
  assert.ok(!$('apps-sync-btn').disabled);
});
