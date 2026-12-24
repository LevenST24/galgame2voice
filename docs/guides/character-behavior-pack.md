# 角色行为包（`behavior.json`）创作指南

> 完整的创作流程见[《角色创作指南》](character-creation.md)。

在角色包根目录放置可选的 `behavior.json`（与 `manifest.json` 同级），即可声明该角色专属的**好感加减关键词、冷却与每日上限、彩蛋触发、关系阶段语气指引、可解锁里程碑与声明式剧情事件**，无需修改任何后端代码。

```text
characters/
└── 澄川栞/
    ├── manifest.json
    ├── behavior.json     ← 可选：角色行为包配置
    ├── refs/
    └── portrait/
```

---

## 一、运行机制与安全回退

1. **解析优先级**：
   - 角色包内存在合法的 `behavior.json` → 使用该配置。
   - `behavior.json` 缺失 → 使用干净的通用默认行为（仅保留通用夸奖词，不混入其他角色设定）。
   - `behavior.json` 畸形、超出体积上限或字段不合法 → 运行时记录警告并安全回退到通用默认行为；网页端导入角色包时会跳过无效的 `behavior.json` 并提示警告，不影响角色包其余内容正常使用。
2. **热重载**：修改已安装角色包里的 `behavior.json` 后，在「设置中心 → 角色与会话」点击**「扫描」**（或调用 `POST /api/characters/rescan`），行为配置缓存会立即清空并生效，无需重启程序；通过应用内编辑器或下方 REST API 保存/重置时也会自动清空缓存并立即生效。
3. **文件编码与体积限制**：
   - 必须为 JSON 对象（`{ ... }`），推荐使用 **UTF-8** 编码。
   - 单文件大小上限 **512 KiB**（`524288` 字节），不得为符号链接或越界路径。
   - 校验采用严格类型模式（例如数值字段不接受布尔值 `true`/`false` 或数字字符串）；未知扩展字段会被自动忽略以保持向前兼容。

---

## 二、顶层字段说明

| 字段 | 类型 | 默认值 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `version` | `string \| int` | `"1.0"` | 非空字符串或整数 | 行为包配置版本 |
| `inherit_default_compliments` | `bool` | `true` | — | 是否继承通用夸奖词（可爱、谢谢你、辛苦了等，触发 `+2`） |
| `base_turn_points` | `int` | `1` | `0` ~ `10` | 每轮对话的基础好感增量 |
| `max_turn_points` | `int` | `10` | `1` ~ `30` | 单轮好感加分上限 |
| `min_turn_points` | `int` | `-10` | `-30` ~ `0` | 单轮好感扣分下限（且须满足 `min_turn_points <= max_turn_points`） |
| `positive_keywords` | `list` | `[]` | 最多 `100` 条 | 角色专属正向好感关键词规则 |
| `negative_keywords` | `list` | `[]` | 最多 `100` 条 | 角色专属负向好感（踩雷）关键词规则 |
| `easter_eggs` | `list` | `[]` | 最多 `64` 条 | 关键词触发彩蛋（含情绪、额外加分与 LLM 反应提示） |
| `relationship_stages` | `list` | `[]` | 最多 `10` 条 | 自定义好感阶段名称与 LLM 语气指引 |
| `milestones` | `list` | `[]` | 最多 `32` 条 | 到达等级/分数后永久解锁的里程碑与对话提示 |
| `story_events` | `list` | `[]` | 最多 `32` 条 | 按好感等级、关键词与场景条件触发的声明式剧情事件（每轮最多触发 1 条） |
| `openings` | `list` | `[]` | 最多 `20` 条 | 角色自带的开场：`text`（≤ 1500 字符，用角色的视角写）和可选的 `title`（≤ 40 字符，不填时显示正文开头）。在新聊天的「设个开场」里排在最前面。旧版本程序会忽略它 |
| `lore` | `list` | `[]` | 最多 `200` 条 | 设定资料（世界书）：`keywords`（1~32 个词，每个 ≤ 64 字符）和 `content`（≤ 4000 字符）。最近三条消息里出现任一关键词时告诉模型，每轮最多 6 条、共 2000 字；不影响好感。旧版本程序会忽略它 |

---

## 三、六大核心配置结构

### 1. `positive_keywords`（正向关键词）

每条规则匹配玩家输入中的未否定关键词（自动过滤「不喜欢」「算不上」等否定句）。

