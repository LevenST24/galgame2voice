# 后续迭代清单

检查基线：`abe97cc`（2026-11-04，PR #288 合并后），结合当前源码、发布工作流与尚未合并的 PR 整理。
优先级表示建议处理顺序；“已确认”表示有代码证据，“待验收”不等于已经发现缺陷。每项应独立修复、回归和交接。

## 优先处理的使用问题

- [x] **T01 / P1：修正 AI 自适应语音的情绪参考音频。**
  - 证据：[`voice_resolver.py`](../../galgame2voice/services/voice_resolver.py) 的 `DEFAULT_EMOTION_KEYS` 使用旧别名，`get_emotion_ref` 直接按输入取键，预解析字典也用查询别名存储；标准 `happy`、`sad` 等输入因此可能退回默认音频。`character_manager.py::_select_emotion_config` 优先规范名，也可能遮住清单中的自定义精确键。
  - 工作：适配 [PR #286](https://github.com/LevenST24/galgame2voice/pull/286) 至当前主分支，保留新加入的参考音频归属、路径与提示文本/语言约束。
  - 验收：标准情绪、别名、自定义清单键分别命中正确参考；缺失或无效参考安全回退；同一角色的音频、提示文本、语言一起变化；通过真实 TTS 请求边界的合成桩断言。真实听感另行验收。
  - 本次收口：原代码的 5 项回归全部失败；适配后加上无 `gentle` 时的真实回退身份用例，6 项通过，13 个相关测试文件共 274 项通过、16 项素材测试排除。最终合并与发布验证见 v3.1.2 Release 的运行链接。

- [x] **T02 / P1：接收另一个标签页已经完成的单句语音修复。**
  - 修复前证据：[`line_audio_recovery.js`](../../frontend/src/controllers/line_audio_recovery.js) 的请求异常路径直接重抛 409，未重新查询已提交音频。重新打开 LOG 仍可能读取本页旧内存。[PR #287](https://github.com/LevenST24/galgame2voice/pull/287) 提供了修复方向。
  - 工作：遇到 409 后只读查询服务端；核对会话、消息、行文本和当前操作归属，确认后更新本地记录。不要自动重发合成 POST。
  - 验收：两标签页修复同一句，后到的一页可获取先提交的结果；切换会话、取消、文本变化、查询失败均不覆盖其他记录；刷新后音频仍存在。
  - 本次收口：409 发生且消息已持久化时，只读发起 1 次消息历史 GET，严格校验会话标识、助手消息 id 与角色、行文本、就绪单 chunk 音频及音色，更新台词并同步元数据，在 LOG 提示「这一句已在另一网页修好，已更新」（本地缓存失败时提示未更新）并直接允许播放；若远端数据不可用或拉取失败则保留原音频与原始 409 错误，若本地归属变更或操作取消则抛出 AbortError 中止。前端 42 个单测用例全部通过；通过 Chromium 隔离运行器执行双标签页经服务端屏障同步的真实浏览器回归，断言一页直接修复（200）、另一页 409 后拉取远端音频并播放（覆盖冷缓存 1-2 次 GET 与温缓存 0 次 GET 且均真正播完 ended），未二次发起合成 POST（注：浏览器测试在桩服务上验证前端并发同步，后端 CAS 由独立集成测试覆盖；真实 GPU 与听感未验证）。

- [x] **T03 / P1：补齐旧格式聊天记录的语音恢复流程。**
  - 证据：[`backlog.js`](../../frontend/src/adv/backlog.js) 的 `renderAssistantLegacyEntry` 与现代分句走不同路径；[`audio_player_ui.js`](../../frontend/src/controllers/audio_player_ui.js) 仍有 16 秒合成等待。缺少 `lines_json` 的历史数据库消息也不满足当前持久化修复条件。
  - 工作：评估 [PR #284（草稿）](https://github.com/LevenST24/galgame2voice/pull/284)；将旧记录的显示、生成时限、服务端存储和取消行为一起收口。不能只增加按钮就宣布兼容完成。
  - 验收：超过七天、音频缺失、无 `lines_json`、慢引擎四种场景均有清晰操作；失败保留原记录；成功后重启与历史分页仍能播放；不猜测服务器消息编号。
  - 本次收口：后端 `line_audio.py`（`POST /api/voice/regenerate-line`）支持对 `lines_json IS NULL` 的旧版消息校验消息和会话编号、角色与日文台词一致后派生规范第 0 句，在合成前与入库前严格校验 `ReplyLineRecord` 规格（超长内容安全返回 422 且保留原音频与文本，10000 字符边界正常往返），合成前采集包含 content/audio_url 的快照，在 `immediate_transaction` 校验 snapshot CAS，原子写入单句 `lines_json` 并清空旧 `audio_url`；严格区分 NULL、损坏 JSON（返回 422 且保留原损坏数据）与空数组（返回 404）；前端 `line_audio_recovery.js` 与 `backlog.js` 接入 600 秒长耗时生成预算、双击保护（<500ms）与取消控制，兼容仅含 chunk/URL 结构的历史旧音频播放，对显式空数组 `lines: []` 消息保留文本与音频但隐藏不可达的修复操作（不扩大控制器适用边界），通过真实音频控制器调度使确认丢失音频（404/410）安全进入失效状态并显式展示修复操作（不静默调用 16 秒未持久化合成），对临时网络抖动与超时保持重试能力而不误禁用，在旧版音频过期（>7天）或失效时展示「用当前音色重新生成」，成功后安装规范第 0 句并写入展平播放元数据，即时允许在 LOG 中点击播放，且支持 409 只读远端同步；Python 单元/集成测试（47 个测试全部通过）、前端控制器与 LOG 单测（58+41 个测试全部通过）、Chromium 隔离回归（4 个旧版场景含真实 HTTP 404 缺失文件到原生 fetch 修复播放全流程、4 个现代场景全部通过且 Web Audio playLine 真实播完 ended）均已验证通过；真实 GPU 生成与听感保持在 T13 持续开放。

## 架构与性能

- [x] **T04 / P2：按业务职责拆分全局设置控制器。**
  - 证据：[`global_settings.js`](../../frontend/src/controllers/global_settings.js) 曾约 1,366 行，同时持有提供商表单、模型测试、运行状态轮询、引擎重启、Telegram 和全局保存的状态及监听器。
  - 工作：先拆提供商草稿与连接测试，再拆运行状态/引擎控制；保留一个设置窗口和入口协调器。让每个控制器明确拥有订阅、取消信号和关闭时的释放，不统一抹掉已有的细分版本守卫。
  - 验收：切页/关窗/重新打开/修改草稿/迟到请求的现有回归保持通过；真实浏览器验证焦点、返回首页和未保存草稿；每次仅迁移一个职责，不同时重做视觉。
  - 本次收口：
    - Phase 1（已完成，PR294）：已将提供商表单/草稿/读取状态、模型与密钥渲染、连通性测试、保存与启用逻辑抽离至实例拥有的 `ProviderSettingsController`（`frontend/src/controllers/provider_settings.js`），保留原有页脚保存预约、细分版本守卫与草稿隔离语义。
    - Phase 2（最终收口）：完成全部剩余业务控制器的生命周期解耦，将遥测轮询与硬件诊断卡片渲染抽离至 `TelemetrySettingsController`（`telemetry_settings.js`），引擎精度自动保存/切换/重启及离线缓存清理抽离至 `EngineSettingsController`（`engine_settings.js`），原 Telegram 相关逻辑当时曾拆至 `TelegramSettingsController`（`telegram_settings.js`，现已随 Telegram 功能一并移除）；`global_settings.js` 收敛为纯粹的公共兼容门面与配置草稿协调器；每个控制器实例独立拥有 AbortController、代数守卫与事件解绑；`waitForEngine` 接入 AbortSignal 退出等待且不影响服务端重启；`initSettingsTabs` 与 `initEngineDirectory` 提供清理接口并在重新初始化时彻底释放旧监听器；消除了旧重启全局阻塞新操作、以及重复初始化堆叠监听器的缺陷；全部 17 项真实 Chromium 浏览器回归与 Node 全套回归（含新增 `test_settings_lifecycle_decomposition.mjs`）验证通过。

- [x] **T05 / P2：缩小流式协调器的职责边界。**
  - 证据：[`stream_coordinator.py`](../../galgame2voice/services/chat_pipelines/stream_coordinator.py) 曾覆盖上游解析、TTS 队列、SSE、快照、拼接、数据库提交和好感度结算，现经六阶段拆分后各终态与 I/O 边界均已独立收口。
  - 工作：优先提取纯粹的快照状态计算和最终持久化策略；统一由现有轮次生命周期拥有任务与清理。先写清完成、截断、取消、断网的终态，再移动代码。
  - 验收：同一轮只保存一次、只结算一次；中断仍保留有效文本和已完整生成的音频；断连任务全部收束；不新增竞争读取 ASGI `receive()` 的任务，也不改变既有音色隔离。
  - 阶段进展：
    - 第一阶段（[PR #400](https://github.com/LevenST24/galgame2voice/pull/400)）：新增无 I/O 纯函数模块 [`stream_snapshot.py`](../../galgame2voice/services/chat_pipelines/stream_snapshot.py) 与单测 [`test_stream_snapshot.py`](../../tests/test_stream_snapshot.py)，将单句音频状态结算（`new_line_audio_state`、`build_line_audio_event`、`resolve_line_audio_snapshot_status`、`snapshot_lines_with_audio`）、完成/截断/取消/断网四类终态的快照状态计算（`compute_completion_snapshot`、`compute_early_exit_snapshot`、`compute_disconnect_snapshot`）、提前退出 `done` 事件构造（`build_early_done_event`）及切片/TTS 参数整理从 [`stream_coordinator.py`](../../galgame2voice/services/chat_pipelines/stream_coordinator.py) 中抽离。
    - 第二阶段（[PR #411](https://github.com/LevenST24/galgame2voice/pull/411)）：新增无 I/O 纯函数模块 [`stream_persist_policy.py`](../../galgame2voice/services/chat_pipelines/stream_persist_policy.py) 与单测 [`test_stream_persist_policy.py`](../../tests/test_stream_persist_policy.py)，将四类终态下的落库动作判定（`decide_completion_policy`、`decide_early_exit_policy`、`decide_teardown_policy`、`decide_turn_message_action`）、空回复分类（`classify_empty_completion_error`）、主音频 WAV 拼接计划（`plan_master_audio_url`、`resolve_concat_pause_seconds`）及 `done` 载荷构造（`build_completion_done_event`）从 [`stream_coordinator.py`](../../galgame2voice/services/chat_pipelines/stream_coordinator.py) 中抽离。
    - 第三阶段：新增 [`stream_turn_store.py`](../../galgame2voice/services/chat_pipelines/stream_turn_store.py) 的 `TurnReplyStore` 与单测 [`test_stream_turn_store.py`](../../tests/test_stream_turn_store.py)，把终态数据库读写执行（完整回复 `save_full`、中断回复 `save_partial`、撤回用户消息 `withdraw_user_message`）及“提交落地后才记为已保存、保留回调只触发一次”的守卫状态从协调器中移出。
    - 第四阶段：新增 [`stream_affection.py`](../../galgame2voice/services/chat_pipelines/stream_affection.py) 的 `TurnAffectionSettler` 与单测 [`test_stream_affection.py`](../../tests/test_stream_affection.py)，把好感度执行（`settle`、失败回退 `fallback`）及“已保存的停止回复留给收束阶段只结算一次”的守卫状态从协调器中移出。
    - 第五阶段：新增 [`stream_lifecycle.py`](../../galgame2voice/services/chat_pipelines/stream_lifecycle.py) 与单测 [`test_stream_lifecycle.py`](../../tests/test_stream_lifecycle.py)，把取消监听（`watch_cancel`）、只请求一次的停止（`request_pipeline_stop`）及断连收束时对取消监听、生产与合成任务的回收等待（`reap_pipeline_tasks`）从协调器中移出；协调器的收束只剩回收任务、保存或撤回未落库的轮次、结算已保留停止回复的好感度三步。
    - 第六阶段（本次收口）：新增 [`audio_concat.py`](../../galgame2voice/services/chat_pipelines/audio_concat.py) 与单测 [`test_audio_concat.py`](../../tests/test_audio_concat.py)，将主音频 WAV 拼接执行（`concat_audio_chunks`、`concat_wav_files` 及兼容别名 `_concat_wav`）从 [`stream_coordinator.py`](../../galgame2voice/services/chat_pipelines/stream_coordinator.py) 移出；`StreamCoordinator._concat_wav` 与 `_concat_audio_chunks` 保留薄委托层以维持既有测试与调用方兼容；后台任务的启动（`_start_subtasks`）作为协调器编排职责保留在协调器自身。
    - 已覆盖验收：以纯函数与管线单测明确了正常完成、异常截断、用户取消与客户端断网四类终态下的有效文本判定、落库/清理/好感度结算策略、主音频拼接与回退及已完成单句音频保留/未完成句标 `failed` 规则；委托切换后不新增竞争读取 ASGI `receive()` 的任务，也不改变既有音色隔离。

- [x] **T06 / P2：让 SSE 和恢复接口契约可以被前后端共同核验。**
  - 证据：[`ai.js`](../../frontend/src/ai.js)、[`conversation.js`](../../frontend/src/conversation.js)、后端流式协调器及轮次恢复接口分别维护事件名、字段和身份判定。
  - 工作：从已有事件选小范围建立版本化样例/契约测试，先覆盖 `turn_started`、`done`、`line_audio` 和 `/api/chat/turn-reply`。无需为此整体迁移 TypeScript 或引入前端框架。
  - 验收：服务端输出样例由真实序列化器生成，前端消费同一样例；缺字段、冲突 ID、乱序、重复和未知事件有明确行为；修改协议时双方测试一起失败或一起更新。
  - 阶段进展：
    - 第一阶段（[PR #402](https://github.com/LevenST24/galgame2voice/pull/402)）：新增版本化共享契约样本 [`sse_turn_reply_v1.json`](../../tests/contracts/sse_turn_reply_v1.json)（`schema_version: "sse_turn_reply_v1"`）及后端 [`test_sse_contract_samples.py`](../../tests/test_sse_contract_samples.py)、前端 [`test_sse_contract_samples.mjs`](../../tests/test_sse_contract_samples.mjs) 双端契约测试，打通后端 [`sse.py`](../../galgame2voice/utils/sse.py) `format_sse_frame`、`sse_event_formatter`、`StreamCoordinator`、`get_turn_reply` 与前端 [`ai.js`](../../frontend/src/ai.js)、[`conversation.js`](../../frontend/src/conversation.js)、`resolveTurnReplyIdentity`、`createLineAudioRecovery` 对同一样本的生成与消费核验。
    - 本次收口（第二阶段）：在 [`sse_turn_reply_v1.json`](../../tests/contracts/sse_turn_reply_v1.json) 与双端契约测试中补齐其余全部 SSE 流式事件（`text`、`progress` 含 `queued`/`thinking`/`voice` 尾音阶段、`voice_job` 含 `started`/`finished`、`audio_chunk_error`、`error` 含 `empty_reply`/`stream_truncated_on_length`/`turn_unavailable`）、`/api/chat/stream` 进度策略响应头（`X-G2V-Progress-Policy` / `X-G2V-Voice-Job-Timeout-Ms`）以及 [PR #1399](https://github.com/LevenST24/galgame2voice/pull/1399) 新增的细粒度 `done.telemetry` 字段（`first_tts_queue_wait_ms`、`first_tts_synth_ms`、`first_tts_cached`，覆盖有声未命中、有声命中缓存与无声 `null` 三种终态），并补齐对应缺字段、重复与未知阶段边界。
    - 已覆盖验收：覆盖全部 10 类命名 SSE 事件（`turn_started`、`progress`、`text`、`line`、`voice_job`、`audio_chunk`、`audio_chunk_error`、`line_audio`、`done`、`error`）、进度策略头、`done.telemetry` 经 [`adv_app.js`](../../frontend/src/adv/adv_app.js) 渲染及 `/api/chat/turn-reply` 全部六种状态（`ready` / `pending` / `unanswered` / `gone` / `ambiguous` / `unavailable`）的真实序列化输出与前端同源消费，并锁定缺字段、冲突 ID、乱序、重复和未知事件五类边界在当前实现下的行为；保活注释帧（`: keep-alive\n\n`）由双端测试单独核验；修改已覆盖字段或状态时双端测试会同步失败。边界：自动化契约测试使用本地替身 LLM/TTS 与内存时钟，不覆盖真实 GPU 推理或商业 API 线上差异（保留在 T13）。
    - 不做：`line_audio` 早于同句 `line` 到达、`line_audio` 缺少合法行号或 `status`，这两种情况后端不会产生，前端不为它们加缓存或校验（[PR #642](https://github.com/LevenST24/galgame2voice/pull/642) 已关闭）。[`stream_coordinator.py`](../../galgame2voice/services/chat_pipelines/stream_coordinator.py) 的 `_queue_lines` 在发布 `line` 前先把该句的 `pending` 设为 1，合成任务在 `line` 入队后才排队；`line_audio` 只为已发布且合成完的台词按序发出，事件队列先进先出。[`stream_snapshot.py`](../../galgame2voice/services/chat_pipelines/stream_snapshot.py) 的 `build_line_audio_event` 总是给出整数 `line` 和 `ready` / `failed` / `skipped`。契约样例 `line_audio_before_line` 锁定的现有行为（到达时 pending，由终稿纠正）保持不变。

- [ ] **T07 / P2：测量用户实际听到第一句的等待时间。**
  - 证据：后端已有 `MetricsCollector`、TTFT、首个 TTS chunk 和排队均值。服务端生成首片段的时刻不等于浏览器开始播放的时刻。
  - 工作：复用 [`metrics_collector.py`](../../galgame2voice/services/metrics_collector.py) 和 [`audio_player.js`](../../frontend/src/audio_player.js)，用单轮时间线区分首字、首句、排队、合成、下载/解码、真正播放；样本有上限且不记录正文或密钥。
  - 验收：冷启动、热缓存、慢合成和网络抖动分别记录分布与环境；先拿到基线再决定缓冲或并行策略，不用固定 sleep 或模拟引擎成绩宣称真实提速。
  - 阶段进展：
    - 第一阶段（[PR #401](https://github.com/LevenST24/galgame2voice/pull/401)）：在 [`ai.js`](../../frontend/src/ai.js) 透传 SSE `done` 事件中的 `telemetry`（来自后端 [`profiler.py`](../../galgame2voice/utils/profiler.py) `ChatTurnProfiler`）与 `latency_ms`，并在 [`adv_app.js`](../../frontend/src/adv/adv_app.js)、[`main.js`](../../frontend/src/main.js) 与 [`index.html`](../../frontend/index.html) 诊断面板 `#g-dash-perf-summary` 中对接 [`audio_player.js`](../../frontend/src/audio_player.js) `StreamAudioController.playLine` 的 `onStart` 回调，建立容量上限为 5 轮的内存环形缓冲 `recentTurnTimelines`，配套单测 [`test_first_audio_timeline.mjs`](../../tests/test_first_audio_timeline.mjs)。
    - 补充修复（[PR #431](https://github.com/LevenST24/galgame2voice/pull/431)）：[`profiler.py`](../../galgame2voice/utils/profiler.py) 在整轮未到达对应里程碑（包括无音频生成时的 `t5_app_ttfa_ms`）时改为上报 `null` 而非回退为整轮耗时，配套单测 [`test_profiler_unrecorded_milestones.py`](../../tests/test_profiler_unrecorded_milestones.py)。
    - 第二阶段（[PR #1399](https://github.com/LevenST24/galgame2voice/pull/1399)）：后端 [`profiler.py`](../../galgame2voice/utils/profiler.py)、[`tts_pipeline.py`](../../galgame2voice/services/chat_pipelines/tts_pipeline.py)、[`stream_coordinator.py`](../../galgame2voice/services/chat_pipelines/stream_coordinator.py) 与 [`metrics_collector.py`](../../galgame2voice/services/metrics_collector.py) 补齐首句有声片段的细分耗时 `first_tts_queue_wait_ms`、`first_tts_synth_ms` 与缓存命中标记 `first_tts_cached`（无声或全失败轮次严格为 `null`，`MetricsCollector` 以 50 轮上限内存环形缓冲仅记录耗时与标记、不记录正文或密钥）；前端 [`audio_player.js`](../../frontend/src/audio_player.js) 在 `onStart` 回传 `fetchDecodeMs` 并由 [`adv_app.js`](../../frontend/src/adv/adv_app.js) 记录与展示 `first_audio_fetch_decode_ms` 及 `(缓存)`/`(合成)` 标签，配套单测 [`test_v34_flow_and_telemetry.py`](../../tests/test_v34_flow_and_telemetry.py)、[`test_first_audio_timeline.mjs`](../../tests/test_first_audio_timeline.mjs) 与共享契约 [`sse_turn_reply_v1.json`](../../tests/contracts/sse_turn_reply_v1.json)。
    - 已覆盖验收：单轮时间线已区分请求发起、首字（`llm_first_token_ms`）、首句切出（`first_sentence_parsed_ms`）、首音排队（`first_tts_queue_wait_ms`）、首音合成/缓存（`first_tts_synth_ms` / `first_tts_cached`）、首音就绪（`first_tts_ready_ms`）、浏览器下载解码（`first_audio_fetch_decode_ms`）、浏览器真正开播（`first_audio_play_ms`）与整轮耗时（`total_ms`），覆盖首句无声跳至后续有声行、全无声/全失败严格上报 `null`、`done` 与 `onStart` 乱序到达、前后端缓冲均有上限（前端 5 轮、后端 50 轮）且不记录对话正文或密钥、不发额外遥测请求。
    - 第三阶段（实机基线，2026-12-17，[PR #1656](https://github.com/LevenST24/galgame2voice/pull/1656)）：新增测量脚本 [`measure_first_audio.py`](../../scripts/measure_first_audio.py)，端口和路径都从命令行传入，配套单测 [`test_measure_first_audio_script.py`](../../tests/test_measure_first_audio_script.py)。环境：RTX 4060 Laptop（8 GB）+ GPT-SoVITS v2ProPlus（半精度），本地角色包（不入库）；大模型用替身（固定回复，首字 0.8 s、每秒 35 个 token）；无头 Chrome，用 AudioContext 时钟记录真正开播的时刻。
      - 端到端，无缓存 12 句：首音 p50 7026 ms、p90 8843 ms。分段中位数：等大模型写完首句 3868 ms（替身速度，不代表真实服务），引擎合成 2866 ms，排队、送到浏览器、下载解码和开播合计约 70 ms。按首句长度：短句 4651 ms、中句 6637 ms、长句 8791 ms。
      - 同一批短句和中句（前 6 句）：首次合成 p50 4353 ms；再发一次命中缓存 p50 3040 ms，合成只要 3–5 ms，剩下几乎全是等大模型的时间。浏览器模拟弱网（150 ms 延迟、1.5 Mbps）的 3 句与不限速时相差 −0.1～+0.4 s，样本少，只作参考。
      - 引擎内部（引擎自己打印的每次耗时，约 1000 次请求）：逐个生成语义 token 的 T2S 平均 1.5–1.8 s，约占八成五；声码器 0.21–0.25 s；换情绪参考音频的那一次多 0.17–0.18 s；文本前端约 5 ms。T2S 在这块显卡上每秒解码约 59 个 token（每秒语音 25 个），所以合成时间大致与台词时长成正比。
      - 首句策略对比（12 句 × 3 轮，同句同轮交替顺序）：A 整句合成（现状）p50 2499 ms；B 把长首句拆成两段、先合成前一段，只有 6 次可拆，中位数快 259 ms（10%）；C1 流式返回、不切分，快 157 ms（6%）；C2 流式返回、按标点切分，快 1409 ms（56%），但片段之间有 210–1440 ms（p50 410 ms）的空白，5.6% 的句子播放中途卡住。事先定的采用标准是中位数快 ≥25% 且 ≥400 ms、卡顿 ≤5%、片段间空白 ≤120 ms，三种都不达标，保持整句合成。
    - 不做：把一句台词里的每个短句单独成行发给引擎（为了减少两句台词漏念后一句）。2026-12-17 两种做法各合成 160 条，用 Whisper 听写判定，标准事先写好：漏念至少减半且少 3 条以上、合成时间增加不超过 10% 或 250 ms、乱念不增加。结果漏念只从 9 条降到 6 条，还新出现了漏念第一句的情况（如「おかえりなさい」「そうなんだ」）；合成中位数 1668.5 ms 对 1685.5 ms。不采用。刚开口就断的情况由 [PR #1642](https://github.com/LevenST24/galgame2voice/pull/1642) 当场重念兜底。
    - 第四阶段（解码方式，2026-12-19，[PR #1657](https://github.com/LevenST24/galgame2voice/pull/1657)）：程序原来不传 `parallel_infer`，引擎默认用批量解码器 `infer_panel_batch_infer`；首句只有一段、`batch_size` 为 1，批量解码只多出每一步的遮罩和补齐开销。同一引擎和权重、同样 12 句 × 4 轮、每对用同一个随机种子并交替先后，改用逐个解码（`parallel_infer: false`）后合成中位数从 2616 ms 降到 2022 ms，配对差中位数快 408 ms（15.6%），48 对里 41 对更快；短句、中句、长句分别快 192、538、728 ms；Whisper 听写覆盖率低于 0.90 的分别是 1 条和 2 条（同一句同一种子两边都漏念后半），语音时长中位数之比为 1.0。事先定的四条标准（快 ≥150 ms 且 ≥8%、没有哪类句子变慢、听写不变差、没有被截短）全部达标，所以 `build_tts_payload` 在 `batch_size` 为 1 时发送 `parallel_infer: false`，一个批次里有多段时仍用批量解码。
    - 第五阶段（冷启动，2026-12-20）：同一引擎和权重（RTX 4060 Laptop 8 GB + GPT-SoVITS v2ProPlus 半精度，含 PR #1657 的 `parallel_infer: false`），测量前本机空闲物理内存 2277–3812 MB（中位数 2975 MB）、提交余量 18.0–18.7 GB（18465–19182 MB，中位数 18875 MB），基线显存 1294–1358 MiB、运行峰值 2902–3001 MiB（中位数 2906 MiB）。共 10 次全新引擎进程冷启动，A/B 两组交替各 5 轮（全部有效）；首句固定 `LEAD_LINES[5]`（中句、`tsundere`），每轮内 3 次同种子（1001–1010）、不同轮换种子，末尾补短/中/长热态参照（`LEAD_LINES[0]`/`[4]`/`[8]`）。A 组就绪后直接连发 3 次首句；B 组先按 [`voice_manager.py`](../../galgame2voice/services/voice_manager.py) `warmup_current_profile` 等价参数发 1 次默认情绪（`gentle`）的「はい。」预热，再连发 3 次首句。
      - 启动与预热耗时：进程启动到 `GET /docs` 返回 200，全部 10 轮中位数 15959 ms（15438–42884 ms），其中第 1 轮（磁盘冷缓存候选）为 42884 ms，第 2–10 轮中位数 15946 ms（15438–18063 ms）。B 组「はい。」预热请求自身中位数 3446 ms（3389–4270 ms，若用户在引擎刚就绪、后台预热未结束时立刻发消息需等其释放引擎锁）。
      - 冷首句与预热对比：A 组冷首句中位数 5644 ms（5453–7369 ms），同轮热态（第 2、3 次中位数）中位数 2051 ms（1882–2227 ms），配对差中位数 +3763 ms（+3226～+5144 ms）、配对比值中位数 2.93×（2.45×–3.31×；其中第 1 轮首句 7369 ms、配对差 +5144 ms / 3.31×，剔除第 1 轮后其余 4 轮配对差中位数 +3677 ms、范围 +3226～+3781 ms、比值 2.84×）。B 组预热后首句中位数 3023 ms（2917–4216 ms），同轮热态中位数 1944 ms（1846–2401 ms），配对差中位数 +1078 ms（+956～+1815 ms）、配对比值中位数 1.58×（1.45×–1.76×）。10 轮末尾热态参照中位数：短句 1303 ms、中句 2322 ms、长句 2977 ms。
      - 判读结论与原因：事先定的达标阈值是 `max(300 ms, 热态中位数的 15%)`（约 300 ms）。现有「はい。」预热消掉了约七成冷启动代价（配对差中位数从 +3763 ms 降到 +1078 ms），但剩余 +1078 ms 仍远超 300 ms 阈值，未达标。按引擎内部 4 段耗时日志拆解 B 组 `首句 − 同轮热态` 配对差中位数：① 文本前端 +492 ms（+442～+845 ms）——「はい。」为纯假名、默认参考文本也以假名开头，预热时未触发 `LangSegmenter` 在含汉字片段上的模型懒加载（预热前端仅 5–6 ms，真正含汉字首句才首次加载，后续新句回落到 2–8 ms）；② VITS 声码器 +336 ms（+302～+421 ms）——预热走 `speed_factor=1.0` 并行分支且音频仅 0.8–0.9 s，首句切换到 `tsundere` 参考与 `speed_factor=1.15` 串行分支后叠加了换参考声码器开销（同轮热态换参考的参照句声码器也需 278–441 ms，同参考连发为 72–96 ms）；③ 参考音频编码 +156 ms（+152～+299 ms）——引擎仅缓存单条参考音频，首句情绪与默认预热情绪不同时需重编码；④ T2S 解码 +162 ms（+14～+216 ms）。建议（本次不改代码）：将 `WARMUP_PROBE_TEXT` 改为含常用汉字与假名的自然短句以在后台预热阶段提前触发 `LangSegmenter` 懒加载（可覆盖约 0.5 s 的主要剩余冷开销），并评估是否使用贴近常规语速/长度的探针（需权衡不明显拉长预热自身约 3.4 s 的锁占用）；换情绪参考音频带来的约 0.35–0.45 s 属引擎单槽缓存特性，单靠默认情绪预热无法消掉。
      - 附加（热态换角色权重，3 轮）：在热态引擎上经 `/set_gpt_weights` 与 `/set_sovits_weights` 切到 `v2ProPlus` 底模再切回角色权重（缓存保留同条参考音频）：切到底模中位数 1219 ms（1173–1407 ms，GPT 351 ms + SoVITS 867 ms），切回角色中位数 1361 ms（1327–1506 ms，GPT 344 ms + SoVITS 1017 ms）；切回后首句中位数 2159 ms（1753–2289 ms），较同轮第 2、3 次热态中位数 1924 ms（1602–2091 ms）配对慢 +198 ms（+151～+235 ms，几乎全在重载 SoVITS 后首次 VITS 解码的约 +190 ms），峰值显存 3210–3294 MiB。
    - 第六阶段（预热句，2026-12-20）：验证把 [`voice_manager.py`](../../galgame2voice/services/voice_manager.py) 的 `WARMUP_PROBE_TEXT` 从「はい。」换成带汉字与假名的自然短句能否在后台预热时提前消掉约 0.5 s 的文本前端冷启动开销。
      - 选句与两段懒加载：引擎文本前端 `LangSegmenter` 调用的 `split_lang` 存在两段独立懒加载——① `fast_langdetect` 模型（约 180–260 ms），仅在 `budoux` 切出纯汉字段时加载（含假名分段直接判 `ja` 跳过检测）；② `wordfreq` 的 `ja`/`zh` 两张词频表（约 230–300 ms），仅在某纯汉字段被判为 `zh` 且紧邻 `ja` 分段触发词频比较时加载。第一轮在独立引擎 Python 进程中试了 5 个含汉字短句（`元気だよ。`、`今行くね。`、`大丈夫だよ。`、`少し待ってね。`、`今日もよろしくね。`），其中 3 个两段均未触发、2 个仅触发第一段，后续 `LEAD_LINES[5]` 仍耗时 293–533 ms，全部未过筛；第二轮扩展 12 个与 `LEAD_LINES[5]` 无共用词的候选，其中 3 个同时触发两段加载，选定最短且通用的「一緒に帰ろうか。」（8 字符）。复跑验证该句在全新进程中耗时 408.2 ms（筛选时 425.4 ms），跑完后 `fasttext_models=1`、`wordfreq_tables=2`，随后 12 句 `LEAD_LINES` 均 ≤ 1.07 ms（`LEAD_LINES[5]` 为 0.83 ms；对照组「はい。」预热 1.45 ms、两段未加载，后续最慢句 208.2 ms）。
      - 冷启动对照复测：同一引擎和权重（RTX 4060 Laptop 8 GB + GPT-SoVITS v2ProPlus 半精度，含 PR #1657 `parallel_infer: false`），正式测量前先空跑 1 次启动至 `GET /docs` 返回 200 即停（26375.5 ms，不计入结果）以热化磁盘缓存。随后共 12 次全新引擎进程冷启动，B 组（现有预热「はい。」）与 C 组（新预热「一緒に帰ろうか。」）交替各 6 轮（全部 12 轮 84 次请求均返回正常音频，0 次休眠作废）；每轮前空闲物理内存 2451–3863 MB（中位数 3286 MB）、提交余量 17.0–18.7 GB（17440–19158 MB，中位数 18273 MB），基线显存 1382–1765 MiB（中位数 1653 MiB）、运行峰值 2980–3501 MiB（中位数 3275 MiB）。两组均按 `warmup_current_profile` 等价参数用默认情绪 `gentle` 预热，再连发 3 次 `LEAD_LINES[5]`（中句、`tsundere`，同轮同种子 2001–2012、不同轮换种子），末尾补短/中/长热态参照（`LEAD_LINES[0]`/`[4]`/`[8]`）。
      - 对比数字与内部拆解：引擎启动至可用中位数 19859 ms（18041–25231 ms；B 组 20367 ms，C 组 19846 ms）。B 组预热自身中位数 4247 ms（3767–5004 ms）、预热后首句 3379 ms（3324–4840 ms）、同轮热态 2416 ms（2018–3526 ms）、预热后剩余（配对差）中位数 +1050 ms（+861～+1314 ms，配对比值 1.41×）；C 组预热自身中位数 5310 ms（4990–5613 ms）、预热后首句 3009 ms（2690–3875 ms）、同轮热态 2397 ms（2150–2839 ms）、预热后剩余中位数 +630 ms（+463～+1037 ms，配对比值 1.26×）；12 轮末尾热态参照中位数：短句 1610 ms、中句 2748 ms、长句 3835 ms。按引擎 4 段日志拆解 `首句 − 同轮热态` 配对差中位数：文本前端从 B 组 +573.2 ms（+460.0～+745.0 ms）降至 C 组 +8.8 ms（+7.5～+12.0 ms），约 0.55 s 的两段懒加载已完整前移至预热阶段（预热自身文本前端 B 组 6.0 ms 对 C 组 547.5 ms）；其余剩余主要来自参考音频编码（B +181.0 ms 对 C +174.5 ms）、VITS 声码器（B +383.8 ms 对 C +352.0 ms）及 T2S 波动（B +3.2 ms 对 C +114.5 ms）。
      - 判读结论：测量前冻结的三条标准（需同时满足）中，① C 组预热后剩余中位数 ≤ 678 ms 通过（629.9 ms）；② B − C 预热后剩余中位数差 ≥ 300 ms 通过（420.0 ms）；③ C 组预热请求自身比 B 组多出 ≤ 1000 ms **未通过**（5310.3 − 4246.8 = +1063.5 ms，超出 63.5 ms；除文本前端前移的 +541.5 ms 外，因探针从 3 字约 0.9 s 增至 8 字 1.74 s，预热 T2S 多出 +274.5 ms，另叠加参考音频与声码器波动约 +140 ms）。按标准不采用新预热句，代码与单测改动未合入，已留存为本地补丁（`.local/agent_tasks/v313/warmup-kanji.patch`，不入库）。注：本次与第五阶段一致仍测 `tsundere` 首句，若首句恰好命中默认情绪 `gentle`，参考音频与换参考声码器开销会不同。
      - 补测（更短的预热句「一緒にね。」）：为压低预热自身的 T2S 时长，第三轮筛选了 19 个不超过 6 个字符的候选（均与 `LEAD_LINES[5]` 无共用词），其中 4 个同时触发两段懒加载（`一緒にね。`、`店に来て。`、`早く来て。`、`一緒に帰ろ。`；2 个仅触发第一段，13 个均未触发）。选定 5 字符 / 5 拍（第二轮为 10 拍）的「一緒にね。」：筛选时自身耗时 407.4 ms，后续 12 句 `LEAD_LINES` 均 ≤ 1.16 ms；开测前全新进程复跑确认 396.94 ms，`fasttext_models=1`、`wordfreq_tables=2`，后续 12 句最大 1.26 ms（`LEAD_LINES[5]` 为 1.05 ms；对照组「はい。」1.52 ms，两段未加载，后续最慢 225.17 ms）。按完全相同的三条冻结标准和流程（先空跑 1 次热化磁盘缓存 19274.4 ms，再做 12 轮全新引擎冷启动，B 组写死「はい。」与 C 组从代码导入 `WARMUP_PROBE_TEXT`「一緒にね。」交替各 6 轮，种子 3001–3012；全部 12 轮 84 次请求均返回正常音频，0 次休眠作废；轮前基线显存稳定 1361 MiB、峰值 2974–2990 MiB，轮前空闲内存 3213–3979 MB、提交余量 18.3–18.7 GB / 18751–19193 MB）：引擎启动至可用中位数 18011.6 ms（B 组 18025.2 ms，C 组 17774.8 ms）；B 组预热自身中位数 3817.4 ms（3528.3–4010.2 ms，音频 820–980 ms）、预热后首句 3245.2 ms（2840.1–3538.3 ms）、同轮热态 2222.8 ms（1907.1–2439.8 ms）、预热后剩余 +960.6 ms（+883.3～+1262.1 ms，比值 1.46×）；C 组预热自身中位数 4398.1 ms（4071.1–4886.5 ms，音频 1140–1220 ms）、预热后首句 2731.1 ms（2571.9–3232.2 ms）、同轮热态 2252.3 ms（2059.4–2479.6 ms）、预热后剩余 +531.0 ms（+318.4～+752.6 ms，比值 1.24×）；12 轮末尾热态参照中位数：短句 1438.2 ms、中句 2455.8 ms、长句 3375.7 ms。引擎 4 段日志 `首句 − 同轮热态` 配对差中位数：文本前端从 B 组 +497.8 ms（+437.5～+573.5 ms）降至 C 组 +8.5 ms（+6.0～+12.5 ms），参考音频编码 B +159.5 ms 对 C +160.5 ms、T2S B +19.2 ms 对 C +10.0 ms、VITS 声码器 B +338.0 ms 对 C +342.8 ms；预热自身 4 段中位数变化为参考音频 1814.0→1806.5 ms（−7.5 ms）、文本前端 6.0→505.5 ms（+499.5 ms）、T2S 331.5→424.0 ms（+92.5 ms，较第二轮 +274.5 ms 显著缩短）、声码器 1455.5→1506.0 ms（+50.5 ms）。按原三条冻结标准判读：① C 组预热后剩余中位数 531.0 ms ≤ 678 ms，**通过**；② B − C 预热后剩余中位数差 429.6 ms（960.6 − 531.0）≥ 300 ms，**通过**；③ C − B 预热自身中位数差 +580.7 ms（4398.1 − 3817.4）≤ 1000 ms，**通过**。**第六阶段最终结论**：三条标准全部通过，采用「一緒にね。」作为 `WARMUP_PROBE_TEXT`（见 [`voice_manager.py`](../../galgame2voice/services/voice_manager.py) 与单测 [`test_warmup_probe_text.py`](../../tests/test_warmup_probe_text.py)）；第二轮 8 字句未过第 3 条、第三轮 5 拍短句通过的全部数据一并保留归档。
    - 首句变短实验（2026-12-20）：评估「让大模型自然生成简短、语义完整的第一句，在第一句合成期间继续生成后续」的实机效果。
      - 现状核查：建议的后半句（「在第一句合成期间继续生成后续」）已经是现状。[`stream_coordinator.py`](../../galgame2voice/services/chat_pipelines/stream_coordinator.py) 的 `_start_subtasks`（L214–219）并行启动 `run_llm_producer` 与单个 `run_tts_worker`，通过有界 `tts_queue`（`stream_run_state.py` L69）解耦；首句切出后由 `queue_lines`/`queue_sentences`（[`stream_workers.py`](../../galgame2voice/services/chat_pipelines/stream_workers.py) L263–347）非阻塞入队并立刻继续接收大模型后续输出、切句并排队；后续句子在首句合成完成后串行开始合成，单张 GPU 上由单消费协程（`stream_workers.py` L388–476）、单 worker 调度器 `TtsScheduler._dispatch_loop`（[`tts_scheduler.py`](../../galgame2voice/services/tts_scheduler.py) L336–379）与 `GptSovitsClient.lock`（[`gpt_sovits_client.py`](../../galgame2voice/services/gpt_sovits_client.py) L103）三层保证引擎一次只合成一句。
      - 本地模型探测：本机 Ollama 0.6.1 仅有推理模型 `deepseek-r1:8b`，用程序真实拼出的系统提示发 6 条日常对话（关 / 开各 3 条）：思考段（首 token 至 `</think>`）耗时 3121–12742 ms、中位数 7357.7 ms（超 3000 ms 阈值），且 0/6 输出结构化 `lines` 或日语台词（全部退化为通用中文散文），单模型显存占用 6534/8188 MiB 无法与语音引擎共存；按预置规则判定不适合做首音对比，改用 B 方案（替身大模型，保持首字 0.8 s、每秒 35 token 默认速度）测量「大模型完全照做时的提速上限」。
      - B 方案实机端到端对比：同一引擎和权重（RTX 4060 Laptop 8 GB + GPT-SoVITS v2ProPlus 半精度，含 PR #1657 `parallel_infer: false`），用 [`measure_first_audio.py`](../../scripts/measure_first_audio.py) `e2e --short-first-ab`（无头 Chrome AudioContext 时钟，12 句 × 3 轮 = 每组 36 轮，同句同轮开 / 关相邻且交替先后，每轮前清缓存，72 轮全部为真实 GPU 合成且零休眠漂移）。关组用原 `LEAD_LINES`（短 10–12 字、中 22–32 字、长 46–48 字）；开组将中/长首句拆为 ≤15 个日文字符的语义完整首句并将剩余内容放到第 2 行（原短句保持原样、不删内容）。浏览器真正开播首音：关组 p50 7264.8 ms（p90 9370.7 ms）、开组 p50 4916.0 ms（p90 6114.7 ms），中位数快 2348.9 ms（32.3%，配对差 p50 2050.8 ms）；其中大模型首句切出 p50 从 3945.5 ms 降至 3068.5 ms（快 877.0 ms），引擎首句合成 p50 从 3182.5 ms 降至 1821.0 ms（快 1361.5 ms）。按原首句分类（每类每组 12 次）：短句 4982.5 对 4903.0 ms（+79.5 ms / +1.6%）、中句 7264.8 对 5109.9 ms（快 2154.9 ms / 29.7%）、长句 9089.7 对 4801.4 ms（快 4288.3 ms / 47.2%）；首句字数中位数 28.5（10–48）对 12.0（10–15），整条回复日语总字数中位数 45.5 对 48.0。
      - 听写与结论：停掉引擎后用本机缓存的 Whisper large-v3 听写全部 72 条首句音频，假名覆盖率 `< 0.90` 的条数为关组 0/36（最低 0.909）、开组 1/36（`on_r0_s05` 0.857，其余 ≥ 0.900），两组中位数与 p90 均为 1.000。按测量前锁定的标准，B 方案上限满足全部 3 条可评估项（首音中位数快 ≥25% 且 ≥400 ms、短/中/长三类无变慢、听写 `< 0.90` 条数 1 ≤ 0 + 1），但因使用替身大模型、未实测真实对话大模型的指令遵从度、完整句比例与总回复长度，不合入功能开关；最小提示与配置改动（`Settings.short_first_line` + `render_lines_contract`）已通过单测并留存为本地补丁（`.local/agent_tasks/v313/first-short.patch`），待后续具备真实非推理对话大模型后按 A 方案复测再决定是否合入。
    - 剩余未完成：冷启动已采样（见第五阶段）；剩余为真实大模型的首字和出句速度（不调用商业 API）。按现有数据，本机热态下首音等待几乎全在大模型出首句和引擎 T2S 两段，程序自身的开销约 70 ms；冷启动下无预热首句额外慢约 3.8 s，经现有「はい。」预热后仍慢约 1.1 s。

## 测试与发布维护

- [x] **T08 / P1：使依赖审计失败真正阻断合并。**
  - 证据：[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) 的 `dependency-audit` 设置 `continue-on-error: true`，与交接文档的六项检查全成功要求不完全一致。
  - 工作：取消允许失败；如需要例外，只针对已分析的具体漏洞建立有负责人和到期日的记录，不能永久放过整个作业。
  - 验收：受控失败能让整次 CI 失败；正常 Python/npm 审计通过。区分审计服务不可用与实际漏洞，不用重试掩盖真实结果。
  - 本次收口：移除作业级 `continue-on-error`，保留原 Python/npm 审计命令、阈值和固定 action 版本；真实执行结果见发布修复 PR 的 CI。尚未注入漏洞或人为失败来进行负向演练，该项边界不等于现有依赖存在漏洞。

- [x] **T09 / P2：把关键便携版回归提前到合并前。**
  - 证据：[`release.yml`](../../.github/workflows/release.yml) 已有真实 EXE 和 Chrome 业务验收，但仅由手动执行或版本标签触发；常规 PR CI 不执行该工作流。
  - 工作：复用现有流程，为启动器、打包、数据库迁移等相关改动添加有界的合并前检查；最终发布仍运行完整便携包验收。复用 workflow，避免复制一套会漂移的命令。
  - 验收：能在 PR 中发现缺少运行文件、启动失败或打包后恢复失败；纯文档变更不重复构建大包；失败上传现有诊断，成功后才允许正式发布。
  - 本次收口（[PR #413](https://github.com/LevenST24/galgame2voice/pull/413)）：新增 [`.github/workflows/portable-premerge.yml`](../../.github/workflows/portable-premerge.yml)，按 `pull_request` 路径过滤仅在打包/启动器/数据库迁移/`WINDOWS_PORTABLE.md` 等相关改动时触发（纯普通文档变更不构建），在 `windows-latest` 上调用 [`build_windows_portable.py`](../../scripts/build_windows_portable.py)、[`verify_windows_portable.py`](../../scripts/verify_windows_portable.py)（`--skip-vite-dist`）及 [`smoke_windows_portable.py`](../../scripts/smoke_windows_portable.py)（`--startup-only`：覆盖运行文件、启动健康检查、首装建库、重复启动保护、运行中恢复拦截、FFmpeg 转换与静态资源检查，失败时上传 `.local/portable-premerge-smoke/diagnostics` 与 PyInstaller 警告）。边界：离线损坏库 `--restore-database` 恢复演练与 `--with-browser-ui` 完整业务验收仍保留在 [`release.yml`](../../.github/workflows/release.yml)。

- [x] **T10 / P2：修复测试能力探测遗留临时目录。**
  - 证据：[`tests/conftest.py`](../../tests/conftest.py) 的 `_probe_writable_private_temp_dir` 创建 `g2v_cap_*`，写入后成功或失败均未清理。
  - 工作：用 `TemporaryDirectory` 或可靠的 `finally` 管理本次创建的目录；禁止按名字批量删除工作区中已有目录。
  - 验收：可写、写失败与不可创建三种探测结果保持原含义，执行后仅本次目录被清理；重复收集测试不会持续制造垃圾目录。
  - 本次收口：探测在 `finally` 中用 `shutil.rmtree` 删除本次 `mkdtemp` 创建的目录，不按名字匹配任何已有目录；新增 [`test_capability_probes.py`](../../tests/test_capability_probes.py) 覆盖可写、写入失败、无法创建三种结果（修复前前两项失败）。修复前 conftest 会以 `conftest` 和 `tests.conftest` 各导入一次，每次 pytest 运行新增两个 `g2v_cap_*` 目录；系统临时目录不可写时落在当前目录（仓库根目录，因此 `.gitignore` 有 `g2v_cap_*/`）。修复后同样的运行不再新增目录。已有的遗留目录没有自动清理。

- [x] **T11 / P2：整理测试入口和模块归属。**
  - 证据：[`frontend/package.json`](../../frontend/package.json) 的 `test` 是逐个文件维护的长命令；测试中仍有 `adversarial_m*`、`challenger` 等历史流程命名。
  - 工作：先建立明确的前端测试发现规则和排除清单，再按被测模块渐进改名/归档。避免一次重写全部测试或只为减少行数删除边界回归。
  - 验收：列出迁移前后同一测试集合；新增符合约定的测试自动执行；独立浏览器/素材/集成任务仍可单独运行；关键失败不会因 glob 或退出码处理漏掉。
  - 阶段进展：
    - 第一阶段（[PR #399](https://github.com/LevenST24/galgame2voice/pull/399)）：新增 [`run_tests.mjs`](../../frontend/run_tests.mjs) 与自检回归 [`test_frontend_test_discovery.mjs`](../../tests/test_frontend_test_discovery.mjs)，将 [`frontend/package.json`](../../frontend/package.json) 的 `npm test` 改为顶层 `tests/test_*.{mjs,js}` 按 ASCII 顺序自动发现（`discoverFrontendTests`）+ 显式冻结排除清单（`EXCLUDED_TESTS`）与临时探测前缀过滤（`TEMP_TEST_PREFIX_RE`）+ 逐文件独立 Node 子进程隔离执行。
    - 已覆盖验收：核对了迁移前 61 个前端测试集合零遗漏（合并时含自检共 62 项，后续新增的合规前端测试已自动纳入执行），独立浏览器/素材/集成脚本与 `tests/helpers/` 保持隔离可单独运行，子进程非零退出码、信号中断与空目录发现失败均严格透传并短路阻断。
    - 本次收口（第二阶段）：将历史带里程碑编号的后端测试 `test_chat_streaming_m4.py` 通过 `git mv` 按职责改名为 [`test_chat_streaming_cancellation.py`](../../tests/test_chat_streaming_cancellation.py)，移除过时的 `MockStreamingLLMAdapter` 重导出，并将 [`test_conftest_helpers.py`](../../tests/test_conftest_helpers.py) 与 [`test_portrait_emotion_cues.py`](../../tests/test_portrait_emotion_cues.py) 改为直接从 `tests.helpers.llm_mocks` 导入；至此 `tests/` 下不再残留 `m*` / `adversarial` / `challenger` 历史命名测试文件。

- [ ] **T12 / P2：为内部界面建立可重复的浏览器视觉验收。**
  - 证据：现有发布 smoke 验证设置 Tab、LOG、导出和音频地址等行为，尚不能证明立绘部件对齐、排版比例或所有滚动/遮挡场景符合审美。
  - 工作：以已认可的首页比例为参照，使用可公开分发的合成分层立绘和固定对话，覆盖舞台、设置、LOG 与错误/加载态；先确定截图和设计标准，再逐页改视觉。
  - 验收：1920×1080、1366×768、窄窗口及系统缩放下，正文、按钮、底部菜单可见可操作；表情/口型定位稳定；人工检查差异。禁止把“截图生成成功”当作视觉通过。
  - 阶段进展：
    - [`capture_visual_scenes.py`](../../scripts/capture_visual_scenes.py) 已扩展为 4 视口（`1920x1080`、`1366x768`、`narrow_900x700`、`portrait_390x844`）× 6 场景（`title`、`stage`、`settings`、`log`、`loading`、`error`）共 24 图自动化采集与 DOM 布局审计（含首页摘录/最近会话与错误条/快捷菜单防重叠断言），并修复 `make_cdp_client` 在 1080p 截图超过 1 MiB 时的 WebSocket 帧上限及竖屏错误条/语音指示器与快捷菜单遮挡；`portrait_390x844` 与桌面视口均已实机截屏逐图人工核验。
    - 剩余未完成：系统 DPI 缩放（125%/150%）及真实第三方立绘表情/口型定位美学验收继续作为持续回归项保留。

- [ ] **T13 / P1（发布验证）：补真实供应商和 GPT-SoVITS 验收。**
  - 证据：自动化门禁仅使用本地替身与合成素材，尚未完成商业 API、真实 GPU/听感与第三方立绘的验证。
  - 工作：由维护者在专用测试安装中提供允许使用的服务和资源，记录配置类别、硬件、版本和结果；不把开发机真实聊天、密钥或素材复制进 CI。
  - 验收：至少完成一轮真实文字流、连续逐句语音、角色切换、停止/重试与离线恢复。没有环境时明确保留“未验证”，不阻塞无关代码维护，也不虚报通过。

- [x] **T14 / P1：在执行便携版业务脚本前确认浏览器导航就绪。**
  - 证据：v3.1.1 发布工作流两次在 `Runtime.evaluate` 报 `Execution context was destroyed`；截图仍处初始加载阶段，而后端回复关联、重启与修复音频校验已通过。
  - 工作：修复 [`smoke_windows_ui.py`](../../scripts/smoke_windows_ui.py) 的初始导航等待，在既定时限内仅重试只读就绪检查，业务脚本执行一次。
  - 验收：初始上下文销毁、URL 不匹配、永不就绪、业务阶段上下文销毁均有协议边界回归；最后在正式 v3.1.2 Windows ZIP 上完整验收。历史失败日志保留，不能靠反复重跑宣告修复。
  - 本次收口：初始导航、非暂态协议错误、错误路径、持续加载与业务仅执行一次均有回归；独立运行驾驶器与界面组合 20 项通过、3 个子用例通过。最终冻结包结果记录在 v3.1.2 Release，正式测试不依赖历史 Git 提交。

## 执行与交接

建议顺序：T01 → T02 → T03；T08/T10 可独立小 PR；随后按 T07 的测量结果选择性能工作，再逐项推进 T04–T06。T09/T12 是防止体验回归的持续工程，T13 需要真实测试环境。

每项交接须记录触发条件、修复前失败/修复后通过的证据、涉及接口与兼容性、实际执行的验证及剩余边界。完成项可勾选并补 PR 链接，未完成项不得随着版本发布自动清空。
