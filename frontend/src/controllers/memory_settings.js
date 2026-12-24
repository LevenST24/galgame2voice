// @ts-check
// Memory Settings Controller: lists, filters by 5 semantic layers, edits,
// toggles promise fulfillment, deletes memories, and renders the character's
// relationship & milestone summary card.
import { requestJson } from '../request.js';

// 第一次点击只进入确认，几秒内再点才真正删除（同会话列表）。
const DELETE_CONFIRM_MS = 5000;
const MEMORY_VALUE_MAX_CHARS = 200;
/** What the player can add by hand. @type {Array<[string, string]>} */
const ADD_KINDS = [['fact', '我的事'], ['shared_event', '一起经历过的'], ['promise', '我们的约定'], ['relationship', '我们的关系']];

export const EMPTY_MEMORY_MESSAGE =
  '还没有记住什么。聊天时聊聊你的名字和喜好、一起经历过的事、约定或让你开心难过的话题，角色都会记下来。也可以在上面直接写。';

export const MEMORY_LAYER_ORDER = [
  'profile',
  'relationship',
  'shared_event',
  'promise',
  'emotional',
];

/** @type {Record<string, string>} */
export const MEMORY_LAYER_LABELS = {
  profile: '玩家档案',
  relationship: '角色关系',
  shared_event: '共同经历',
  promise: '未完成约定',
  emotional: '情绪记忆',
};

/** @type {Record<string, string>} */
export const CATEGORY_LABELS = {
  profile: '档案',
  nickname: '称呼',
  identity: '身份',
  preference: '喜欢',
  dislike: '讨厌',
  taboo: '讨厌',
  fact: '事实',
  relationship: '关系',
  relation: '关系',
  bond: '羁绊',
  role: '定位',
  milestone: '纪念',
  shared_event: '经历',
  event: '经历',
  experience: '经历',
  memory_event: '经历',
  promise: '约定',
  appointment: '约定',
  plan: '计划',
  todo: '约定',
  emotional: '情绪',
  emotion: '情绪',
  feeling: '感受',
  mood: '心境',
  trigger: '在意',
};

/** @type {Record<string, string>} */
const CATEGORY_TO_LAYER = {
  profile: 'profile',
  nickname: 'profile',
  identity: 'profile',
  preference: 'profile',
  dislike: 'profile',
  taboo: 'profile',
  fact: 'profile',
  relationship: 'relationship',
  relation: 'relationship',
  bond: 'relationship',
  role: 'relationship',
  milestone: 'relationship',
  shared_event: 'shared_event',
  event: 'shared_event',
  experience: 'shared_event',
  memory_event: 'shared_event',
  promise: 'promise',
  appointment: 'promise',
  plan: 'promise',
  todo: 'promise',
  emotional: 'emotional',
  emotion: 'emotional',
  feeling: 'emotional',
  mood: 'emotional',
  trigger: 'emotional',
};

/** @type {Array<[string, string]>} */
const KEY_PREFIX_TO_LAYER = [
  ['promise_', 'promise'],
  ['shared_event_', 'shared_event'],
  ['event_', 'shared_event'],
  ['emotional_', 'emotional'],
  ['emotion_', 'emotional'],
  ['feeling_', 'emotional'],
  ['relationship_', 'relationship'],
  ['relation_', 'relationship'],
  ['bond_', 'relationship'],
];

/**
 * Resolves a memory record's canonical layer, falling back cleanly when older
 * records omit `layer` or carry legacy categories.
 * @param {Record<string, any> | null | undefined} item
 * @returns {string}
 */
export function resolveMemoryLayer(item) {
  const explicit = typeof item?.layer === 'string' ? item.layer.trim().toLowerCase() : '';
  if (explicit && Object.prototype.hasOwnProperty.call(MEMORY_LAYER_LABELS, explicit)) {
    return explicit;
  }
  const cat = typeof item?.category === 'string' ? item.category.trim().toLowerCase() : '';
  if (cat && Object.prototype.hasOwnProperty.call(CATEGORY_TO_LAYER, cat)) {
    return CATEGORY_TO_LAYER[cat];
  }
  const key = typeof item?.fact_key === 'string' ? item.fact_key.trim().toLowerCase() : '';
  for (const [prefix, layer] of KEY_PREFIX_TO_LAYER) {
    if (key.startsWith(prefix)) return layer;
  }
  return 'profile';
}