| 字段 | 类型 | 默认值 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `id` | `string \| null` | `null` | 1~64 字符 | 可选规则标识（未填自动生成 `pos_<索引>`，用于冷却与每日上限统计） |
| `keywords` | `list[str]` | **必填** | 1~64 个词，单次 ≤ 64 字符 | 触发关键词列表（也支持单数别名 `keyword: "某词"`） |
| `delta` | `int` | `3` | `1` ~ `20` | 命中时增加的好感度 |
| `reason` | `string` | `"character_preference"` | 1~64 字符 | 记录原因标签（设为 `"compliment"` 时会与通用夸奖去重） |
| `check_teasing` | `bool` | `false` | — | 是否过滤反讽/调侃句式（如「哪里可爱了」「可爱个鬼」） |
| `cooldown_turns` | `int` | `0` | `0` ~ `100` | 触发后的冷却回合数（`0` 表示无冷却） |
| `daily_cap` | `int \| null` | `null` | `1` ~ `100` | 该规则每日累计最多可提供的好感分值（`null` 不限） |

### 2. `negative_keywords`（负向关键词）

| 字段 | 类型 | 默认值 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `id` | `string \| null` | `null` | 1~64 字符 | 可选规则标识（未填自动生成 `neg_<索引>`） |
| `keywords` | `list[str]` | **必填** | 1~64 个词，单次 ≤ 64 字符 | 触发关键词列表（支持别名 `keyword`） |
| `delta` | `int` | `-2` | `-20` ~ `-1` | 命中时扣除的好感度（必须为负数；总好感最低夹紧为 `0`） |
| `reason` | `string` | `"negative_keyword"` | 1~64 字符 | 记录原因标签 |
| `respect_negation` | `bool` | `true` | — | 是否尊重否定句（为 `true` 时「一点也不讨厌」不会扣分） |
| `cooldown_turns` | `int` | `0` | `0` ~ `100` | 冷却回合数 |
| `daily_cap` | `int \| null` | `null` | `1` ~ `100` | 该规则每日最多扣除的总分值（填正整数，如 `6` 表示每天最多扣 6 分） |

### 3. `easter_eggs`（互动彩蛋）

按声明顺序匹配第一条满足门槛的彩蛋。

| 字段 | 类型 | 默认值 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `id` | `string` | **必填** | 1~64 字符，**组内唯一** | 彩蛋唯一标识（解锁后写入数据库） |
| `title` | `string` | `""` | ≤ 100 字符 | 彩蛋标题 |
| `triggers` | `list[str]` | **必填** | 1~32 个词，单次 ≤ 64 字符 | 触发关键词（支持别名 `keywords` 或 `keyword`） |
| `bonus_delta` | `int` | `0` | `0` ~ `20` | 额外好感奖励 |
| `one_time_bonus` | `bool` | `false` | — | 为 `true` 时额外加分仅在首次解锁时发放 |
| `emotion` | `string \| null` | `null` | 支持的情绪名 | 触发时切换的目标情绪（支持 `gentle`、`shy`、`happy`、`tsundere`、`cool`、`sad`、`angry` 及常见中/日文同义词） |
| `min_level` | `int` | `1` | `1` ~ `5` | 最低好感等级门槛 |
| `min_score` | `int \| null` | `null` | `0` ~ `100` | 可选最低好感分数门槛 |
| `reaction_hint` | `string` | `""` | ≤ 300 字符 | 注入给 LLM 的临场反应提示 |
| `unlock_note` | `string` | `""` | ≤ 300 字符 | 补充说明/解锁记忆提示 |
| `chinese` / `japanese` | `string` | `""` | 各 ≤ 500 字符 | 可选固定台词参考文本 |

### 4. `relationship_stages`（自定义关系阶段）

配置后将按当前好感分覆盖默认阶段名称，并把对应 `prompt_guidance` 注入系统提示词。

- **必填约束**：如果非空，**必须包含一条 `min_score: 0` 的基础阶段**，且所有阶段的 `min_score` 不能重复（加载时自动按 `min_score` 升序排列）。

| 字段 | 类型 | 默认值 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `min_score` | `int` | **必填** | `0` ~ `100`，**不可重复** | 阶段起始分数 |
| `title` | `string` | **必填** | 1~40 字符 | 阶段标题 |
| `level_name` | `string \| null` | `null` | 1~40 字符 | 可选对外显示名（为空时使用 `title`） |
| `prompt_guidance` | `string` | **必填** | 1~400 字符 | 该阶段下角色对玩家的态度与语气指引 |

