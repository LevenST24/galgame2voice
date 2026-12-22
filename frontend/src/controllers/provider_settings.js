// @ts-check
// Provider Settings Controller: LLM Providers, Model & Key Rendering, Connection Tests, Save/Activate
import {
  clearProviderKey,
  fetchProviders,
  testProviderConnection,
} from '../api.js';
import { chatModelsIn, describeProviderModelCheck, formatProviderDiagnostic, BUILTIN_PRESETS, resolvePresetCapabilities } from '../settings.js';
import { showToast } from '../ui.js';
import { saveConfirmedProvider, activateConfirmedProvider } from './provider_recovery.js';

// An address or model name copied from a doc page or chat app can carry zero-width characters that trim() keeps.
const ZERO_WIDTH_RE = /[\u200B-\u200D\u2060\uFEFF]/g;

/** @param {HTMLInputElement | null | undefined} input */
function pastedFieldValue(input) {
  return input ? input.value.replace(ZERO_WIDTH_RE, '').trim() : '';
}

const PROVIDER_FIELDS = ['gApiKey', 'gBaseUrl', 'gChatModel', 'gChatModelSelect', 'gReasoningEffort', 'gCustomName'];

const API_KEY_PAGES = Object.freeze({
  deepseek: 'https://platform.deepseek.com/api_keys',
  gemini: 'https://aistudio.google.com/api-keys',
  openai: 'https://platform.openai.com/api-keys',
  anthropic: 'https://platform.claude.com/settings/keys',
  xai: 'https://console.x.ai/team/default/api-keys',
  glm: 'https://bigmodel.cn/usercenter/proj-mgmt/apikeys',
  qwen: 'https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key',
  siliconflow: 'https://cloud.siliconflow.cn/account/ak',
  moonshot: 'https://platform.kimi.com/console/api-keys',
});

function activeServiceMark(isActive, requiresKey, hasKey) {
  if (!isActive) return '';
  return requiresKey && !hasKey ? '未填密钥' : '当前生效';
}

function isLoopbackOrPrivateIpv4(host) {
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (!m) return false;
  const octets = m.slice(1).map(Number);
  if (octets.some((n) => n > 255)) return false;
  const [a, b] = octets;
  return a === 0 || a === 10 || a === 127 || (a === 169 && b === 254)
    || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || (a === 100 && b >= 64 && b <= 127);
}

