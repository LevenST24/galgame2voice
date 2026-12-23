import assert from 'node:assert/strict';
import test from 'node:test';
import { createConfigPanel } from '../frontend/src/adv/config_panel.js';
import { getTextSize } from '../frontend/src/adv/text_size.js';
import { pickSettings } from '../frontend/src/session_data.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { memoryStorage, mountApp } from './helpers/adv_log_app.mjs';

function setup(t, options = {}) {
  const h = mountApp(t, { voice: false, ...options, settings: { advTextIntervalMs: 0, ...options.settings },
    saveSettings: patch => {
      h.active.settings = pickSettings({ ...h.active.settings, ...patch }, DEFAULT_SESSION_SETTINGS);
    } });
  h.start();
  h.line(0);
  const panel = () => h.app.configPanel;
  return { ...h, app: h.app, get active() { return h.active; }, panel,
    get controls() { return panel().controls; },
    open: () => h.app.action('settings'),
    find: selector => panel().element.querySelector(selector),
    save: () => panel().element.querySelector('.adv-config-btn-save').click(),
    cancel: () => panel().element.querySelector('.adv-config-btn-cancel').click(),
    set(name, value) {
      const control = panel().controls[name];
      control.value = value;
      control.dispatchEvent({ type: control.tagName === 'SELECT' ? 'change' : 'input' });
    },
    stageShows: () => [h.q('.adv-band').style['--adv-window-opacity'], h.q('.adv-primary-text').textContent,
      h.q('.adv-subtitle-text').textContent] };
}

test('changes show on the stage at once, survive a reply streaming behind, and cancel takes them back', t => {
  const h = setup(t, { settings: { advWindowOpacity: 75 } }), before = ['75', '「你好世界。」', '「こんにちは。」'];
  assert.deepEqual(h.stageShows(), before);
  h.open();
  assert.equal(h.app.player.state, 'suspended');
  h.set('advWindowOpacity', '35');
  h.set('advPrimaryLanguage', 'ja');
  assert.deepEqual(h.stageShows(), ['35', '「こんにちは。」', '「你好世界。」']);
  h.set('advSubtitleLanguage', 'none');
  h.app.update();
  assert.deepEqual(h.stageShows(), ['35', '「こんにちは。」', '']);
  assert.equal(h.panel().valElements.advWindowOpacity.textContent, '35%');
  h.find('.adv-config-btn-close').click();
  h.app.update();
  assert.deepEqual([h.stageShows(), h.panel().isOpen], [before, false]);
  assert.equal(h.active.settings.advPrimaryLanguage, 'zh');
});

test('every setting is saved for this chat only, volume and text size for this device, and all is shown again', t => {
  globalThis.localStorage = memoryStorage();
  t.after(() => { delete globalThis.localStorage; });
  const h = setup(t), device = { voiceVolume: '140', textSize: '130' };
  const chosen = { advPlayerName: '爱丽丝', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh', advWindowOpacity: 45,
    advTextIntervalMs: 15, advAutoBaseMs: 3500, advAutoPerCharMs: 85, advAutoMode: 'normal', advReplyLength: 'long',
    advIdleOpening: '10', advOutfit: 'summer_uniform', advBlink: false, advLipSync: false, advInterruptVoice: false };
  const shown = () => Object.keys({ ...chosen, ...device }).map(name => h.controls[name].value);
  h.open();
  const before = shown();
  for (const leave of ['cancel', 'save']) {
    assert.deepEqual(shown(), before, 'nothing is kept until it is saved');
    for (const [name, value] of Object.entries({ ...chosen, ...device })) {
      if (value === false) h.controls[name].click();
      else h.set(name, String(value));
    }
    h[leave]();
    if (leave === 'cancel') h.open();
  }
  for (const [name, value] of Object.entries(chosen)) assert.equal(h.active.settings[name], value, name);
  assert.deepEqual([localStorage.getItem('g2v.voiceVolume.v1'), getTextSize()], ['{"1":140}', 130]);
  h.switchSession(1);
  assert.deepEqual([h.active.settings.advPlayerName, h.active.settings.advWindowOpacity], ['我', 75]);
  h.switchSession(0);
  h.open();
  assert.deepEqual(shown(), Object.values({ ...chosen, ...device }).map(String));
});

