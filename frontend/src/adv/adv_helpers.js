// @ts-check
/**
 * adv_helpers.js - Pure helper utilities for the ADV stage app.
 */

import { earliestExpiry } from './bg_controller.js';

/** @param {any} value */
export function validAffectionLevel(value) {
  const num = Number(value);
  return Number.isInteger(num) && num >= 1 && num <= 5 ? num : null;
}

/**
 * Computes the ms delay before renewing transient signed portrait URLs.
 * @param {any} model
 * @param {number} nowMs
 * @returns {number | null}
 */
export function computePortraitRefreshDelay(model, nowMs) {
  const spriteFiles = Object.values(model?.sprites || {}).flatMap(faces =>
    faces && typeof faces === 'object' ? Object.values(faces) : []
  );
  const layerFiles = Object.values(model?.layers || {});
  const minExpiry = earliestExpiry([...spriteFiles, ...layerFiles].map(item => item?.file));
  if (minExpiry <= 0) return null;
  return Math.max(1000, minExpiry * 1000 - nowMs - 60000);
}

/**
 * @param {{
 *   destroyed: boolean,
 *   demoMode: boolean,
 *   messages: any,
 *   hit: any,
 *   resolveHistoryHitLine: (messages: any, hit: any) => any,
 *   choiceOverlay: any,
 *   textbox: any,
 *   settings: any,
 *   characterName: string,
 *   setCurrentLine: (line: any) => void,
 *   setPreviewPages: (pages: string[]) => void,
 *   syncControls: () => void,
 * }} ctx
 */
export function previewHistoryMessage(ctx) {
  const resolvedHit = !ctx.destroyed && !ctx.demoMode ? ctx.resolveHistoryHitLine(ctx.messages, ctx.hit) : null;
  if (!resolvedHit) return false;
  const { line, role } = resolvedHit;
  ctx.choiceOverlay.clear();
  ctx.setCurrentLine(line);
  ctx.textbox.releaseInput();
  ctx.textbox.setSpeaker(role === 'user' ? { name: ctx.settings.advPlayerName || '我', mode: 'player' } : { name: ctx.characterName || '角色', mode: 'character' });
  ctx.textbox.activate(line, { skipping: true, reducedMotion: true });
  const primary = ctx.settings.advPrimaryLanguage === 'ja' ? (line.ja || line.zh) : (line.zh || line.ja);
  const pages = ctx.textbox.paginate(line, primary);
  const previewPages = pages.length ? pages : [primary];
  ctx.setPreviewPages(previewPages);
  ctx.textbox.reveal(previewPages[0] || primary, { durationMs: 0, pageIndex: 0, pageCount: previewPages.length });
  ctx.textbox.glyph(true);
  ctx.syncControls();
  return true;
}