function isLoopbackOrPrivateBaseUrl(rawUrl) {
  if (!rawUrl) return false;
  let parsed;
  try { parsed = new URL(rawUrl); } catch (_) { return false; }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
  const hostname = parsed.hostname.replace(/^\[|\]$/g, '').toLowerCase().replace(/\.+$/, '');
  if (!hostname) return false;
  if (hostname === 'localhost' || hostname.endsWith('.localhost') || hostname.endsWith('.local')) return true;
  if (isLoopbackOrPrivateIpv4(hostname) || hostname === '::1' || hostname === '::') return true;
  if (/^fe[89ab][0-9a-f]:/.test(hostname) || /^(?:fc|fd)[0-9a-f]{0,2}:/.test(hostname)) return true;
  if (hostname.startsWith('::ffff:')) {
    const hex = /^([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(hostname.slice(7));
    if (hex) {
      const hi = parseInt(hex[1], 16), lo = parseInt(hex[2], 16);
      return isLoopbackOrPrivateIpv4(`${(hi >> 8) & 0xff}.${hi & 0xff}.${(lo >> 8) & 0xff}.${lo & 0xff}`);
    }
  }
  return false;
}

/** A test only speaks for the saved model when it used the same service, address, model name and stored key. */
function providerCheckKey(provider) {
  return provider ? [provider.id, provider.api_base_url || '', provider.chat_model || ''].join('\n') : '';
}

export class ProviderSettingsController {
  constructor(dom = {}, coordinator = {}) {
    this.dom = dom || {};
    this.coordinator = coordinator || {};
    this.cachedProviders = [];
    this.cachedPresets = [];
    this.cachedBuiltinPresets = [];
    this.currentActiveProvider = null;
    this.loadedProviderId = '';
    this.providersLoaded = false;
    this.providerReadError = false;
    this.providerDirty = false;
    this.providerRevision = 0;
    this.providerLoad = 0;
    this.providerLoadingLoad = 0;
    this.providerSaving = false;
    this.dirtyProviderFields = new Set();
    this.providerTestRevision = 0;
    this.providerTestController = null;
    // Outcome of the last connectivity test of the saved active model: { key, state, revision }.
    this.activeCheck = null;
    this.providerTestInitialHtml = dom.gProviderTest?.innerHTML || '<svg class="icon" style="width:14px;height:14px;vertical-align:-2px;"><use href="#i-activity"></use></svg><span>测试连通性</span>';
    this.disposed = false;
    this.advancedFor = null;
    this.cleanups = [];

    this._bindEvents();
  }

  _bind(element, type, handler) {
    if (!element || typeof element.addEventListener !== 'function') return;
    const bound = (...args) => {
      if (this.disposed) return;
      return handler(...args);
    };
    element.addEventListener(type, bound);
    this.cleanups.push(() => {
      if (typeof element.removeEventListener === 'function') {
        element.removeEventListener(type, bound);
      }
    });
  }

  _bindEvents() {
    if (this.dom.gProvider) this._bind(this.dom.gProvider, 'change', () => this.onProviderChange());
    if (this.dom.gBtnToggleKeyVisibility) this._bind(this.dom.gBtnToggleKeyVisibility, 'click', () => this.toggleKeyVisibility());
    if (this.dom.gBtnClearKey) this._bind(this.dom.gBtnClearKey, 'click', () => this.clearStoredKey());
    if (this.dom.gChatModelSelect) this._bind(this.dom.gChatModelSelect, 'change', () => this.onChatModelSelectChange());
    if (this.dom.gProviderTest) this._bind(this.dom.gProviderTest, 'click', () => this.handleProviderTest());
    if (this.dom.gProviderActivate) this._bind(this.dom.gProviderActivate, 'click', () => this.handleActivateProvider());
    if (this.dom.gAllowPrivateEndpoints) {
      this._bind(this.dom.gAllowPrivateEndpoints, 'change', () => {
        if (this.dom.gAllowPrivateEndpoints.checked) this.resetTestResultBox();
      });
    }
    for (const field of PROVIDER_FIELDS) {
      for (const event of ['input', 'change']) {
        if (this.dom[field]) {
          this._bind(this.dom[field], event, () => this.markProviderDirty(field));
        }
      }
    }
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    this.invalidateActiveProviderTest();
    this.providerLoad += 1;
    this.providerLoadingLoad = 0;
    this.providerRevision += 1;
    if (this.dom.gBtnResetBaseUrl) {
      this.dom.gBtnResetBaseUrl.onclick = null;
    }
    for (const cleanup of this.cleanups) {
      try { cleanup(); } catch (_) {}
    }
    this.cleanups = [];
    this.dom = {};
  }

  getCurrentActiveProvider() {
    return this.currentActiveProvider;
  }

  haveProvidersLoaded() {
    return this.providersLoaded;
  }

  hasProviderReadError() {
    return this.providerReadError;
  }

  /** 'checking' | 'ok' | 'failed' for the saved active model's last connectivity test, or null if untested. */
  getActiveProviderCheck() {
    const check = this.activeCheck;
    return check && check.key === providerCheckKey(this.currentActiveProvider) ? check.state : null;
  }

  _setActiveCheck(check) {
    this.activeCheck = check;
    this.coordinator.updateBadge?.();
  }

  /** A reply from the saved model proves it is reachable, so an earlier failed test no longer holds. */
  noteActiveProviderReplied() {
    const check = this.activeCheck;
    if (check?.state === 'failed' && check.key === providerCheckKey(this.currentActiveProvider)) {
      this._setActiveCheck({ ...check, state: 'ok' });
    }
  }

  _settleActiveCheck(revision, state) {
    if (this.activeCheck?.revision === revision) this._setActiveCheck({ ...this.activeCheck, state });
  }

  ensureProvidersLoaded() {
    if (this.disposed || (this.providersLoaded && !this.providerReadError) || this.providerLoadingLoad !== 0) {
      return Promise.resolve();
    }
    return this.loadProviders({ silent: this.providerReadError });
  }

  isProviderSaving() {
    return this.providerSaving;
  }

  invalidateActiveProviderTest() {
    if (this.activeCheck?.state === 'checking') this._setActiveCheck(null);
    this.providerTestRevision += 1;
    if (this.providerTestController) {
      this.providerTestController.abort();
      this.providerTestController = null;
    }
    if (this.dom.gProviderTest) {
      this.dom.gProviderTest.disabled = false;
      if (this.providerTestInitialHtml) this.dom.gProviderTest.innerHTML = this.providerTestInitialHtml;
    }
  }

  resetTestResultBox() {
    if (this.dom.gProviderTestResult) {
      this.dom.gProviderTestResult.className = 'test-result-box hidden';
      if (this.dom.gTestResultBody) this.dom.gTestResultBody.textContent = '';
    }
  }

  /** The address, model name and reasoning fields sit in a folded section: open it when one of them needs attention. */
  _revealAdvanced() {
    if (this.dom.gProviderAdvanced) this.dom.gProviderAdvanced.open = true;
  }

  _promptEnablePrivateEndpoints() {
    this._revealAdvanced();
    if (this.dom.gProviderTestResult) this.dom.gProviderTestResult.className = 'test-result-box test-result-error';
    if (this.dom.gTestResultTitle) this.dom.gTestResultTitle.textContent = '尚未开启本机 / 局域网连接权限';
    if (this.dom.gTestResultLatency) this.dom.gTestResultLatency.textContent = '未发送';
    if (this.dom.gTestResultBody) {
      this.dom.gTestResultBody.textContent =
        '当前填写的是本机或局域网地址。请先勾选本页「允许连接本机或局域网的模型服务」开关，再测试连通性或保存。';
    }
    if (this.dom.gPrivateEndpointsStatus) {
      this.dom.gPrivateEndpointsStatus.textContent = '请先勾选「允许连接本机或局域网的模型服务」';
    }
    this.dom.gAllowPrivateEndpoints.scrollIntoView({ block: 'nearest' });
    this.dom.gAllowPrivateEndpoints.focus();
  }

  isProviderTestCurrent(revision, snapshot) {
    if (this.disposed) return false;
    if (revision !== this.providerTestRevision) return false;
    if (this.coordinator.settingsVisible && !this.coordinator.settingsVisible()) return false;
    if (!this.dom.gProvider || this.dom.gProvider.value !== snapshot.rawPid) return false;
    if (pastedFieldValue(this.dom.gBaseUrl) !== snapshot.baseUrl) return false;
    if (pastedFieldValue(this.dom.gChatModel) !== snapshot.chatModel) return false;
    if ((this.dom.gApiKey?.value.trim() || '') !== snapshot.apiKey) return false;
    if ((this.dom.gReasoningEffort?.value || '') !== snapshot.reasoningEffort) return false;
    return true;
  }

  markProviderDirty(field) {
    if (this.disposed) return;
    this.providerDirty = true;
    this.providerRevision += 1;
    this.dirtyProviderFields.add(field);
    if (field === 'gChatModelSelect') this.dirtyProviderFields.add('gChatModel');
    if (PROVIDER_FIELDS.includes(field)) {
      this.invalidateActiveProviderTest();
      this.resetTestResultBox();
    }
  }

  onProviderChange() {
    if (this.disposed) return;
    this.invalidateActiveProviderTest();
    this.providerRevision += 1;
    this.dirtyProviderFields.clear();
    const pid = this.dom.gProvider?.value;
    const realId = (pid === '__custom__' || pid === 'custom') ? 'custom' : (pid || '');
    const baselineId = this.currentActiveProvider?.id || this.loadedProviderId || '';
    this.providerDirty = Boolean(realId && baselineId && realId !== baselineId);
    this.renderProviderForm();
  }

  renderLoadedProvider(keepDraft) {
    if (this.disposed) return;
    this.renderProviderForm(keepDraft);
    if (!keepDraft) {
      const rawPid = this.dom.gProvider?.value;
      const normPid = (rawPid === '__custom__' || rawPid === 'custom') ? 'custom' : (rawPid || '');
      this.loadedProviderId = normPid || this.currentActiveProvider?.id || '';
      this.providerDirty = false;
      this.dirtyProviderFields.clear();
    }
  }

  /** Closing the settings center drops unsaved model edits; the next loadProviders() renders the saved ones. */
  discardDraft() {
    this.providerDirty = false;
    this.dirtyProviderFields.clear();
  }

  presetCapabilities(providerId) {
    return resolvePresetCapabilities({
      legacyPreset: this.cachedPresets.find((p) => p.id === providerId) || null,
      builtinPreset: this.cachedBuiltinPresets.find((p) => p.id === providerId) || null,
      fallbackPreset: BUILTIN_PRESETS.find((p) => p.id === providerId) || null,
      providerId,
    });
  }

  renderProviderForm(keepDraft = false) {
    if (this.disposed || !this.dom.gProvider) return;
    const fill = (field, apply) => {
      if (this.dom[field] && !(keepDraft && this.dirtyProviderFields.has(field))) apply(this.dom[field]);
    };
    const pid = this.dom.gProvider.value;
    const isCustom = pid === 'custom' || pid === '__custom__';
    const realId = isCustom ? 'custom' : pid;

    const stored = this.cachedProviders.find((p) => p.id === realId);
    const capabilities = this.presetCapabilities(realId);

    // 1. 自定义提供商名称字段显隐
    if (this.dom.gCustomNameField) {
      this.dom.gCustomNameField.classList.toggle('hidden', !isCustom);
      fill('gCustomName', el => { el.value = isCustom ? stored?.name || '自定义模型' : ''; });
    }

    // 2. 当前生效状态徽标与描述文本
    const isActive = Boolean(stored?.is_active);
    if (this.dom.gProviderActive) {
      this.dom.gProviderActive.textContent = isActive ? `当前：${stored ? stored.name : realId} · ${stored?.chat_model || ''}` : '';
    }
    if (this.dom.gProviderDesc) {
      this.dom.gProviderDesc.textContent =
        capabilities.description ||
        stored?.description ||
        (isCustom ? '本地或私有部署的 OpenAI 兼容推理服务 (Ollama / vLLM / LMStudio)' : '外部 AI 大模型服务提供商');
    }

    // 3. API Key 状态与脱敏占位符处理
    const keepKey = keepDraft && this.dirtyProviderFields.has('gApiKey');
    fill('gApiKey', el => { el.value = ''; el.type = 'password'; });
    if (this.dom.gBtnToggleKeyText && !keepKey) {
      this.dom.gBtnToggleKeyText.textContent = '显示';
    }
    if (this.dom.gIconKeyEye && !keepKey) {
      const use = this.dom.gIconKeyEye.querySelector('use');
      if (use) use.setAttribute('href', '#i-eye');
    }

    const maskedKey = (stored?.api_key || '').trim();
    const hasKey = Boolean(maskedKey && maskedKey.length > 0);
    const hasUnreadableKey = Boolean(stored?.api_key_unreadable) && !hasKey;
    const serviceMark = activeServiceMark(isActive, capabilities.requires_api_key, hasKey);
    if (this.dom.gBtnClearKey) this.dom.gBtnClearKey.classList.toggle('hidden', !hasKey && !hasUnreadableKey);
    if (this.dom.gProviderActiveBadge) {
      const unusable = serviceMark === '未填密钥';
      const tone = unusable ? 'badge-pill-yellow' : isActive ? 'badge-pill-green' : 'badge-pill-gray';
      this.dom.gProviderActiveBadge.className = `badge-status-pill ${tone}`;
      this.dom.gProviderActiveBadge.textContent = serviceMark || '未启用';
    }

    if (hasKey) {
      if (this.dom.gApiKey) this.dom.gApiKey.placeholder = `已配置：${maskedKey}（留空保持原密钥，输入新密钥可覆盖）`;
      if (this.dom.gProviderKeyTag) this.dom.gProviderKeyTag.className = 'provider-status-tag tag-configured';
      if (this.dom.gKeyStatusText) this.dom.gKeyStatusText.textContent = `已配置密钥 (${maskedKey})`;
      if (this.dom.gApiKeyTip) this.dom.gApiKeyTip.textContent = '密钥已保存。如需修改，请在此输入新密钥后保存；点「清除」可删除已保存的密钥。';
    } else if (!capabilities.requires_api_key && !stored?.api_key_unreadable) {
      if (this.dom.gApiKey) this.dom.gApiKey.placeholder = 'sk-…（本地 Ollama / vLLM 等无鉴权服务可留空）';
      if (this.dom.gProviderKeyTag) this.dom.gProviderKeyTag.className = 'provider-status-tag tag-optional';
      if (this.dom.gKeyStatusText) this.dom.gKeyStatusText.textContent = '可选 (本地服务可免密)';
      if (this.dom.gApiKeyTip) this.dom.gApiKeyTip.textContent = '本地服务（如 Ollama）无需填写，公网中转或鉴权服务请输入对应凭据。';
    } else {
      const unreadable = Boolean(stored?.api_key_unreadable);
      if (this.dom.gApiKey) this.dom.gApiKey.placeholder = `请输入 ${capabilities.name || pid} 的有效 API Key${capabilities.requires_api_key ? ' (必填)' : ''}`;
      if (this.dom.gProviderKeyTag) this.dom.gProviderKeyTag.className = 'provider-status-tag tag-unconfigured';
      if (this.dom.gKeyStatusText) this.dom.gKeyStatusText.textContent = unreadable ? '密钥无法读取 · 需重新填写' : '未配置 API Key · 无法调用';
      if (this.dom.gApiKeyTip) {
        const keyUrl = API_KEY_PAGES[realId];
        this.dom.gApiKeyTip.textContent = unreadable
          ? `之前保存的 API 密钥在这台电脑上读不出来：密钥按 Windows 账户加密保存，换电脑、重装系统或换账户后需要重新填写。请重新填写并保存。${capabilities.requires_api_key ? '' : '若改用本机免密服务（如 Ollama），可点「清除」删掉无法读取的旧密钥。'}`
          : '还没有填写密钥。';
        if (keyUrl) {
          const link = document.createElement('a');
          link.href = keyUrl;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.textContent = `去 ${capabilities.name} 官网申请 API 密钥`;
          this.dom.gApiKeyTip.appendChild(link);
        }
      }
    }

    // 4. Base URL 填充与一键恢复默认
    const defaultUrl = capabilities.default_base_url || (isCustom ? 'http://127.0.0.1:11434/v1' : 'https://api.openai.com/v1');
    const currentUrl = stored?.api_base_url || defaultUrl;
    // A listed service only needs its key; the rest stays folded unless it was changed or is a custom endpoint.
    if (this.dom.gProviderAdvanced && this.advancedFor !== realId) {
      this.advancedFor = realId;
      this.dom.gProviderAdvanced.open = isCustom || currentUrl !== defaultUrl;
    }
    fill('gBaseUrl', el => { el.value = currentUrl; el.placeholder = defaultUrl; });
    if (this.dom.gBtnResetBaseUrl) {
      this.dom.gBtnResetBaseUrl.textContent = '重置为默认';
      this.dom.gBtnResetBaseUrl.title = `恢复官方默认端点: ${defaultUrl}`;
      this.dom.gBtnResetBaseUrl.onclick = () => {
        if (this.disposed) return;
        if (this.dom.gBaseUrl) {
          this.dom.gBaseUrl.value = defaultUrl;
          this.markProviderDirty('gBaseUrl');
        }
        showToast(`已恢复官方默认接口地址：${defaultUrl}`, 'info');
      };
    }

    // 5. 对话模型选择
    const presetModels = capabilities.preset_models || (stored?.chat_model ? [stored.chat_model] : []);
    const keepModelSelect = keepDraft && this.dirtyProviderFields.has('gChatModelSelect');
    if (this.dom.gChatModelSelect && !keepModelSelect) this._fillModelSelect(presetModels, '-- 选择预设推荐模型 --');

    const currentModel = keepDraft && this.dirtyProviderFields.has('gChatModel') ? this.dom.gChatModel.value
      : stored?.chat_model || capabilities.default_chat_model || presetModels[0] || '';
    fill('gChatModel', el => { el.value = currentModel; });
    if (this.dom.gChatModelSelect && !keepModelSelect) this._showModelInSelect(presetModels, currentModel);

    // 6. 思考强度设置
    fill('gReasoningEffort', el => { el.value = stored ? (stored.reasoning_effort || '') : (capabilities.default_reasoning_effort || ''); });

    // 7. 诊断输出框重置
    this.resetTestResultBox();
  }

  async clearStoredKey() {
    if (this.disposed || this.providerSaving || !this.dom.gProvider) return;
    if (this.coordinator.isConfigSaving?.()) return;
    const pid = this.dom.gProvider.value;
    const realId = (pid === 'custom' || pid === '__custom__') ? 'custom' : pid;
    const stored = this.cachedProviders.find((p) => p.id === realId);
    if (!realId || (!(stored?.api_key || '').trim() && !stored?.api_key_unreadable)) return;
    const capabilities = this.presetCapabilities(realId);
    const name = stored.name || capabilities.name || realId;
    const confirmFn = globalThis.confirm;
    const warning = !capabilities.requires_api_key
      ? '本地免密服务不受影响；若所连接口需要鉴权，清除后需重新填写密钥。'
      : stored.is_active
        ? '这是当前生效的模型服务，清除后角色将无法回复，直到重新填写密钥。'
        : '清除后需要重新填写才能使用它。';
    if (typeof confirmFn === 'function' && !confirmFn(`确定清除已保存的 ${name} API 密钥？${warning}`)) return;
    this.invalidateActiveProviderTest();
    this.resetTestResultBox();
    const button = this.dom.gBtnClearKey;
    this.providerSaving = true;
    this.coordinator.updateSaveButtons?.();
    if (button) button.disabled = true;
    try {
      await clearProviderKey(realId);
      if (this.disposed) return;
      stored.api_key = '';
      stored.api_key_unreadable = false;
      if (this.currentActiveProvider?.id === realId) {
        this.currentActiveProvider.api_key = '';
        this.currentActiveProvider.api_key_unreadable = false;
      }
      this.coordinator.updateBadge?.();
      this.renderProviderForm(this.providerDirty);
      showToast(`已清除 ${name} 的 API 密钥。`, 'success');
      await this.loadProviders({ silent: true });
    } catch (e) {
      if (this.disposed) return;
      showToast(`密钥没有清除：${e.message || e}`, 'error');
    } finally {
      this.providerSaving = false;
      if (!this.disposed) this.coordinator.updateSaveButtons?.();
      if (button) button.disabled = false;
    }
  }

  toggleKeyVisibility() {
    if (this.disposed || !this.dom.gApiKey) return;
    const isPass = this.dom.gApiKey.type === 'password';
    this.dom.gApiKey.type = isPass ? 'text' : 'password';
    if (this.dom.gBtnToggleKeyText) {
      this.dom.gBtnToggleKeyText.textContent = isPass ? '隐藏' : '显示';
    }
    if (this.dom.gIconKeyEye) {
      const use = this.dom.gIconKeyEye.querySelector('use');
      if (use) use.setAttribute('href', isPass ? '#i-eye-off' : '#i-eye');
    }
  }

  _fillModelSelect(models, placeholder) {
    const select = this.dom.gChatModelSelect;
    select.innerHTML = '';
    for (const [value, text] of [['', placeholder], ...models.map((m) => [m, m]), ['__custom_model__', '✏️ 手动输入任意模型 ID...']]) {
      const opt = document.createElement('option');
      opt.value = value;
      opt.textContent = text;
      select.appendChild(opt);
    }
  }

  _showModelInSelect(models, name) {
    this.dom.gChatModelSelect.value = models.includes(name) ? name : name ? '__custom_model__' : '';
  }

  /** The user's own server says which models it has, so the list offers those instead of our suggestions. */
  _offerServedModels(pid, models, chatModel) {
    const served = pid === 'custom' && this.dom.gChatModelSelect ? chatModelsIn(models) : [];
    if (!served.length) return false;
    this._fillModelSelect(served, '-- 选择这个服务里已有的模型 --');
    this.dom.gChatModelSelect.value = served.find((m) => m === chatModel || m === `${chatModel}:latest`) || '';
    return true;
  }

  onChatModelSelectChange() {
    if (this.disposed || !this.dom.gChatModelSelect || !this.dom.gChatModel) return;
    const val = this.dom.gChatModelSelect.value;
    if (val && val !== '__custom_model__') {
      this.dom.gChatModel.value = val;
    } else if (val === '__custom_model__') {
      this.dom.gChatModel.focus();
      this.dom.gChatModel.select();
    }
  }

  async loadProviders({ formRevision = this.providerRevision, silent = false } = {}) {
    if (this.disposed) return;
    const load = ++this.providerLoad;
    this.providerLoadingLoad = load;
    const hadOptions = Boolean(this.dom.gProvider?.children?.length);
    if (this.dom.gProvider && !hadOptions) this.dom.gProvider.innerHTML = '<option value="">加载模型服务列表…</option>';
    try {
      const data = await fetchProviders();
      if (load !== this.providerLoad || this.disposed) return;
      this.cachedProviders = data && data.providers ? data.providers : [];
      this.cachedPresets = data && data.presets && data.presets.length ? data.presets : BUILTIN_PRESETS;
      this.cachedBuiltinPresets = data && Array.isArray(data.builtin_presets) ? data.builtin_presets : [];

      const active = this.cachedProviders.find((p) => p.is_active);
      this.currentActiveProvider = active || null;
      this.providersLoaded = true;
      this.providerReadError = false;
      if (this.coordinator.updateBadge) this.coordinator.updateBadge();

      const presetOrder = ['gemini', 'openai', 'anthropic', 'deepseek', 'xai', 'siliconflow', 'glm', 'qwen', 'moonshot', 'custom'];
      const providerMap = new Map();

      presetOrder.forEach((pid) => {
        const preset = this.cachedPresets.find((p) => p.id === pid);
        const stored = this.cachedProviders.find((p) => p.id === pid);
        if (preset || stored) {
          providerMap.set(pid, {
            id: pid,
            name: stored?.name || preset?.name || pid,
            chat_model: stored?.chat_model || preset?.default_chat_model || '',
            is_active: Boolean(stored?.is_active),
          });
        }
      });

      this.cachedPresets.forEach((p) => {
        if (!providerMap.has(p.id) && p.id !== 'custom') {
          const stored = this.cachedProviders.find((sp) => sp.id === p.id);
          providerMap.set(p.id, {
            id: p.id,
            name: stored?.name || p.name || p.id,
            chat_model: stored?.chat_model || p.default_chat_model || '',
            is_active: Boolean(stored?.is_active),
          });
        }
      });

      this.cachedProviders.forEach((p) => {
        if (!providerMap.has(p.id)) {
          providerMap.set(p.id, {
            id: p.id,
            name: p.name,
            chat_model: p.chat_model || '',
            is_active: Boolean(p.is_active),
          });
        }
      });

      const items = Array.from(providerMap.values());
      const sorted = active
        ? [items.find((i) => i.id === active.id) || active, ...items.filter((i) => i.id !== active.id)]
        : items;

      const keepDraft = this.providerDirty || this.providerRevision !== formRevision;
      const selection = keepDraft ? this.dom.gProvider?.value : null;
      if (this.dom.gProvider) {
        this.dom.gProvider.innerHTML = '';
        sorted.forEach((p) => {
          const opt = document.createElement('option');
          opt.value = p.id;
          const row = this.cachedProviders.find((item) => item.id === p.id);
          const rowHasKey = Boolean((row?.api_key || '').trim());
          const rowNeedsKey = this.presetCapabilities(p.id).requires_api_key;
          const rowMark = activeServiceMark(p.is_active, rowNeedsKey, rowHasKey);
          opt.textContent = `${p.name} · ${p.chat_model || '未设定'}${rowMark ? `（${rowMark}）` : ''}`;
          if (p.is_active) opt.selected = true;
          this.dom.gProvider.appendChild(opt);
        });
        const customOpt = document.createElement('option');
        customOpt.value = '__custom__';
        customOpt.textContent = '＋ 自定义模型 / 接口…';
        if (!active && !sorted.length) customOpt.selected = true;
        this.dom.gProvider.appendChild(customOpt);
        if (selection && [...this.dom.gProvider.children].some(option => option.value === selection)) {
          this.dom.gProvider.value = selection;
        }
      }

      this.renderLoadedProvider(keepDraft);
    } catch (e) {
      if (load !== this.providerLoad || this.disposed) return;
      console.error('Failed to load providers:', e);
      this.providersLoaded = true;
      this.providerReadError = true;
      if (this.coordinator.updateBadge) this.coordinator.updateBadge();
      if (hadOptions) {
        if (!silent) showToast(`列表暂时无法刷新，当前输入已保留：${e.message}`, 'error');
        return;
      }
      this.cachedBuiltinPresets = [];
      if (this.dom.gProvider) {
        this.dom.gProvider.innerHTML = '';
        BUILTIN_PRESETS.forEach((p) => {
          const opt = document.createElement('option');
          opt.value = p.id;
          opt.textContent = `${p.name} · ${p.default_chat_model}`;
          this.dom.gProvider.appendChild(opt);
        });
        const customOpt = document.createElement('option');
        customOpt.value = '__custom__';
        customOpt.textContent = '＋ 自定义模型 / 接口…';
        this.dom.gProvider.appendChild(customOpt);
      }
      if (!silent) showToast('模型服务列表加载失败：请检查网络后重试。', 'error');
      this.renderLoadedProvider(this.providerDirty || this.providerRevision !== formRevision);
    } finally {
      if (this.providerLoadingLoad === load) {
        this.providerLoadingLoad = 0;
      }
    }
  }

  /**
   * @param {{ afterSave?: boolean }} [options] afterSave: a model name the service does not list stays usable,
   *   because many relays return an incomplete list or none.
   * @returns {Promise<boolean>} whether the service answered and nothing contradicts the settings.
   */
  async handleProviderTest({ afterSave = false } = {}) {
    if (this.disposed || !this.dom.gProviderTest || !this.dom.gProvider) return false;
    if (this.coordinator.isConnectionPreferencePending && this.coordinator.isConnectionPreferencePending()) return false;

    this.invalidateActiveProviderTest();
    const rawPid = this.dom.gProvider.value;
    const pid = rawPid === '__custom__' ? 'custom' : rawPid;
    const baseUrl = pastedFieldValue(this.dom.gBaseUrl);
    if (this.dom.gBaseUrl && !baseUrl) {
      const guidance = pid === 'custom'
        ? '请先填写「接口地址」（例如 http://127.0.0.1:11434/v1 或服务商提供的 API 地址），再测试连通性。'
        : '请先填写「接口地址」，或点击右侧「重置为默认」恢复官方地址，再测试连通性。';
      if (this.dom.gProviderTestResult) this.dom.gProviderTestResult.className = 'test-result-box test-result-error';
      if (this.dom.gTestResultTitle) this.dom.gTestResultTitle.textContent = '请先填写接口地址';
      if (this.dom.gTestResultLatency) this.dom.gTestResultLatency.textContent = '未发送';
      if (this.dom.gTestResultBody) this.dom.gTestResultBody.textContent = guidance;
      this._revealAdvanced();
      this.dom.gBaseUrl.scrollIntoView?.({ block: 'nearest' });
      this.dom.gBaseUrl.focus?.();
      showToast(guidance, 'warning');
      return false;
    }
    if (
      pid === 'custom' &&
      this.dom.gAllowPrivateEndpoints &&
      !this.dom.gAllowPrivateEndpoints.checked &&
      isLoopbackOrPrivateBaseUrl(baseUrl)
    ) {
      this._promptEnablePrivateEndpoints();
      showToast('请先勾选「允许连接本机或局域网的模型服务」后再测试连接', 'warning');
      return false;
    }

    const revision = ++this.providerTestRevision;
    const controller = new AbortController();
    this.providerTestController = controller;

    const chatModel = pastedFieldValue(this.dom.gChatModel);
    const apiKey = this.dom.gApiKey ? this.dom.gApiKey.value.trim() : '';
    const reasoningEffort = this.dom.gReasoningEffort ? this.dom.gReasoningEffort.value : '';

    const snapshot = {
      rawPid,
      pid,
      baseUrl,
      chatModel,
      apiKey,
      reasoningEffort,
    };

    this.dom.gProviderTest.disabled = true;
    if (!this.providerTestInitialHtml && this.dom.gProviderTest.innerHTML && !this.dom.gProviderTest.innerHTML.includes('测试中')) {
      this.providerTestInitialHtml = this.dom.gProviderTest.innerHTML;
    }
    this.dom.gProviderTest.innerHTML =
      '<svg class="icon" style="width:14px;height:14px;vertical-align:-2px;"><use href="#i-activity"></use></svg><span>测试中…</span>';

    const payload = {
      id: pid,
      api_base_url: baseUrl,
      chat_model: chatModel,
      reasoning_effort: reasoningEffort || null,
    };
    if (apiKey && !apiKey.includes('****')) {
      payload.api_key = apiKey;
    }
    const active = this.currentActiveProvider;
    if (!payload.api_key && active && active.id === pid && (active.api_base_url || '') === baseUrl
      && (active.chat_model || '') === chatModel) {
      this._setActiveCheck({ key: providerCheckKey(active), state: 'checking', revision });
    }

    try {
      const data = await testProviderConnection(payload, { signal: controller.signal });
      if (!controller.signal.aborted) {
        const named = data.success && describeProviderModelCheck(chatModel, data.models).ok;
        this._settleActiveCheck(revision, named ? 'ok' : data.success && afterSave ? null : 'failed');
      }

      if (!this.isProviderTestCurrent(revision, snapshot)) return false;

      if (this.dom.gProviderTestResult) this.dom.gProviderTestResult.classList.remove('hidden');

      if (data.success) {
        const lat = Math.round(data.latency_ms || 0);
        const checked = describeProviderModelCheck(chatModel, data.models);
        const unlisted = afterSave && !data.models?.length;
        const offered = this._offerServedModels(pid, data.models, chatModel);
        if (!checked.ok) this._revealAdvanced();
        showToast(
          checked.ok ? `连通性测试成功（耗时 ${lat} ms）`
            : unlisted ? `已连上模型服务，但它没有提供模型列表，发一句话就能确认「${chatModel}」能不能用。`
              : `${afterSave ? '设置已保存，但还不能聊天' : '连通性测试未通过'}: ${checked.title}`,
          checked.ok ? 'success' : unlisted ? 'info' : 'error',
        );
        if (this.dom.gProviderTestResult) {
          this.dom.gProviderTestResult.className = checked.ok
            ? 'test-result-box test-result-success'
            : 'test-result-box test-result-error';
        }
        if (this.dom.gTestResultTitle) this.dom.gTestResultTitle.textContent = checked.title;
        if (this.dom.gTestResultLatency) {
          this.dom.gTestResultLatency.textContent = checked.ok ? `耗时 ${lat}ms` : '失败';
        }
        if (this.dom.gTestResultBody) {
          this.dom.gTestResultBody.textContent = offered && !checked.ok
            ? checked.body.replace(/。?$/, '。请在「模型名称」的下拉框里选一个已有的模型，再点「保存并启用此模型」。') : checked.body;
        }
        return checked.ok || unlisted;
      } else {
        if ([400, 404, 405].includes(data.status_code)
          || /BASE_URL|PRIVATE_ENDPOINT|MODEL|NOT_FOUND/.test(data.diagnostic_code || '')) this._revealAdvanced();
        const diag = formatProviderDiagnostic(data);
        showToast(`${afterSave ? '设置已保存，但还不能聊天' : '连通性测试未通过'}: ${diag.title}`, 'error');
        if (this.dom.gProviderTestResult) {
          this.dom.gProviderTestResult.className = 'test-result-box test-result-error';
        }
        if (this.dom.gTestResultTitle) this.dom.gTestResultTitle.textContent = diag.title;
        if (this.dom.gTestResultLatency) this.dom.gTestResultLatency.textContent = '失败';
        if (this.dom.gTestResultBody) this.dom.gTestResultBody.textContent = diag.guidance;
      }
    } catch (e) {
      if (e.name === 'AbortError' || controller.signal.aborted) {
        return false;
      }
      this._settleActiveCheck(revision, 'failed');
      if (!this.isProviderTestCurrent(revision, snapshot)) return false;
      showToast(`测试请求异常: ${e.message || e}`, 'error');
      if (this.dom.gProviderTestResult) {
        this.dom.gProviderTestResult.className = 'test-result-box test-result-error';
        this.dom.gProviderTestResult.classList.remove('hidden');
        if (this.dom.gTestResultTitle) this.dom.gTestResultTitle.textContent = '网络请求异常';
        if (this.dom.gTestResultLatency) this.dom.gTestResultLatency.textContent = '异常';
        if (this.dom.gTestResultBody) this.dom.gTestResultBody.textContent = `请求发送失败: ${e.message || e}`;
      }
    } finally {
      if (revision === this.providerTestRevision && !this.disposed) {
        if (this.dom.gProviderTestResult?.classList?.contains('hidden') === false) this.dom.gProviderTestResult.scrollIntoView?.({ block: 'nearest' });
        if (this.providerTestController === controller) this.providerTestController = null;
        if (this.dom.gProviderTest) {
          this.dom.gProviderTest.disabled = false;
          if (this.providerTestInitialHtml) this.dom.gProviderTest.innerHTML = this.providerTestInitialHtml;
        }
      }
    }
    return false;
  }

  /** Saves, then tests what was saved, so a wrong key shows here instead of in the first chat message. */
  async handleActivateProvider() {
    const saved = await this.saveAndActivateProvider({ testNext: true });
    if (!saved || this.disposed || this.providerDirty) return saved;
    if (await this.handleProviderTest({ afterSave: true })) this.coordinator.onModelReady?.();
    return saved;
  }

  /** @param {{ testNext?: boolean }} [options] testNext: a connection test follows, so the toast claims no more than "saved" */
  async saveAndActivateProvider({ testNext = false } = {}) {
    if (this.disposed || !this.dom.gProviderActivate || !this.dom.gProvider) return false;
    const configSaving = this.coordinator.isConfigSaving ? this.coordinator.isConfigSaving() : false;
    if (this.providerSaving || configSaving) return false;
    if (this.coordinator.isConnectionPreferencePending && this.coordinator.isConnectionPreferencePending()) return false;
    const savedRevision = this.providerRevision;
    this.providerSaving = true;
    this.coordinator.updateSaveButtons?.();
    const origHtml = this.dom.gProviderActivate.innerHTML;
    this.dom.gProviderActivate.innerHTML =
      '<svg class="icon" style="width:14px;height:14px;vertical-align:-2px;"><use href="#i-check"></use></svg><span>保存并启用中…</span>';

    try {
      const selected = this.dom.gProvider.value;
      const isCustom = selected === '__custom__' || selected === 'custom';
      const pid = isCustom ? 'custom' : selected;

      const baseUrl = pastedFieldValue(this.dom.gBaseUrl);
      const chatModel = pastedFieldValue(this.dom.gChatModel);
      const apiKey = this.dom.gApiKey ? this.dom.gApiKey.value.trim() : '';
      const reasoningEffort = this.dom.gReasoningEffort ? this.dom.gReasoningEffort.value : null;
      const customName = this.dom.gCustomName ? this.dom.gCustomName.value.trim() : '';

      if (!baseUrl || !chatModel) this._revealAdvanced();
      if (!baseUrl) {
        throw new Error('请填写接口地址');
      }
      if (!chatModel) {
        throw new Error('请填写或选择模型名称');
      }
      if (
        isCustom &&
        this.dom.gAllowPrivateEndpoints &&
        !this.dom.gAllowPrivateEndpoints.checked &&
        isLoopbackOrPrivateBaseUrl(baseUrl)
      ) {
        this._promptEnablePrivateEndpoints();
        showToast('请先勾选「允许连接本机或局域网的模型服务」后再保存启用', 'warning');
        return false;
      }

      const stored = this.cachedProviders.find((p) => p.id === pid);
      const capabilities = this.presetCapabilities(pid);

      const hasExistingKey = Boolean(stored?.api_key && stored.api_key.length > 0);
      if (capabilities.requires_api_key && !hasExistingKey && !apiKey) {
        if (this.dom.gApiKey) this.dom.gApiKey.focus();
        throw new Error(`请先输入 ${capabilities.name || pid} 的 API Key 再启用`);
      }

      const payload = {
        id: pid,
        name: isCustom ? customName || '自定义模型' : capabilities.name || stored?.name || pid,
        api_base_url: baseUrl,
        chat_model: chatModel,
        reasoning_effort: reasoningEffort || null,
        is_active: true,
      };
      if (apiKey && !apiKey.includes('****')) {
        payload.api_key = apiKey;
      }

      const saved = await saveConfirmedProvider(payload);
      if (this.disposed) return true;

      // is_active is committed with the fields by POST /providers. A second
      // activation can fail after success, or overwrite a later tab's selection.
      let active;
      if (saved?.provider?.id === pid && saved.provider.is_active === true) {
        active = saved.provider;
      } else {
        if (this.disposed) return true;
        const activated = await activateConfirmedProvider(payload);
        if (this.disposed) return true;
        active = activated.active_provider;
      }

      if (this.disposed) return true;

      this.currentActiveProvider = active || { name: payload.name, chat_model: chatModel };
      this.activeCheck = null;
      this.loadedProviderId = active?.id || pid;
      if (this.coordinator.updateBadge) this.coordinator.updateBadge();

      if (savedRevision === this.providerRevision && !this.disposed) {
        this.providerDirty = false;
        this.dirtyProviderFields.clear();
      }
      await this.loadProviders({ formRevision: savedRevision });
      if (this.disposed) return true;

      if (testNext && !this.providerDirty) showToast(`已保存 ${payload.name} · ${chatModel}，正在测试能不能连上…`, 'info');
      else showToast(`已成功保存并启用：${payload.name} · ${chatModel}${this.providerDirty ? '；当前修改尚未保存。' : ''}`, 'success');
      return true;
    } catch (e) {
      if (this.disposed) return false;
      console.error('Failed to activate provider:', e);
      const message = e.code === 'PROVIDER_UNCONFIRMED' ? e.message : `模型设置未保存或启用失败：${e.message || e}`;
      showToast(message, 'error');
      return false;
    } finally {
      this.providerSaving = false;
      if (!this.disposed) {
        this.coordinator.updateSaveButtons?.();
        if (this.dom.gProviderActivate) {
          this.dom.gProviderActivate.innerHTML = origHtml;
        }
      }
    }
  }
}

export function createProviderSettingsController(dom, coordinator) {
  return new ProviderSettingsController(dom, coordinator);
}