### 5. `milestones`（可解锁里程碑）

当等级与分数达到条件后自动永久解锁，并将其 `prompt_unlock` 持续注入后续对话上下文。

| 字段 | 类型 | 默认值 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `id` | `string` | **必填** | 1~64 字符，**组内唯一** | 里程碑唯一标识 |
| `level` | `int` | `1` | `1` ~ `5` | 达到此好感等级后解锁 |
| `min_score` | `int \| null` | `null` | `0` ~ `100` | 可选分数门槛（与 `level` 同时满足） |
| `title` | `string` | `""` | ≤ 100 字符 | 里程碑名称 |
| `prompt_unlock` | `string` | `""` | ≤ 400 字符 | 解锁后注入给 LLM 的长期关系变化说明 |
| `chinese` / `japanese` | `string` | `""` | 各 ≤ 500 字符 | 可选纪念台词 |
| `emotion` | `string \| null` | `null` | 支持的情绪名 | 可选关联情绪 |

### 6. `story_events`（声明式剧情事件）

按声明顺序匹配当前回合满足条件的第一条剧情事件（每轮最多注入 1 条，防止系统提示词膨胀），命中时以单行 `【触发剧情事件】` 指令注入对话上下文。

| 字段 | 类型 | 默认值 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `id` | `string` | **必填** | 1~64 字符，**组内唯一** | 剧情事件唯一标识（用于 `once` 去重） |
| `title` | `string` | **必填** | 1~100 字符 | 剧情事件标题 |
| `min_level` | `int` | `1` | `1` ~ `5` | 最低好感等级门槛 |
| `max_level` | `int \| null` | `null` | `1` ~ `5`（须 `>= min_level`） | 可选最高好感等级上限 |
| `keywords` | `list[str]` | `[]` | 0~32 个词，单词 ≤ 64 字符 | 可选触发关键词（支持别名 `keyword`；留空则仅按等级/场景触发） |
| `scene` | `string \| null` | `null` | ≤ 128 字符 | 可选场景匹配（支持完整 `<作品>/<场景>` 或短场景 ID） |
| `prompt_hint` | `string` | **必填** | 1~300 字符 | 触发时注入给 LLM 的单行剧情演进提示 |
| `once` | `bool` | `true` | — | 为 `true` 时，同一个角色的这个事件只会触发一次；记录存在数据库里，换一段聊天也不会再触发 |
| `choices` | `list[str]` | `[]` | 0~4 项，每项 ≤ 80 字符 | 可选交互式分支选项（自动去空白、去重、最多保留 4 项；填写 ≥ 2 项时会在该回合 SSE `done.choices` 中展示给玩家，优先于模型临时生成的选项） |

---

## 四、校验与打包命令

在发布角色包前，建议用内置打包工具校验 `manifest.json`、音频时长与 `behavior.json`：

```bash
# 1. 校验角色包目录（含 behavior.json 严格模式校验）
python scripts/tools/character_packager.py validate characters/澄川栞

# 2. 打包为标准 .zip（自动包含 behavior.json；校验失败将阻止打包）
python scripts/tools/character_packager.py pack characters/澄川栞 --output dist/sumikawa_shiori.zip

# 3. 本地安装测试
python scripts/tools/character_packager.py install dist/sumikawa_shiori.zip --target-dir characters/
```

> 打包后的 `.zip` 也可直接在网页端「设置中心 → 角色与会话 → 导入角色包」中一键导入。

---

## 五、最小可用示例（原创角色「澄川 栞」）

以下为可直接复制使用的完整 `behavior.json` 模板（原创演示角色「澄川 栞」）：

