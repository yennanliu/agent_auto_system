// Résumés page (ui/js/resumes.js): run picker, job table, the five panes, deep links
// and safe rendering of scraped text.
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { setupDom, importUi, flush, click, setValue, $ } from './harness.js';

const XSS = '<img src=x onerror=alert(1)>';
let runs, reports;
const { fetchMock } = setupDom({
  routes: [
    ['GET', '/api/resume-reports', () => runs],
    ['GET', /^\/api\/resume-reports\/\d+$/, (url) => reports[url.pathname.split('/').pop()] ?? 404],
  ],
});
const { loadResumesPage, openResumeReport } = await importUi('resumes.js');
const { bootApp } = await importUi('auth.js');

const job = (over = {}) => ({
  index: 0, title: 'AI Engineer', company: 'Acme', url: 'https://jobs.example/1', status: 'tailored',
  variant: 'ai.pdf', tailored: 'ANN\nnew text', jd: 'the posting',
  metrics: { keywords_total: 8, keywords_before: 5, keywords_after: 7, keywords_missing: ['Kafka'],
    not_in_resume: ['Rust'], quantified_before: 0.5, quantified_after: 0.75, duplicates_before: 2, duplicates_after: 0 },
  review: { fit_score: 72, score_before: 70, verdict: 'Apply.', strengths: ['RAG'], gaps: ['Rust'],
    suggestions: ['Add a baseline'], interview_risks: ['Dates overlap'],
    requirements: [{ requirement: 'Python', status: 'met', evidence: 'Python services' },
      { requirement: 'Scale', status: 'unverified', evidence: 'made up' }] },
  diff: { lines: [{ op: 'same', text: 'ANN' },
    { op: 'changed', text: 'new text', segments: [['-', 'old'], ['+', 'new'], ['=', ' text']] },
    { op: 'borrowed', source: 'infra.pdf', text: 'k8s', segments: [['=', 'k8s']] },
    { op: 'new', text: 'fresh' }], removed: ['gone line'] },
  ...over,
});
const report = (over = {}) => ({
  id: 7, status: 'success', summary: 'ok', warnings: [], reviewer_model: 'm2', reviewer_independent: true,
  jobs: [job()], resumes: [{ name: 'ai.pdf', text: 'base text' }, { name: 'infra.pdf', text: 'infra text' }], ...over,
});
const body = () => $('resumes-body');
const openTab = (id) => click(body().querySelector(`[data-rr-tab="${id}"]`));

beforeEach(() => {
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('active', p.id === 'page-resumes'));
  runs = [{ id: 7, status: 'success', summary: 'ok', started_at: '2026-12-29T10:00:00' }];
  reports = { 7: report() };
  history.replaceState(null, '', '#resumes');
  fetchMock.reset();
});

test('opens the newest run on its evaluation, with the score and suggestions', async () => {
  await loadResumesPage();
  assert.ok(body().querySelector('pre').textContent.includes('new text'));   // the résumé comes first
  openTab('eval');
  assert.equal(location.hash, '#resumes/7/0');
  assert.equal($('resumes-run').value, '7');
  assert.equal(body().querySelector('.rr-num').textContent, '72');
  const text = body().textContent;
  for (const s of ['Add a baseline', 'Dates overlap', '7 of 8', '50% → 75%', 'Rust', 'not in the résumé']) {
    assert.ok(text.includes(s), s);
  }
});

test('diff pane shows sources, word changes and dropped lines; "Changes only" hides the rest', async () => {
  await loadResumesPage();
  openTab('diff');
  assert.equal(body().querySelectorAll('.rr-line').length, 5);
  assert.equal(body().querySelector('.rr-changed del').textContent, 'old');
  assert.equal(body().querySelector('.rr-changed ins').textContent, 'new');
  assert.ok(body().querySelector('.rr-borrowed').textContent.includes('From infra.pdf'));
  assert.equal(body().querySelector('.rr-removed').textContent, 'gone line');
  click('#rr-changes-only');
  assert.equal(body().querySelectorAll('.rr-same').length, 0);
  click('#rr-changes-only');
});

