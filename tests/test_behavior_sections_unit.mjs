import test from 'node:test';
import assert from 'node:assert/strict';

import {
  createBehaviorFormHelpers,
  renderBasicSection,
  renderEasterEggsSection,
  renderPositiveSection,
  renderStoryEventsSection,
} from '../frontend/src/controllers/behavior_sections.js';

function createFakeElement(tagName) {
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: tagName.toUpperCase(),
    className: '',
    textContent: '',
    value: '',
    type: '',
    step: '',
    checked: false,
    selected: false,
    disabled: false,
    children: [],
    append(...nodes) {
      for (const n of nodes) this.children.push(n);
    },
    appendChild(node) {
      this.children.push(node);
      return node;
    },
    setAttribute(k, v) {
      attrs.set(k, String(v));
    },
    getAttribute(k) {
      return attrs.has(k) ? attrs.get(k) : null;
    },
    hasAttribute(k) {
      return attrs.has(k);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of listeners.get(type) || []) {
        fn(event);
      }
    },
    findAll(pred) {
      const out = [];
      const walk = (node) => {
        if (pred(node)) out.push(node);
        for (const child of node.children || []) walk(child);
      };
      walk(this);
      return out;
    },
    findOne(pred) {
      return this.findAll(pred)[0] || null;
    },
  };
  return el;
}

function createFakeDoc() {
  return {
    createElement(tag) {
      return createFakeElement(tag);
    },
  };
}

function makeCtx(disabled = false) {
  let dirtyCount = 0;
  let rerenderCount = 0;
  const doc = createFakeDoc();
  const helpers = createBehaviorFormHelpers({
    doc,
    isDisabled: () => disabled,
    onDirty: () => { dirtyCount += 1; },
    onRerender: () => { rerenderCount += 1; },
  });
  return {
    helpers,
    getDirty: () => dirtyCount,
    getRerender: () => rerenderCount,
  };
}

test('createBehaviorFormHelpers: makeTextInput/makeNumberInput/makeTextarea skip nullish attrs and fire onDirty+onChange', () => {
  const { helpers, getDirty } = makeCtx(false);
  const changes = [];
  const input = helpers.makeTextInput('init', { placeholder: 'ph', ignoredNull: null, ignoredUndef: undefined }, (v) => changes.push(v));
  assert.equal(input.type, 'text');
  assert.equal(input.value, 'init');
  assert.equal(input.disabled, false);
  assert.equal(input.getAttribute('placeholder'), 'ph');
  assert.equal(input.hasAttribute('ignoredNull'), false);
  assert.equal(input.hasAttribute('ignoredUndef'), false);

  input.value = 'next';
  input.dispatch('input');
  input.dispatch('change');
  assert.deepEqual(changes, ['next', 'next']);
  assert.equal(getDirty(), 2);

  const numChanges = [];
  const num = helpers.makeNumberInput(5, { min: 0, max: 10 }, (v) => numChanges.push(v));
  assert.equal(num.type, 'number');
  assert.equal(num.step, '1');
  assert.equal(num.value, '5');
  num.value = '8';
  num.dispatch('change');
  assert.deepEqual(numChanges, ['8']);
});

test('createBehaviorFormHelpers: renderSectionHeader respects disabled state on add click', () => {
  let added = 0;
  const enabledCtx = makeCtx(false);
  const header = enabledCtx.helpers.renderSectionHeader('标题', 2, 'add-item', '+ 添加', () => { added += 1; });
  const btn = header.findOne((el) => el.getAttribute('data-behavior-action') === 'add-item');
  assert.ok(btn);
  assert.equal(btn.disabled, false);
  btn.dispatch('click');
  assert.equal(added, 1);
  assert.equal(enabledCtx.getDirty(), 1);
  assert.equal(enabledCtx.getRerender(), 1);

  let disabledAdded = 0;
  const disabledCtx = makeCtx(true);
  const disabledHeader = disabledCtx.helpers.renderSectionHeader('标题', 0, 'add-item', '+ 添加', () => { disabledAdded += 1; });
  const disabledBtn = disabledHeader.findOne((el) => el.getAttribute('data-behavior-action') === 'add-item');
  assert.equal(disabledBtn.disabled, true);
  disabledBtn.dispatch('click');
  assert.equal(disabledAdded, 0);
  assert.equal(disabledCtx.getDirty(), 0);
  assert.equal(disabledCtx.getRerender(), 0);
});

test('renderBasicSection: handles inherit_default_compliments default and numeric fallback', () => {
  const { helpers, getDirty } = makeCtx(false);
  const config = {
    base_turn_points: 2,
    max_turn_points: 10,
    min_turn_points: -5,
  };
  const card = renderBasicSection(config, helpers);

  const checkbox = card.findOne((el) => el.getAttribute('data-behavior-field') === 'inherit_default_compliments');
  assert.equal(checkbox.checked, true);
  checkbox.checked = false;
  checkbox.dispatch('change');
  assert.equal(config.inherit_default_compliments, false);

  const baseInput = card.findOne((el) => el.getAttribute('data-behavior-field') === 'base_turn_points');
  baseInput.value = 'not-a-number';
  baseInput.dispatch('change');
  assert.equal(config.base_turn_points, 2);

  baseInput.value = '4';
  baseInput.dispatch('input');
  assert.equal(config.base_turn_points, 4);
  assert.equal(getDirty(), 3);
});

