// @ts-check
import { isStarterGreeting } from './store.js';
import { createListAvatar } from './adv/avatar.js';
import { splitGraphemes } from './adv/graphemes.js';
// Shared session drawer and toast rendering.
function timeLabel(ts) {
  const d = new Date(ts);
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.getFullYear() === now.getFullYear()) return `${d.getMonth() + 1}月${d.getDate()}日`;
  return `${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())}`;
}

const TOAST_BATCH_MS = 1000;
const MAX_VISIBLE_TOASTS = 2;

/** @typedef {HTMLDivElement & { _shownAt?: number, _timer?: ReturnType<typeof setTimeout> }} ToastElement */

// 新提示出现时撤掉已显示超过 1 秒的其他提示。1 秒内连着出现的几条留在同一批。
/**
 * @param {HTMLElement} root
 * @param {number} now
 */
function dropToastsOlderThanBatch(root, now) {
  for (const toast of /** @type {ToastElement[]} */ ([...root.querySelectorAll('.toast')])) {
    if (!(now - /** @type {number} */ (toast._shownAt) > TOAST_BATCH_MS)) continue;
    clearTimeout(toast._timer);
    toast.remove();
  }
}

/**
 * @param {string} message
 * @param {string} [type]
 * @param {{ actionLabel?: string, onAction?: () => any } | null} [options]
 */
export function showToast(message, type = 'info', options = null) {
  const root = document.getElementById('toastRoot');
  if (!root) return;
  const action = options && typeof options === 'object' && typeof options.onAction === 'function'
    ? { label: options.actionLabel || '前往处理', onAction: options.onAction }
    : null;
  // 同文案 toast 去重：已存在则只重置消失计时，避免堆叠闪烁
  const existing = /** @type {ToastElement[]} */ ([...root.querySelectorAll('.toast')]).find((t) => t.dataset.msg === message && !t.classList.contains('leaving'));
  const duration = action ? 10000 : (type === 'error' ? 8000 : Math.min(7000, Math.max(3200, message.length * 80)));
  if (existing) {
    clearTimeout(existing._timer);
    existing._timer = setTimeout(() => {
      existing.classList.add('leaving');
      setTimeout(() => existing.remove(), 260);
    }, duration);
    return;
  }
  const now = Date.now();
  dropToastsOlderThanBatch(root, now);
  // Keep at most MAX_VISIBLE_TOASTS notices on screen so bursts do not obscure headers or forms.
  const activeToasts = /** @type {ToastElement[]} */ ([...root.querySelectorAll('.toast')].filter(t => !t.classList.contains('leaving')));
  while (activeToasts.length >= MAX_VISIBLE_TOASTS) {
    const dropIdx = activeToasts.findIndex(t => !t.classList.contains('toast-with-action'));
    const victim = activeToasts.splice(dropIdx >= 0 ? dropIdx : 0, 1)[0];
    clearTimeout(victim._timer);
    victim.remove();
  }
  /** @type {ToastElement} */
  const el = document.createElement('div');
  el.className = `toast toast-${type}${action ? ' toast-with-action' : ''}`;
  el.dataset.msg = message;
  el._shownAt = now;
  if (action) {
    const span = document.createElement('span');
    span.className = 'toast-text';
    span.textContent = message;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'toast-action-btn';
    btn.textContent = action.label;
    // The button goes away once clicked; focus stays where it was, or the stage shortcuts stop working.
    btn.addEventListener('mousedown', (e) => e.preventDefault());
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      clearTimeout(el._timer);
      el.remove();
      action.onAction();
    });
    el.append(span, btn);
  } else {
    el.textContent = message;
  }
  root.appendChild(el);
  el._timer = setTimeout(() => {
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 260);
  }, duration);
}

// 第一次点击只进入确认，几秒内再点才真正删除。列表重绘会丢掉这次确认。
const DELETE_CONFIRM_MS = 5000;
let disarmPending = () => {};

const MAX_SESSION_TITLE_LEN = 120;

