// @ts-check
/**
 * bg_panel.js - ADV 背景 overlay panel.
 *
 * Picks one stage background plus a time-of-day choice. Every click applies at
 * once (preview) and writes both session settings; Esc or the close button ends
 * the panel. Tiles and time buttons are real <button>s, and the active choice
 * carries aria-pressed="true".
 */

import { createAmbienceSection } from './stage_ambience.js';
import { createMusicSection } from './stage_music.js';
import { createWeatherSection } from './stage_weather.js';
import { BG_AUTO, BG_NONE, effectiveBackgroundKey, normalizeBackgroundSelection, resolveVariant, timeOfDay } from './background.js';

const TIMES = [['auto', '自动（跟随时间）'], ['day', '白天'], ['evening', '傍晚'], ['night', '夜晚']];
const SKY_ID = BG_NONE;
const SKY_NAME = '无（天空）';
const AUTO_ID = BG_AUTO;
const AUTO_NAME = '自动（跟随剧情）';

/**
 * @param {HTMLElement} container
 * @param {object} [options]
 * @param {() => any[]} [options.getList]
 * @param {() => any[]} [options.getWorks]
 * @param {() => string | null} [options.getWork]
 * @param {() => { id: string, time: string }} [options.getSelection]
 * @param {(patch: Record<string, any>) => void} [options.saveSettings]
 * @param {(selection: { id: string, time: string }) => void} [options.onPreview]
 * @param {() => void} [options.onOpen]
 * @param {() => void} [options.onClose]
 * @param {ReturnType<typeof import('./stage_music.js').createStageMusic> | null} [options.music]
 * @param {ReturnType<typeof import('./stage_ambience.js').createStageAmbience> | null} [options.ambience]
 * @param {Parameters<typeof createWeatherSection>[1] | null} [options.weather]
 * @param {() => Date} [options.now]
 * @param {Document} [options.documentObj]
 */
