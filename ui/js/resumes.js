// Résumés page: what the resume_tailor runs made (GET /api/resume-reports). For each
// job: evaluation, diff, tailored résumé, job description and the résumé versions.
// The page address is #resumes/<run id>/<job index>, so a report can be linked to.

import { escHtml, showToast } from './helpers.js';
import { navigate } from './navigation.js';

const TABS = [
  ['tailored', 'Updated résumé'], ['diff', 'Diff'], ['eval', 'Evaluation & suggestions'],
  ['jd', 'Job description'], ['base', 'Résumé versions'],
];
const STATUS = {
  tailored: ['badge-success', 'Ready'], needs_review: ['badge-queued', 'Needs review'], failed: ['badge-failed', 'Failed'],
};
const REQUIREMENT = {
  met: ['badge-success', 'Met'], partial: ['badge-queued', 'Partial'],
  missing: ['badge-failed', 'Missing'], unverified: ['badge-pending', 'Unverified'],
};
const DIFF_TAG = { changed: 'Reworded', borrowed: 'From', new: 'New' };
const ACTIVE = ['pending', 'queued', 'running'];
const POLL_MS = 5000;

// Module state: reassigned here only (imported bindings are read-only).
let report = null;       // the open report
let jobIndex = 0;
let tab = 'tailored';
let changesOnly = false;
let loadSeq = 0;         // a slow answer must not replace a newer one
let pollTimer = null;

const el = (id) => document.getElementById(id);
const onPage = () => el('page-resumes').classList.contains('active');
const percent = (share) => `${Math.round((share || 0) * 100)}%`;
const badge = ([cls, label]) => `<span class="badge ${cls}">${label}</span>`;
const currentJob = () => report && (report.jobs.find(j => j.index === jobIndex) || report.jobs[0]);

export function openResumeReport(runId) {
  navigate('resumes', `${runId}`);
}

function wantedFromHash() {
  const [, run, job] = location.hash.slice(1).split('/');
  return { run: parseInt(run, 10) || null, job: parseInt(job, 10) || 0 };
}

export async function loadResumesPage() {
  const seq = ++loadSeq;
  clearTimeout(pollTimer);
  const wanted = wantedFromHash();
  try {
    const resp = await fetch('/api/resume-reports');
    if (!resp.ok) throw new Error('Failed to load the résumé reports');
    const runs = await resp.json();
    if (seq !== loadSeq) return;
    const id = wanted.run || runs[0]?.id;
    renderRunPicker(runs, id);
    if (!id) {
      report = null;
      el('resumes-body').innerHTML = `<div class="empty-state">No résumé reports yet.
        <br><br><button class="btn btn-primary btn-sm" data-page="run">Run Resume Tailor</button></div>`;
      return;
    }
    await loadReport(id, wanted.job, seq);
  } catch (err) {
    if (seq === loadSeq) el('resumes-body').innerHTML = `<div class="empty-state">${escHtml(err.message)}</div>`;
  }
}

async function loadReport(id, job, seq) {
  const resp = await fetch(`/api/resume-reports/${id}`);
  if (!resp.ok) throw new Error(resp.status === 404 ? 'This report no longer exists.' : 'Failed to load the report');
  const data = await resp.json();
  if (seq !== loadSeq) return;
  report = data;
  jobIndex = job;
  render();
  if (ACTIVE.includes(report.status)) {
    pollTimer = setTimeout(() => { if (onPage()) loadResumesPage(); }, POLL_MS);
  }
}

function renderRunPicker(runs, id) {
  const known = runs.some(r => r.id === id);
  const options = runs.map(r => {
    const when = r.started_at ? new Date(r.started_at).toLocaleString() : '';
    return `<option value="${r.id}">#${r.id} · ${escHtml(when)} · ${escHtml(r.summary || r.status)}</option>`;
  });
  if (id && !known) options.unshift(`<option value="${id}">#${id}</option>`);
  el('resumes-run').innerHTML = options.join('') || '<option value="">No runs</option>';
  if (id) el('resumes-run').value = String(id);
}

function setHash() {
  if (onPage()) history.replaceState(null, '', `#resumes/${report.id}/${jobIndex}`);
}

// ── Rendering ─────────────────────────────────────────────────────────────────

