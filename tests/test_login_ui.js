/* Login-item controls use fake HTTP; the user's macOS settings stay untouched. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../src/bridge/web/index.html'), 'utf8');
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {disabled: true, checked: false, textContent: '',
    addEventListener(event, handler) { this[event] = handler; }});
  return elements.get(id);
};
const context = vm.createContext({$: element, configDirty: true});
vm.runInContext(html.slice(html.indexOf('let launchAtLoginSaving='),
  html.indexOf('function applyMenuBarVisibility(')), context);

(async () => {
  const toggle = element('cfg-login');
  context.applyLaunchAtLogin({launch_at_login: null});
  assert.equal(toggle.disabled, true);
  assert.match(toggle.title, /macOS/);
  context.applyLaunchAtLogin({launch_at_login: false, show_menu_bar_icon: false});
  assert.equal(toggle.disabled, false);
  for (const enabled of [true, false]) {
    toggle.checked = enabled;
    let finish;
    context.fetch = (url, options) => {
      assert.equal(url, '/api/launch-at-login');
      assert.equal(options.method, 'POST');
      assert.deepEqual(JSON.parse(options.body), {enabled});
      return new Promise(resolve => { finish = resolve; });
    };
    const saving = toggle.change();
    assert.equal(toggle.disabled, true);
    context.applyLaunchAtLogin({launch_at_login: !enabled});
    assert.equal(toggle.checked, enabled);
    finish({ok: true, json: async () => ({ok: true, launch_at_login: enabled})});
    await saving;
    assert.equal(toggle.disabled, false);
    assert.equal(toggle.checked, enabled);
    assert.equal(context.configDirty, true);
    assert.match(element('save-status').textContent, /其他更改尚未保存/);
  }
  for (const failure of ['server', 'network']) {
    toggle.checked = true;
    context.fetch = async () => {
      if (failure === 'network') throw Error('offline');
      return {ok: false, json: async () => ({ok: false, error: 'read-only'})};
    };
    await toggle.change();
    assert.equal(toggle.checked, false);
    assert.equal(toggle.disabled, false);
    assert.match(element('save-status').textContent, /设置失败/);
  }
  context.applyLaunchAtLogin({launch_at_login: true});
  assert.equal(toggle.checked, true);
  assert.match(html, /setFlip\(p.flip\);applyMenuBarVisibility\(s\);applyLaunchAtLogin\(s\)/);
  console.log('Login-item enable, disable, external changes and failure recovery passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