/**
 * @param {unknown} category
 * @returns {string}
 */
function resolveCategoryLabel(category) {
  const key = typeof category === 'string' ? category.trim().toLowerCase() : '';
  if (key && Object.prototype.hasOwnProperty.call(CATEGORY_LABELS, key)) {
    return CATEGORY_LABELS[key];
  }
  return '记忆';
}

/**
 * @param {Record<string, any>} item
 * @param {string} layer
 * @returns {boolean}
 */
function isPromiseMemory(item, layer) {
  return layer === 'promise' || String(item?.category || '').trim().toLowerCase() === 'promise';
}

function resetDeleteButton(del) {
  del.disabled = false;
  del.classList.remove('si-del-confirm');
  del.textContent = '删除';
  del.setAttribute('title', '删除这条记忆');
  del.setAttribute('aria-label', '删除这条记忆');
}

function syncPromiseToggleButton(btn, fulfilled) {
  btn.disabled = false;
  btn.classList.toggle('is-done', fulfilled);
  btn.setAttribute('aria-pressed', String(fulfilled));
  btn.textContent = fulfilled ? '已完成' : '标记完成';
  const tip = fulfilled ? '取消完成标记' : '标记为已完成';
  btn.setAttribute('title', tip);
  btn.setAttribute('aria-label', tip);
}

class MemorySettingsController {
  constructor(dom, coordinator) {
    this.dom = dom;
    this.coordinator = coordinator;
    this.loadController = null;
    this.loadRevision = 0;
    this.disarmPending = () => {};
    this.characterId = null;
    this.sessionId = '';
    this.activeLayer = 'all';
    /** @type {any[]} */
    this.memories = [];
    /** @type {Record<string, any> | null} */
    this.relationship = null;
    /** @type {string | number | null} */
    this.editingId = null;
    /** Kept while the list is drawn again, so what is typed in it stays. @type {any} */
    this.addForm = null;
  }

  dispose() {
    this.cancelLoad();
  }

  // 递增编号让进行中的读取、编辑和删除结果作废。
  cancelLoad() {
    this.disarmPending();
    this.editingId = null;
    this.loadRevision += 1;
    this.loadController?.abort();
    this.loadController = null;
  }

  onTabChange(tabName) {
    if (tabName === 'memory') this.load();
    else this.cancelLoad();
  }

  _setError(message) {
    this.dom.gMemoryError.textContent = message;
    this.dom.gMemoryError.classList.toggle('hidden', !message);
  }

  _renderHeader(characterName) {
    const label = characterName || '当前角色';
    this.dom.gMemoryTitle.textContent = `${label}记住的事`;
    this.dom.gMemoryNote.textContent =
      `这些是${label}在所有对话里记住的关于你的事。删掉一条后，之后的回复不会再用到它。`;
  }

  _renderStatusText(text) {
    const listEl = this.dom.gMemoryList;
    this.disarmPending();
    listEl.innerHTML = '';
    if (!text) return;
    const p = document.createElement('p');
    p.className = 'memory-empty';
    p.textContent = text;
    listEl.appendChild(p);
  }