export function createBgPanel(container, {
  getList = () => [],
  getWorks = () => [],
  getWork = () => null,
  getSelection = () => ({ id: AUTO_ID, time: 'auto' }),
  saveSettings = () => {},
  onPreview = () => {},
  onOpen,
  onClose,
  music = null,
  ambience = null,
  weather = null,
  now = () => new Date(),
  documentObj,
} = {}) {
  const doc = documentObj || container?.ownerDocument || globalThis.document;
  const disposers = [];
  const listen = (el, type, fn) => {
    if (!el?.addEventListener) return;
    el.addEventListener(type, fn);
    disposers.push(() => el.removeEventListener(type, fn));
  };

  let isOpen = false;
  let savedFocus = null;
  let showAllWorks = false;
  let selection = { id: AUTO_ID, time: 'auto' };
  let tilesKey = '';
  const tiles = [];

  const overlay = doc.createElement('div');
  overlay.className = 'adv-bg-overlay';
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', '舞台背景');
  overlay.hidden = true;
  overlay.setAttribute('hidden', '');

  const backdrop = doc.createElement('div');
  backdrop.className = 'adv-bg-backdrop';
  overlay.appendChild(backdrop);

  const dialog = doc.createElement('div');
  dialog.className = 'adv-bg-dialog';
  overlay.appendChild(dialog);

  listen(overlay, 'click', event => event.stopPropagation());
  listen(backdrop, 'click', () => close());

  const header = doc.createElement('header');
  header.className = 'adv-bg-header';
  const titleGroup = doc.createElement('div');
  const title = doc.createElement('h2');
  title.className = 'adv-bg-title';
  title.textContent = '背景';
  titleGroup.appendChild(title);

  const closeButton = doc.createElement('button');
  closeButton.type = 'button';
  closeButton.className = 'adv-bg-close';
  closeButton.setAttribute('aria-label', '关闭背景设置');
  closeButton.innerHTML = '<svg viewBox="0 0 24 24"><path d="M18 6L6 18M6 6l12 12" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>';
  listen(closeButton, 'click', () => close());

  // What is seen and what is heard: on one page the pictures would be below the edge of a phone.
  const pageRow = doc.createElement('div');
  pageRow.className = 'adv-bg-times';
  pageRow.setAttribute('role', 'group');
  pageRow.setAttribute('aria-label', '背景设置的页面');
  pageRow.hidden = !music && !ambience;
  Object.assign(pageRow.style, { flex: '1', padding: '0 16px' });
  const pages = ['画面', '声音'].map(label => {
    const page = doc.createElement('div');
    const button = doc.createElement('button');
    button.type = 'button';
    button.className = 'adv-bg-time';
    button.textContent = label;
    listen(button, 'click', () => showPage(page));
    pageRow.appendChild(button);
    return { page, button };
  });
  const [pictures, sounds] = pages.map(({ page }) => page);
  function showPage(shown) {
    for (const { page, button } of pages) {
      page.style.display = page === shown ? 'contents' : 'none';
      button.setAttribute('aria-pressed', String(page === shown));
      button.classList.toggle('is-selected', page === shown);
    }
  }
  showPage(pictures);

  header.appendChild(titleGroup);
  header.appendChild(pageRow);
  header.appendChild(closeButton);
  dialog.appendChild(header);

  const body = doc.createElement('div');
  body.className = 'adv-bg-body';
  body.appendChild(pictures);
  body.appendChild(sounds);
  dialog.appendChild(body);

  const timeSection = doc.createElement('section');
  timeSection.className = 'adv-bg-section';
  const timeTitle = doc.createElement('h3');
  timeTitle.className = 'adv-bg-section-title';
  timeTitle.textContent = '时间';
  const timeRow = doc.createElement('div');
  timeRow.className = 'adv-bg-times';
  timeRow.setAttribute('role', 'group');
  timeRow.setAttribute('aria-label', '背景时间');
  timeSection.appendChild(timeTitle);
  timeSection.appendChild(timeRow);
  pictures.appendChild(timeSection);
  const musicSection = music && createMusicSection(doc, music);
  const weatherSection = weather && createWeatherSection(doc, {
    ...weather, set: next => { weather.set(next); ambienceSection?.refresh(); }, // 「跟着场景」 follows the rain too
  });
  const ambienceSection = ambience && createAmbienceSection(doc, ambience);
  for (const element of weatherSection?.elements || []) pictures.appendChild(element);
  for (const element of [...(musicSection?.elements || []), ...(ambienceSection?.elements || [])]) sounds.appendChild(element);

  const timeButtons = TIMES.map(([value, label]) => {
    const button = doc.createElement('button');
    button.type = 'button';
    button.className = 'adv-bg-time';
    button.dataset.time = value;
    button.setAttribute('aria-pressed', 'false');
    button.textContent = label;
    listen(button, 'click', () => apply({ id: selection.id, time: value }));
    timeRow.appendChild(button);
    return button;
  });

  const gridSection = doc.createElement('section');
  gridSection.className = 'adv-bg-section';
  const gridHead = doc.createElement('div');
  gridHead.className = 'adv-bg-section-head';
  const gridTitle = doc.createElement('h3');
  gridTitle.className = 'adv-bg-section-title';
  gridTitle.textContent = '选择背景';
  const showOthersButton = doc.createElement('button');
  showOthersButton.type = 'button';
  showOthersButton.className = 'adv-bg-show-others';
  showOthersButton.textContent = '显示其他作品';
  showOthersButton.setAttribute('aria-pressed', 'false');
  listen(showOthersButton, 'click', () => {
    showAllWorks = !showAllWorks;
    showOthersButton.setAttribute('aria-pressed', String(showAllWorks));
    buildTiles();
    refresh();
  });
  gridHead.appendChild(gridTitle);
  gridHead.appendChild(showOthersButton);
  const grid = doc.createElement('div');
  grid.className = 'adv-bg-grid';
  grid.setAttribute('role', 'group');
  grid.setAttribute('aria-label', '背景列表');
  gridSection.appendChild(gridHead);
  gridSection.appendChild(grid);
  pictures.appendChild(gridSection);

  const hint = doc.createElement('p');
  hint.className = 'adv-bg-hint';
  hint.textContent = '点击立即生效并保存到当前会话；按 Esc 关闭。';
  pictures.appendChild(hint);

  function addTile(item) {
    const tile = doc.createElement('button');
    tile.type = 'button';
    tile.className = 'adv-bg-tile';
    tile.dataset.background = item.key;
    tile.setAttribute('aria-pressed', 'false');
    let thumb;
    if (item.sky || item.auto) {
      thumb = doc.createElement('span');
      thumb.className = 'adv-bg-swatch';
    } else {
      thumb = doc.createElement('img');
      thumb.className = 'adv-bg-thumb';
      thumb.setAttribute('alt', '');
    }
    const name = doc.createElement('span');
    name.className = 'adv-bg-name';
    name.textContent = String(item.name || item.key);
    if (item.auto) tile.title = '从当前角色的默认背景开始，聊天里去了别处就跟着换';
    tile.appendChild(thumb);
    tile.appendChild(name);
    tile.onclick = () => apply({ id: item.key, time: selection.time });
    grid.appendChild(tile);
    tiles.push({ tile, thumb, item });
  }

  function groupLabel(work) {
    const known = (Array.isArray(getWorks()) ? getWorks() : []).find(w => w && w.id === work);
    return String((known && known.name) || work);
  }

  function tileSignature() {
    const items = (Array.isArray(getList()) ? getList() : [])
      .filter(item => item && typeof item.key === 'string' && item.key);
    const works = Array.isArray(getWorks()) ? getWorks() : [];
    return JSON.stringify([
      showAllWorks,
      getWork?.() || null,
      works.map(w => [w?.id || '', w?.name || '']),
      items.map(i => [i.key, i.name || '', i.work || '']),
    ]);
  }

  function clearTiles() {
    for (const { tile, thumb } of tiles) {
      tile.onclick = null;
      if (thumb.tagName === 'IMG') {
        if (thumb.removeAttribute) thumb.removeAttribute('src');
        else thumb.src = '';
      } else if (thumb.style) {
        thumb.style.backgroundImage = '';
      }
    }
    tiles.length = 0;
    tilesKey = '';
    grid.replaceChildren();
  }

  function buildTiles() {
    clearTiles();
    tilesKey = tileSignature();
    const items = (Array.isArray(getList()) ? getList() : [])
      .filter(item => item && typeof item.key === 'string' && item.key);
    const activeWork = getWork ? getWork() : null;
    const own = activeWork ? items.filter(item => item.work === activeWork) : [];
    // A work without a pack yet lists everything rather than an empty grid.
    const grouped = showAllWorks || own.length === 0;
    const visible = grouped ? items : own;
    showOthersButton.hidden = own.length === 0 || own.length === items.length;
    const worksInOrder = (Array.isArray(getWorks()) ? getWorks() : [])
      .map(w => (w && typeof w.id === 'string' ? w.id : '')).filter(Boolean);
    const groupKeys = [];
    const byWork = new Map();
    for (const item of visible) {
      const work = item.work || '';
      if (!byWork.has(work)) { byWork.set(work, []); groupKeys.push(work); }
      byWork.get(work).push(item);
    }
    groupKeys.sort((a, b) => {
      const ia = worksInOrder.indexOf(a), ib = worksInOrder.indexOf(b);
      if (ia === ib) return a < b ? -1 : a > b ? 1 : 0;
      if (ia < 0) return 1;
      if (ib < 0) return -1;
      return ia - ib;
    });

    addTile({ key: AUTO_ID, name: AUTO_NAME, auto: true });
    addTile({ key: SKY_ID, name: SKY_NAME, sky: true });
    if (grouped && groupKeys.length > 1) {
      for (const work of groupKeys) {
        const heading = doc.createElement('h4');
        heading.className = 'adv-bg-group-title';
        heading.textContent = groupLabel(work);
        grid.appendChild(heading);
        for (const item of byWork.get(work)) addTile(item);
      }
    } else {
      for (const item of visible) addTile(item);
    }
  }

  // The tile the stage is showing: a stored key the list no longer has (its background was
  // deleted or renamed on disk) falls back to auto on stage, so 自动 is the one marked.
  function shownId() {
    const { id } = selection;
    if (id === AUTO_ID || id === SKY_ID) return id;
    return effectiveBackgroundKey(id, { list: Array.isArray(getList()) ? getList() : [] }) === id ? id : AUTO_ID;
  }

  function refresh() {
    if (isOpen && tileSignature() !== tilesKey) {
      const active = /** @type {HTMLElement | null} */ (doc.activeElement);
      const focusedKey = active?.classList?.contains('adv-bg-tile') && grid.contains(active)
        ? active.dataset?.background : undefined;
      buildTiles();
      if (focusedKey !== undefined) {
        const target = tiles.find(entry => entry.item.key === focusedKey)?.tile || tiles[0]?.tile;
        target?.focus?.();
      }
    }
    const effective = selection.time === 'auto' ? timeOfDay(now()) : selection.time;
    const list = Array.isArray(getList()) ? getList() : [];
    for (const button of timeButtons) {
      const on = button.dataset.time === selection.time;
      button.setAttribute('aria-pressed', String(on));
      button.classList.toggle('is-selected', on);
    }
    const pressed = shownId();
    for (const entry of tiles) {
      const on = entry.item.key === pressed;
      entry.tile.setAttribute('aria-pressed', String(on));
      entry.tile.classList.toggle('is-selected', on);
      if (entry.item.auto) {
        // Show what auto resolves to for the current character; the sky when nothing does.
        const key = effectiveBackgroundKey(AUTO_ID, { list, works: getWorks(), work: getWork?.() || null });
        const target = key ? list.find(item => item?.key === key) : null;
        const shown = target ? resolveVariant(target, effective) : null;
        entry.thumb.dataset.time = effective;
        entry.thumb.style.backgroundImage = shown ? `url("${shown.url}")` : '';
        entry.thumb.classList.toggle('has-image', Boolean(shown));
        continue;
      }
      if (entry.item.sky) {
        entry.thumb.dataset.time = effective;
        continue;
      }
      const found = resolveVariant(list.find(item => item?.key === entry.item.key) || entry.item, effective);
      if (found) entry.thumb.src = found.url;
      else if (entry.thumb.removeAttribute) entry.thumb.removeAttribute('src');
      else entry.thumb.src = '';
    }
  }

  function apply(next) {
    selection = normalizeBackgroundSelection(next);
    saveSettings?.({ advBackground: selection.id, advBgTime: selection.time });
    onPreview?.(selection);
    refresh();
    musicSection?.refresh();
    ambienceSection?.refresh();
    weatherSection?.refresh();
  }

  /** Whether neither the button nor what it is in is hidden, such as the other page. @param {any} node */
  function isShown(node) {
    for (let at = node; at && at !== dialog; at = at.parentNode) if (at.hidden || at.style.display === 'none') return false;
    return true;
  }

  listen(dialog, 'keydown', event => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (event.key !== 'Tab') return;
    const focusable = [...dialog.querySelectorAll('button')].filter(node => !node.disabled && node.tabIndex >= 0 && isShown(node));
    if (!focusable.length) return;
    const first = focusable[0], last = /** @type {HTMLButtonElement} */ (focusable.at(-1));
    if (!dialog.contains(doc.activeElement) ||
      (event.shiftKey && doc.activeElement === first) ||
      (!event.shiftKey && doc.activeElement === last)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    }
  });

  function focusFirstControl() {
    const pressed = shownId();
    const selected = tiles.find(entry => entry.item.key === pressed)?.tile;
    // The panel opens at its top: time and weather sit above the pictures.
    (selected || tiles[0]?.tile || closeButton).focus?.({ preventScroll: true });
  }

  function open() {
    if (isOpen) return;
    isOpen = true;
    savedFocus = doc.activeElement;
    selection = normalizeBackgroundSelection(getSelection?.());
    // A background from another work stays visible: open with every work listed.
    const activeWork = getWork?.() || null;
    const pressed = shownId();
    showAllWorks = Boolean(activeWork && pressed !== AUTO_ID && pressed !== SKY_ID &&
      !pressed.startsWith(`${activeWork}/`));
    showOthersButton.setAttribute('aria-pressed', String(showAllWorks));
    showPage(pictures);
    buildTiles();
    refresh();
    musicSection?.open();
    ambienceSection?.refresh();
    weatherSection?.refresh();
    overlay.hidden = false;
    overlay.removeAttribute('hidden');
    onOpen?.();
    focusFirstControl();
  }

  function close() {
    if (!isOpen) return;
    isOpen = false;
    overlay.hidden = true;
    overlay.setAttribute('hidden', '');
    clearTiles();
    onClose?.();
    if (savedFocus?.isConnected && typeof savedFocus.focus === 'function') savedFocus.focus();
  }

  if (container) container.appendChild(overlay);

  return {
    element: overlay,
    dialog,
    open,
    close,
    refresh,
    get isOpen() { return isOpen; },
    get selection() { return { ...selection }; },
    destroy() {
      for (const off of disposers.splice(0)) off();
      isOpen = false;
      clearTiles();
      overlay.remove();
    },
  };
}
