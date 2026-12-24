import assert from 'node:assert/strict';
import test from 'node:test';
import { createConfigPanel } from '../frontend/src/adv/config_panel.js';
import { getTextSize } from '../frontend/src/adv/text_size.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { memoryStorage, mountApp } from './helpers/adv_log_app.mjs';

function setup(t, options = {}) {
  const h = mountApp(t, { voice: false, ...options, settings: { advTextIntervalMs: 0, ...options.settings } });
  h.start();
  h.line(0);
  const panel = () => h.app.configPanel, find = selector => panel().element.querySelector(selector);
  return Object.defineProperties(h, Object.getOwnPropertyDescriptors({ panel, find,
    get controls() { return panel().controls; },
    open: () => h.app.action('settings'),
    press: name => find(`.adv-config-btn-${name}`).click(),
    set(name, value) {
      const control = panel().controls[name];
      control.value = value;
      control.dispatchEvent({ type: control.tagName === 'SELECT' ? 'change' : 'input' });
    },
    stageShows: () => [h.q('.adv-band').style['--adv-window-opacity'], h.q('.adv-primary-text').textContent,
      h.q('.adv-subtitle-text').textContent] }));
}

test('changes show on the stage at once, survive a reply streaming behind, and closing takes them back', t => {
  const h = setup(t, { settings: { advWindowOpacity: 75 } }), before = ['75', '「你好世界。」', '「こんにちは。」'];
  h.open();
  assert.equal(h.app.player.state, 'suspended');
  h.set('advWindowOpacity', '35');
  h.set('advPrimaryLanguage', 'ja');
  assert.deepEqual(h.stageShows(), ['35', '「こんにちは。」', '「你好世界。」']);
  h.set('advSubtitleLanguage', 'none');
  h.app.update();
  assert.deepEqual(h.stageShows(), ['35', '「こんにちは。」', '']);
  h.set('textSize', '130');
  const { advWindowOpacity, textSize } = h.panel().valElements;
  assert.deepEqual([advWindowOpacity.textContent, textSize.textContent], ['35%', '130%']);
  const sample = [['50', 150], ['0', 0]].map(([interval, ms]) => {
    h.set('advTextIntervalMs', interval);
    h.clock.tick(ms);
    return h.find('.adv-config-sample-text').textContent.length;
  });
  assert.ok(sample[0] === 3 && sample[1] > 10, 'a sample line types at the chosen speed');
  h.press('close');
  h.app.update();
  assert.deepEqual([h.stageShows(), h.panel().isOpen], [before, false]);
});

test('every setting is saved with the chat, volume and text size for this device, and all is shown again', t => {
  globalThis.localStorage = memoryStorage();
  t.after(() => { delete globalThis.localStorage; });
  const h = setup(t);
  const chosen = { advPlayerName: '爱丽丝', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh', advWindowOpacity: 45,
    advTextIntervalMs: 15, advAutoBaseMs: 3500, advAutoPerCharMs: 85, advAutoMode: 'normal', advReplyLength: 'long', advNarration: true, advOfferIdeas: true,
    advIdleOpening: '10', advOutfit: 'summer_uniform', advBlink: false, advLipSync: false, advInterruptVoice: false };
  const all = { ...chosen, voiceVolume: '140', textSize: '130' };
  const shown = () => Object.keys(all).map(name => h.controls[name].value);
  let before;
  for (const leave of ['cancel', 'save']) {
    h.open();
    before ??= shown();
    assert.deepEqual(shown(), before, 'nothing is kept until it is saved');
    for (const [name, value] of Object.entries(all)) {
      if (typeof value === 'boolean') h.controls[name].click();
      else h.set(name, String(value));
    }
    h.press(leave);
  }
  for (const [name, value] of Object.entries(chosen)) assert.equal(h.active.settings[name], value, name);
  assert.deepEqual([localStorage.getItem('g2v.voiceVolume.v1'), getTextSize()], ['{"1":140}', 130]);
  h.open();
  assert.deepEqual(shown(), Object.values(all).map(String));
});

test('a wrong value is pointed out and nothing is saved until it is right', t => {
  const h = setup(t);
  h.open();
  for (const [name, bad, good, field = name] of [
    ['advPlayerName', '   ', '名字'], ['advPlayerName', '🌸'.repeat(41), '名字'], ['advWindowOpacity', '150', '75'],
    ['advSubtitleLanguage', 'zh', 'ja', 'advLanguages'], ['advOutfit', '../evil/path', 'valid_costume-1'],
  ]) {
    h.set(name, bad);
    h.press('save');
    assert.deepEqual([h.panel().isOpen, h.panel().errorElements[field].hidden], [true, false], `${name} ${bad}`);
    assert.equal(h.active.settings.advPlayerName, '我');
    h.set(name, good);
  }
  h.press('save');
  assert.deepEqual([h.panel().isOpen, h.active.settings.advPlayerName], [false, '名字']);
});

test('the open panel keeps the keyboard from F8 to Esc, also while a Chinese candidate is chosen', t => {
  const h = setup(t, { settings: { advWindowOpacity: 75 } }), button = h.q('.adv-qm-btn-config'), { textbox } = h.app;
  const key = (target, name, extra) => !target.dispatchEvent({ type: 'keydown', key: name, ...extra });
  const inside = () => h.panel().isOpen && h.panel().element.contains(h.doc.activeElement);
  button.focus();
  for (const composing of [{ isComposing: true }, { keyCode: 229 }]) {
    key(h.stage, 'F8', composing);
    assert.equal(h.panel().isOpen, false);
    key(h.stage, 'F8');
    for (const steal of [() => textbox.inputElement.focus(), () => textbox.enterInput(), () => h.app.update()]) {
      steal();
      assert.ok(inside());
    }
    const last = h.find('.adv-config-btn-save');
    last.focus();
    key(last, 'Tab');
    assert.ok(inside() && h.doc.activeElement !== last);
    h.set('advWindowOpacity', '35');
    assert.deepEqual(['Escape', 'Tab'].map(name => key(h.controls.advPlayerName, name, composing)), [false, false]);
    assert.deepEqual([h.panel().isOpen, h.stageShows()[0]], [true, '35']);
    key(h.controls.advPlayerName, 'Escape');
    assert.deepEqual([h.panel().isOpen, h.stageShows()[0]], [false, '75']);
    assert.equal(h.doc.activeElement, button);
  }
});

