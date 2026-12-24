// @ts-check
/**
 * openings_editor.js - 「开场」 in the behavior editor: the situations the character's author wrote for
 * a new chat to begin with. 「设个开场」 on the stage offers them before the ones every character has.
 */
import { openingLabel } from './behavior_schema.js';

/**
 * @param {Record<string, any>} config
 * @param {ReturnType<typeof import('./behavior_sections.js').createBehaviorFormHelpers>} h
 */
export function renderOpeningsSection(config, h) {
  const { doc, isDisabled, onDirty, onRerender, makeField, makeTextInput, makeTextarea, renderSectionHeader } = h;
  /** @type {Array<{ title: string, text: string }>} */
  const openings = config.openings;
  const section = doc.createElement('section');
  section.className = 'memory-layer-group';
  section.appendChild(renderSectionHeader('开场', openings.length, 'add-opening', '+ 添加开场', () => {
    openings.push({ title: '', text: '' });
  }));
  const note = doc.createElement('p');
  note.className = 'memory-panel-note';
  note.textContent = '新聊天里点「设个开场」时，这里写的会排在最前面。用角色的视角写：在哪里，正在发生什么，她会说的第一句话。';
  section.appendChild(note);

  const list = doc.createElement('div');
  list.className = 'memory-list';
  openings.forEach((entry, idx) => {
    const card = doc.createElement('details');
    card.className = 'rel-card';
    card.setAttribute('data-behavior-rule', 'opening');
    card.open = !entry.text;
    const summary = doc.createElement('summary');
    summary.style.fontSize = '14px';
    const sync = () => { summary.textContent = openingLabel(entry) || '新的开场'; };
    sync();
    const title = makeField('名字（可不填，选开场时显示）', makeTextInput(entry.title, {
        placeholder: '如：雨天的天台', 'data-rule-field': 'title',
      }, (val) => { entry.title = val; sync(); }));
    const text = makeField('内容', makeTextarea(entry.text, {
        rows: 4, placeholder: '如：放学后下起了雨。我抱着书包站在天台门口，看见玩家也没带伞。「……你也被困住了？」', 'data-rule-field': 'text',
      }, (val) => { entry.text = val; sync(); }));
    for (const field of [title, text]) Object.assign(field.style, { margin: '10px 0' });
    const remove = doc.createElement('button');
    remove.type = 'button';
    remove.className = 'memory-del';
    remove.textContent = '删除';
    remove.disabled = isDisabled();
    remove.setAttribute('data-behavior-action', 'remove-opening');
    remove.addEventListener('click', () => {
      if (isDisabled()) return;
      onDirty();
      openings.splice(idx, 1);
      onRerender();
    });
    card.append(summary, title, text, remove);
    list.appendChild(card);
  });
  section.appendChild(list);
  return section;
}
