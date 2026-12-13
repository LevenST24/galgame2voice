// @ts-check
// Bounded JSON requests and actionable messages shared by settings controllers.

import { onConsoleTokenPromptClose, pendingConsoleTokenPrompt } from './auth.js';

/**
 * @typedef {Error & { status?: number, data?: any, code?: string }} RequestError
 */

/**
 * @typedef {object} RequestTimeoutOptions
 * @property {number} [timeoutMs]
 */

/**
 * @param {number} status
 * @returns {string}
 */
function statusMessage(status) {
  if (status === 401) return '需要访问令牌，请在弹出的验证窗口中输入启动目录 data/.console_token 中的令牌。';
  if (status === 403) return '当前操作未获授权，请检查访问令牌或服务地址。';
  if (status === 404) return '此配置或功能已不存在，请刷新列表后重新选择。';
  if (status === 422 || status === 400) return '配置不完整或数值超出范围，请检查填写内容后重新保存。';
  if (status === 429) return '请求过于频繁，请稍候再试。';
  return '此次操作未完成，请稍后重试；若仍失败，请打开「运行状态」检查服务。';
}

const TECHNICAL_ERROR_MARKER = /(?:Traceback\b|File\s*"|\[WinError\b|\[Errno\b|\bstatus\s+\d{3}\b|TTS synthesis failed)/i;

/**
 * Strip trailing technical diagnostics (tracebacks, OS error codes, raw HTTP/TTS failures,
 * a closing bracket with no Chinese such as 「（database or disk is full）」)
 * and return only a user-facing Chinese prefix if one remains.
 * @param {string} message
 * @returns {string | null}
 */
function extractChineseUserMessage(message) {
  const match = TECHNICAL_ERROR_MARKER.exec(message);
  const candidate = (match ? message.slice(0, match.index) : message)
    .trim()
    .replace(/[（(][^\u3400-\u9fff（）()]*[）)]$/, '')
    .replace(/[：:\-—(（\s]+$/, '');
  return /[\u3400-\u9fff]/.test(candidate) ? candidate : null;
}

/**
 * @param {any} data
 * @param {string} [fallback]
 * @returns {string}
 */
export function getErrorMessage(data, fallback = '请求失败') {
  const detail = data?.detail ?? data?.message ?? data?.error;
  const message = typeof detail === 'string' ? detail
    : (!Array.isArray(detail) && detail && (detail.message || detail.error));
  if (typeof message === 'string') {
    const userMessage = extractChineseUserMessage(message);
    if (userMessage) return userMessage;
  }
  if (Array.isArray(detail)) {
    const promptItem = detail.find(err => Array.isArray(err?.loc) && err.loc.includes('prompt'));
    if (promptItem?.type === 'string_too_long') return '单次发送内容不能超过 4000 字，请删减后再发送。';
    if (promptItem?.type === 'string_too_short') return '请输入要发送的对话内容。';
    return '配置不完整或数值超出范围，请检查填写内容后重新保存。';
  }
  const http = /^HTTP (\d+)$/.exec(fallback);
  return http ? statusMessage(Number(http[1])) : fallback;
}

/**
 * True when the page was opened from another device, such as a phone on the same Wi-Fi,
 * where the player cannot double-click 启动.bat.
 * @returns {boolean}
 */
export function openedFromAnotherDevice() {
  const host = globalThis.location?.hostname || '';
  return Boolean(host) && host !== 'localhost' && host !== '[::1]' && !/^127\./.test(host);
}

/**
 * @param {any} error
 * @returns {string}
 */
export function connectionMessage(error) {
  if (error?.code === 'REQUEST_TIMEOUT') return error.message;
  if (error?.name === 'TypeError' || /failed to fetch|network|load failed|fetch failed/i.test(error?.message || '')) {
    if (openedFromAnotherDevice()) {
      return '连不上电脑上的服务。请确认这台设备和电脑连着同一个 Wi-Fi，电脑上的启动窗口没有关、电脑没有睡眠，然后再试；仍不行请刷新网页。';
    }
    return '无法连接本机服务。请保留启动窗口；若已关闭，请双击「启动.bat」，然后刷新网页再试。';
  }
  return /[\u3400-\u9fff]/.test(error?.message || '') ? error.message : '连接中断，请检查服务与网络后再试。';
}

/**
 * @param {string | URL} url
 * @param {RequestInit} [options]
 * @param {RequestTimeoutOptions} [timeoutOptions]
 * @returns {Promise<any>}
 */
export async function requestJson(url, options = {}, { timeoutMs = 30000 } = {}) {
  const controller = new AbortController();
  const external = options.signal;
  if (external?.aborted) throw new DOMException('操作已取消', 'AbortError');
  /** @type {any} */
  let timer;
  /** @type {any} */
  let cancel;
  let settled = false;
  let timerId = 0;
  let unsubscribePrompt = () => {};
  const interrupted = new Promise((_, reject) => {
    cancel = () => {
      settled = true;
      clearTimeout(timer);
      unsubscribePrompt();
      controller.abort();
      reject(new DOMException('操作已取消', 'AbortError'));
    };
    if (external?.aborted) cancel();
    else external?.addEventListener('abort', cancel, { once: true });
    const armTimer = () => {
      clearTimeout(timer);
      if (settled || timeoutMs <= 0) return;
      const current = ++timerId;
      timer = setTimeout(() => {
        if (settled || current !== timerId) return;
        if (pendingConsoleTokenPrompt()) return;
        const error = /** @type {RequestError} */ (
          new Error('等待服务响应超时。请打开「运行状态」检查；保存结果可能尚未确认，请刷新配置后再决定是否重试。')
        );
        error.code = 'REQUEST_TIMEOUT';
        reject(error);
        controller.abort();
      }, timeoutMs);
    };
    if (timeoutMs > 0 && !settled) {
      unsubscribePrompt = onConsoleTokenPromptClose(armTimer);
      armTimer();
    }
  });
  try {
    const operation = (async () => {
      const response = await fetch(url, { ...options, signal: controller.signal });
      let data;
      try { data = await response.json(); } catch {
        if (response.ok) throw new Error('服务返回了无法读取的结果，请刷新网页后重试；若仍失败，请重新启动程序。');
      }
      if (!response.ok) {
        const error = /** @type {RequestError} */ (
          new Error(getErrorMessage(data, `HTTP ${response.status}`))
        );
        error.status = response.status;
        error.data = data;
        throw error;
      }
      return data;
    })();
    return await Promise.race([operation, interrupted]);
  } catch (error) {
    if (error.name === 'AbortError' || error.status || error.code) throw error;
    throw new Error(connectionMessage(error));
  } finally {
    settled = true;
    clearTimeout(timer);
    unsubscribePrompt();
    external?.removeEventListener('abort', cancel);
  }
}