```json
{
  "version": "1.0",
  "inherit_default_compliments": true,
  "base_turn_points": 1,
  "max_turn_points": 10,
  "min_turn_points": -8,
  "positive_keywords": [
    {
      "id": "shiori_seaside_sunset",
      "keywords": ["海边", "晚霞", "黄昏", "潮声"],
      "delta": 3,
      "reason": "favorite_scene",
      "cooldown_turns": 2,
      "daily_cap": 9
    },
    {
      "id": "shiori_reading",
      "keywords": ["书签", "旧书店", "海风诗集"],
      "delta": 2,
      "reason": "shared_hobby",
      "cooldown_turns": 1
    }
  ],
  "negative_keywords": [
    {
      "id": "shiori_harsh",
      "keywords": ["吵死了", "真无聊", "别烦我"],
      "delta": -3,
      "reason": "cold_words",
      "respect_negation": true,
      "cooldown_turns": 1,
      "daily_cap": 6
    }
  ],
  "easter_eggs": [
    {
      "id": "egg_pressed_flower_bookmark",
      "title": "押花书签的约定",
      "triggers": ["押花书签", "海边捡的贝壳"],
      "bonus_delta": 3,
      "one_time_bonus": true,
      "emotion": "shy",
      "min_level": 1,
      "reaction_hint": "微微低头露出不好意思的笑容，轻声承认自己一直把那枚书签夹在最喜欢的诗集里",
      "unlock_note": "解锁了关于海边押花书签的小秘密"
    }
  ],
  "relationship_stages": [
    {
      "min_score": 0,
      "title": "海风初遇",
      "prompt_guidance": "语气温和礼貌，略带文静的距离感，喜欢聊海边黄昏与阅读。"
    },
    {
      "min_score": 25,
      "title": "堤岸同行",
      "prompt_guidance": "态度自然亲近，愿意主动分享自己的阅读笔记和放学后的小见闻。"
    },
    {
      "min_score": 65,
      "title": "潮声相守",
      "prompt_guidance": "言语间流露信赖与柔软的依恋，会在傍晚海风起时轻声期待下次再见。"
    }
  ],
  "milestones": [
    {
      "id": "ms_shiori_sunset_walk",
      "level": 2,
      "min_score": 25,
      "title": "黄昏堤岸的散步邀请",
      "emotion": "gentle",
      "prompt_unlock": "现在可以在聊到傍晚或海边时，主动邀请对方一起沿着防波堤散步。"
    }
  ],
  "story_events": [
    {
      "id": "ev_shiori_seaside_bookmark",
      "title": "海风里的旧书签",
      "min_level": 2,
      "max_level": 5,
      "keywords": ["晚霞", "防波堤"],
      "scene": "seaside_sunset",
      "prompt_hint": "海风吹起书页，自然地拿出夹在诗集里的押花书签，轻声提起第一次在海边相遇时的心情。",
      "once": true,
      "choices": ["接过书签细看", "顺势聊起初次相遇"]
    }
  ]
}
```

---

## 六、应用内编辑与 REST API

除手动编辑文件外，已关联本地角色包的角色还支持通过应用内行为编辑器或以下 REST API 直接读取、原子保存与重置 `behavior.json`（无需重启服务或手动重新扫描）：

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/characters/{character_id}/behavior` | 读取角色当前生效的行为配置、来源（`pack` / `builtin_natsume` / `default`）、是否关联可写本地角色包（`has_pack_folder` / `writable`）以及磁盘校验警告（`validation_warning`）。若磁盘上的 `behavior.json` 损坏或校验失败，会安全回退为默认配置并在 `validation_warning` 中返回原因。 |
| `PUT /api/characters/{character_id}/behavior` | 提交完整的 `CharacterBehaviorConfig` JSON 请求体，经严格类型与 512 KiB 体积上限校验后原子写入角色包根目录的 `behavior.json` 并立即刷新缓存；未关联本地角色包的纯自建音色会返回 `400`，字段或安全校验失败返回 `422`。 |
| `DELETE /api/characters/{character_id}/behavior` | 删除角色包根目录的 `behavior.json`、立即刷新缓存并返回重置后的回退配置（`removed` 表示是否实际删除了文件；文件本就不存在时幂等返回 `removed: false`）。 |
| `GET /api/characters/{character_id}/export` | 导出可移植、可直接再次导入的标准 `.zip` 角色包（始终包含规范化根目录 `manifest.json`，若角色存在合法 `behavior.json` 一并打包；查询参数 `include_assets=true` 默认打包立绘/语音参考等安全素材，设为 `false` 时仅导出元数据；自动过滤系统垃圾文件、密钥与对话记忆，拒绝符号链接越界并限制单包 ≤ 500 文件 / 256 MiB）。 |

> 常见工作流：先调用 `GET` 获取当前生效配置（或内置/默认起点）→ 在编辑器中修改规则 → `PUT` 原子写回并立即在下一轮对话生效；编辑完成后可直接调用 `GET /api/characters/{character_id}/export` 导出 `.zip` 角色包分享或备份，并通过 `POST /api/characters/import` 一键重新导入。若想放弃自定义配置回到内置/通用默认行为，调用 `DELETE` 即可一键重置。