test('the panel turns the voice off and leads on to the model and chat settings', t => {
  const seen = [];
  const h = setup(t, { voice: true, toggleVoice: () => seen.push('voice'), onHome: () => seen.push('home') });
  h.open();
  h.find('#cfg-voiceMode').click();
  assert.deepEqual([h.find('#cfg-voiceMode').getAttribute('aria-pressed'), seen], ['false', []]);
  h.press('save');
  for (const button of ['models', 'session', 'home']) {
    h.open();
    h.find(`#cfg-btn-${button}`).click();
    assert.equal(h.panel().isOpen, false);
  }
  assert.deepEqual([h.calls, seen], [{ models: 1, settings: 1 }, ['voice', 'home']]);
});

test('the outfit list names what is installed and keeps a chosen one that is missing', async t => {
  const costumes = [{ id: 'school uniform ', name: '水手服' }, { id: 'casual_wear', name: '便服' }];
  const pack = { enabled: true, defaultCostume: 'casual_wear', sprites: {}, faces: {}, expressionSets: {}, costumes };
  const h = setup(t, { loadPortrait: async () => pack });
  await microtasks();
  const installed = [['', '默认（角色包默认）'], ['school uniform ', '水手服'], ['casual_wear', '便服']];
  const gone = ['dlc_gothic', '（未安装）dlc_gothic'];
  for (const [chosen, missing] of [['school uniform ', []], ['dlc_gothic', [gone]], ['', []]]) {
    h.active.settings.advOutfit = chosen;
    h.open();
    const options = h.controls.advOutfit.querySelectorAll('option').map(o => [o.value, o.textContent]);
    assert.deepEqual([options, h.controls.advOutfit.value], [[...installed, ...missing], chosen]);
    h.press('save');
    assert.equal(h.active.settings.advOutfit, chosen);
  }
});

// The panel alone, with a save that the test finishes.
function openPanel(t) {
  const doc = fakeDocument(), errors = [], writes = [];
  let session = { id: 'first', settings: { ...DEFAULT_SESSION_SETTINGS } };
  const panel = createConfigPanel(doc.body, { documentObj: doc, clock: fakeClock(), getSession: () => session,
    saveSettings: values => new Promise((resolve, reject) => writes.push({ values, resolve, reject })),
    onSaveError: (error, origin) => errors.push([error.message, origin.id]) });
  t.after(() => panel.destroy());
  panel.open();
  const name = panel.controls.advPlayerName, error = () => doc.getElementById('cfg-global-error');
  return { panel, errors, writes, name, error,
    async save(outcome, value) {
      const saving = panel.save();
      writes.at(-1)[outcome](value);
      return saving;
    },
    leave() { session = { ...session, id: 'second' }; } };
}

test('the panel closes once the save is confirmed; a failure keeps the words for another try', async t => {
  const h = openPanel(t);
  h.name.value = '保留这个名字';
  for (const [outcome, value, said] of [['reject', new Error('连接中断'), /连接中断/], ['resolve', false, /未能确认/]]) {
    assert.equal(await h.save(outcome, value), false);
    assert.match(h.error().textContent, said);
    assert.deepEqual([h.panel.isOpen, h.name.value], [true, '保留这个名字']);
  }
  const saving = h.panel.save();
  h.panel.save();
  assert.deepEqual([h.writes.length, h.panel.isOpen, h.panel.saving], [3, true, true], 'a double click saves once');
  h.name.value = '稍后改的名字';
  h.writes[2].resolve();
  await saving;
  assert.deepEqual([h.panel.isOpen, h.name.value], [true, '稍后改的名字'], 'words written meanwhile stay open');
  assert.deepEqual([await h.save('resolve'), h.panel.isOpen, h.panel.save()], [true, false, false]);
  h.panel.open();
  const late = h.save('reject', new Error('迟到'));
  h.panel.close({ revert: true });
  h.panel.open();
  h.name.value = '重新打开后的草稿';
  await late;
  assert.deepEqual([h.panel.isOpen, h.name.value, h.error().hidden], [true, '重新打开后的草稿', true]);
  assert.deepEqual(h.errors, [['迟到', 'first']]);
});

test('closing with unsaved changes offers to save just those, in the chat they were made in', async t => {
  const h = openPanel(t);
  assert.equal(h.panel.close({ revert: true }), null, 'nothing was edited');
  h.panel.open();
  h.name.value = '小雨';
  const save = h.panel.close({ revert: true });
  assert.equal(h.writes.length, 0);
  for (const [answer, result] of [['reject', null], ['resolve', true]]) {
    const pending = save();
    h.writes.at(-1)[answer](new Error('连接中断'));
    assert.equal(await pending, result);
  }
  assert.deepEqual(h.errors, [['连接中断', 'first']]);
  assert.deepEqual(h.writes[1].values, { advPlayerName: '小雨' });
  h.leave();
  assert.deepEqual([await save(), h.writes.length], [false, 2]);
});
