// @ts-check
/** Home is a transparent overlay on the active session's real ADV stage. */
import { drawAvatar } from './avatar.js';
import { createFullScreenButton } from './full_screen.js';
import { createInstallButton } from './install_app.js';
import { GEAR_ICON } from './quick_menu.js';
import { canReplayLine } from './replay.js';
import { formatDisplayQuote } from './textbox.js';
import { splitGraphemes } from './graphemes.js';
import { isPlaceholderTitle } from '../store.js';

const PAGE_SIZE = 6;
const TICK_ICON = '<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const DEMO_SPRITE_URL = '/static/demo/sprites/gentle.webp';
const DEMO_SHOWCASE_QUOTE = '「初次见面！我是澄川栞，欢迎来到 Galgame2Voice。」';
export function formatHomeTime(value, now = new Date()) {
  const date = new Date(value);
  if (value == null || Number.isNaN(date.getTime())) return '';
  const day = d => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  const days = (day(now) - day(date)) / 86400000;
  const clock = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
  if (days === 0) return `今天 ${clock}`;
  if (days === 1) return `昨天 ${clock}`;
  if (days > 1 && days <= 6) return `周${'日一二三四五六'[date.getDay()]}`;
  return `${date.getFullYear() === now.getFullYear() ? '' : `${date.getFullYear()}年`}${date.getMonth() + 1}月${date.getDate()}日`;
}

function createInitialStatus() {
  return {
    modelLoaded: false,
    engineLoaded: false,
    engine: {
      state: 'checking',
      message: '正在核对语音引擎，可以先用文字聊天',
    },
  };
}

/**
 * @param {Element} root
 * @param {object} [options]
 * @param {Record<string, any>} [options.actions]
 * @param {Document} [options.documentObj]
 * @param {any} [options.matchMedia]
 * @param {any} [options.clock]
 * @param {() => Date} [options.now]
 * @param {boolean} [options.deferMediaRelease]
 */