test('renderPositiveSection: empty state, add rule, badge fallback, field updates, and remove', () => {
  const { helpers, getDirty, getRerender } = makeCtx(false);
  const config = { positive_keywords: [] };
  const emptySection = renderPositiveSection(config, helpers);
  assert.equal(emptySection.findOne((el) => el.className === 'memory-panel-note')?.textContent, '暂无自定义喜好关键词规则。');

  const addBtn = emptySection.findOne((el) => el.getAttribute('data-behavior-action') === 'add-positive');
  addBtn.dispatch('click');
  assert.equal(config.positive_keywords.length, 1);
  assert.equal(getRerender(), 1);

  config.positive_keywords.push({ id: '   ', keywords: ['红茶'], delta: 5, reason: 'like' });
  const listSection = renderPositiveSection(config, helpers);
  const badges = listSection.findAll((el) => el.className === 'rel-lv');
  assert.equal(badges[1].textContent, '规则 #2');

  const firstCard = listSection.findOne((el) => el.getAttribute('data-behavior-rule') === 'positive' && el.getAttribute('data-index') === '0');
  const kwInput = firstCard.findOne((el) => el.getAttribute('data-rule-field') === 'keywords');
  kwInput.value = '猫、咖啡, 红茶';
  kwInput.dispatch('change');
  assert.deepEqual(config.positive_keywords[0].keywords, ['猫', '咖啡', '红茶']);

  const reasonInput = firstCard.findOne((el) => el.getAttribute('data-rule-field') === 'reason');
  reasonInput.value = '  favorite_drink  ';
  reasonInput.dispatch('change');
  assert.equal(config.positive_keywords[0].reason, 'favorite_drink');

  const delBtn = firstCard.findOne((el) => el.getAttribute('data-behavior-action') === 'remove-positive');
  delBtn.dispatch('click');
  assert.equal(config.positive_keywords.length, 1);
  assert.equal(getRerender(), 2);
  assert.ok(getDirty() >= 4);
});

test('renderEasterEggsSection: custom emotion option, nulling empty emotion, and disabled remove no-op', () => {
  const { helpers } = makeCtx(false);
  const config = {
    easter_eggs: [
      { id: 'egg_1', title: 't', triggers: ['hi'], chinese: 'cn', japanese: 'jp', emotion: 'custom_mood', min_level: 2, bonus_delta: 3 },
    ],
  };
  const section = renderEasterEggsSection(config, helpers);
  const select = section.findOne((el) => el.getAttribute('data-rule-field') === 'emotion');
  assert.ok(select.children.some((opt) => opt.value === 'custom_mood'));
  assert.equal(select.value, 'custom_mood');

  select.value = '';
  select.dispatch('change');
  assert.equal(config.easter_eggs[0].emotion, null);

  const disabledCtx = makeCtx(true);
  const disabledSection = renderEasterEggsSection(config, disabledCtx.helpers);
  const delBtn = disabledSection.findOne((el) => el.getAttribute('data-behavior-action') === 'remove-egg');
  assert.equal(delBtn.disabled, true);
  delBtn.dispatch('click');
  assert.equal(config.easter_eggs.length, 1);
});

test('renderStoryEventsSection: empty state, add, scene nulling, choices parsing, once toggle, and remove', () => {
  const { helpers, getRerender } = makeCtx(false);
  const config = { story_events: [] };
  const emptySection = renderStoryEventsSection(config, helpers);
  assert.equal(emptySection.findOne((el) => el.className === 'memory-panel-note')?.textContent, '暂无剧情事件配置。');

  emptySection.findOne((el) => el.getAttribute('data-behavior-action') === 'add-event').dispatch('click');
  assert.equal(config.story_events.length, 1);
  assert.equal(getRerender(), 1);

  const section = renderStoryEventsSection(config, helpers);
  const sceneInput = section.findOne((el) => el.getAttribute('data-rule-field') === 'scene');
  sceneInput.value = '  cafe  ';
  sceneInput.dispatch('change');
  assert.equal(config.story_events[0].scene, 'cafe');
  sceneInput.value = '   ';
  sceneInput.dispatch('change');
  assert.equal(config.story_events[0].scene, null);

  const choicesInput = section.findOne((el) => el.getAttribute('data-rule-field') === 'choices');
  choicesInput.value = '选项A、选项B';
  choicesInput.dispatch('change');
  assert.equal(config.story_events[0].choices.length, 2);

  const onceCheckbox = section.findOne((el) => el.getAttribute('data-rule-field') === 'once');
  assert.equal(onceCheckbox.checked, true);
  onceCheckbox.checked = false;
  onceCheckbox.dispatch('change');
  assert.equal(config.story_events[0].once, false);

  section.findOne((el) => el.getAttribute('data-behavior-action') === 'remove-event').dispatch('click');
  assert.equal(config.story_events.length, 0);
  assert.equal(getRerender(), 2);
});
