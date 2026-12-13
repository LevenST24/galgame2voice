// The 另开一段对话 draft shows no status: a status change must not rebuild it under the player.
import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument, fakeClock, microtasks } from './helpers/adv_dom.mjs';
import { createTitleScreen } from '../frontend/src/adv/title.js';

test('an open draft dropdown and its focus survive a home status change', async t => {
  const doc = fakeDocument(), clock = fakeClock();
  const stage = doc.createElement('div'); stage.className = 'adv-stage'; doc.body.appendChild(stage);
  const root = doc.createElement('div'); root.className = 'adv-layer-overlay'; stage.appendChild(root);
  let status = { model: { state: 'ok', label: '假模型' }, modelLoaded: true, hasModel: true, engine: { state: 'starting' } };
  const session = { id: 'a', title: '对话a', characterName: '角色甲', updatedAt: Date.now(), hasUserMessages: true,
    settings: { voiceProfileId: 7, advBackground: '', advBgTime: 'auto' }, excerpt: { zh: '你好' }, lastLine: '你好', background: '' };
  const ui = createTitleScreen(root, { documentObj: doc, clock, actions: {
    listSessions: () => [session], getActiveId: () => 'a', getStatus: async () => status, previewSession: async () => {},
    listCharacters: () => [{ id: 7, name: '角色甲' }, { id: 8, name: '角色乙' }],
    getBackgrounds: () => [{ key: 'w/sea', name: '海边' }],
  } });
  t.after(() => ui.destroy()); ui.open(); await microtasks();
  ui.element.querySelector('.home-new').click();
  ui.element.querySelector('.home-pick-voiceProfileId').click();
  const options = ui.element.querySelectorAll('.home-option');
  assert.equal(options.length, 2, 'the character dropdown is open');
  options[1].focus();
  assert.equal(doc.activeElement, options[1]);
  // The voice engine finishes starting while the player is choosing.
  status = { ...status, engine: { state: 'ready', base_url: 'http://127.0.0.1:9880' } };
  clock.tick(5000); await microtasks();
  assert.equal(ui.element.querySelectorAll('.home-option').length, 2, 'the dropdown stays open');
  assert.equal(doc.activeElement === options[1], true, 'focus stays on the option the player was on');
});
