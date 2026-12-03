/* Check reset dates, source windows and model estimates without a live feed. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../src/bridge/web/index.html'), 'utf8');
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {id, hidden: false, textContent: '', value: '',
    disabled: false, checked: false, tagName: 'INPUT', type: 'datetime-local',
    classList: {toggle() {}}, addEventListener() {}, reportValidity() {return true;},
    querySelectorAll() {return [element(this.id.replace(/-field$/, ''))];},
    removeAttribute(name) { delete this[name]; }});
  return elements.get(id);
};
const context = vm.createContext({$: element, resetSaving: false, applyResetPreview() {}});
vm.runInContext(html.slice(html.indexOf('function resetTime('),
  html.indexOf("$('cfg-reset-news').addEventListener")), context);
const seconds = value => Date.parse(value) / 1000;
const state = {
  packet: {ts: seconds('2026-11-11T16:30:00+08:00'), offset: 480, demo: false},
  reset_news: {enabled: true, stale: false, event: {
    type: 'reset_credit', status: 'announced', precision: 'date',
    from: seconds('2026-11-12T16:00:00+08:00'),
    through: seconds('2026-11-13T16:00:00+08:00'),
    estimate_from: seconds('2026-11-13T08:30:00+08:00'),
    estimate_through: seconds('2026-11-13T13:30:00+08:00'),
    estimate_reason: '原话只说周四',
  }},
};
context.applyResetNews(state);
assert.equal(element('reset-timing').textContent, '预告日期 11/12 至 11/13');
assert.equal(element('reset-estimate').hidden, false);
assert.equal(element('reset-estimate').textContent,
  '模型预计时段 11/13 08:30 至 11/13 13:30');
assert.match(element('reset-relative').textContent, /模型推算/);
assert.equal(element('reset-estimate-reason').textContent, '原话只说周四');
state.packet.ts = seconds('2026-11-13T14:00:00+08:00');
context.applyResetNews(state);
assert.match(element('reset-title').textContent, /预告/);
assert.doesNotMatch(element('reset-estimate').textContent, /未确认/);
state.reset_news.event.status = 'confirmed';
state.reset_news.event.confirmed_at = state.packet.ts;
context.applyResetNews(state);
assert.equal(element('reset-estimate').hidden, true);
assert.equal(element('reset-estimate-reason').hidden, true);
assert.match(element('reset-title').textContent, /公开确认/);
state.reset_news.event.status = 'announced';
delete state.reset_news.event.estimate_from;
delete state.reset_news.event.estimate_through;
context.applyResetNews(state);
assert.equal(element('reset-estimate').hidden, true);
assert.match(element('reset-relative').textContent, /具体时刻未确定/);
state.reset_news.event = null;
context.applyResetNews(state);
assert.equal(element('reset-body').hidden, true);

state.reset_news.event = {
  type: 'direct_reset', status: 'announced', precision: 'deadline',
  from: seconds('2026-12-03T16:00:00+08:00'), through: seconds('2026-12-03T16:00:00+08:00'),
  estimate_basis: 'source', estimate_from: seconds('2026-12-02T16:00:00+08:00'),
  estimate_through: seconds('2026-12-03T17:00:00+08:00'), estimate_reason: '按原帖换算并预留缓冲',
};
state.packet.ts = seconds('2026-12-02T15:00:00+08:00');
context.applyResetNews(state);
assert.equal(element('reset-relative').textContent, '距预计开始 1小时0分');
state.packet.ts = seconds('2026-12-03T16:30:00+08:00');
context.applyResetNews(state);
assert.equal(element('reset-title').textContent, '额度重置 · 预告');
assert.equal(element('reset-relative').textContent, '已进入预计重置时段');
assert.equal(element('reset-timing').textContent, '原帖称 12/03 16:00 前完成');
assert.equal(element('reset-estimate').textContent, '预计时段 12/02 16:00 至 12/03 17:00');
assert.equal(element('reset-estimate-reason').textContent, '按原帖换算并预留缓冲');

// Load the actual preview form logic into the same fake DOM.
Object.assign(context, {resetPreviewActive: false, resetPreviewSaving: false,
  resetPreviewDirty: false, resetPreviewOffset: 480, previewPage: 'dashboard',
  timezoneLabel: () => 'UTC+08:00'});
element('reset-preview-estimate').type = 'checkbox';
vm.runInContext(html.slice(html.indexOf('function previewDateInput('),
  html.indexOf('async function postResetPreview(')), context);
vm.runInContext(html.slice(html.indexOf('function updateResetPreview(){'),
  html.indexOf("$('reset-preview-form').addEventListener('change'")), context);
let sent;
context.postResetPreview = payload => {sent = JSON.parse(JSON.stringify(payload));};
state.reset_news = {enabled: false, stale: true, error: '真实消息查询失败',
  event: {type: 'direct_reset', status: 'confirmed', confirmed_at: state.packet.ts}};
state.reset_preview = {mode: 'announced', page: 'dashboard', event: {
  type: 'reset_credit', status: 'announced', precision: 'date',
  from: seconds('2026-11-12T16:00:00+08:00'),
  through: seconds('2026-11-13T16:00:00+08:00'),
  estimate_from: seconds('2026-11-13T08:30:00+08:00'),
  estimate_through: seconds('2026-11-13T13:30:00+08:00'),
}};
state.serial = {device_page: 'settings'};
const liveBefore = JSON.stringify(state.reset_news);
context.applyResetNews(state);
assert.equal(element('cfg-reset-news').checked, false);
assert.equal(element('reset-body').hidden, false);
assert.match(element('reset-title').textContent, /重置卡发放.*预告.*模拟/);
assert.match(element('reset-context').textContent, /模拟.*实体屏/);
assert.equal(element('reset-warning').hidden, true);
assert.equal(element('reset-links').hidden, true);
assert.equal(element('reset-preview-controls').hidden, false);
assert.equal(element('reset-preview-estimate').checked, true);
assert.equal(element('reset-preview-estimate-from').value, '2026-11-13T08:30');
assert.equal(element('reset-preview-estimate-from').disabled, false);
context.updateResetPreview();
assert.equal(sent.estimate_from, state.reset_preview.event.estimate_from);
assert.equal(sent.estimate_through, state.reset_preview.event.estimate_through);
assert.equal(sent.precision, 'date');
element('reset-preview-estimate').checked = false;
context.syncResetPreviewFields();
context.updateResetPreview();
assert.equal(sent.estimate_from, undefined);
assert.equal(element('reset-preview-estimate-from-field').hidden, true);
assert.equal(element('reset-preview-estimate-from').disabled, true);
assert.equal(element('reset-preview-estimate-from').required, false);

element('reset-preview-state').value = 'confirmed';
element('reset-preview-estimate').checked = true;
context.syncResetPreviewFields();
context.updateResetPreview();
assert.equal(sent.mode, 'confirmed');
assert.equal(sent.estimate_from, undefined);
assert.equal(element('reset-preview-estimate-field').hidden, true);
state.reset_preview = {mode: 'confirmed', page: 'reset', event: {
  type: 'direct_reset', status: 'confirmed', confirmed_at: state.packet.ts}};
context.applyResetNews(state);
assert.match(element('reset-title').textContent, /额度重置.*公开确认.*模拟/);
assert.equal(element('reset-estimate').hidden, true);
assert.equal(element('reset-preview-estimate').checked, false);
state.reset_preview = {mode: 'empty', page: 'dashboard', event: null};
context.applyResetNews(state);
assert.equal(element('reset-body').hidden, true);
assert.equal(element('reset-empty').textContent, '模拟：暂无消息');
assert.equal(element('reset-preview-controls').hidden, false);
state.reset_preview = {mode: 'live', event: null};
context.applyResetNews(state);
assert.equal(element('reset-preview-controls').hidden, true);
assert.equal(element('reset-links').hidden, false);
assert.match(element('reset-context').textContent, /真实消息/);
assert.equal(element('reset-empty').textContent, '重置消息已关闭');
assert.equal(JSON.stringify(state.reset_news), liveBefore);
state.reset_news.enabled = true;
context.applyResetNews(state);
assert.match(element('reset-title').textContent, /额度重置.*公开确认/);
assert.doesNotMatch(element('reset-title').textContent, /模拟/);
assert.match(html, /\.reset-links\[hidden\]/);
console.log('Real and simulated messages, estimate form, isolation and switch-off passed.');
