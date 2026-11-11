/* Quit interactions use fake HTTP and never stop the user's application. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../src/bridge/web/index.html'), 'utf8');
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {value: '', textContent: '', disabled: false, style: {}});
  return elements.get(id);
};
const dashboard = {}, actions = {};
let confirmed = true, scheduled = 0;
const context = vm.createContext({$: element, programUpdating: false, programStatus: 'idle',
  programUpdateSupported: true, serialConnected: true, selectedProgramFile: null,
  configDirty: false, AbortSignal, clearTimeout() {},
  window: {confirm: () => confirmed},
  document: {hidden: false, querySelector: selector => selector === '.dashboard' ? dashboard : actions},
  setTimeout() { scheduled++; }, update() { throw Error('unexpected poll'); }
});
vm.runInContext(html.slice(html.indexOf('function programBusy('), html.indexOf('function apply(s)')), context);
vm.runInContext(html.slice(html.indexOf('let refreshTimer;'),
  html.indexOf("document.addEventListener('visibilitychange'")), context);

(async () => {
  const button = element('quit');
  for (const status of ['preparing', 'uploading', 'restarting']) {
    context.applyProgramState({program_update: {status}});
    assert.equal(button.disabled, true);
  }
  context.applyProgramState({program_update: {status: 'idle'}});
  assert.equal(button.disabled, false);
  context.configDirty = true;
  confirmed = false;
  context.fetch = () => { throw Error('cancelled exit sent a request'); };
  await context.quitApp();
  assert.equal(button.disabled, false);
  confirmed = true;
  for (const failure of ['server', 'network']) {
    context.fetch = async () => {
      if (failure === 'network') throw Error('offline');
      return {ok: false, json: async () => ({ok: false, error: '正在更新 K210'})};
    };
    await context.quitApp();
    assert.equal(button.disabled, false);
    assert.match(element('save-status').textContent, /退出失败/);
  }
  let finish, requests = 0;
  context.fetch = (url, options) => {
    requests++;
    assert.equal(url, '/api/quit');
    assert.equal(options.method, 'POST');
    assert.equal(options.headers['Content-Type'], 'application/json');
    assert.equal(options.body, '{}');
    return new Promise(resolve => { finish = resolve; });
  };
  const quitting = context.quitApp();
  assert.equal(button.disabled, true);
  await context.quitApp();
  assert.equal(requests, 1);
  finish({ok: true, json: async () => ({ok: true})});
  await quitting;
  assert.match(element('offline').textContent, /可关闭此页面/);
  assert.equal(dashboard.inert, true);
  assert.equal(actions.inert, true);
  const before = scheduled;
  context.scheduleRefresh();
  assert.equal(scheduled, before);
  console.log('Quit, update protection, unsaved settings, retries and stopped polling passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