  _renderRelationshipCard() {
    const rel = this.relationship;
    const aff = rel?.affection;
    if (!aff || typeof aff !== 'object') return;

    const level = Number.isFinite(Number(aff.level)) ? Number(aff.level) : 1;
    const stageName = typeof aff.stage_name === 'string' && aff.stage_name.trim()
      ? aff.stage_name.trim()
      : `阶段 ${level}`;
    const pct = Math.max(0, Math.min(100, Math.round(Number(aff.progress_percent) || 0)));
    const milestones = Array.isArray(rel?.milestones) ? rel.milestones : [];
    const unlockedCount = milestones.filter((m) => Boolean(m?.unlocked)).length;
    const activePromises = Math.max(0, Number(rel?.promises?.active) || 0);
    const fulfilledPromises = Math.max(0, Number(rel?.promises?.fulfilled) || 0);

    const card = document.createElement('div');
    card.className = 'rel-card';

    const head = document.createElement('div');
    head.className = 'rel-head';
    const stage = document.createElement('div');
    stage.className = 'rel-stage';
    const lv = document.createElement('span');
    lv.className = 'rel-lv';
    lv.textContent = `Lv.${level}`;
    const name = document.createElement('strong');
    name.className = 'rel-name';
    name.textContent = stageName;
    stage.append(lv, name);
    const pctEl = document.createElement('span');
    pctEl.className = 'rel-pct';
    pctEl.textContent = aff.next_level_score === null ? `${pct}% · 已满级` : `${pct}%`;
    head.append(stage, pctEl);

    const bar = document.createElement('div');
    bar.className = 'rel-bar';
    bar.setAttribute('role', 'progressbar');
    bar.setAttribute('aria-valuemin', '0');
    bar.setAttribute('aria-valuemax', '100');
    bar.setAttribute('aria-valuenow', String(pct));
    const fill = document.createElement('div');
    fill.className = 'rel-fill';
    fill.style.width = `${pct}%`;
    bar.appendChild(fill);

    const meta = document.createElement('div');
    meta.className = 'rel-meta';
    const mileStat = document.createElement('span');
    mileStat.className = 'rel-stat';
    mileStat.textContent = `里程碑 ${unlockedCount}/${milestones.length}`;
    const promiseStat = document.createElement('span');
    promiseStat.className = 'rel-stat';
    promiseStat.textContent = `约定 ${activePromises} 待完成 / ${fulfilledPromises} 已完成`;
    meta.append(mileStat, promiseStat);

    card.append(head, bar, meta);
    if (Array.isArray(rel.levels) && rel.levels.length) card.appendChild(this._buildLevelPicker(rel.levels, level));

    if (milestones.length) {
      const pills = document.createElement('div');
      pills.className = 'rel-miles';
      for (const m of milestones) {
        const pill = document.createElement('span');
        pill.className = 'rel-mile';
        const unlocked = Boolean(m?.unlocked);
        pill.classList.toggle('is-on', unlocked);
        pill.textContent = m?.level != null ? `Lv.${m.level} ${m.title || ''}`.trim() : String(m?.title || '');
        if (m?.description || m?.title) {
          pill.setAttribute('title', String(m.description || m.title));
        }
        pills.appendChild(pill);
      }
      card.appendChild(pills);
    }

    this.dom.gMemoryList.appendChild(card);
  }

  /**
   * Lets the player start from a closer relationship than strangers.
   * @param {string[]} levels
   * @param {number} current
   */
  _buildLevelPicker(levels, current) {
    const row = document.createElement('label');
    row.className = 'rel-meta';
    const text = document.createElement('span');
    text.textContent = '现在的关系不对？直接选一个，从那一级的开头算起';
    const select = document.createElement('select');
    select.className = 'adv-config-select rel-level';
    levels.forEach((name, index) => {
      const option = document.createElement('option');
      option.value = String(index + 1);
      option.textContent = `Lv.${index + 1} ${name}`;
      select.appendChild(option);
    });
    select.value = String(current);
    select.addEventListener('change', () => this._setLevel(select, current));
    row.append(text, select);
    return row;
  }

