// @ts-check
// Memory Settings Controller: lists, filters by 5 semantic layers, and deletes
// the long-term memories of the current session's character.
import { requestJson } from '../request.js';

// 第一次点击只进入确认，几秒内再点才真正删除（同会话列表）。
const DELETE_CONFIRM_MS = 5000;

export const EMPTY_MEMORY_MESSAGE =
  '还没有记住什么。聊天时聊聊你的名字和喜好、一起经历过的事、约定或让你开心难过的话题，角色都会记下来。';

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

function resetDeleteButton(del) {
  del.disabled = false;
  del.classList.remove('si-del-confirm');
  del.textContent = '删除';
  del.setAttribute('title', '删除这条记忆');
  del.setAttribute('aria-label', '删除这条记忆');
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
  }

  dispose() {
    this.cancelLoad();
  }

  // 递增编号让进行中的读取和删除结果作废。
  cancelLoad() {
    this.disarmPending();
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

  _renderFilterBar(memories, presentLayers, grouped) {
    const bar = document.createElement('div');
    bar.className = 'memory-layer-filters';
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-label', '按记忆分层筛选');

    const choices = [
      { id: 'all', label: `全部 (${memories.length})` },
      ...presentLayers.map(layer => ({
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
        this.activeLayer = choice.id;
        this._renderList(this.memories);
      });
      bar.appendChild(pill);
    }

    this.dom.gMemoryList.appendChild(bar);
  }

  _buildMemoryRow(item, layer, memories) {
    const row = document.createElement('div');
    row.className = 'memory-item';
    row.dataset.id = String(item.id);
    row.dataset.layer = layer;

    const main = document.createElement('div');
    main.className = 'memory-item-main';
    const cat = document.createElement('span');
    cat.className = 'memory-item-cat';
    cat.textContent = `${resolveCategoryLabel(item.category)}：`;
    const val = document.createElement('span');
    val.className = 'memory-item-val';
    val.textContent = item.fact_value;
    main.append(cat, val);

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

    row.append(main, del);
    return row;
  }

  _renderList(memories) {
    this.memories = Array.isArray(memories) ? memories : [];
    if (!this.memories.length) {
      this.activeLayer = 'all';
      this._renderStatusText(EMPTY_MEMORY_MESSAGE);
      return;
    }

    /** @type {Map<string, any[]>} */
    const grouped = new Map();
    for (const item of this.memories) {
      const layer = resolveMemoryLayer(item);
      if (!grouped.has(layer)) grouped.set(layer, []);
      grouped.get(layer)?.push(item);
    }

    const presentLayers = MEMORY_LAYER_ORDER.filter(layer => (grouped.get(layer)?.length || 0) > 0);
    if (this.activeLayer !== 'all' && !presentLayers.includes(this.activeLayer)) {
      this.activeLayer = 'all';
    }

    this._renderStatusText('');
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

  async _deleteMemory(item, del, memories) {
    const revision = this.loadRevision;
    this._setError('');
    const qs = this.sessionId ? `?session_id=${encodeURIComponent(this.sessionId)}` : '';
    try {
      await requestJson(`/api/characters/${this.characterId}/memories/${item.id}${qs}`, { method: 'DELETE' });
      if (revision !== this.loadRevision) return;
      const idx = memories.indexOf(item);
      if (idx >= 0) memories.splice(idx, 1);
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
    this._renderHeader(null);
    this._setError('');
    this._renderStatusText('正在读取记忆…');

    // 聊天时每条消息都带着会话绑定的音色，服务端优先用它；读取记忆时也传过去，两边是同一个角色。
    const params = new URLSearchParams({ session_id: session.id });
    const hintCharacterId = session.settings.voiceProfileId;
    if (hintCharacterId) params.set('character_id', String(hintCharacterId));

    try {
      const data = await requestJson(`/api/characters/memories?${params}`, { signal: controller.signal });
      if (revision !== this.loadRevision) return;
      this.characterId = data.character_id;
      this._renderHeader(data.character_name);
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
