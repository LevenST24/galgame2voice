// @ts-check
/**
 * paginate.js - Pure pagination and bilingual pairing functions for the ADV message window.
 */

import { splitGraphemes } from './graphemes.js';

/**
 * Sentence and clause punctuation marks that are preferred break points.
 */
const SENTENCE_PUNCT_BREAK = /^[，。！？；：、…—～〜~·」』）)】》〉”’!?]/u;

/**
 * Ellipsis and em dash can open the next clause (，…… / 。…… / ，——)
 * when another word still follows that pause.
 * A different mark that already fits stays a break before them.
 * A run of …… or —— is not split, and a trailing pause is not its own page.
 */
const LEADING_PAUSE_PUNCT = /^[…—]/u;

/**
 * Punctuation and whitespace characters that are valid break points.
 * Opening brackets and quotes are strictly excluded to avoid violating line-end prohibition (行末禁则).
 * Breaks occur after the punctuation/whitespace cluster.
 */
const PUNCT_OR_SPACE_BREAK = /^[，。！？；：、…—～〜~·」』）)】》〉”’!?,;:\.\s\-\/\\|]$/u;

/**
 * Opening quotes and brackets cannot stand alone as words on a page.
 */
const OPENING_PUNCT = /^[「『（(【《〈“‘"'\[{]$/u;

/** @param {string} cluster */
function isWordCluster(cluster) {
  return !PUNCT_OR_SPACE_BREAK.test(cluster) && !OPENING_PUNCT.test(cluster);
}


/**
 * Paginates text into display pages based on a fits(candidate) predicate.
 *
 * Rules:
 * - Break only at punctuation or whitespace when possible, and never inside a grapheme.
 * - pages.join('') === text (lossless).
 * - A single unbreakable run longer than the box is force-split by graphemes.
 *
 * @param {string} text The full text to paginate.
 * @param {(candidate: string) => boolean} fits Function reporting whether candidate string fits the textbox.
 * @returns {string[]} Array of page strings.
 */
export function paginate(text, fits) {
  if (typeof text !== 'string') text = String(text ?? '');
  if (!text) return [''];
  if (typeof fits !== 'function') return [text];

  // If the whole text fits, return single page immediately
  if (fits(text)) return [text];

  const pages = [];
  let remaining = text;

  while (remaining.length > 0) {
    if (fits(remaining)) {
      pages.push(remaining);
      break;
    }

    const clusters = splitGraphemes(remaining);
    if (clusters.length === 0) break;

    let bestPunctIndex = -1;
    let longestFitIndex = -1;
    let candidate = '';
    // A page of nothing but marks (the 「、」 left over after a forced split) is not a page.
    // A break before …… or —— also needs a later word, so a trailing pause is not its own page.
    let hasWords = false;
    const lastWordIndex = clusters.findLastIndex(c => !PUNCT_OR_SPACE_BREAK.test(c));

    for (let i = 0; i < clusters.length; i++) {
      candidate += clusters[i];
      if (fits(candidate)) {
        longestFitIndex = i;
        const next = clusters[i + 1] ?? '';
        if (!PUNCT_OR_SPACE_BREAK.test(clusters[i])) {
          hasWords = true;
        } else if (
          hasWords &&
          i < lastWordIndex &&
          (!SENTENCE_PUNCT_BREAK.test(next) ||
            (LEADING_PAUSE_PUNCT.test(next) && !LEADING_PAUSE_PUNCT.test(clusters[i])))
        ) {
          // 好。」 breaks after its last mark, so the next page does not open with 」.
          // A comma or period that already fits stays the break before …… or ——
          // when another word still follows that pause.
          bestPunctIndex = i;
        }
      } else {
        // Once candidate exceeds the box, longer candidates will not fit
        break;
      }
    }

    let splitIndex;
    if (bestPunctIndex >= 0) {
      splitIndex = bestPunctIndex;
    } else if (longestFitIndex >= 0) {
      // Unbreakable run: force-split at the longest grapheme cluster sequence that fits,
      // moved back so a mark that does not fit stays with the character before it
      // (…真好。 → …真 | 好。, and a full line plus ， does not open the next page with ，).
      splitIndex = longestFitIndex;
      while (splitIndex > 0 && SENTENCE_PUNCT_BREAK.test(clusters[splitIndex + 1] ?? '')) splitIndex--;
    } else {
      // Even a single grapheme cluster exceeded the predicate:
      // Force at least one grapheme cluster to make forward progress
      splitIndex = 0;
    }

    const pageText = clusters.slice(0, splitIndex + 1).join('');
    pages.push(pageText);
    remaining = clusters.slice(splitIndex + 1).join('');
  }

  return pages.length > 0 ? pages : [''];
}

/**
 * Splits subtitle text into the same number of pages as primary text,
 * breaking at punctuation proportionally to text length.
 *
 * Rules:
 * - pages.length === pageCount
 * - pages.join('') === subtitle (lossless)
 * - Break at punctuation boundaries closest to proportional targets when possible
 *
 * When `fits` is given, a cut never makes a page longer than the box allows,
 * as long as the next grapheme on its own fits.
 *
 * @param {string} subtitle
 * @param {number} pageCount
 * @param {(candidate: string) => boolean} [fits]
 * @returns {string[]}
 */
export function pairSubtitle(subtitle, pageCount, fits) {
  if (typeof subtitle !== 'string') subtitle = String(subtitle ?? '');
  const count = Math.max(1, Math.floor(pageCount || 1));

  if (count === 1) {
    return [subtitle];
  }

  if (!subtitle) {
    return Array(count).fill('');
  }

  const clusters = splitGraphemes(subtitle);
  const totalClusters = clusters.length;

  if (totalClusters <= count) {
    if (typeof fits === 'function' && fits(subtitle)) return [subtitle, ...Array(count - 1).fill('')];
    const pages = [];
    for (let i = 0; i < count; i++) {
      pages.push(clusters[i] ?? '');
    }
    return pages;
  }

  // A cut right before another mark (「…吗？」 → 吗？ | 」…) would open the next page with that mark,
  // except …… or —— that opens the next clause.
  const opensWithMark = i => {
    const next = clusters[i] ?? '';
    return SENTENCE_PUNCT_BREAK.test(next) && !(LEADING_PAUSE_PUNCT.test(next) && !LEADING_PAUSE_PUNCT.test(clusters[i - 1]));
  };

  const cutIndices = [];
  let prevCut = 0;
  // A cut after the last word would leave a page of nothing but marks (「バカ」 | 「。」).
  const lastWordIndex = clusters.findLastIndex(isWordCluster);

  for (let p = 1; p < count; p++) {
    const idealTarget = Math.round((totalClusters * p) / count);
    const minCut = prevCut + 1;
    let maxCut = Math.min(totalClusters - (count - p), lastWordIndex);
    if (minCut > maxCut) break;
    if (typeof fits === 'function') {
      let fitEnd = minCut;
      while (fitEnd < maxCut && fits(clusters.slice(prevCut, fitEnd + 1).join(''))) fitEnd++;
      maxCut = fitEnd;
    }

    // A cut before the first word on this page would leave a page of nothing but marks (「……」 | 「バカ。」).
    let firstWordIndex = -1;
    for (let i = prevCut; i < totalClusters; i++) {
      if (isWordCluster(clusters[i])) {
        firstWordIndex = i;
        break;
      }
    }
    if (firstWordIndex >= lastWordIndex && (typeof fits !== 'function' || fits(clusters.slice(prevCut).join('')))) {
      break;
    }

    let bestCut = -1;
    let minDistance = Infinity;

    if (firstWordIndex >= 0 && firstWordIndex < maxCut) {
      const breakStart = Math.max(minCut, firstWordIndex + 1);

      // 1. Prioritize sentence/clause punctuation within [breakStart, maxCut]
      for (let i = breakStart; i <= maxCut; i++) {
        if (SENTENCE_PUNCT_BREAK.test(clusters[i - 1]) && !opensWithMark(i)) {
          const dist = Math.abs(i - idealTarget);
          if (dist < minDistance) {
            minDistance = dist;
            bestCut = i;
          }
        }
      }

      // 2. Fall back to any punctuation or whitespace break within [breakStart, maxCut]
      if (bestCut === -1) {
        for (let i = breakStart; i <= maxCut; i++) {
          const prev = clusters[i - 1];
          const next = clusters[i] ?? '';
          if (
            PUNCT_OR_SPACE_BREAK.test(prev) &&
            (!PUNCT_OR_SPACE_BREAK.test(next) ||
              (LEADING_PAUSE_PUNCT.test(next) && !LEADING_PAUSE_PUNCT.test(prev)))
          ) {
            const dist = Math.abs(i - idealTarget);
            if (dist < minDistance) {
              minDistance = dist;
              bestCut = i;
            }
          }
        }
      }
    }

    if (bestCut === -1) {
      // No break point: a rest that fits stays whole on this page (「バカ。」, not 「バ」 | 「カ。」).
      if (typeof fits === 'function' && fits(clusters.slice(prevCut).join(''))) break;
      const minWordCut = firstWordIndex >= 0 && firstWordIndex < maxCut ? firstWordIndex + 1 : minCut;
      bestCut = Math.max(minWordCut, Math.min(maxCut, idealTarget));
      while (bestCut > minWordCut && SENTENCE_PUNCT_BREAK.test(clusters[bestCut] ?? '')) bestCut--;
    }

    cutIndices.push(bestCut);
    prevCut = bestCut;
  }

  const pages = [];
  let start = 0;
  for (const cut of cutIndices) {
    pages.push(clusters.slice(start, cut).join(''));
    start = cut;
  }
  pages.push(clusters.slice(start).join(''));
  while (pages.length < count) pages.push('');

  return pages;
}

/**
 * Splits text into exactly `pageCount` pages that each fit the box.
 *
 * Tries the proportional split of pairSubtitle first, so both languages turn
 * pages at similar points. If a page still would not fit, it falls back to the
 * pages paginate() found and splits the longest of them until the count is met,
 * since a piece of a page that fits also fits.
 *
 * @param {string} text
 * @param {number} pageCount
 * @param {(candidate: string) => boolean} fits
 * @returns {string[]}
 */
export function pairToFit(text, pageCount, fits) {
  if (typeof text !== 'string') text = String(text ?? '');
  const paired = pairSubtitle(text, pageCount, fits);
  if (paired.every(page => !page || fits(page))) return paired;

  const count = Math.max(1, Math.floor(pageCount || 1));
  const pages = paginate(text, fits);
  while (pages.length < count) {
    let longest = -1;
    let longestSize = 1;
    pages.forEach((page, index) => {
      const size = splitGraphemes(page).length;
      if (size > longestSize) {
        longest = index;
        longestSize = size;
      }
    });
    if (longest === -1) break;
    const split = pairSubtitle(pages[longest], 2);
    if (!split[1]) break;
    pages.splice(longest, 1, ...split);
  }
  while (pages.length < count) pages.push('');
  return pages;
}
