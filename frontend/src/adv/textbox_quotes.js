// @ts-check
/**
 * textbox_quotes.js - Display-only quotation mark formatting for ADV lines.
 */

const QUOTE_PAIRS = /** @type {Record<string, string>} */ ({ '「': '」', '『': '』', '“': '”', '"': '"' });
const CLOSING_TO_OPEN = /** @type {Record<string, string>} */ ({ '」': '「', '』': '『', '”': '“', '"': '"' });
/** End marks that may follow a closing quote without making it an inner quotation. */
const TRAILING_MARKS = /[。．.！!？?…～〜~、，,]+$/u;
const STAGE_DIRECTION_ONLY = /^(?:[（(][^（）()]+[）)]\s*)+$/u;
/** @param {string} text */
const stripTrailingMarks = (text) => text.replace(TRAILING_MARKS, '').trimEnd();

/**
 * How a line's own quote marks sit around it:
 * 'whole' when one pair encloses the whole line, perhaps followed by end marks or another whole quote,
 * 'open' when the first opener is never closed,
 * 'close' when the line ends on a closer (perhaps followed by end marks) that has no opener, and 'none' otherwise.
 * An inner quotation at either end (「笨蛋」什么的 / 就是「笨蛋」) is 'none'.
 * @param {string} trimmed
 */
function outerQuoteShape(trimmed) {
  const open = trimmed[0];
  const close = QUOTE_PAIRS[open];
  if (close) {
    let closeIndex = -1;
    if (open === close) {
      closeIndex = trimmed.indexOf(close, 1);
      if (closeIndex === -1) return 'open';
    } else {
      let depth = 0;
      for (let i = 0; i < trimmed.length; i++) {
        if (trimmed[i] === open) depth++;
        else if (trimmed[i] === close && --depth === 0) {
          closeIndex = i;
          break;
        }
      }
      if (depth > 0) return 'open';
    }
    if (closeIndex > 0) {
      // 「好啊」。 and 「等等！」「听我说！」 are already quoted as a whole.
      const rest = trimmed.slice(closeIndex + 1).trimStart();
      if (!stripTrailingMarks(rest) || (rest[0] in QUOTE_PAIRS && outerQuoteShape(rest) === 'whole')) {
        return 'whole';
      }
    }
  }
  const core = stripTrailingMarks(trimmed);
  const last = core.at(-1) || '';
  const opener = CLOSING_TO_OPEN[last];
  if (!opener) return 'none';
  if (opener === last) return (core.split(last).length - 1) % 2 === 1 ? 'close' : 'none';
  let depth = 0;
  for (let i = core.length - 1; i >= 0; i--) {
    if (core[i] === last) depth++;
    else if (core[i] === opener && --depth === 0) return 'none';
  }
  return 'close';
}

/**
 * Wraps text with display-only quotation marks if it is character speech
 * and not already enclosed in quotes. Never mutates the raw stored string.
 * @param {string} text
 * @param {string} mode
 */
export function formatDisplayQuote(text, mode) {
  if (!text) return '';
  if (mode !== 'character') return text;
  const trimmed = text.trim();
  // A line that is only a stage direction, （转过身去） or （笑）, is not something said aloud.
  if (STAGE_DIRECTION_ONLY.test(trimmed)) return text;
  switch (outerQuoteShape(trimmed)) {
    case 'whole': return text;
    case 'open': return `${text}${QUOTE_PAIRS[trimmed[0]]}`;
    case 'close': {
      const last = stripTrailingMarks(trimmed).at(-1) || '';
      return `${CLOSING_TO_OPEN[last] || '「'}${text}`;
    }
    default: return `「${text}」`;
  }
}