export function renderSessionList(container, { sessions, activeId, onSelect, onDelete, onRename, characterName = _session => '', getAvatar = /** @type {((session: any) => any) | undefined} */ (undefined) }) {
  disarmPending();
  // The redraw removes the focused row, and focus would fall to <body>, out of reach of
  // the drawer's Esc and Tab. Put it back on the same row (or its 删除/重命名), else a neighbour.
  const focused = /** @type {HTMLElement | null} */ (document.activeElement);
  const focusedId = focused && container.contains(focused)
    ? /** @type {HTMLElement | null} */ (focused?.closest('.session-item'))?.dataset.id : undefined;
  const focusedOnDelete = Boolean(focused?.classList.contains('si-del'));
  const focusedOnRename = Boolean(focused?.classList.contains('si-rename'));
  const oldIds = focusedId ? [...container.querySelectorAll('.session-item')].map(item => item.dataset.id) : [];
  const oldAvatars = new Map(getAvatar ? [...container.querySelectorAll('.session-item')].map(item => [item.dataset.id, item.querySelector('.home-avatar')]) : []);
  container.innerHTML = '';
  const frag = document.createDocumentFragment();
  sessions.forEach((s, idx) => {
    const item = document.createElement('div');
    item.className = `session-item animate-in${s.id === activeId ? ' active' : ''}`;
    item.style.setProperty('--i', /** @type {any} */ (Math.min(idx, 10)));
    item.dataset.id = s.id;
    item.tabIndex = 0;
    item.setAttribute('role', 'button');

    const last = s.messages.findLast(message => !isStarterGreeting(message));
    const lastLine = last?.lines?.findLast(item => String(item.zh || item.ja || '').trim());
    const lastText = last && (last.content || lastLine?.zh || lastLine?.ja || last.japanese);
    // Cut by whole characters so an emoji at the 26th place is not split in half.
    const clip = text => splitGraphemes(text.replace(/[*`#\n]/g, ' ')).slice(0, 26).join('');
    const preview = lastText
      ? `${last.role === 'user' ? '你：' : ''}${clip(lastText)}`
      : (s.lastLine ? clip(s.lastLine) : '暂无消息');

    item.innerHTML = `
      <div class="si-main">
        <div class="si-title"></div>
        <div class="si-meta">
          <span class="si-time">${timeLabel(s.updatedAt)}</span>
          <span class="si-preview"></span>
        </div>
      </div>
      <div class="si-actions">
        ${onRename ? '<button type="button" class="si-rename" title="重命名对话" aria-label="重命名对话">重命名</button>' : ''}
        <button type="button" class="si-del" title="删除对话" aria-label="删除对话">
          <svg class="icon"><use href="#i-trash"></use></svg>
        </button>
      </div>`;
    const titleEl = /** @type {HTMLElement} */ (item.querySelector('.si-title'));
    titleEl.textContent = s.title;
    titleEl.title = s.title;
    /** @type {HTMLElement} */ (item.querySelector('.si-preview')).textContent = preview;
    const name = characterName(s);
    if (name) {
      const who = document.createElement('span');
      who.className = 'si-who';
      who.textContent = name;
      item.querySelector('.si-time')?.before(who);
    }
    if (getAvatar) {
      item.style.gridTemplateColumns = 'auto 1fr auto';
      item.style.columnGap = '10px';
      item.prepend(createListAvatar({
        initial: splitGraphemes(name || s.title)[0] || '',
        who: JSON.stringify([name, s.settings?.voiceProfileId, s.settings?.advOutfit]),
        previous: oldAvatars.get(s.id),
        load: () => getAvatar(s),
      }));
    }

    item.addEventListener('click', () => {
      if (titleEl.querySelector('.si-rename-input')) return;
      onSelect(s.id);
    });
    item.addEventListener('keydown', (e) => {
      if (e.target === item && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); onSelect(s.id); }
    });
    const renameBtn = /** @type {HTMLButtonElement | null} */ (item.querySelector('.si-rename'));
    if (renameBtn && onRename) {
      renameBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        disarmPending();
        if (titleEl.querySelector('.si-rename-input')) return;
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'si-rename-input';
        input.maxLength = MAX_SESSION_TITLE_LEN;
        input.value = s.title;
        input.setAttribute('aria-label', '输入新的对话标题');
        titleEl.textContent = '';
        titleEl.appendChild(input);
        let settled = false;
        const restore = () => {
          titleEl.textContent = s.title;
          titleEl.title = s.title;
        };
        const commit = () => {
          if (settled) return;
          settled = true;
          const next = input.value.trim();
          if (!next || next === s.title) {
            restore();
            return;
          }
          if (next.length > MAX_SESSION_TITLE_LEN) {
            showToast(`标题不能超过 ${MAX_SESSION_TITLE_LEN} 个字符`, 'error');
            restore();
            return;
          }
          titleEl.textContent = next;
          titleEl.title = next;
          onRename(s.id, next);
        };
        input.addEventListener('click', ev => ev.stopPropagation());
        input.addEventListener('keydown', (ev) => {
          ev.stopPropagation();
          if (ev.isComposing || ev.keyCode === 229) return;
          if (ev.key === 'Enter') { ev.preventDefault(); commit(); }
          else if (ev.key === 'Escape') { ev.preventDefault(); settled = true; restore(); renameBtn.focus(); }
        });
        input.addEventListener('blur', commit);
        input.focus();
        input.select?.();
      });
    }
    const del = /** @type {HTMLButtonElement} */ (item.querySelector('.si-del'));
    del.addEventListener('click', (e) => {
      e.stopPropagation();
      if (del.classList.contains('si-del-confirm')) {
        disarmPending();
        onDelete(s.id);
        return;
      }
      disarmPending();
      const label = `再点一次删除「${s.title}」`;
      del.classList.add('si-del-confirm');
      del.setAttribute('title', label);
      del.setAttribute('aria-label', label);
      del.textContent = '确认删除';
      const timer = setTimeout(() => disarmPending(), DELETE_CONFIRM_MS);
      disarmPending = () => {
        clearTimeout(timer);
        disarmPending = () => {};
        del.classList.remove('si-del-confirm');
        del.setAttribute('title', '删除对话');
        del.setAttribute('aria-label', '删除对话');
        del.innerHTML = '<svg class="icon"><use href="#i-trash"></use></svg>';
      };
    });
    frag.appendChild(item);
  });
  container.appendChild(frag);
  if (!focusedId) return;
  const rows = new Map([...container.querySelectorAll('.session-item')].map(item => [item.dataset.id, item]));
  const at = oldIds.indexOf(focusedId);
  const same = rows.get(focusedId);
  const near = [...oldIds.slice(at + 1), ...oldIds.slice(0, at).reverse()].find(id => rows.has(id));
  const target = same
    ? (focusedOnDelete ? same.querySelector('.si-del') : focusedOnRename ? same.querySelector('.si-rename') : same)
    : rows.get(near);
  /** @type {HTMLElement | null | undefined} */ (target
    || container.closest('[role="dialog"]')?.querySelector('button, [tabindex]'))?.focus();
}

const TRANSIENT_DIAGNOSTIC_CODES = new Set([
  'NETWORK_TIMEOUT',
  'CONNECTION_RESET',
  'NETWORK_CONNECTION_FAILED',
  'BAD_GATEWAY',
  'SERVER_OVERLOADED',
  'REQUEST_TIMEOUT',
  'STREAM_INCOMPLETE',
  'STREAM_IDLE_TIMEOUT',
]);

const SESSION_SETTING_DIAGNOSTIC_CODES = new Set([
  'CONTEXT_LENGTH_EXCEEDED',
  'MAX_TOKENS_TOO_LARGE',
]);

/**
 * 语音报错该打开的设置页。
 * 权重不匹配同时写了「语音服务」和「角色与会话」，先去引擎目录。
 * 写了「运行状态」的（例如显存不足）仍去运行状态。
 * @param {unknown} text
 * @returns {{ page: 'inference' | 'session' | 'dashboard', actionLabel: string }}
 */
export function voiceErrorGuidance(text) {
  const message = typeof text === 'string' ? text : '';
  if (message.includes('语音服务') && !message.includes('运行状态')) {
    return { page: 'inference', actionLabel: '去语音服务' };
  }
  if (message.includes('角色与会话') && !message.includes('运行状态')) {
    return { page: 'session', actionLabel: '去选择角色' };
  }
  return { page: 'dashboard', actionLabel: '检查运行状态' };
}

/** 失败是否需要去「角色与会话」调整会话级对话参数。只看错误码。 */
export function needsSessionSettings(code = null) {
  const normalized = String(code ?? '').trim().toUpperCase();
  return SESSION_SETTING_DIAGNOSTIC_CODES.has(normalized);
}

/** 失败是否需要去「对话模型」处理。只看错误码，不根据错误原文猜测。 */
export function needsModelSettings(_error, code = null) {
  const normalized = String(code ?? '').trim().toUpperCase();
  if (!normalized || normalized.startsWith('VOICE_PROFILE_') || SESSION_SETTING_DIAGNOSTIC_CODES.has(normalized)) {
    return false;
  }
  // The conversation was deleted or cleared elsewhere; nothing in the model settings changes that.
  if (normalized === 'TURN_UNAVAILABLE') return false;
  return !TRANSIENT_DIAGNOSTIC_CODES.has(normalized) && !normalized.endsWith('RATE_LIMIT');
}
