import assert from 'node:assert/strict';
import { test } from 'node:test';
import { paginate, pairSubtitle, pairToFit } from '../frontend/src/adv/paginate.js';
import { countGraphemes } from '../frontend/src/adv/graphemes.js';

test('paginate: losslessness (pages.join("") === text)', () => {
  const cases = [
    '',
    '短文本直接装下',
    '长文本测试，第一句在这里结束。第二句紧接着开始！第三句再写一些内容。',
    'English text without CJK characters, testing punctuation splitting. Another sentence here!',
    '混合中英文 Mixed language text with punctuation, 如逗号与句号。',
    '   多余的空格   \n\n以及换行符测试。\t制表符也保留。',
  ];

  for (const text of cases) {
    // Fits text only if length <= 15 graphemes
    const fits = candidate => countGraphemes(candidate) <= 15;
    const pages = paginate(text, fits);
    assert.equal(pages.join(''), text, `Failed losslessness for: ${JSON.stringify(text)}`);
  }
});

test('paginate: prefers punctuation boundaries over mid-word splits', () => {
  const text = '第一段话很长很长，第二段话也很长很长。';
  // Fits up to 12 graphemes: "第一段话很长很长，" is 9 graphemes, "第二段话也很长很长。" is 10 graphemes
  const fits = candidate => countGraphemes(candidate) <= 12;
  const pages = paginate(text, fits);

  assert.equal(pages.length, 2);
  assert.equal(pages[0], '第一段话很长很长，');
  assert.equal(pages[1], '第二段话也很长很长。');
  assert.equal(pages.join(''), text);
});

test('paginate: grapheme safety (emoji, ZWJ sequences, combining marks)', () => {
  // Family emoji is a single grapheme cluster 👨‍👩‍👧‍👦
  // Flag emoji 🇯🇵 is a single grapheme cluster
  // Combining accent e\u0301 is a single grapheme cluster
  const complex = '欢迎光临👨‍👩‍👧‍👦！东京铁塔🇯🇵。café\u0301美味！';
  const fits = candidate => countGraphemes(candidate) <= 6;
  const pages = paginate(complex, fits);

  assert.equal(pages.join(''), complex);
  for (const page of pages) {
    // Ensure no broken surrogate or incomplete combining sequence
    assert.doesNotThrow(() => {
      new Intl.Segmenter().segment(page);
    });
  }
});

test('paginate: single unbreakable run longer than the box is force-split by graphemes', () => {
  const longRun = '这是一串完全没有任何标点符号的极其漫长的一长串文本内容';
  const fits = candidate => countGraphemes(candidate) <= 8;
  const pages = paginate(longRun, fits);

  assert.ok(pages.length > 1);
  assert.equal(pages.join(''), longRun);
  for (const page of pages) {
    assert.ok(countGraphemes(page) <= 8);
  }
});

test('paginate: fits predicate that fits everything returns single page', () => {
  const text = '一整句话全部都能装下。';
  const pages = paginate(text, () => true);
  assert.deepEqual(pages, [text]);
});

test('pairSubtitle: exact page count and losslessness', () => {
  const subtitle = '今日はとてもいい天気ですね。一緒にお散歩でもいかがですか？';

  for (const pageCount of [1, 2, 3, 4, 5]) {
    const pages = pairSubtitle(subtitle, pageCount);
    assert.equal(pages.length, pageCount, `Expected ${pageCount} pages, got ${pages.length}`);
    assert.equal(pages.join(''), subtitle, `Subtitle losslessness failed for pageCount ${pageCount}`);
  }
});

test('pairSubtitle: splits proportionally at punctuation', () => {
  const subtitle = 'こんにちは、世界！今日もいい天気ですね。';
  // 2 pages: proportional target is at punctuation near middle
  const pages = pairSubtitle(subtitle, 2);
  assert.equal(pages.length, 2);
  assert.equal(pages.join(''), subtitle);
  // Ends page 0 with punctuation
  assert.ok(/[！、。]$/.test(pages[0]));
});

test('pairSubtitle: empty subtitle handling', () => {
  const pages = pairSubtitle('', 3);
  assert.deepEqual(pages, ['', '', '']);
  assert.equal(pages.join(''), '');
});

test('paginate: a mark left over after a forced split never gets a page of its own', () => {
  // The textbox fallback width: 35 graphemes plus the two quote marks.
  const fits = candidate => countGraphemes(candidate) + 2 <= 37;
  const ja = 'きょうはてんきがとてもいいからいっしょにこうえんへさんぽにいきましょう、それからおみせでおいしいおかしをかってかえってきていっしょにたべましょうね、どうかな';
  const pages = paginate(ja, fits);
  assert.equal(pages.join(''), ja);
  assert.ok(pages.every(fits));
  assert.deepEqual(pages.filter(page => /^[、。，！？」\s]+$/u.test(page)), [], JSON.stringify(pages));
  // A sentence that opens with a short clause still breaks after it.
  assert.deepEqual(paginate('嗯，今天天气真好。', candidate => countGraphemes(candidate) <= 4), ['嗯，', '今天天气', '真好。']);
  // A line that exactly fills the box keeps its closing marks with the word before them.
  const six = candidate => countGraphemes(candidate) <= 6;
  assert.deepEqual(paginate('今天天气真好。', six), ['今天天气真', '好。']);
  assert.deepEqual(paginate('今天天气好。」', six), ['今天天气', '好。」']);
});