function render() {
  const body = el('resumes-body');
  if (!report.jobs.length) {
    body.innerHTML = `<div class="empty-state">${ACTIVE.includes(report.status)
      ? 'This run is still working. The report opens here when it finishes.'
      : escHtml(report.summary || 'This run produced no report.')}</div>`;
    return;
  }
  const job = currentJob();
  jobIndex = job.index;
  setHash();
  const warnings = report.warnings.map(w => `<li>${escHtml(w)}</li>`).join('');
  body.innerHTML = `
    ${warnings ? `<ul class="rr-warnings">${warnings}</ul>` : ''}
    <div class="table-wrap"><table>
      <thead><tr><th>Job</th><th>Fit</th><th>Job keywords</th><th>Bullets with a number</th><th>Status</th></tr></thead>
      <tbody>${report.jobs.map(jobRow).join('')}</tbody>
    </table></div>
    <div class="rr-job">${jobDetail(job)}</div>`;
}

function jobRow(job) {
  const m = job.metrics;
  const name = escHtml(job.title || job.url || 'Pasted job');
  return `<tr class="rr-row${job.index === jobIndex ? ' active' : ''}">
    <td><button class="rr-pick" data-rr-job="${job.index}">${name}</button>
      ${job.company ? `<div class="muted">${escHtml(job.company)}</div>` : ''}</td>
    <td>${job.review ? `<strong>${job.review.fit_score}</strong>/100` : '—'}</td>
    <td>${m ? `${m.keywords_before} → ${m.keywords_after} of ${m.keywords_total}` : '—'}</td>
    <td>${m ? `${percent(m.quantified_before)} → ${percent(m.quantified_after)}` : '—'}</td>
    <td>${badge(STATUS[job.status] || ['', escHtml(job.status)])}</td>
  </tr>`;
}

function jobDetail(job) {
  // Only http(s) links become anchors: the URL comes from the run form.
  const link = /^https?:\/\//i.test(job.url || '')
    ? `<a href="${escHtml(job.url)}" target="_blank" rel="noopener noreferrer">Open posting ↗</a>` : '';
  const head = `<div class="rr-head"><h2>${escHtml(job.title || 'Job')}</h2>
    <p class="muted">${[escHtml(job.company), link, job.variant ? `Based on ${escHtml(job.variant)}` : '']
      .filter(Boolean).join(' · ')}</p></div>`;
  const notice = job.reason ? `<div class="rr-notice">${job.status === 'needs_review'
    ? '<strong>Do not send this draft as it is.</strong> ' : ''}${escHtml(job.reason)}</div>` : '';
  const restored = job.restored_lines ? `<p class="muted">${job.restored_lines} rewritten line(s) failed the fact check and went back to your own wording, or were left out.</p>` : '';
  if (!job.tailored) {
    return head + notice + (job.jd ? `<pre class="rr-text">${escHtml(job.jd)}</pre>` : '');
  }
  const tabs = TABS.map(([id, label]) =>
    `<button class="detail-tab${id === tab ? ' active' : ''}" data-rr-tab="${id}">${label}</button>`).join('');
  const pane = { eval: evalPane, diff: diffPane, tailored: tailoredPane, jd: jdPane, base: basePane }[tab];
  return `${head}${notice}${restored}<div class="detail-tabs rr-tabs">${tabs}</div><div class="rr-pane">${pane(job)}</div>`;
}

const list = (title, items) => (items && items.length
  ? `<section><h3>${title}</h3><ul>${items.map(i => `<li>${escHtml(i)}</li>`).join('')}</ul></section>` : '');

function evalPane(job) {
  const r = job.review, m = job.metrics;
  const counted = `<section><h3>Counted, not judged</h3><ul>
    <li>Job keywords used: ${m.keywords_after} of ${m.keywords_total} your résumé supports${m.keywords_missing.length ? ` (left out: ${escHtml(m.keywords_missing.join(', '))})` : ''}</li>
    <li>Bullets with a number: ${percent(m.quantified_before)} → ${percent(m.quantified_after)}</li>
    <li>Repeated bullets: ${m.duplicates_before} → ${m.duplicates_after}</li>
    ${m.not_in_resume.length ? `<li>Asked for but in none of your résumés, so never claimed: ${escHtml(m.not_in_resume.join(', '))}</li>` : ''}
  </ul></section>`;
  if (!r) return `<p class="muted">The reviewer gave no usable answer for this job. Run it again for a score.</p>${counted}`;
  const before = r.score_before == null ? '' : `<span class="muted">before tailoring ${r.score_before}</span>`;
  const by = report.reviewer_model
    ? `<p class="muted">Scored by ${escHtml(report.reviewer_model)}${report.reviewer_independent ? ', not the model that wrote the résumé' : ', which also wrote the résumé'}. An opinion, not a prediction.</p>` : '';
  const requirements = r.requirements.map(q => `<tr><td>${escHtml(q.requirement)}</td>
    <td>${badge(REQUIREMENT[q.status] || REQUIREMENT.unverified)}</td>
    <td class="app-why">${escHtml(q.evidence)}${q.status === 'unverified' ? ' <em>(this quote is not in the résumé)</em>' : ''}</td></tr>`).join('');
  return `
    <div class="rr-score"><span class="rr-num">${r.fit_score}</span><span>/100 fit</span>${before}</div>
    <p>${escHtml(r.verdict)}</p>${by}
    ${list('Suggestions', r.suggestions)}
    ${requirements ? `<section><h3>Requirements</h3><div class="table-wrap"><table>
      <thead><tr><th>Requirement</th><th>Status</th><th>Evidence in the résumé</th></tr></thead>
      <tbody>${requirements}</tbody></table></div></section>` : ''}
    <div class="rr-columns">${list('Strengths', r.strengths)}${list('Gaps', r.gaps)}</div>
    ${list('Be ready to explain', r.interview_risks)}
    ${counted}`;
}