  async _setLevel(select, current) {
    const revision = this.loadRevision;
    this._setError('');
    select.disabled = true;
    try {
      const relationship = await requestJson(
        `/api/characters/${this.relationship?.character_id}/relationship?${new URLSearchParams({ session_id: this.sessionId })}`,
        { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ level: Number(select.value) }) },
      );
      if (revision !== this.loadRevision) return;
      this.relationship = relationship;
      this._renderList(this.memories);
      this.coordinator.showToast(`你们现在是「${relationship.affection.stage_name}」了，从下一条回复开始`, 'success');
    } catch (err) {
      if (revision !== this.loadRevision) return;
      select.value = String(current);
      select.disabled = false;
      this._setError(err.message);
    }
  }

  _renderFilterBar(memories, presentLayers, grouped) {
    const bar = document.createElement('div');
    bar.className = 'memory-layer-filters';
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-label', '按记忆分层筛选');

    const choices = [
      { id: 'all', label: `全部 (${memories.length})` },
      ...presentLayers.map((layer) => ({
        id: layer,
        label: `${MEMORY_LAYER_LABELS[layer]} (${grouped.get(layer).length})`,
      })),
    ];

    for (const choice of choices) {
      const pill = document.createElement('button');
      pill.type = 'button';
      pill.className = 'memory-layer-pill';
      pill.dataset.layer = choice.id;
      const active = this.activeLayer === choice.id;
      pill.classList.toggle('is-active', active);
      pill.setAttribute('aria-pressed', String(active));
      pill.textContent = choice.label;
      pill.addEventListener('click', () => {
        if (this.activeLayer === choice.id) return;
        this.editingId = null;
        this.activeLayer = choice.id;
        this._renderList(this.memories);
      });
      bar.appendChild(pill);
    }

    this.dom.gMemoryList.appendChild(bar);
  }

  /** 「让角色记住…」: something the player wants remembered without having to say it in a chat. */
  _buildAddForm() {
    const row = document.createElement('div');
    row.className = 'memory-acts';
    row.style.flexWrap = 'wrap';
    const kind = document.createElement('select');
    kind.className = 'adv-config-select memory-add-kind';
    kind.setAttribute('aria-label', '这是哪一类的事');
    for (const [value, label] of ADD_KINDS) {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      kind.appendChild(option);
    }
    kind.value = ADD_KINDS[0][0];
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'adv-config-input memory-add-input';
    input.style.flex = '1 1 200px';
    input.placeholder = '想让角色记住什么，例如：我对花生过敏';
    input.setAttribute('maxlength', String(MEMORY_VALUE_MAX_CHARS));
    input.setAttribute('aria-label', '想让角色记住什么');
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'memory-act memory-add';
    add.textContent = '记住';
    const run = () => this._addMemory(kind.value, input, add);
    add.addEventListener('click', run);
    input.addEventListener('keydown', (ev) => {
      if (ev.key !== 'Enter' || ev.isComposing || ev.keyCode === 229) return;
      ev.preventDefault();
      run();
    });
    row.append(kind, input, add);
    return row;
  }

  async _addMemory(category, input, add) {
    if (add.disabled) return;
    const value = String(input.value || '').trim();
    this._setError('');
    if (!value) return void input.focus?.();
    const revision = this.loadRevision;
    const qs = this.sessionId ? `?session_id=${encodeURIComponent(this.sessionId)}` : '';
    input.disabled = true;
    add.disabled = true;
    try {
      const added = await requestJson(`/api/characters/${this.characterId}/memories${qs}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ category, fact_value: value }),
      });
      if (revision !== this.loadRevision) return;
      const known = this.memories.findIndex((m) => m.id === added.id);
      const before = known >= 0 ? this.memories.splice(known, 1)[0] : null;
      const open = (m) => (m && isPromiseMemory(m, resolveMemoryLayer(m)) && !m.fulfilled ? 1 : 0);
      const done = (m) => (m && isPromiseMemory(m, resolveMemoryLayer(m)) && m.fulfilled ? 1 : 0);
      this._adjustPromiseSummary(open(added) - open(before), done(added) - done(before));
      input.value = '';
      this.activeLayer = 'all';
      this._renderList([added, ...this.memories]);
      this.coordinator.showToast('记住了，从下一条回复开始', 'success');
    } catch (err) {
      if (revision !== this.loadRevision) return;
      this._setError(err.message);
    } finally {
      input.disabled = false;
      add.disabled = false;
    }
    input.focus?.();
  }

  _buildMemoryRow(item, layer, memories) {
    const row = document.createElement('div');
    row.className = 'memory-item';
    row.dataset.id = String(item.id);
    row.dataset.layer = layer;

    const promiseItem = isPromiseMemory(item, layer);
    const fulfilled = promiseItem && Boolean(item.fulfilled);
    const isEditing = this.editingId !== null && String(this.editingId) === String(item.id);

    if (fulfilled) row.classList.add('is-fulfilled');
    if (isEditing) row.classList.add('is-editing');

    const main = document.createElement('div');
    main.className = 'memory-item-main';
    const cat = document.createElement('span');
    cat.className = 'memory-item-cat';
    cat.textContent = `${resolveCategoryLabel(item.category)}：`;

    const actions = document.createElement('div');
    actions.className = 'memory-acts';

    if (isEditing) {
      const input = document.createElement('input');
      input.type = 'text';
      input.className = 'memory-edit-input';
      input.value = String(item.fact_value ?? '');
      input.setAttribute('maxlength', String(MEMORY_VALUE_MAX_CHARS));
      input.setAttribute('aria-label', '编辑记忆内容');
      main.append(cat, input);

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'memory-act memory-edit-save';
      saveBtn.textContent = '保存';

      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'memory-act memory-edit-cancel';
      cancelBtn.textContent = '取消';

      saveBtn.addEventListener('click', () => this._saveEdit(item, input, saveBtn, cancelBtn));
      cancelBtn.addEventListener('click', () => this._cancelEdit());
      input.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) {
          ev.preventDefault();
          this._saveEdit(item, input, saveBtn, cancelBtn);
        } else if (ev.key === 'Escape') {
          ev.preventDefault();
          this._cancelEdit();
        }
      });

      actions.append(saveBtn, cancelBtn);
      row.append(main, actions);
      return row;
    }

    const val = document.createElement('span');
    val.className = 'memory-item-val';
    val.textContent = item.fact_value;
    main.append(cat, val);
    if (fulfilled) {
      const badge = document.createElement('span');
      badge.className = 'memory-done-tag';
      badge.textContent = '已完成';
      main.appendChild(badge);
    }

    if (promiseItem) {
      const toggle = document.createElement('button');
      toggle.type = 'button';
      toggle.className = 'memory-act memory-promise-toggle';
      syncPromiseToggleButton(toggle, fulfilled);
      toggle.addEventListener('click', () => this._togglePromise(item, toggle));
      actions.appendChild(toggle);
    }

    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.className = 'memory-act memory-edit';
    editBtn.textContent = '编辑';
    editBtn.setAttribute('title', '编辑这条记忆');
    editBtn.setAttribute('aria-label', '编辑这条记忆');
    editBtn.addEventListener('click', () => {
      this.disarmPending();
      this._setError('');
      this.editingId = item.id;
      this._renderList(this.memories);
      const inputEl = this.dom.gMemoryList.querySelector('.memory-edit-input');
      inputEl?.focus?.();
    });
    actions.appendChild(editBtn);

    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'memory-del';
    resetDeleteButton(del);
    del.addEventListener('click', () => {
      if (del.classList.contains('si-del-confirm')) {
        this.disarmPending();
        del.disabled = true;
        del.textContent = '删除中…';
        this._deleteMemory(item, del, memories);
        return;
      }
      this.disarmPending();
      del.classList.add('si-del-confirm');
      del.textContent = '确认删除';
      del.setAttribute('title', '再点一次确认删除');
      del.setAttribute('aria-label', '再点一次确认删除');
      const timer = setTimeout(() => this.disarmPending(), DELETE_CONFIRM_MS);
      this.disarmPending = () => {
        clearTimeout(timer);
        this.disarmPending = () => {};
        resetDeleteButton(del);
      };
    });
    actions.appendChild(del);

    row.append(main, actions);
    return row;
  }

  _renderList(memories) {
    this.memories = Array.isArray(memories) ? memories : [];
    if (this.editingId !== null && !this.memories.some((m) => String(m.id) === String(this.editingId))) {
      this.editingId = null;
    }

    if (!this.memories.length) {
      this.activeLayer = 'all';
      this._renderStatusText('');
      this._renderRelationshipCard();
      this.dom.gMemoryList.appendChild(this.addForm);
      const p = document.createElement('p');
      p.className = 'memory-empty';
      p.textContent = EMPTY_MEMORY_MESSAGE;
      this.dom.gMemoryList.appendChild(p);
      return;
    }

    /** @type {Map<string, any[]>} */
    const grouped = new Map();
    for (const item of this.memories) {
      const layer = resolveMemoryLayer(item);
      if (!grouped.has(layer)) grouped.set(layer, []);
      grouped.get(layer)?.push(item);
    }

    const presentLayers = MEMORY_LAYER_ORDER.filter((layer) => (grouped.get(layer)?.length || 0) > 0);
    if (this.activeLayer !== 'all' && !presentLayers.includes(this.activeLayer)) {
      this.activeLayer = 'all';
    }

    this._renderStatusText('');
    this._renderRelationshipCard();
    this.dom.gMemoryList.appendChild(this.addForm);
    this._renderFilterBar(this.memories, presentLayers, grouped);

    const visibleLayers = this.activeLayer === 'all' ? presentLayers : [this.activeLayer];
    for (const layer of visibleLayers) {
      const items = grouped.get(layer) || [];
      if (!items.length) continue;

      const section = document.createElement('section');
      section.className = 'memory-layer-group';
      section.dataset.layer = layer;
      section.setAttribute('aria-label', MEMORY_LAYER_LABELS[layer]);

      const heading = document.createElement('div');
      heading.className = 'memory-layer-heading';
      const title = document.createElement('h5');
      title.className = 'memory-layer-title';
      title.textContent = MEMORY_LAYER_LABELS[layer];
      const count = document.createElement('span');
      count.className = 'memory-layer-count';
      count.textContent = `${items.length} 条`;
      heading.append(title, count);
      section.appendChild(heading);

      const groupItems = document.createElement('div');
      groupItems.className = 'memory-layer-items';
      for (const item of items) {
        groupItems.appendChild(this._buildMemoryRow(item, layer, this.memories));
      }
      section.appendChild(groupItems);
      this.dom.gMemoryList.appendChild(section);
    }
  }

  _adjustPromiseSummary(deltaActive, deltaFulfilled) {
    if (!this.relationship?.promises) return;
    const prevActive = Number(this.relationship.promises.active) || 0;
    const prevFulfilled = Number(this.relationship.promises.fulfilled) || 0;
    this.relationship.promises = {
      active: Math.max(0, prevActive + deltaActive),
      fulfilled: Math.max(0, prevFulfilled + deltaFulfilled),
    };
  }

  _cancelEdit() {
    this._setError('');
    this.editingId = null;
    this._renderList(this.memories);
  }

  async _saveEdit(item, input, saveBtn, cancelBtn) {
    if (saveBtn.disabled) return;
    const nextValue = String(input.value || '').trim();
    if (!nextValue) {
      this._setError('记忆内容不能为空');
      input.focus?.();
      return;
    }
    if ([...nextValue].length > MEMORY_VALUE_MAX_CHARS) {
      this._setError(`记忆内容最多 ${MEMORY_VALUE_MAX_CHARS} 字，请删减后再保存`);
      input.focus?.();
      return;
    }
    if (nextValue === String(item.fact_value ?? '').trim()) {
      this._cancelEdit();
      return;
    }

    const revision = this.loadRevision;
    this._setError('');
    input.disabled = true;
    saveBtn.disabled = true;
    cancelBtn.disabled = true;
    saveBtn.textContent = '保存中…';
    const qs = this.sessionId ? `?session_id=${encodeURIComponent(this.sessionId)}` : '';

    try {
      const updated = await requestJson(`/api/characters/${this.characterId}/memories/${item.id}${qs}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fact_value: nextValue }),
      });
      if (revision !== this.loadRevision) return;
      item.fact_value = typeof updated?.fact_value === 'string' ? updated.fact_value : nextValue;
      if (typeof updated?.fulfilled === 'boolean') item.fulfilled = updated.fulfilled;
      if (typeof updated?.layer === 'string' && updated.layer) item.layer = updated.layer;
      this.editingId = null;
      this._renderList(this.memories);
      this.coordinator.showToast('已更新这条记忆', 'success');
    } catch (err) {
      if (revision !== this.loadRevision) return;
      if (err.status === 404) {
        this.editingId = null;
        this.coordinator.showToast('这条记忆已经不在了，已刷新列表', 'info');
        this.load();
        return;
      }
      input.disabled = false;
      saveBtn.disabled = false;
      cancelBtn.disabled = false;
      saveBtn.textContent = '保存';
      this._setError(err.message);
    }
  }

  async _togglePromise(item, toggleBtn) {
    if (toggleBtn.disabled) return;
    this.disarmPending();
    const revision = this.loadRevision;
    const prevFulfilled = Boolean(item.fulfilled);
    const nextFulfilled = !prevFulfilled;
    this._setError('');
    toggleBtn.disabled = true;
    toggleBtn.textContent = '更新中…';
    const qs = this.sessionId ? `?session_id=${encodeURIComponent(this.sessionId)}` : '';

    try {
      const updated = await requestJson(`/api/characters/${this.characterId}/memories/${item.id}${qs}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fulfilled: nextFulfilled }),
      });
      if (revision !== this.loadRevision) return;
      const nowFulfilled = typeof updated?.fulfilled === 'boolean' ? updated.fulfilled : nextFulfilled;
      item.fulfilled = nowFulfilled;
      if (typeof updated?.fact_value === 'string') item.fact_value = updated.fact_value;
      if (nowFulfilled !== prevFulfilled) {
        this._adjustPromiseSummary(nowFulfilled ? -1 : 1, nowFulfilled ? 1 : -1);
      }
      this._renderList(this.memories);
      this.coordinator.showToast(nowFulfilled ? '已标记约定完成' : '已恢复为未完成约定', 'success');
    } catch (err) {
      if (revision !== this.loadRevision) return;
      if (err.status === 404) {
        this.coordinator.showToast('这条记忆已经不在了，已刷新列表', 'info');
        this.load();
        return;
      }
      syncPromiseToggleButton(toggleBtn, prevFulfilled);
      this._setError(err.message);
    }
  }

  async _deleteMemory(item, del, memories) {
    const revision = this.loadRevision;
    this._setError('');
    const qs = this.sessionId ? `?session_id=${encodeURIComponent(this.sessionId)}` : '';
    try {
      await requestJson(`/api/characters/${this.characterId}/memories/${item.id}${qs}`, { method: 'DELETE' });
      if (revision !== this.loadRevision) return;
      const idx = memories.indexOf(item);
      if (idx >= 0) memories.splice(idx, 1);
      if (isPromiseMemory(item, resolveMemoryLayer(item))) {
        this._adjustPromiseSummary(item.fulfilled ? 0 : -1, item.fulfilled ? -1 : 0);
      }
      this._renderList(memories);
      this.coordinator.showToast('已删除这条记忆', 'success');
    } catch (err) {
      if (revision !== this.loadRevision) return;
      if (err.status === 404) {
        // A reply that just ended can drop the row ("I like it now" removes "I hate it"), or another
        // window deleted it. Keeping the stale row left a delete that failed on every click.
        this.coordinator.showToast('这条记忆已经不在了，已刷新列表', 'info');
        this.load();
        return;
      }
      resetDeleteButton(del);
      this._setError(err.message);
    }
  }

  async load() {
    this.cancelLoad();
    const controller = new AbortController();
    this.loadController = controller;
    const revision = this.loadRevision;

    const session = this.coordinator.getActiveSession();
    this.sessionId = session.id;
    this.characterId = null;
    this.activeLayer = 'all';
    this.memories = [];
    this.relationship = null;
    this.editingId = null;
    this._renderHeader(null);
    this._setError('');
    this._renderStatusText('正在读取记忆…');

    // 聊天时每条消息都带着会话绑定的音色，服务端优先用它；读取记忆与关系时也传过去，两边是同一个角色。
    const params = new URLSearchParams({ session_id: session.id });
    const hintCharacterId = session.settings.voiceProfileId;
    if (hintCharacterId) params.set('character_id', String(hintCharacterId));

    const memoriesReq = requestJson(`/api/characters/memories?${params}`, { signal: controller.signal });
    const relationshipReq = requestJson(`/api/characters/relationship?${params}`, { signal: controller.signal })
      .catch(() => null);

    try {
      const [data, relationship] = await Promise.all([memoriesReq, relationshipReq]);
      if (revision !== this.loadRevision) return;
      this.characterId = data.character_id;
      this.relationship = relationship && typeof relationship === 'object' ? relationship : null;
      this._renderHeader(data.character_name);
      this.addForm = this._buildAddForm();
      this._renderList(Array.isArray(data.memories) ? [...data.memories] : []);
    } catch (err) {
      if (revision !== this.loadRevision) return;
      this._renderStatusText('');
      this._setError(err.message);
    } finally {
      if (this.loadController === controller) this.loadController = null;
    }
  }
}

export function createMemorySettingsController(dom, coordinator) {
  return new MemorySettingsController(dom, coordinator);
}
