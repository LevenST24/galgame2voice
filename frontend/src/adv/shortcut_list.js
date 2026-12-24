// @ts-check
/** shortcut_list.js - 「键盘和鼠标」 in 聊天体验: what the keys of shortcuts.js do. */

/** @type {ReadonlyArray<[string, string]>} */
export const SHORTCUTS = [
  ['空格 / Enter / 点画面', '看下一句'],
  ['T', '打字说话'],
  ['1 – 4', '选对应的选项'],
  ['A / F6', '自动播放'],
  ['F / F7 / 按住 Ctrl', '快进'],
  ['F9', '重播这句语音'],
  ['R / F5 / 滚轮向上', '打开「记录」'],
  ['S', '存档，存下现在这一刻'],
  ['L', '打开存档列表，可以读档'],
  ['H / 右键', '隐藏或显示对话框'],
  ['X', '中文和日文对调'],
  ['F8', '打开设置'],
  ['Ctrl + K', '新建会话'],
  ['Esc', '停止回复，或关闭打开的面板'],
];

/** Folded, since it is looked up now and then. @param {any} doc */
export function createShortcutList(doc) {
  const group = doc.createElement('section');
  group.className = 'adv-config-group';
  const details = doc.createElement('details');
  const summary = doc.createElement('summary');
  summary.textContent = '键盘和鼠标';
  details.appendChild(summary);
  const list = doc.createElement('dl');
  list.style.cssText = 'display:grid;grid-template-columns:auto 1fr;gap:10px 24px;margin:14px 0 0;font-size:14px';
  for (const [keys, does] of SHORTCUTS) {
    const key = doc.createElement('dt'), what = doc.createElement('dd');
    key.textContent = keys;
    what.textContent = does;
    what.style.cssText = 'margin:0;opacity:.75';
    list.appendChild(key);
    list.appendChild(what);
  }
  details.appendChild(list);
  const note = doc.createElement('p');
  note.style.cssText = 'margin:12px 0 0;font-size:13px;opacity:.6';
  note.textContent = '打字时字母键照常输入，不会触发这些功能。';
  details.appendChild(note);
  group.appendChild(details);
  return group;
}