test('paginate: fitting mark breaks before ellipsis or dash only when words follow', () => {
  assert.equal(paginate('我知道，……但是我做不到。', c => countGraphemes(c) <= 4)[0], '我知道，');
  assert.equal(paginate('我知道。……但是我做不到。', c => countGraphemes(c) <= 5)[0], '我知道。');
  assert.deepEqual(paginate('今天天气真好。……', c => countGraphemes(c) <= 7), ['今天天气真', '好。……']);
});

test('pairToFit: every page fits the box when re-paired to more pages', () => {
  const ja = '昨日は駅前のあのカフェで午後ずっと座ってあなたが言ったあの言葉の意味を考えていたの。でも分からなくて、気づいたら暗くなってた。';
  const fits = candidate => countGraphemes(candidate) <= 38;
  assert.equal(paginate(ja, fits).length, 2);
  for (const count of [3, 4, 5]) {
    const pages = pairToFit(ja, count, fits);
    assert.equal(pages.length, count);
    assert.equal(pages.join(''), ja);
    for (const page of pages) assert.ok(fits(page), `page too long: ${page}`);
  }
});

test('pairSubtitle: a fits check caps each cut at the box width', () => {
  const text = '一二三四五六七八九十一二三四五六七八九十。甲乙。';
  const fits = candidate => countGraphemes(candidate) <= 12;
  const pages = pairSubtitle(text, 3, fits);
  assert.equal(pages.join(''), text);
  assert.ok(countGraphemes(pages[0]) <= 12, pages[0]);
  assert.ok(countGraphemes(pages[1]) <= 12, pages[1]);
});

test('pairSubtitle: a page does not open with the closing mark of the previous one', () => {
  assert.deepEqual(pairSubtitle('他说：「真的吗？」我点了点头。', 2), ['他说：「真的吗？」', '我点了点头。']);
  for (const pages of [pairSubtitle('彼は「本当なの？」って何度も聞いてきた。', 2), pairSubtitle('真的？！我还是不敢相信呢。', 2)]) {
    assert.ok(!/^[」』）)！!？?]/u.test(pages[1]), pages[1]);
  }
});

test('paginate: 〜 is a break point like ～, so a word is not cut across pages', () => {
  const fits = candidate => countGraphemes(candidate) <= 8;
  for (const dash of ['〜', '～']) {
    const text = `ねえねえ、聞いてよ${dash}もう本当に大変だったんだから${dash}！`;
    const pages = paginate(text, fits);
    assert.equal(pages.join(''), text);
    assert.equal(pages[1], `聞いてよ${dash}`);
  }
});

test('paginate: a run of 〜 is not left as a page of its own', () => {
  const pages = paginate('あのね〜〜〜、今日はね〜', candidate => countGraphemes(candidate) <= 6);
  assert.ok(pages.every(page => /[^〜、]/u.test(page)), JSON.stringify(pages));
});

test('pairSubtitle: a short line that fits is never split down to a lone mark', () => {
  const fits = candidate => countGraphemes(candidate) <= 36;
  assert.deepEqual(pairSubtitle('バカ。', 2, fits), ['バカ。', '']);
  assert.deepEqual(pairSubtitle('はい。', 3, fits), ['はい。', '', '']);
  assert.deepEqual(pairSubtitle('笨蛋。', 2, fits), ['笨蛋。', '']);
});

test('pairSubtitle: leading pauses and punctuation runs never become a mark-only page', () => {
  const fits = candidate => countGraphemes(candidate) <= 36;
  assert.deepEqual(pairSubtitle('……バカ。', 2, fits), ['……バカ。', '']);
  assert.deepEqual(pairSubtitle('……嗯。', 3, fits), ['……嗯。', '', '']);
  assert.deepEqual(pairSubtitle('「……バカ。」', 2, fits), ['「……バカ。」', '']);
  assert.deepEqual(pairSubtitle('嗯……はい。', 3, fits), ['嗯……', 'はい。', '']);
  assert.deepEqual(pairSubtitle('什么？！好。', 3, fits), ['什么？！', '好。', '']);
  assert.deepEqual(pairSubtitle('「好。」嗯。', 3, fits), ['「好。」', '嗯。', '']);
  assert.deepEqual(pairSubtitle('那个，……没事。', 3, fits), ['那个，', '……没事。', '']);
});