function segments(parts) {
  return parts.map(([op, text]) => (op === '+' ? `<ins>${escHtml(text)}</ins>`
    : op === '-' ? `<del>${escHtml(text)}</del>` : escHtml(text))).join('');
}

function diffPane(job) {
  if (!job.diff) return '<p class="muted">No diff: the original résumé is not in this run.</p>';
  const lines = job.diff.lines.filter(l => !changesOnly || l.op !== 'same').map(l => {
    const label = l.op === 'borrowed' ? `${DIFF_TAG.borrowed} ${escHtml(l.source)}` : DIFF_TAG[l.op];
    const text = l.op === 'new' ? `<ins>${escHtml(l.text)}</ins>` : l.segments ? segments(l.segments) : escHtml(l.text);
    return `<div class="rr-line rr-${l.op}">${label ? `<span class="rr-tag">${label}</span>` : ''}${text}</div>`;
  }).join('');
  const removed = job.diff.removed.map(t => `<div class="rr-line rr-removed"><del>${escHtml(t)}</del></div>`).join('');
  return `<div class="rr-toolbar"><label><input type="checkbox" id="rr-changes-only"${changesOnly ? ' checked' : ''}> Changes only</label>
      <span class="muted"><ins>added</ins> <del>removed</del> · compared with ${escHtml(job.variant)}. “New” lines have no close match in any version: read them first.</span></div>
    <div class="rr-diff">${lines || '<p class="muted">No changes.</p>'}</div>
    ${removed ? `<h3>Left out of the original (${job.diff.removed.length})</h3><div class="rr-diff">${removed}</div>` : ''}`;
}

function tailoredPane(job) {
  const files = job.status === 'tailored' ? ['txt', 'pdf'].map(fmt =>
    `<a class="btn-copy" href="/api/resume-reports/${report.id}/jobs/${job.index}/resume.${fmt}">⬇ Download ${fmt.toUpperCase()}</a>`).join('') : '';
  return `<div class="rr-toolbar"><button class="btn-copy" data-rr-copy>Copy text</button>${files}</div>
    <pre class="rr-text">${escHtml(job.tailored)}</pre>`;
}

function jdPane(job) {
  return `<pre class="rr-text">${escHtml(job.jd)}</pre>`;
}

function basePane(job) {
  return report.resumes.map(r => `<details class="rr-version"${r.name === job.variant ? ' open' : ''}>
    <summary>${escHtml(r.name)}${r.name === job.variant ? ' · used for this job' : ''}</summary>
    <pre class="rr-text">${escHtml(r.text)}</pre></details>`).join('');
}

async function copyTailored() {
  try {
    await navigator.clipboard.writeText(currentJob().tailored);
    showToast('Résumé copied', 'success');
  } catch {
    showToast('Could not copy; select the text instead', 'error');
  }
}

el('resumes-refresh-btn').addEventListener('click', loadResumesPage);
el('resumes-run').addEventListener('change', (e) => {
  if (e.target.value) openResumeReport(e.target.value);
});
el('resumes-body').addEventListener('click', (e) => {
  const pick = e.target.closest('[data-rr-job]');
  const tabBtn = e.target.closest('[data-rr-tab]');
  if (pick) { jobIndex = parseInt(pick.dataset.rrJob, 10); render(); }
  else if (tabBtn) { tab = tabBtn.dataset.rrTab; render(); }
  else if (e.target.closest('[data-rr-copy]')) copyTailored();
});
el('resumes-body').addEventListener('change', (e) => {
  if (e.target.id === 'rr-changes-only') { changesOnly = e.target.checked; render(); }
});
