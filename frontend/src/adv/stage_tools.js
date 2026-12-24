// @ts-check
/** stage_tools.js - The row of words at the stage's top left: 会话, 输入, 语音, 停止, 存档, 留影, 首页, 全屏. */
import { createFullScreenButton } from './full_screen.js';
import { buildDemoTools } from './shiori_chat.js';
import { takeStagePhoto } from './stage_photo.js';
import { showToast } from '../ui.js';

/**
 * @param {{ doc: Document, stage: HTMLElement, action: (name: string) => void, demoMode?: any, home?: boolean,
 *   listen: (el: any, type: string, handler: (event: any) => void) => void }} options
 */
export function createStageTools({ doc, stage, action, demoMode, home = false, listen }) {
  const tools = doc.createElement('div'); tools.className = 'adv-app-tools';
  /** @type {HTMLButtonElement | undefined} */
  let voiceModeButton;
  stage.appendChild(tools);
  listen(tools, 'click', event => event.stopPropagation());
  // As in the quick menu: after a mouse click the next Enter or Space should advance, not press 语音开关 again.
  const focusStageAfterPointer = (event, button) => {
    if (event?.detail > 0 && doc.activeElement === button) stage.focus?.({ preventScroll: true });
  };
  const toolDefs = demoMode ? buildDemoTools(demoMode)
    : [
      ['会话', 'sessions', '会话', ''],
      ['输入', 'input', '输入', '打字说话 (T)'],
      ['语音开关', 'voice_mode', '语音开关', ''],
      ['停止', 'stop', '停止', ''],
      ['存档', 'save_moment', '存档，存下现在这一刻', '存下现在这一刻 (S)'],
    ];
  for (const [label, name, ariaLabel, title] of toolDefs) {
    const button = doc.createElement('button'); button.type = 'button'; button.textContent = label;
    button.setAttribute('aria-label', ariaLabel); button.dataset.action = name;
    if (title) button.title = title;
    if (name === 'voice_mode') voiceModeButton = button;
    listen(button, 'click', event => { focusStageAfterPointer(event, button); action(name); }); tools.appendChild(button);
  }
  if (!demoMode) {
    const button = doc.createElement('button'); button.type = 'button'; button.textContent = '留影';
    button.title = '把这一幕存成图片'; button.setAttribute('aria-label', '留影，把这一幕存成图片');
    listen(button, 'click', event => { focusStageAfterPointer(event, button); takeStagePhoto(stage, { onToast: showToast }); });
    tools.appendChild(button);
  }
  if (!demoMode && home) {
    const button = doc.createElement('button'); button.type = 'button'; button.textContent = '首页';
    button.dataset.action = 'home'; button.setAttribute('aria-label', '返回首页');
    listen(button, 'click', () => action('home')); tools.appendChild(button);
  }
  const fullScreen = createFullScreenButton(doc, listen, { onClick: focusStageAfterPointer });
  if (fullScreen) tools.appendChild(fullScreen);
  return { tools, voiceModeButton };
}