export function createTitleScreen(root, { actions = {}, documentObj = globalThis.document,
  matchMedia = globalThis.matchMedia, clock = globalThis, now = () => new Date(), deferMediaRelease = false } = {}) {
  const doc = documentObj || root.ownerDocument;
  const stage = root.closest?.('.adv-stage');
  const screen = el('section', 'adv-title-screen');
  screen.setAttribute('aria-label', '首页'); screen.hidden = true;
  const top = el('header', 'home-topbar');
  const brand = el('div', 'home-wordmark');
  add(brand, el('span', '', 'Gal'), el('span', 'home-accent', '2'), el('span', '', 'Voice'));
  top.appendChild(brand);
  const tools = el('div', 'home-tools'); top.appendChild(tools);
  const pills = {};
  for (const kind of ['chat', 'voice']) {
    const wrap = el('div', 'home-pill-wrap');
    const button = btn('home-pill', '', () => togglePopover(kind));
    const dot = el('i', 'home-dot'); dot.setAttribute('aria-hidden', 'true');
    const text = el('span', 'home-pill-text');
    const short = el('span', 'home-pill-short', kind === 'chat' ? '对话' : '语音'); short.setAttribute('aria-hidden', 'true');
    button.replaceChildren(dot, text, short);
    button.setAttribute('aria-expanded', 'false');
    wrap.appendChild(button); tools.appendChild(wrap); pills[kind] = { wrap, button, dot, text };
  }
  const demoTopBtn = btn('home-demo-btn', '离线体验', () => launchDemo(demoTopBtn), '离线体验演示');
  demoTopBtn.hidden = true;
  tools.appendChild(demoTopBtn);
  const gear = btn('home-gear', '', () => { stopListen(); actions.openSettings?.(); }, '设置中心');
  gear.innerHTML = GEAR_ICON;
  tools.appendChild(gear);
  /** @type {(() => void)[]} */
  const disposers = [];
  const fullScreen = createFullScreenButton(doc, (target, type, fn) => {
    target.addEventListener(type, fn); disposers.push(() => target.removeEventListener(type, fn));
  }, { icon: true });
  if (fullScreen) { fullScreen.className = 'home-gear'; tools.appendChild(fullScreen); }
  const install = createInstallButton(doc);
  install.button.className = 'home-gear'; tools.appendChild(install.button); disposers.push(install.destroy);
  screen.appendChild(top);
  const pane = el('section', 'home-excerpt'); screen.appendChild(pane);
  const showcase = el('aside', 'home-demo-showcase');
  showcase.setAttribute('aria-label', '离线体验');
  showcase.hidden = true;
  screen.appendChild(showcase);
  const recents = el('section', 'home-recents'); screen.appendChild(recents);
  const load = el('section', 'adv-title-load'); load.hidden = true;
  load.setAttribute('aria-label', '全部会话');
  const head = el('header', 'adv-title-load-head');
  add(head, el('h2', '', '全部会话'), btn('adv-title-back', '← 返回', returnHome));
  const grid = el('div', 'adv-title-grid');
  const pager = el('div', 'adv-title-pager');
  const prev = btn('adv-title-page-prev', '上一页', () => setPage(page - 1));
  const info = el('span', 'adv-title-page-info');
  const next = btn('adv-title-page-next', '下一页', () => setPage(page + 1));
  add(pager, prev, info, next); add(load, head, grid, pager); screen.appendChild(load);
  root.appendChild(screen);
  let opened = false, destroyed = false, paused = false, mode = 'home', page = 0, sessions = [], mainId = null;
  let recentOrder = [];
  let status = createInitialStatus(), textOnly = false, draft = null;
  let hasSaves = false;
  /** 「前情提要」 by chat, read once each time the page opens. @type {Map<any, string>} */
  const recaps = new Map();
  let recapShown = false;
  const isTextOnly = () => (typeof actions.setVoiceEnabled === 'function' && typeof actions.voiceEnabled === 'function'
    ? !actions.voiceEnabled() : textOnly);
  let popup = null, popupButton = null, dropdown = null, dropdownButton = null;
  let timer = null, unsubscribe = null, revision = 0, previewRevision = 0, polling = null;
  let playing = false, playRevision = 0, listenButton = null, rendered = '';
  let pendingFocus = null;
  const failedAudio = new Set();
  const stageControls = new Map();

  function add(node, ...children) { children.forEach(child => node.appendChild(child)); }
  function el(tag, cls = '', text) {
    const node = doc.createElement(tag); node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function btn(cls, text, action, label) {
    const node = el('button', cls); node.type = 'button'; node.appendChild(el('span', '', text));
    if (label) node.setAttribute('aria-label', label);
    node.onclick = event => {
      event.stopPropagation();
      if (!opened || node.disabled) return;
      if (popup && !popup.contains(node) && node !== popupButton) closePopup();
      if (dropdown && !dropdown.contains(node) && node !== dropdownButton) closeDropdown();
      action();
    };
    return node;
  }
  function focus(node) { node?.focus?.({ preventScroll: true }); }
  function main() { return sessions.find(s => s.id === mainId); }
  function chatOK() { return status.modelLoaded && status.hasModel !== false && status.model?.state === 'ok'; }
  function readSessions() {
    sessions = (actions.listSessions?.() || []).slice().sort((a, b) => /** @type {any} */ (new Date(b.updatedAt || 0)) - /** @type {any} */ (new Date(a.updatedAt || 0)));
    const active = actions.getActiveId?.();
    if (sessions.some(s => s.id === active)) mainId = active;
    else if (!sessions.some(s => s.id === mainId)) mainId = sessions[0]?.id ?? null;
  }
  function closePopup(restore = false) {
    popup?.remove(); popup = null; popupButton?.setAttribute('aria-expanded', 'false');
    if (restore) focus(popupButton); popupButton = null;
  }
  function closeDropdown(restore = false) {
    dropdown?.remove(); dropdown = null; dropdownButton?.setAttribute('aria-expanded', 'false');
    if (restore) focus(dropdownButton); dropdownButton = null;
  }
  const voiceSettingsTab = () => (status.engine?.state !== 'ready' && status.engine?.directory_configured ? 'dashboard' : 'inference');
  function togglePopover(kind) {
    const was = popupButton === pills[kind].button;
    closePopup(); closeDropdown(); if (was) return;
    popupButton = pills[kind].button; popupButton.setAttribute('aria-expanded', 'true');
    popup = el('div', 'home-popover'); popup.setAttribute('role', 'group');
    add(popup, el('p', '', explanation(kind)), btn('home-link', '去设置', () => {
      closePopup(); stopListen();
      actions.openSettings?.(kind === 'chat' ? 'models' : (isTextOnly() && status.engine?.state === 'ready' ? 'experience' : voiceSettingsTab()));
    }));
    pills[kind].wrap.appendChild(popup); focus(popup.querySelector('button'));
  }
  function explanation(kind) {
    if (kind === 'chat') {
      if (status.model?.apiKeyUnreadable) return '换了电脑或账户，之前保存的 API 密钥需要重新填写';
      if (status.model?.connection === 'failed') return status.model.title;
      return status.model?.connection == null && chatOK()
        ? `${status.model.label} · 已配置，还没测试过连通性` : (status.model?.label || '正在读取模型配置…');
    }
    const engine = status.engine || {};
    if (engine.state === 'ready') {
      if (isTextOnly()) return '语音引擎已连接，但当前已关闭自动播放语音。请点下方「去设置」开启「自动播放语音（全局）」，或进入聊天后点左上角「语音：关」。';
      return `语音引擎已连接${engine.base_url || engine.address ? ` · ${engine.base_url || engine.address}` : ''}`;
    }
    const base = engine.message || '语音引擎未连接，可以先用文字聊天';
    return isTextOnly() ? `${base}（已关闭自动播放语音，恢复请到「设置中心 → 聊天体验」开启「自动播放语音（全局）」）` : base;
  }
  function renderStatus() {
    const connection = status.model?.connection;
    const states = { chat: !status.modelLoaded ? ['warn', '对话 检查中'] : status.model?.readFailed ? ['warn', '对话 状态未确认']
      : connection === 'failed' ? ['bad', '对话 连接失败']
      : !chatOK() ? ['bad', '对话 未设置']
      : connection === 'checking' ? ['warn', '对话 检查中']
      : connection === 'ok' ? ['ok', '对话 可用'] : ['ok', '对话 已配置'],
      voice: status.engine?.state === 'ready' ? (isTextOnly() ? ['warn', '语音 已关闭'] : ['ok', '语音 可用'])
        : status.engine?.state === 'starting' ? ['warn', '语音 启动中']
        : status.engine?.state === 'loading_slow' ? ['warn', '语音 加载较慢']
        : status.engine?.state === 'checking' ? ['warn', '语音 待确认']
        : ['bad', '语音 未连接'] };
    for (const [kind, [color, text]] of Object.entries(states)) {
      pills[kind].dot.className = `home-dot ${color}`; pills[kind].text.textContent = text;
      pills[kind].button.setAttribute('aria-label', text);
    }
    if (popup) popup.querySelector('p').textContent = explanation(popupButton === pills.chat.button ? 'chat' : 'voice');
  }
  function launchDemo(trigger) {
    if (!opened || paused) return;
    stopListen(); closePopup(); closeDropdown();
    paused = true;
    ++revision;
    clock.clearTimeout(timer); timer = null;
    let resumed = false;
    const resumeFromDemo = ({ restoreFocus = true } = {}) => {
      if (resumed) return;
      resumed = true;
      paused = false;
      if (!opened || destroyed) return;
      schedule();
      if (restoreFocus) {
        if (trigger?.isConnected && !trigger.hidden) focus(trigger);
        else focusPrimary();
      }
    };
    const handle = actions.startDemo?.({ trigger, onExit: resumeFromDemo, onEnterChat: () => close() });
    if (!handle) resumeFromDemo({ restoreFocus: false });
  }
  function hasBoundCharacter(session = main(), characters = actions.listCharacters?.() || []) {
    return characters.some(p => p.id === session?.settings?.voiceProfileId);
  }
  function ensureShowcaseDom() {
    if (showcase.children.length > 0) return;
    const art = el('img', 'home-demo-art');
    art.src = DEMO_SPRITE_URL;
    art.alt = '';
    art.setAttribute('aria-hidden', 'true');
    const card = el('div', 'home-demo-card');
    const head = el('div', 'home-demo-head');
    const avatar = el('span', 'home-demo-avatar');
    avatar.setAttribute('aria-hidden', 'true');
    const avatarImg = el('img', '');
    avatarImg.src = DEMO_SPRITE_URL;
    avatarImg.alt = '';
    avatar.appendChild(avatarImg);
    const headText = el('div', 'home-demo-head-text');
    add(headText, el('span', 'home-demo-tag', '离线体验'), el('span', 'home-demo-name', '澄川 栞 · 内置文字角色'));
    add(head, avatar, headText);
    const quote = el('p', 'home-demo-quote', DEMO_SHOWCASE_QUOTE);
    const foot = el('div', 'home-demo-foot');
    const actionsRow = el('div', 'home-demo-actions');
    const startBtn = btn('home-primary home-demo-start', '▶ 体验 30 秒演示', () => launchDemo(startBtn));
    const chatBtn = btn('home-link home-demo-chat', '和栞聊天', () => {
      stopListen(); closePopup(); closeDropdown();
      actions.chatWithShiori?.({ onEnterChat: () => close() });
    });
    add(actionsRow, startBtn, chatBtn);
    const note = el('p', 'home-demo-note', '演示无需 API Key，也不用语音引擎');
    add(foot, actionsRow, note);
    add(card, head, quote, foot);
    add(showcase, art, card);
  }
  function syncShowcase(bound = hasBoundCharacter()) {
    const showShowcase = mode === 'home' && !bound;
    if (showShowcase) ensureShowcaseDom();
    showcase.hidden = !showShowcase;
    screen.classList.toggle('is-empty-stage', showShowcase);
    screen.classList.toggle('has-recents', !recents.hidden);
    demoTopBtn.hidden = mode !== 'home' || showShowcase;
  }
  function enter(id = mainId) {
    close(); if (id != null) actions.loadSession?.(id); else actions.startNew?.();
  }
  function stopListen() {
    ++playRevision;
    if (playing) actions.stopExcerpt?.(); playing = false;
    if (listenButton) { listenButton.children[0].textContent = '▶ 试听这句'; listenButton.setAttribute('aria-pressed', 'false'); }
  }
  async function toggleListen(excerpt) {
    if (playing) { stopListen(); return; }
    if (!canReplayLine(excerpt.line, excerpt, actions.voiceEnabled?.() ?? true, now().getTime())) {
      listenButton.hidden = true; return;
    }
    playing = true; const token = ++playRevision;
    listenButton.children[0].textContent = '■ 停止'; listenButton.setAttribute('aria-pressed', 'true');
    let result;
    try { result = await actions.playExcerpt?.(excerpt); } catch { result = 'failed'; }
    if (!opened || token !== playRevision) return;
    playing = false; listenButton.children[0].textContent = '▶ 试听这句'; listenButton.setAttribute('aria-pressed', 'false');
    if (result === 'failed') { failedAudio.add(JSON.stringify(excerpt)); renderPane(true); }
  }
  function loadRecap(session) {
    if (!actions.getRecap || !session?.hasUserMessages || recaps.has(session.id)) return;
    recaps.set(session.id, '');
    actions.getRecap(session.id).then((/** @type {string} */ text) => {
      recaps.set(session.id, text || '');
      if (opened && mode === 'home') renderPane();
    }, () => {});
  }
  function isCheckingState() {
    const anySessionHasMessages = sessions.some(s => Boolean(s?.hasUserMessages));
    const enginePending = chatOK() && !anySessionHasMessages && !isTextOnly() && !status.engineLoaded;
    return !status.modelLoaded || enginePending;
  }
  function renderPane(force = false) {
    const session = main();
    if (mode === 'home') loadRecap(session);
    const characters = actions.listCharacters?.() || [];
    const modelReady = chatOK();
    const voiceStepDone = status.engine?.state === 'ready' || isTextOnly();
    const characterStepDone = characters.some(p => p.id === session?.settings?.voiceProfileId);
    const anySessionHasMessages = sessions.some(s => Boolean(s?.hasUserMessages));
    const enginePending = modelReady && !anySessionHasMessages && !isTextOnly() && !status.engineLoaded;
    const checking = !status.modelLoaded || enginePending;
    const firstUse = status.modelLoaded && !status.model?.readFailed
      && (!modelReady || (!anySessionHasMessages && !enginePending && (!voiceStepDone || !characterStepDone)));
    // The draft shows no status: a poll must not close its dropdown or move focus.
    const signature = mode === 'new'
      ? JSON.stringify([mode, characters.map(p => [p.id, p.name, p.work]), (actions.getBackgrounds?.() || []).map(b => [b.key, b.name, b.work])])
      : JSON.stringify([mode, session, status.modelLoaded, status.engineLoaded, firstUse, modelReady, Boolean(status.model?.apiKeyUnreadable), status.engine?.state,
      isTextOnly(), anySessionHasMessages, characters.map(p => p.id), characterStepDone, hasSaves, recaps.get(session?.id),
      canReplayLine(session?.excerpt?.line, session?.excerpt, actions.voiceEnabled?.() ?? true, now().getTime())]);
    if (!force && rendered === signature) {
      // Same page: only the time label moves on (今天 becomes 昨天 after midnight).
      const time = pane.querySelector('.home-time');
      if (time && session) time.textContent = ` · ${formatHomeTime(session.updatedAt, now())}`;
      syncShowcase(characterStepDone);
      return;
    }
    rendered = signature;
    pane.classList.toggle('is-reading', mode === 'home' && !firstUse);
    screen.classList.toggle('is-first', mode === 'home' && firstUse);
    syncShowcase(characterStepDone);
    const hadFocus = pane.contains(doc.activeElement);
    stopListen(); closeDropdown(); pane.replaceChildren(); listenButton = null;
    if (mode === 'new') renderDraft();
    else if (firstUse) renderFirst();
    else {
      const engineState = status.engine?.state;
      const notice = engineState === 'ready' ? (isTextOnly() ? '已关闭语音播放；进入聊天点左上角「语音：关」，或在「设置中心 → 聊天体验」开启「自动播放语音（全局）」' : '')
        : engineState === 'starting' ? '语音引擎正在启动，可以先用文字聊天'
        : engineState === 'loading_slow' ? '语音引擎加载较慢，可以先用文字聊天'
        : engineState === 'checking' ? '正在核对语音引擎，可以先用文字聊天'
        : '语音引擎未连接，可以先用文字聊天';
      if (notice) pane.appendChild(el('p', 'home-notice', notice));
      pane.appendChild(el('p', 'home-label', '继续这一页'));
      const meta = el('p', 'home-meta');
      add(meta, el('b', '', session?.characterName || session?.title || '新对话'));
      if (chatTitle(session) && !titleIsLine(session)) meta.appendChild(el('span', 'home-chat-title', ` · ${chatTitle(session)}`));
      meta.appendChild(el('span', 'home-time', session ? ` · ${formatHomeTime(session.updatedAt, now())}` : ''));
      pane.appendChild(meta);
      const excerpt = (session?.excerpt?.zh || session?.excerpt?.ja) ? session.excerpt : { zh: '从这一刻，开始你们的故事。' };
      const recap = recaps.get(session?.id);
      if (recap && recapShown) {
        const story = el('p', 'home-recap', recap);
        story.tabIndex = 0; // so that the keyboard can scroll a long one
        story.style.cssText = 'font-size: max(15px, calc(26 * var(--u))); max-height: 38vh; overflow-y: auto; margin-bottom: 1em; line-height: 1.9; white-space: pre-wrap; text-shadow: 0 1px 8px #000a;';
        pane.appendChild(story);
      } else {
        if (excerpt.user) pane.appendChild(el('p', 'home-you', `你：${excerpt.user}`));
        const quote = excerpt.zh || excerpt.ja || '';
        pane.appendChild(el('blockquote', 'home-quote', formatDisplayQuote(String(quote), 'character')));
        if (excerpt.zh && excerpt.ja && excerpt.zh !== excerpt.ja) pane.appendChild(el('p', 'home-ja', excerpt.ja));
      }
      const row = el('div', 'home-actions');
      if (checking) row.appendChild(el('p', 'home-checking', '正在检查设置…'));
      else {
        const primaryLabel = session?.hasUserMessages ? '接着聊 →' : '开始聊天';
        row.appendChild(btn('home-primary home-continue', primaryLabel, () => enter()));
        const canPlay = canReplayLine(excerpt.line, excerpt, actions.voiceEnabled?.() ?? true, now().getTime());
        if (canPlay && failedAudio.has(JSON.stringify(excerpt))) {
          row.appendChild(el('p', 'home-listen-note', '这句语音已过期或不可用'));
        } else if (canPlay) {
          listenButton = btn('home-link home-listen', '▶ 试听这句', () => toggleListen(excerpt));
          listenButton.setAttribute('aria-pressed', 'false');
          row.appendChild(listenButton);
        }
        if (recap) {
          const toggle = btn('home-link home-recap-toggle', recapShown ? '收起提要' : '前情提要', () => {
            recapShown = !recapShown; renderPane(true); focus(pane.querySelector('.home-recap-toggle'));
          });
          toggle.setAttribute('aria-expanded', String(recapShown));
          row.appendChild(toggle);
        }
        row.appendChild(btn('home-link home-new', '另开一段对话', openNew));
        if (hasSaves && mainId != null) row.appendChild(btn('home-link home-load', '读档', () => { const id = mainId; close(); actions.openSaves?.(id); }));
      }
      pane.appendChild(row);
    }
    const idleFocus = !doc.activeElement || doc.activeElement === doc.body || doc.activeElement === pendingFocus;
    if (hadFocus || (pendingFocus && idleFocus)) focusPrimary();
    else if (!checking) pendingFocus = null;
  }
  function focusPrimary() {
    const target = pane.querySelector('.home-continue')
      || pane.querySelector('.home-step-pending') || pane.querySelector('button');
    pendingFocus = !target && mode === 'home' && isCheckingState() ? (doc.activeElement || true) : null;
    focus(target);
  }
  function renderFirst() {
    // Keep the actual session's greeting available in the DOM while onboarding
    // replaces its visual excerpt (also used by portable initialization smoke).
    const excerpt = main()?.excerpt;
    const greetingText = excerpt?.zh || excerpt?.ja;
    if (greetingText) { const greeting = el('blockquote', 'home-greeting', greetingText); greeting.hidden = true; pane.appendChild(greeting); }
    const keyUnreadable = Boolean(status.model?.apiKeyUnreadable);
    const heading = el('div', 'home-first-heading');
    heading.appendChild(el('p', 'home-label', keyUnreadable ? '需要重新填写密钥' : '第一次使用'));
    if (main()?.hasUserMessages) {
      heading.appendChild(btn('home-link home-existing', '查看已有对话 →', () => enter()));
    }
    add(pane, heading, el('h1', 'home-first-title', keyUnreadable ? '换了电脑或账户，之前保存的 API 密钥需要重新填写'
      : chatOK() ? '对话模型已配好，可以开始聊天了' : '配好一个对话模型，就能开始聊天'));
    const characters = actions.listCharacters?.() || [];
    const installed = characters.some(p => !p.isBuiltin);
    // A character id the browser kept from an earlier install counts only once that character is installed here.
    const chosen = characters.some(p => p.id === main()?.settings?.voiceProfileId);
    const done = [chatOK(), status.engine?.state === 'ready' || isTextOnly(), chosen];
    const labels = ['连接对话模型', '连接语音引擎（可选）', '选一个角色（可选）'];
    const descriptions = ['让她能用文字回答你', '让她用声音念出日语台词，之后再配也行',
      installed ? '从已安装的角色里挑一位，之后再选也行' : '还没有角色也能先和澄川 栞聊，之后再加'];
    const stepsWrap = el('div', 'home-steps');
    labels.forEach((label, i) => {
      const row = el('div', `home-step${done[i] ? ' is-done' : ''}`);
      const copy = el('div', 'home-step-copy');
      add(copy, el('b', '', label), el('p', '', descriptions[i]));
      const mark = el('span', 'home-step-mark');
      if (done[i]) mark.innerHTML = TICK_ICON;
      add(row, mark, copy);
      // Stays visible while text only is on, even once the engine is ready: a second click turns voice back on.
      if (i === 1 && (status.engine?.state !== 'ready' || isTextOnly())) row.appendChild(
        btn('home-link home-text-only', isTextOnly() ? '✓ 暂时只用文字' : '暂时只用文字', () => {
          const next = !isTextOnly();
          textOnly = next;
          actions.setVoiceEnabled?.(!next);
          renderStatus(); renderPane(true);
        }));
      if (i === 2 && !installed && actions.makeCharacter) row.appendChild(
        btn('home-link home-make-character', '自己做一个', () => { stopListen(); actions.makeCharacter(); }));
      row.appendChild(btn(`home-step-button${done[i] ? '' : ' home-step-pending'}`, i === 2 ? (installed ? '选择' : '去导入') : '去设置', () => {
        stopListen();
        if (i === 2) actions.openCharacters?.(); else actions.openSettings?.(i === 0 ? 'models' : voiceSettingsTab());
      }));
      stepsWrap.appendChild(row);
    });
    pane.appendChild(stepsWrap);
    // Optional voice/character steps never block entry once the model is ready.
    if (chatOK()) {
      const row = el('div', 'home-actions');
      // Nothing but the built-in character here: start with her instead of an empty stage that asks for a character.
      const meetShiori = !installed && !chosen && !main()?.hasUserMessages && characters.length && actions.chatWithShiori;
      row.appendChild(btn('home-primary home-continue', '开始聊天', () => {
        if (!meetShiori) { enter(); return; }
        stopListen(); actions.chatWithShiori({ onEnterChat: () => close() });
      }));
      pane.appendChild(row);
    }
  }
  function openNew() {
    ++previewRevision; screen.removeAttribute('aria-busy');
    closePopup(); stopListen(); mode = 'new';
    const s = main()?.settings || {};
    draft = { voiceProfileId: s.voiceProfileId ?? null, advBackground: s.advBackground || '', advBgTime: s.advBgTime || 'auto' };
    renderPane(true); focus(pane.querySelector('button'));
  }
  function renderDraft() {
    pane.appendChild(el('p', 'home-label', '另开一段对话'));
    const sentence = el('div', 'home-sentence');
    const characters = actions.listCharacters?.() || [];
    const chars = characters.map(p => [p.id, p.isBuiltin ? `${p.name}（内置 · 文字角色）` : p.textOnly ? `${p.name} · 文字角色（未配置语音权重）` : p.name]);
    // A character deleted in settings while the draft names it would start a chat with a voice that is gone.
    if (characters.length && !characters.some(p => p.id === draft.voiceProfileId)) draft.voiceProfileId = null;
    const backgrounds = actions.getBackgrounds?.() || [];
    const work = characters.find(p => p.id === draft.voiceProfileId)?.work;
    const own = work ? backgrounds.filter(b => b.work === work) : [];
    const places = [['', '默认背景'], ...(own.length ? own : backgrounds).map(b => [b.key, b.name || b.key])];
    // A place the list cannot show (another work, the plain sky) would start a different scene than the label says.
    if (backgrounds.length && !places.some(([key]) => key === draft.advBackground)) draft.advBackground = '';
    const times = [['auto', '自动（跟随时间）'], ['day', '白天'], ['evening', '傍晚'], ['night', '夜晚']];
    for (const [prefix, key, choices] of [['和 ', 'voiceProfileId', chars], ['，在 ', 'advBackground', places], ['，', 'advBgTime', times]]) {
      sentence.appendChild(el('span', '', prefix));
      const wrap = el('span', 'home-pick-wrap');
      const fallback = key === 'voiceProfileId' ? '选择角色' : key === 'advBackground' ? '默认背景' : '自动（跟随时间）';
      const button = btn(`home-pick home-pick-${key}`, `${choices.find(c => c[0] === draft[key])?.[1] || fallback} ▾`, () => {
        const same = dropdownButton === button; closePopup(); closeDropdown(); if (same) return;
        dropdownButton = button; button.setAttribute('aria-expanded', 'true');
        dropdown = el('div', 'home-dropdown'); dropdown.setAttribute('role', 'group');
        for (const [value, label] of choices) {
          const option = btn('home-option', label, () => {
            draft[key] = value;
            if (key === 'voiceProfileId') {
              const nextWork = characters.find(p => p.id === value)?.work;
              const place = backgrounds.find(b => b.key === draft.advBackground);
              if (nextWork && place?.work !== nextWork) draft.advBackground = '';
            }
            renderPane(true); focus(pane.querySelector(`.home-pick-${key}`));
          });
          option.setAttribute('aria-pressed', String(value === draft[key])); dropdown.appendChild(option);
        }
        if (!choices.length) dropdown.appendChild(el('p', '', '暂无角色，请在设置中添加'));
        wrap.appendChild(dropdown); focus(dropdown.querySelector('button'));
      });
      button.setAttribute('aria-expanded', 'false'); wrap.appendChild(button); sentence.appendChild(wrap);
    }
    pane.appendChild(sentence);
    const row = el('div', 'home-actions');
    add(row, btn('home-primary home-start', '开始新对话', () => { const settings = { ...draft }; close(); actions.startNewWith?.(settings); }),
      btn('home-link home-cancel', '取消', returnHome)); pane.appendChild(row);
  }
  // With a character bound the name says who, and the title says which of their chats.
  // A placeholder title such as 新对话 tells the chats apart no better than nothing.
  const chatTitle = session => (session?.characterName && !isPlaceholderTitle(session.title) && session.title) || '';
  // A new chat is named after its first message, which 「你：…」 right below already shows.
  const titleIsLine = session => String(session.excerpt?.user || '').startsWith(session.title.replace(/…$/, ''));
  // The first whole character: slice(0, 1) cut an emoji title such as 🌸花火大会 in half.
  const avatarInitial = session => splitGraphemes(session.characterName || session.title)[0] || '';
  function clearImages(container) {
    for (const image of container.querySelectorAll('img')) {
      image.onload = null; image.onerror = null;
      if (image.removeAttribute) image.removeAttribute('src');
      else image.src = '';
    }
    container.replaceChildren();
  }
  function releaseMedia() {
    clearImages(recents); delete recents.dataset.key;
    clearImages(grid); delete grid.dataset.key;
    clearImages(showcase);
    failedAudio.clear();
  }
  function renderRecents() {
    clearImages(recents);
    const others = [...new Set([...recentOrder, ...sessions.map(s => s.id)])]
      .filter(id => id !== mainId).map(id => sessions.find(s => s.id === id)).filter(Boolean);
    recents.hidden = !others.length || mode === 'all';
    screen.classList.toggle('has-recents', !recents.hidden);
    if (!others.length) return;
    recents.appendChild(el('p', 'home-recent-label', '最近还聊过'));
    for (const session of others.slice(0, 3)) {
      const button = btn('home-recent', '', () => preview(session.id));
      button.setAttribute('aria-label', `切换到${session.characterName || session.title}${chatTitle(session) ? `：${chatTitle(session)}` : ''}`);
      button.dataset.session = session.id;
      const avatar = el('span', 'home-avatar', avatarInitial(session));
      const text = el('span', 'home-recent-text');
      add(text, el('b', '', session.characterName || session.title));
      if (chatTitle(session)) text.appendChild(el('span', 'home-recent-title', chatTitle(session)));
      text.appendChild(el('span', 'home-recent-time', formatHomeTime(session.updatedAt, now())));
      button.replaceChildren(avatar, text); recents.appendChild(button);
      updateAvatar(avatar, session);
    }
    recents.appendChild(btn('home-link home-all', '全部会话 →', () => {
      ++previewRevision; screen.removeAttribute('aria-busy');
      stopListen(); closePopup(); closeDropdown(); mode = 'all'; page = 0;
      pane.hidden = true; recents.hidden = true; load.hidden = false; syncShowcase(); renderGrid(); focus(grid.querySelector('button'));
    }));
  }
  function updateAvatar(avatar, session) {
    Promise.resolve(actions.getAvatar?.(session)).then(data => {
      if (!opened || !avatar.isConnected || !data) return;
      drawAvatar(avatar, data, avatarInitial(session));
    }).catch(() => {});
  }
  async function preview(id) {
    if (!sessions.some(s => s.id === id)) return;
    const token = ++previewRevision, previous = mainId, previousOrder = [...recentOrder];
    stopListen(); closePopup(); closeDropdown();
    if (id !== previous || mode !== 'home') {
      const order = recentOrder.length ? [...recentOrder] : sessions.filter(s => s.id !== previous).map(s => s.id);
      const slot = order.indexOf(id);
      if (slot >= 0) order[slot] = previous; else order.unshift(previous);
      mainId = id; mode = 'home'; pane.hidden = false; load.hidden = true;
      recentOrder = order.filter(other => other != null && other !== mainId);
      setStageHome(true); renderPane(true); renderRecents(); focusPrimary();
    }
    screen.setAttribute('aria-busy', 'true');
    try {
      const result = await actions.previewSession?.(id);
      if (!opened || token !== previewRevision) return;
      if (result === false) {
        readSessions();
        if (sessions.some(s => s.id === previous)) mainId = previous;
        recentOrder = previousOrder.filter(other => other != null && other !== mainId);
        setStageHome(true); renderPane(true); renderRecents(); focusPrimary();
        return;
      }
      readSessions();
      if (sessions.some(s => s.id === id)) mainId = id;
      setStageHome(true); renderPane(true); renderRecents();
    } finally { if (token === previewRevision) screen.removeAttribute('aria-busy'); }
  }
  function returnHome() {
    closePopup(); closeDropdown(); mode = 'home'; load.hidden = true; pane.hidden = false;
    clearImages(grid); delete grid.dataset.key;
    renderPane(true); renderRecents(); focusPrimary();
  }
  function gridSignature() {
    const slice = sessions.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
    return JSON.stringify([page, sessions.length, slice.map(s => [s.id, s.title, s.characterName, s.lastLine, s.updatedAt, s.background])]);
  }
  function setPage(value) { page = value; renderGrid(); }
  function renderGrid() {
    // A refresh can drop chats deleted elsewhere; stay on a page that still exists.
    page = Math.max(0, Math.min(page, Math.ceil(sessions.length / PAGE_SIZE) - 1));
    // A poll that changes the page rebuilds it; the focused session keeps focus.
    const focusedId = doc.activeElement?.closest('.adv-title-slot')?.getAttribute('data-session');
    grid.dataset.key = gridSignature();
    clearImages(grid);
    for (const session of sessions.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE)) {
      const slot = btn('adv-title-slot', '', () => enter(session.id)); slot.setAttribute('data-session', session.id);
      if (session.background) { const image = el('img', 'adv-title-thumb-image'); image.src = session.background; image.alt = ''; slot.appendChild(image); }
      const meta = el('span', 'adv-title-slot-meta');
      meta.appendChild(el('b', '', session.title));
      if (session.characterName) meta.appendChild(el('span', 'adv-title-slot-title', session.characterName));
      add(meta, el('span', 'adv-title-slot-line', session.lastLine), el('span', 'adv-title-slot-date', formatHomeTime(session.updatedAt, now())));
      const avatar = el('span', 'home-avatar', avatarInitial(session));
      avatar.setAttribute('aria-hidden', 'true');
      Object.assign(avatar.style, { position: 'absolute', right: 'calc(20 * var(--u))', bottom: 'calc(20 * var(--u))' });
      meta.style.paddingRight = 'calc(112 * var(--u))';
      slot.appendChild(meta); slot.appendChild(avatar); grid.appendChild(slot);
      updateAvatar(avatar, session);
    }
    if (!sessions.length) grid.appendChild(el('p', '', '还没有会话'));
    const count = Math.max(1, Math.ceil(sessions.length / PAGE_SIZE));
    info.textContent = `第 ${page + 1} / ${count} 页 · 共 ${sessions.length} 个会话`;
    prev.disabled = page === 0; next.disabled = page >= count - 1;
    if (focusedId) {
      const target = [...grid.children].find(c => c.getAttribute('data-session') === focusedId);
      if (target) focus(target);
    }
  }
  async function refresh() {
    if (!opened || paused) return;
    const syncRecents = () => {
      // Keep recent buttons stable during polling so keyboard focus is preserved.
      const recentKey = JSON.stringify(sessions.map(s => [s.id, s.characterName, s.title, s.updatedAt, s.settings?.voiceProfileId]));
      if (recents.dataset.key !== recentKey) { recents.dataset.key = recentKey; renderRecents(); }
      else for (const button of recents.querySelectorAll('.home-recent')) {
        const session = sessions.find(s => s.id === button.dataset.session);
        if (!session) continue;
        updateAvatar(button.querySelector('.home-avatar'), session);
        const time = button.querySelector('.home-recent-time');
        if (time) time.textContent = formatHomeTime(session.updatedAt, now());
      }
    };
    const syncGrid = () => {
      if (mode !== 'all') return;
      if (grid.dataset.key !== gridSignature()) {
        renderGrid();
      } else {
        // Same sessions on the page: only the relative times move on.
        const slice = sessions.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
        for (const slot of grid.querySelectorAll('.adv-title-slot')) {
          const session = slice.find(s => s.id === slot.getAttribute('data-session'));
          const dateEl = slot.querySelector('.adv-title-slot-date');
          if (dateEl && session) dateEl.textContent = formatHomeTime(session.updatedAt, now());
        }
      }
    };
    readSessions();
    renderStatus();
    renderPane();
    syncGrid();
    syncRecents();
    if (polling?.revision === revision) return;
    const token = revision, request = { revision: token };
    polling = request;
    const apply = next => {
      if (!opened || token !== revision) return;
      status = { ...status, ...next };
      readSessions();
      renderStatus();
      renderPane();
      syncGrid();
      syncRecents();
    };
    try {
      const result = await actions.getStatus?.(apply);
      if (!opened || token !== revision) return;
      status = result ? { ...result, engineLoaded: result.engineLoaded ?? true } : status;
      readSessions(); renderStatus(); renderPane();
      syncGrid();
      syncRecents();
      setStageHome(true);
    } finally { if (polling === request) polling = null; }
  }
  function schedule() {
    if (!opened || paused) return;
    // A hidden tab keeps the home screen open; skip its status reads until it is shown again.
    timer = clock.setTimeout(() => { timer = null; if (!doc?.hidden && !paused) refresh().catch(() => {}); if (opened && !paused) schedule(); }, 5000);
    timer?.unref?.();
  }
  function setStageHome(on) {
    stage?.classList.toggle('is-home', on);
    const controls = /** @type {HTMLElement[]} */ ([...(stage?.querySelectorAll('.adv-layer-textbox, .adv-layer-quickmenu, .adv-app-tools, .adv-art-status') || []),
      ...[...root.children].filter(node => node !== screen && !node.classList.contains('adv-config-overlay'))]);
    for (const layer of controls) {
      if (on) { if (!stageControls.has(layer)) stageControls.set(layer, layer.inert); layer.inert = true; }
      else layer.inert = stageControls.get(layer) ?? false;
    }
    if (!on) stageControls.clear();
  }
  function open() {
    if (opened || destroyed) return;
    opened = true; paused = false; ++revision; screen.hidden = false; screen.removeAttribute('hidden');
    mode = 'home'; pane.hidden = false; load.hidden = true; textOnly = false;
    status = createInitialStatus();
    setStageHome(true); readSessions(); recentOrder = []; recaps.clear(); recapShown = false;
    renderStatus(); renderPane(true); renderRecents(); focusPrimary();
    // Reconcile even a matching id: startup sync may have changed its settings
    // or the character list since the stage last rendered.
    if (mainId != null) preview(mainId);
    refresh().catch(() => {}); schedule();
    actions.countSaves?.().then((/** @type {number} */ count) => {
      hasSaves = count > 0;
      if (opened && mode === 'home') renderPane();
    }, () => {});
    unsubscribe = actions.subscribeSettings?.(open => { if (open) stopListen(); else refresh().catch(() => {}); });
  }
  function close() {
    if (!opened) return;
    opened = false; paused = false; ++revision; ++previewRevision; screen.removeAttribute('aria-busy');
    closePopup(); closeDropdown(); stopListen();
    clock.clearTimeout(timer); timer = null; unsubscribe?.(); unsubscribe = null;
    pendingFocus = null;
    screen.hidden = true; setStageHome(false);
    if (!deferMediaRelease) releaseMedia();
    else if (mode !== 'all') { clearImages(grid); delete grid.dataset.key; }
  }
  function keydown(event) {
    if (!opened || paused || event.isComposing || event.keyCode === 229) return;
    // Keep home keystrokes away from stage shortcuts and its hidden input.
    event.stopPropagation();
    if (event.key !== 'Escape') return;
    event.preventDefault();
    // One layer per press: a held Escape's repeats must not close the dropdown and then the page.
    if (event.repeat) return;
    if (popup) closePopup(true);
    else if (dropdown) closeDropdown(true);
    else if (mode !== 'home') returnHome();
  }
  function outside(event) { if (!screen.contains(event.target) || !event.target.closest?.('.home-pill-wrap')) closePopup(); if (!event.target.closest?.('.home-pick-wrap')) closeDropdown(); }
  screen.addEventListener('keydown', keydown); doc.addEventListener('click', outside);
  const onVisibility = () => { if (opened && !paused && !doc.hidden) refresh().catch(() => {}); };
  doc.addEventListener?.('visibilitychange', onVisibility);
  disposers.push(() => screen.removeEventListener('keydown', keydown), () => doc.removeEventListener('click', outside),
    () => doc.removeEventListener?.('visibilitychange', onVisibility));
  return { element: screen, menuScreen: screen, loadScreen: load, open, close, refresh, releaseMedia,
    get isOpen() { return opened; }, destroy() { close(); releaseMedia(); destroyed = true; for (const off of disposers) off(); screen.remove(); } };
}