test('a wrong value is pointed out and nothing is saved until it is right', t => {
  const h = setup(t);
  h.open();
  for (const [name, bad, good, field = name] of [
    ['advPlayerName', '   ', '名字'], ['advPlayerName', '🌸'.repeat(41), '名字'], ['advWindowOpacity', '150', '75'],
    ['advSubtitleLanguage', 'zh', 'ja', 'advLanguages'], ['advOutfit', '../evil/path', 'valid_costume-1'],
  ]) {
    h.set(name, bad);
    h.save();
    assert.deepEqual([h.panel().isOpen, h.panel().errorElements[field].hidden], [true, false], `${name} ${bad}`);
    assert.equal(h.active.settings.advPlayerName, '我');
    h.set(name, good);
  }
  h.save();
  assert.deepEqual([h.panel().isOpen, h.active.settings.advPlayerName], [false, '名字']);
});

test('a sample line types at the chosen speed', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 40 } });
  h.open();
  const sample = () => h.find('.adv-config-sample-text').textContent.length;
  h.clock.tick(120);
  assert.equal(sample(), 3);
  h.set('advTextIntervalMs', '0');
  const whole = sample();
  h.set('advTextIntervalMs', '50');
  h.clock.tick(50);
  assert.equal(sample(), 1);
  h.reduceMotion();
  h.set('advTextIntervalMs', '50');
  assert.ok(whole > 10 && sample() === whole);
});

test('F8 opens the panel, but no key is taken while a Chinese candidate is chosen', t => {
  const h = setup(t, { settings: { advWindowOpacity: 75 } });
  const press = (target, key, extra) => !target.dispatchEvent({ type: 'keydown', key, ...extra });
  for (const composing of [{ isComposing: true }, { keyCode: 229 }]) press(h.stage, 'F8', composing);
  assert.equal(h.panel().isOpen, false);
  h.app.textbox.setDraft('保留玩家草稿');
  const button = h.q('.adv-qm-btn-config');
  button.focus();
  press(h.stage, 'F8');
  assert.ok(h.panel().isOpen && h.panel().element.contains(h.doc.activeElement));
  h.set('advWindowOpacity', '35');
  for (const composing of [{ isComposing: true }, { keyCode: 229 }]) {
    assert.equal(press(h.controls.advPlayerName, 'Escape', composing), false);
    assert.equal(press(h.controls.advPlayerName, 'Tab', composing), false);
  }
  assert.deepEqual([h.panel().isOpen, h.stageShows()[0]], [true, '35']);
  press(h.controls.advPlayerName, 'Escape');
  assert.deepEqual([h.panel().isOpen, h.stageShows()[0]], [false, '75']);
  assert.deepEqual([h.doc.activeElement, h.app.textbox.draft], [button, '保留玩家草稿']);
});

test('the open panel keeps the keyboard, and leads on to the voice, model and chat settings', t => {
  const toggled = [], left = [];
  const h = setup(t, { voiceEnabled: () => true, toggleVoice: () => toggled.push(1), onHome: () => left.push('home') });
  h.q('.adv-qm-btn-config').click();
  const inside = () => h.panel().element.contains(h.doc.activeElement);
  const { textbox } = h.app;
  for (const steal of [() => textbox.inputElement.focus(), () => textbox.enterInput(), () => h.app.update()]) {
    steal();
    assert.ok(inside());
  }
  const last = h.find('.adv-config-btn-save');
  last.focus();
  h.find('.adv-config-dialog').dispatchEvent({ type: 'keydown', key: 'Tab' });
  assert.ok(inside() && h.doc.activeElement !== last);
  h.find('#cfg-voiceMode').click();
  assert.deepEqual([h.find('#cfg-voiceMode').getAttribute('aria-pressed'), toggled.length], ['false', 0]);
  h.save();
  assert.equal(toggled.length, 1);
  for (const [button, call] of [['#cfg-btn-models', 'models'], ['#cfg-btn-session', 'settings']]) {
    h.open();
    h.find(button).click();
    assert.deepEqual([h.calls[call], h.panel().isOpen], [1, false]);
  }
  h.open();
  h.find('#cfg-btn-home').click();
  assert.deepEqual([left, h.panel().isOpen], [['home'], false]);
});

