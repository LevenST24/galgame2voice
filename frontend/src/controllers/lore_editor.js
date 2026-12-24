// @ts-check
/**
 * lore_editor.js - 「设定资料」 in the behavior editor: facts about the character's world that the
 * model is only told while one of their keywords is being talked about.
 */
import { formatTagList, parseTagList } from './behavior_schema.js';

/**
 * @param {Record<string, any>} config
 * @param {ReturnType<typeof import('./behavior_sections.js').createBehaviorFormHelpers>} h
 */
export function renderLoreSection(config, h) {
  const { doc, isDisabled, onDirty, onRerender, makeField, makeTextInput, makeTextarea, renderSectionHeader } = h;
  /** @type {Array<{ keywords: string[], content: string }>} */
  const lore = config.lore;
  const section = doc.createElement('section');
  section.className = 'memory-layer-group';
  section.appendChild(renderSectionHeader('设定资料', lore.length, 'add-lore', '+ 添加设定', () => {
    lore.unshift({ keywords: [], content: '' });
  }));
  const note = doc.createElement('p');
  note.className = 'memory-panel-note';
  note.textContent = '角色的家人、住处、往事这类内容，不用全塞进人设。写在这里，聊到关键词时角色才会想起来，平时不占用对话模型的字数。';
  section.appendChild(note);

  const list = doc.createElement('div');
  list.className = 'memory-list';
  lore.forEach((entry, idx) => {
    // A card may bring a hundred entries, so only new ones start open.
    const card = doc.createElement('details');
    card.className = 'rel-card';
    card.setAttribute('data-behavior-rule', 'lore');
    card.open = !entry.keywords.length || !entry.content;
    const summary = doc.createElement('summary');
    summary.style.fontSize = '14px';
    const sync = () => { summary.textContent = formatTagList(entry.keywords) || '新的设定'; };
    sync();
    const keywords = makeField('关键词（用 、 或 , 分隔，聊到其中一个就会想起）', makeTextInput(formatTagList(entry.keywords), {
        placeholder: '如：年糕、猫', 'data-rule-field': 'keywords',
      }, (val) => { entry.keywords = parseTagList(val); sync(); }));
    const content = makeField('内容', makeTextarea(entry.content, {
        rows: 3, placeholder: '如：年糕是你养的橘猫，三岁，怕打雷。', 'data-rule-field': 'content',
      }, (val) => { entry.content = val; }));
    for (const field of [keywords, content]) Object.assign(field.style, { margin: '10px 0' });
    card.append(summary, keywords, content);
    const remove = doc.createElement('button');
    remove.type = 'button';
    remove.className = 'memory-del';
    remove.textContent = '删除';
    remove.disabled = isDisabled();
    remove.setAttribute('data-behavior-action', 'remove-lore');
    remove.addEventListener('click', () => {
      if (isDisabled()) return;
      onDirty();
      lore.splice(idx, 1);
      onRerender();
    });
    card.appendChild(remove);
    list.appendChild(card);
  });
  section.appendChild(list);
  return section;
}
