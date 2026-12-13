// @ts-check
/**
 * @param {object} deps
 * @param {() => any} deps.getCurrentActiveProvider
 * @param {() => any} deps.getActive
 * @param {() => any[]} deps.getVoiceProfiles
 * @param {() => boolean} deps.haveProvidersLoaded
 * @param {() => boolean} [deps.hasProviderReadError]
 * @param {() => ('checking' | 'ok' | 'failed' | null)} [deps.getActiveProviderCheck] last connectivity test of the saved model
 */
export function getModelStatus({ getCurrentActiveProvider, getActive, getVoiceProfiles, haveProvidersLoaded,
  hasProviderReadError = () => false, getActiveProviderCheck = () => null }) {
  if (hasProviderReadError()) {
    return { label: '模型配置暂时无法读取', title: '请检查本机服务连接，然后打开「设置中心 → 对话模型」重试',
      state: 'error', readFailed: true };
  }
  const activeProvider = getCurrentActiveProvider();
  const s = getActive();
  const profiles = getVoiceProfiles();
  const boundProfile = s?.settings?.voiceProfileId
    ? profiles.find((p) => p.id === s.settings.voiceProfileId)
    : null;
  // Cloud providers cannot answer without a key; say so before the first message fails.
  const hasKey = Boolean(String(activeProvider?.api_key || '').trim());
  const apiKeyUnreadable = Boolean(activeProvider?.api_key_unreadable) && !hasKey;
  const missingKey = Boolean(activeProvider) && (activeProvider.id !== 'custom' || apiKeyUnreadable) && !hasKey;
  let modelText = haveProvidersLoaded() ? '未配置对话模型' : '正在读取模型配置…';
  if (activeProvider && (activeProvider.name || activeProvider.chat_model)) {
    const pName = activeProvider.name || '活跃模型';
    const mName = activeProvider.chat_model || '';
    modelText = apiKeyUnreadable ? `${pName} · 需重填 API Key` : missingKey ? `${pName} · 未填写 API Key` : mName ? `${pName} · ${mName}` : pName;
  }
  const label = activeProvider
    ? (apiKeyUnreadable ? '需重填 API Key' : missingKey ? '未填写 API Key' : activeProvider.chat_model || activeProvider.name || '活跃模型')
    : modelText;
  const title = !activeProvider
    ? '点击在「设置中心 → 对话模型」中配置模型'
    : apiKeyUnreadable
      ? `「${activeProvider.name || activeProvider.id}」保存的 API 密钥在这台电脑上读不出来，换电脑或账户后需重新填写${boundProfile?.name ? `；当前音色：${boundProfile.name}` : ''}`
      : missingKey
        ? `「${activeProvider.name || activeProvider.id}」尚未填写 API Key${boundProfile?.name ? `；当前音色：${boundProfile.name}` : ''}，发送消息前请点击这里配置`
        : `当前模型：${modelText}${boundProfile?.name ? ` | 当前音色：${boundProfile.name}` : ''}（点击配置模型）`;
  if (!activeProvider || missingKey) {
    return { label, title, state: 'error', ...(apiKeyUnreadable ? { apiKeyUnreadable: true } : {}) };
  }
  const connection = getActiveProviderCheck();
  if (connection === 'failed') {
    return { label: '连接失败', state: 'error', connection,
      title: `「${activeProvider.name || activeProvider.id}」上次连通性测试未通过，请到「设置中心 → 对话模型」检查地址、密钥和模型名称后重新测试` };
  }
  return { label, title, state: 'ok', connection };
}