test('the outfit list names what is installed and keeps a chosen one that is missing', async t => {
  const costumes = [{ id: 'school uniform ', name: '水手服' }, { id: 'casual_wear', name: '便服' }];
  const pack = { enabled: true, defaultCostume: 'casual_wear', sprites: {}, faces: {}, expressionSets: {}, costumes };
  const h = setup(t, { loadPortrait: async () => pack, settings: { advOutfit: 'school uniform ' } });
  await microtasks();
  const options = () => h.controls.advOutfit.querySelectorAll('option').map(o => [o.value, o.textContent]);
  const installed = [['', '默认（角色包默认）'], ['school uniform ', '水手服'], ['casual_wear', '便服']];
  h.open();
  assert.deepEqual([options(), h.controls.advOutfit.value], [installed, 'school uniform ']);
  h.save();
  assert.equal(h.active.settings.advOutfit, 'school uniform ');
  h.active.settings.advOutfit = 'dlc_gothic';
  h.open();
  assert.deepEqual([options().at(-1), h.controls.advOutfit.value], [['dlc_gothic', '（未安装）dlc_gothic'], 'dlc_gothic']);
  h.set('advOutfit', '');
  h.save();
  assert.equal(h.active.settings.advOutfit, '');
});

// The panel alone, with a save that the test finishes.
function openPanel(t) {
  const doc = fakeDocument(), errors = [], writes = [];
  let session = { id: 'first', settings: { ...DEFAULT_SESSION_SETTINGS } };
  const panel = createConfigPanel(doc.body, { documentObj: doc, clock: fakeClock(), getSession: () => session,
    saveSettings: values => {
      const answer = {};
      const saved = new Promise((resolve, reject) => Object.assign(answer, { values, resolve, reject }));
      writes.push(answer);
      return saved;
    },
    onSaveError: (error, origin) => errors.push([error.message, origin.id]) });
  t.after(() => panel.destroy());
  panel.open();
  const name = panel.controls.advPlayerName;
  return { panel, errors, writes, name, error: () => doc.getElementById('cfg-global-error'),
    leave() { session = { ...session, id: 'second' }; } };
}

test('the panel closes once the save is confirmed; a failure keeps the words for another try', async t => {
  const h = openPanel(t);
  h.name.value = '保留这个名字';
  const first = h.panel.save();
  h.panel.save();
  assert.deepEqual([h.writes.length, h.panel.isOpen, h.panel.saving], [1, true, true]);
  h.writes[0].reject(new Error('连接中断'));
  assert.equal(await first, false);
  assert.match(h.error().textContent, /连接中断|保存/);
  assert.deepEqual([h.panel.isOpen, h.name.value], [true, '保留这个名字']);
  const denied = h.panel.save();
  h.writes[1].resolve(false);
  assert.equal(await denied, false);
  assert.match(h.error().textContent, /未能确认/);
  const second = h.panel.save();
  h.name.value = '稍后改的名字';
  h.writes[2].resolve();
  await second;
  assert.deepEqual([h.panel.isOpen, h.name.value], [true, '稍后改的名字'], 'words written meanwhile stay open');
  const last = h.panel.save();
  h.writes[3].resolve();
  assert.deepEqual([await last, h.panel.isOpen, h.panel.save()], [true, false, false]);
  assert.deepEqual(h.writes.map(w => w.values.advPlayerName), ['保留这个名字', '保留这个名字', '保留这个名字', '稍后改的名字']);
});

test('a late answer does not touch a panel opened again, and a save that fails at once says so', async t => {
  for (const outcome of ['resolve', 'reject']) {
    const h = openPanel(t), pending = h.panel.save();
    h.panel.close({ revert: true });
    h.panel.open();
    h.name.value = '重新打开后的草稿';
    h.writes[0][outcome](new Error('迟到'));
    await pending;
    assert.deepEqual([h.panel.isOpen, h.name.value, h.error().hidden], [true, '重新打开后的草稿', true]);
    assert.deepEqual(h.errors, outcome === 'reject' ? [['迟到', 'first']] : []);
    h.writes.push = () => { throw new Error('无法写入'); };
    assert.equal(await h.panel.save(), false);
    assert.match(h.error().textContent, /无法写入/);
  }
});

test('closing with unsaved changes offers to save just those, in the chat they were made in', async t => {
  const h = openPanel(t);
  assert.equal(h.panel.close({ revert: true }), null, 'nothing was edited');
  h.panel.open();
  h.name.value = '小雨';
  const save = h.panel.close({ revert: true }), tries = [];
  assert.equal(h.writes.length, 0);
  for (const answer of ['reject', 'resolve']) {
    const pending = save();
    h.writes.at(-1)[answer](new Error('连接中断'));
    tries.push(await pending);
  }
  assert.deepEqual([tries, h.errors], [[null, true], [['连接中断', 'first']]]);
  assert.deepEqual(h.writes[1].values, { advPlayerName: '小雨' });
  h.leave();
  assert.deepEqual([await save(), h.writes.length], [false, 2]);
});
