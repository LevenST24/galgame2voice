// @ts-check
/**
 * settings_search.js - Finds a setting by its name and goes there: the page, the folded part, the field.
 *
 * The list is read from the page each time, so a new setting can be found without being added here.
 */
const FOUND_IN = '.adv-config-label, .field > label, h4, h3.update-title-text, .status-card-title, summary, button.btn, button.memory-add';
// Everyday words for a setting that is called something else. The setting must be named here as on its page.
const ALIASES = /** @type {const} */ ([
  ['台词文字大小', '字号 字体大小 放大 看不清'], ['配音语言', '中文 日语 普通话'],
  ['最近的聊天', '延迟 速度 慢 费用 花费 用量 token'], ['玩家名字', '昵称 我的名字 称呼'],
  ['角色音量', '声音大小 太吵 太小声'], ['念错的词', '发音 读音 读错'], ['计算方式', '显卡 显存 gpu cpu'],
  ['当前角色记住的事', '好感 关系 忘记'], ['程序版本与更新', '升级 新版本'], ['每次说多少', '话太多 回复长度 简短 字数'],
  ['每次给我选项', '分支 选择 推荐回复 不知道说什么'], ['安静久了主动开口', '主动说话 找我聊天'], ['连续语音对话', '麦克风 免提'], ['API 密钥', 'key 令牌'], ['键盘和鼠标', '快捷键 按键 热键'],
]);
const MOST = 8;
const LIST_STYLE = 'position:absolute;top:calc(100% + 6px);left:0;z-index:9;width:max(100%, min(270px, 66vw));max-height:60vh;overflow-y:auto;'
  + 'padding:6px;border:1px solid var(--line);border-radius:12px;background:#171a26;box-shadow:0 12px 40px #000a';
const OPTION_STYLE = 'display:flex;justify-content:space-between;align-items:baseline;gap:14px;width:100%;padding:9px 12px;'
  + 'border:0;border-radius:8px;color:inherit;font:inherit;font-size:14px;text-align:left;cursor:pointer;background:';

/** @param {unknown} text */
const tidy = text => String(text ?? '').replace(/\s+/g, ' ').trim();

/** The name alone, without the hint or the value that share its label. @param {any} el @returns {string} */
function nameOf(el) {
  if (el.tagName !== 'BUTTON') {
    for (const node of el.childNodes || []) {
      if (tidy(node.textContent)) return node.childNodes?.length ? nameOf(node) : tidy(node.textContent);
    }
  }
  return tidy(el.textContent);
}

/** Whether it would show once its page is open. @param {any} el @param {any} panel */
function isOffered(el, panel) {
  for (let node = el; node && node !== panel; node = node.parentNode) {
    // These two are only put away because their page is not the one open.
    if (node.classList.contains('settings-session-editor') || node.classList.contains('adv-config-overlay')) continue;
    if (node.hidden || node.classList.contains('hidden') || node.style?.display === 'none') return false;
  }
  return true;
}

/**
 * @param {string} query
 * @param {{ name: string, more: string }[]} entries
 */
export function rankSettings(query, entries) {
  const words = tidy(query).toLowerCase().split(' ').filter(Boolean);
  if (!words.length) return [];
  const score = (/** @type {{ name: string, more: string }} */ entry) => {
    const name = entry.name.toLowerCase(), more = entry.more.toLowerCase();
    const alias = ALIASES.find(([title]) => entry.name.startsWith(title))?.[1].toLowerCase() || '';
    let worst = 0;
    for (const word of words) {
      const at = name === word ? 0 : name.startsWith(word) ? 1 : name.includes(word) ? 2 : alias.includes(word) ? 3 : more.includes(word) ? 4 : 9;
      worst = Math.max(worst, at);
    }
    return worst;
  };
  return entries.map(entry => ({ entry, at: score(entry) })).filter(({ at }) => at < 9)
    .sort((a, b) => a.at - b.at).slice(0, MOST).map(({ entry }) => entry);
}

/** @param {any} root */
export function listSettings(root) {
  const entries = [], seen = new Set();
  for (const tab of root.querySelectorAll('[data-gtab]')) {
    const panel = root.querySelector(`#gp-${tab.dataset.gtab}`);
    if (!panel) continue;
    const page = tidy(tab.textContent);
    entries.push({ name: page, more: '', page: '', tab, el: null });
    for (const el of panel.querySelectorAll(FOUND_IN)) {
      const name = nameOf(el);
      if (!name || seen.has(`${page} ${name}`) || !isOffered(el, panel)) continue;
      seen.add(`${page} ${name}`);
      const row = el.tagName === 'BUTTON' ? null : el.closest('.adv-config-row, .field');
      const said = row ? [...row.querySelectorAll('small, option, .adv-config-hint')].map(node => node.textContent) : [];
      entries.push({ name, more: tidy([el.title || '', ...said].join(' ')), page, tab, el });
    }
  }
  return entries;
}