test('résumé, job description and versions panes', async () => {
  await loadResumesPage();
  openTab('tailored');
  assert.ok(body().querySelector('pre').textContent.includes('new text'));
  assert.deepEqual([...body().querySelectorAll('a.btn-copy')].map(a => a.getAttribute('href')),
    ['/api/resume-reports/7/jobs/0/resume.txt', '/api/resume-reports/7/jobs/0/resume.pdf']);
  openTab('jd');
  assert.equal(body().querySelector('pre').textContent, 'the posting');
  openTab('base');
  assert.equal(body().querySelectorAll('details').length, 2);
  assert.ok(body().querySelector('details[open]').textContent.includes('base text'));
  openTab('eval');
});

test('a draft that failed the fact check warns and offers no download; a failed job shows why', async () => {
  reports[7] = report({ jobs: [job({ restored_lines: 2 })] });
  await loadResumesPage();
  assert.ok(body().textContent.includes('2 rewritten line(s)'));
  reports[7] = report({ jobs: [job({ status: 'needs_review', reason: 'number 95', review: null }),
    { index: 1, title: '', url: 'https://gone.example', status: 'failed', reason: 'HTTP 404' }] });
  await loadResumesPage();
  assert.ok(body().querySelector('.rr-notice').textContent.includes('Do not send'));
  openTab('tailored');
  assert.equal(body().querySelector('a.btn-copy'), null);
  openTab('eval');
  click(body().querySelector('[data-rr-job="1"]'));
  assert.equal(location.hash, '#resumes/7/1');
  assert.ok(body().querySelector('.rr-notice').textContent.includes('HTTP 404'));
});

test('scraped and model text is escaped, and only http links become anchors', async () => {
  const j = job({ title: XSS, company: XSS, url: 'javascript:alert(1)', jd: XSS, tailored: XSS, reason: XSS });
  j.review.verdict = XSS; j.review.suggestions = [XSS]; j.review.requirements[0].evidence = XSS;
  j.diff = { lines: [{ op: 'changed', text: XSS, segments: [['+', XSS]] }, { op: 'new', text: XSS }], removed: [XSS] };
  reports[7] = report({ jobs: [j], warnings: [XSS], resumes: [{ name: XSS, text: XSS }] });
  runs[0].summary = XSS;
  await loadResumesPage();
  for (const id of ['eval', 'diff', 'tailored', 'jd', 'base']) {
    openTab(id);
    assert.equal(document.querySelectorAll('#page-resumes img').length, 0, id);
    assert.equal(body().querySelectorAll('a[href^="javascript"]').length, 0, id);
  }
  openTab('eval');
});

test('a link to a run and job opens it, also at boot', async () => {
  reports[3] = report({ id: 3, jobs: [job(), job({ index: 1, title: 'Second' })] });
  history.replaceState(null, '', '#resumes/3/1');
  bootApp();
  await flush();
  await flush();
  assert.equal(body().querySelector('h2').textContent, 'Second');
  assert.equal(location.hash, '#resumes/3/1');
  assert.equal($('resumes-run').value, '3');
});

test('the picker switches runs; empty, running, missing and failing states say so', async () => {
  runs.push({ id: 5, status: 'running', summary: '', started_at: null });
  reports[5] = report({ id: 5, status: 'running', jobs: [] });
  await loadResumesPage();
  setValue('#resumes-run', '5');
  await flush();
  await flush();
  assert.ok(body().textContent.includes('still working'));
  openResumeReport(99);
  await flush();
  await flush();
  assert.ok(body().textContent.includes('no longer exists'));
  runs = [];
  history.replaceState(null, '', '#resumes');
  await loadResumesPage();
  assert.ok(body().textContent.includes('No résumé reports yet'));
  fetchMock.on('GET', '/api/resume-reports', () => 500);
  await loadResumesPage();
  assert.ok(body().textContent.includes('Failed to load'));
});