/** @param {any} root the settings window */
export function createSettingsSearch(root) {
  const doc = root.ownerDocument || document;
  const place = root.querySelector('.modal-head > div') || root.querySelector('.modal-head')?.children?.[0];
  if (!place) return null;
  // The words of the window give way to the search, not the other way round.
  Object.assign(place.style, { flex: '1', alignItems: 'center' });
  const box = doc.createElement('div');
  box.style.cssText = 'position:relative;flex:0 1 270px;min-width:0;align-self:center';
  const input = doc.createElement('input');
  input.type = 'search'; input.placeholder = '找设置'; input.autocomplete = 'off'; input.id = 'gSettingsSearch';
  input.style.cssText = 'width:100%;height:34px;padding:0 14px;border:1px solid var(--line);border-radius:999px;background:#0004;color:inherit;font-size:14px';
  const list = doc.createElement('div');
  list.id = 'gSettingsFound'; list.hidden = true; list.style.cssText = LIST_STYLE;
  list.setAttribute('role', 'listbox'); list.setAttribute('aria-label', '找到的设置');
  for (const [name, value] of [['role', 'combobox'], ['aria-label', '找设置'], ['aria-autocomplete', 'list'],
    ['aria-controls', list.id], ['aria-expanded', 'false']]) input.setAttribute(name, value);
  box.appendChild(input); box.appendChild(list); place.appendChild(box);

  /** @type {ReturnType<typeof listSettings>} */
  let found = [];
  let at = 0;

  function mark() {
    [...list.children].forEach((option, index) => {
      option.setAttribute('aria-selected', String(index === at));
      /** @type {any} */ (option).style.background = index === at && found.length ? 'var(--brand-soft)' : 'transparent';
    });
    if (found.length) input.setAttribute('aria-activedescendant', `gSettingsFound${at}`);
    else input.removeAttribute('aria-activedescendant');
    /** @type {any} */ (list.children[at])?.scrollIntoView?.({ block: 'nearest' });
  }
  function close() {
    list.hidden = true; found = []; list.replaceChildren();
    input.setAttribute('aria-expanded', 'false'); input.removeAttribute('aria-activedescendant');
  }
  function show() {
    if (!tidy(input.value)) { close(); return; }
    found = /** @type {any} */ (rankSettings(input.value, listSettings(root)));
    at = 0;
    list.replaceChildren(...found.map((entry, index) => {
      const option = doc.createElement('button');
      option.type = 'button'; option.id = `gSettingsFound${index}`; option.tabIndex = -1;
      option.setAttribute('role', 'option'); option.style.cssText = OPTION_STYLE;
      const name = doc.createElement('span'); name.textContent = entry.name;
      const page = doc.createElement('small'); page.textContent = entry.page; page.style.cssText = 'flex:none;opacity:.6';
      option.appendChild(name); option.appendChild(page);
      option.addEventListener('click', () => go(entry));
      return option;
    }));
    if (!found.length) {
      const none = doc.createElement('div');
      none.textContent = '没有找到，换个说法试试'; none.style.cssText = 'padding:9px 12px;font-size:14px;opacity:.7';
      list.appendChild(none);
    }
    list.hidden = false;
    input.setAttribute('aria-expanded', 'true');
    mark();
  }

  /** @param {ReturnType<typeof listSettings>[number]} entry */
  function go({ tab, el }) {
    close();
    input.value = '';
    tab.click();
    if (!el) { tab.focus?.(); return; }
    for (let node = el.parentNode; node && node !== root; node = node.parentNode) if (node.tagName === 'DETAILS') node.open = true;
    const row = el.closest('.adv-config-row, .field, summary, button') || el;
    const field = el.tagName === 'BUTTON' || el.tagName === 'SUMMARY' ? el
      : [...row.querySelectorAll('input, select, textarea, button')].find(node => !node.hidden && node.type !== 'hidden' && node.type !== 'file');
    const reveal = () => row.scrollIntoView?.({ block: 'center' });
    reveal();
    field?.focus?.({ preventScroll: true });
    row.animate?.([{ background: 'var(--brand-soft)' }, { background: 'transparent' }], { duration: 1800, easing: 'ease-in' });
    // Some pages fill themselves in after opening, which pushes the field away.
    setTimeout(reveal, 350);
  }

  input.addEventListener('input', show);
  input.addEventListener('focus', () => { if (tidy(input.value)) show(); });
  box.addEventListener('focusout', event => { if (!box.contains(/** @type {any} */ (event).relatedTarget)) close(); });
  input.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Escape' && input.value) {
      // The first press clears the search; the window closes with the next.
      event.preventDefault(); event.stopPropagation();
      input.value = ''; close();
    } else if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && found.length) {
      event.preventDefault();
      at = (at + (event.key === 'ArrowDown' ? 1 : found.length - 1)) % found.length;
      mark();
    } else if (event.key === 'Enter' && found[at]) {
      event.preventDefault();
      go(found[at]);
    }
  });
  return { input, list };
}
