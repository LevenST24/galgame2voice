<div align="center">

# Galgame2Voice

**用中文聊天，听 Galgame 角色用日语原声回答——运行在你自己电脑上的本地 AI 视觉小说对话引擎。**

[![CI](https://github.com/LevenST24/galgame2voice/actions/workflows/ci.yml/badge.svg)](https://github.com/LevenST24/galgame2voice/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/LevenST24/galgame2voice?label=Release)](https://github.com/LevenST24/galgame2voice/releases/latest)
[![Windows Portable](https://img.shields.io/badge/Windows%20%E4%BE%BF%E6%90%BA%E7%89%88-%E5%89%8D%E5%BE%80%E4%B8%8B%E8%BD%BD-0078d4)](https://github.com/LevenST24/galgame2voice/releases/latest)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-3776ab)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**[官方网站](https://levenst.tech/demos/g2v/) · [在线体验有声对话](https://levenst.tech/demos/g2v/#stage-sec) · [下载最新版](https://github.com/LevenST24/galgame2voice/releases/latest)**

[Windows 安装说明](#windows-便携版下载) · [界面一览](#界面一览) · [三步快速开始](#三步快速开始) · [核心特性](#核心特性) · [角色包与开发文档](#角色包制作与开发文档) · [常见问题](#常见问题)

</div>

<p align="center">
  <img src="docs/images/stage-dialogue.webp" alt="Galgame2Voice ADV 对话舞台（内置原创离线演示角色「澄川 栞」）" width="900" />
</p>
<p align="center">
  <sub>上图取自内置离线体验模式的原创示例角色「澄川 栞」（海边黄昏舞台、双语字幕与日语配音演出）。程序本身不附带任何第三方游戏角色、模型权重或 API Key。</sub>
</p>

Galgame2Voice 是一个运行在你自己电脑上的角色对话程序：对话由你配置的大模型生成，每条回复同时包含**中文字幕**与**日语台词**，日语逐句交给你自己的 [GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS) 引擎合成，角色情绪自动驱动参考音频与立绘表情切换。没有 GPT-SoVITS 也能纯文字使用；首次打开还可一键体验内置的 **30 秒离线演示**，无需 API Key 或语音引擎即可预览完整演出效果。

## Windows 便携版下载

适合不想折腾环境的 Windows 10/11 64 位用户：

> **[前往 GitHub Releases 下载最新版 Windows 便携包](https://github.com/LevenST24/galgame2voice/releases/latest)**（下载文件名包含 `windows-x64` 的压缩包，如 `galgame2voice-v<版本>-windows-x64.zip`）

- **约 55 MB，零环境安装**：内置 Python 运行环境与应用依赖、FFmpeg，无需安装 Python、Node.js、FFmpeg 或 Docker。
- **解压即用**：右键「全部解压」到有写入权限的目录（例如「文档」，不要放进 `Program Files`，也不要在压缩软件里直接双击），双击 `启动.bat`（或 `Galgame2Voice.exe`），服务就绪后浏览器自动打开。
- **内置 30 秒离线体验**：首次打开无需填写 API Key，也无需安装 GPT-SoVITS，在首页点「体验 30 秒演示」即可试看立绘、表情切换、双语字幕与日语语音演出。

> 不带 `windows-x64` 的 `galgame2voice-v<版本>.zip` 是源码包，需按[其他运行方式](#其他运行方式)准备 Python 环境。更新、备份、数据恢复（`数据恢复.bat`）与启动故障排查见 [Windows 便携版使用说明](docs/WINDOWS_PORTABLE.md)，也可以[自行构建 Windows 便携版](#构建-windows-便携版)。

## 界面一览

以下截图均截取自内置离线体验模式的原创示例素材（「澄川 栞」）：

| ![首次打开首页](docs/images/home-demo.webp) | ![ADV 对话舞台](docs/images/stage-dialogue.webp) |
| :---: | :---: |
| **首次打开首页**：首次引导（配好对话模型即可开聊）+ 原创示例卡片，一键进入 30 秒离线体验 | **ADV 对话舞台**：16:9 视觉小说舞台、双语字幕、语音波形与快捷菜单 |
| ![表情与特效切换](docs/images/stage-expression.webp) | ![双语对话记录](docs/images/stage-backlog.webp) |
| **情绪与表情演出**：按台词情绪自动切换立绘表情、动作与气泡特效 | **双语对话记录**：滚动回看历史中日台词，每句可单独重播语音 |

## 三步快速开始

实际聊天需要准备两样东西（程序不内置游戏角色、模型权重或 API Key）：**对话模型**（云端 API 或本机 Ollama / LM Studio）与**可选的角色语音**（GPT-SoVITS 引擎及你有权使用的 `.ckpt` / `.pth` 权重和参考音频）。

1. **下载解压，双击启动（可先点「体验 30 秒演示」）**
   解压便携包后双击 `启动.bat`（或从源码启动），浏览器自动打开标题画面。初次打开可先点击右侧**「体验 30 秒演示」**试看完整演出；准备好配置时，点首页引导右侧按钮（或右上角齿轮、聊天快捷菜单「设置」、快捷键 `F8`）进入**设置中心**。
2. **配置对话模型 + 可选连接 GPT-SoVITS**
   - **对话模型**：进入「对话模型」，选择服务并填写「API 密钥」，点「保存并启用此模型」，保存后会自动测试能不能连上。接口地址和模型名称已填好默认值，要改时展开「更多设置」。
     - 使用本机或局域网模型（Ollama 默认 `http://127.0.0.1:11434/v1`、LM Studio 默认 `http://127.0.0.1:1234/v1`、vLLM 等）：选择「自定义 / 本地模型 (Ollama / vLLM)」，填写接口地址并勾选「允许连接本机或局域网的模型服务」，等保存成功后再测试与启用（默认关闭，仅用于可信地址）。
       点「测试连通性」后，「模型名称」下拉框会列出这个服务里已有的模型，选一个再启用。想让角色开口更快，优先选不带思考的模型；`deepseek-r1` 这类模型每次回复前都会先想一会儿。在「思考强度」里选「关闭」，需要 Ollama 0.12.4 或更高版本才会生效。
   - **语音引擎（可选）**：仅文字聊天可跳过。需要日语语音时，先准备 [GPT-SoVITS 官方整合包](https://github.com/RVC-Boss/GPT-SoVITS/blob/main/docs/cn/README.md#windows)（按 V2 Pro Plus 整合包 HTTP API 开发，其它提供相同 `api_v2` 接口的版本通常也可用）；在「语音服务」点「选择文件夹」选中解压出来的引擎文件夹，程序会保存并启动引擎，进度在「运行状态」查看；若引擎已在别处运行，直接填写「语音服务地址」（默认 `http://127.0.0.1:9880`）即可。
3. **导入角色包，开始聊天**
   进入「角色与会话 → 角色音色」，点「导入角色包」（`.zip`）或「选择文件夹」，或直接把角色包拖进设置窗口（也可通过「兑换码」下载导入，或手动放入 `characters/` 后点「扫描」）；没有角色包时选「＋ 新建自定义音色（选择 ckpt / pth / 参考音频）…」，填写音色名称、选择 `.ckpt` / `.pth` / 参考音频与参考文本后点「创建并绑定」。想做一个带立绘和人设的角色，点「新建角色」跟着向导走四步。最后点「保存」，返回首页点「开始聊天」（已有记录时为「接着聊 →」）。
   - 发送消息用 `Enter`，换行用 `Shift + Enter`，也可以点输入框里的麦克风按钮进行语音输入；左上角「语音：开」/「语音：关」控制是否自动朗读。窗口顶部「返回首页」与聊天界面的「首页」按钮都会保留聊天记录和输入草稿，`Esc` 关闭设置并返回原画面。

### 其他运行方式

#### 从源码运行（Windows / Linux / macOS）

需要 Python 3.10–3.12（CI 在 Windows 3.10/3.12 与 Linux 3.12 上测试），建议在虚拟环境中安装；OGG/Opus 音频转码需要系统中有 `ffmpeg`。仓库已包含构建好的网页（`galgame2voice/static/`），克隆后无需 Node.js 即可运行：

```bash
git clone https://github.com/LevenST24/galgame2voice.git
cd galgame2voice
pip install -r requirements.txt
python scripts/run_server.py
```

- 使用 [uv](https://docs.astral.sh/uv/)：`uv sync --frozen`，然后 `uv run python scripts/run_server.py`。
- Windows 源码目录可直接双击 `启动.bat`（优先用 `.venv`，否则用本机 Python 并在缺依赖时尝试自动安装）；Linux 可运行 `bash run.sh`（自动创建 `.venv`、安装依赖并启动）。

#### Docker

```bash
docker compose up -d --build
```

启动后打开 <http://127.0.0.1:8080>。容器默认启用访问令牌：首次启动自动生成并写入 `./data/.console_token`，也可通过环境变量 `GALGAME2VOICE_CONSOLE_TOKEN` 指定。

- GPT-SoVITS 运行在宿主机时，在 `docker-compose.yml` 中取消注释 `GPT_SOVITS_BASE_URL=http://host.docker.internal:9880`。语音引擎按文件路径读取模型与参考音频，宿主机上的引擎须能在与容器相同的路径（如 `/app/characters/...`）读到这些文件。
- `docker-compose.yml` 会挂载宿主机的 `./data`、`./audio`、`./logs`、`./characters`，并以只读方式挂载 `./backgrounds`。容器以 UID 1000 运行，宿主机 UID 不同时请按 `Dockerfile` 说明重新构建。
- 容器默认时区为 `Asia/Shanghai`（影响每日好感度重置、备份与日志命名）；其他时区可在 `.env` 中设置 `TZ`（如 `TZ=Asia/Tokyo`）后重新执行 `docker compose up -d`。

#### 在手机 / 平板上打开

手机或平板与电脑连着同一个 Wi-Fi 时，可直接用手机浏览器聊天：

1. 在程序目录的 `.env` 中加入以下两行（没有则新建），保存后重新启动：

   ```dotenv
   GALGAME2VOICE_HOST=0.0.0.0
   GALGAME2VOICE_AUTH_DISABLED=0
   ```

2. 启动窗口会显示「手机/平板在同一 Wi-Fi 下打开 `http://192.168.x.x:端口/`」，在手机浏览器中打开该地址。
3. 首次打开需输入访问令牌：在电脑上用记事本打开 `data/.console_token`，复制内容粘贴到手机页面中。
4. Windows 弹出防火墙提示时，勾选「专用网络」并点击「允许访问」。

## 核心特性

- **ADV 演出系统**：以 16:9 视觉小说舞台作为唯一界面（自动适配桌面与半屏，画面铺满窗口，只有特别宽或特别方的窗口才留黑边；手机竖着拿时画面铺满整个屏幕；触屏点按推进、长按隐藏文本框；遵循系统减弱动态效果设置）。支持 7 种情绪（温柔、开心、害羞、傲娇、高冷、难过、生气）驱动表情切换、多套服装与好感度脸红差分；没有立绘素材也可正常对话。
  - 操作与快捷键：点击舞台 / `Enter` / `Space` 推进（先补全本句，再进下一句）；右键或长按隐藏文本框；滚轮向上 / `R` / `F5` 打开「记录」（「对话记录」）；按住 `Ctrl` 临时快进；`T` 随时打开输入框；`F8` 打开设置，`F9` 重播当前句，`Esc` 关闭当前面板、恢复文本框或停止生成。快捷菜单提供「自动」「快进」「记录」「重播」「背景」「隐藏」「设置」与模型状态指示；左上角提供「会话」「输入」「语音：开/关」「停止」「首页」「全屏」。选择背景或排队下一句时自动预加载时间差分与表情图层。
- **音画时钟同步与逐句配音**：默认「语音同步」模式在对应声音开始时出字，「自动」等本句读完再推进；也可点击先看文字或无语音纯文字聊天。日语台词按句流式合成、排队播放，第一句合成好即开口。支持按情绪自动调节语速与温度、内存与磁盘两级语音缓存（缓存与重新生成的台词默认保留 7 天供重播，可改为更久或一直保留）、部分 Galgame 角色名日语读音修正与括号舞台提示清洗，以及浏览器语音识别输入与录音回放。
- **断线与跨页恢复**：流式输出遇断线或错误时保留已收到的台词并在对话框与「对话记录」说明原因，可点「重新发送」或「继续」（不会自动重发以免重复计费）；打开弹窗、刷新或切走页面回来保留记录与输入草稿；音频加载失败自动跳过不阻塞阅读，可在「对话记录」逐句重播或「用当前音色重新生成」。支持多会话独立绑定角色与采样参数、长期记忆与好感度系统，内置 10 个模型服务预设（OpenAI、Anthropic Claude、Google Gemini、DeepSeek、xAI Grok、智谱 GLM、通义千问、Moonshot Kimi、SiliconFlow 及任意 OpenAI 兼容接口）。
- **越聊越熟**：角色会记住你说过的事和安排，知道现在几点、今天是什么日子，隔久了会先打招呼；还能改自己说错的话、换个回答、调整每次说多少。用法见[《聊天小技巧》](docs/guides/chatting.md)。
- **在网页里做角色**：「新建角色」向导分四步填好名字、人设、立绘和参考音频，就能生成角色包；「试听台」逐条检查每种情绪的参考音频并试听合成效果，「立绘调试」把分层立绘挪正，剧情事件可以用「试一试」预演。导出前自动检查，也可以导出不带语音权重的轻量包再分享。图文教程见[《角色创作指南》](docs/guides/character-creation.md)。
- **便携版与自动精度校准**：Windows 便携版自带 Python 与 FFmpeg 解压即用；GPT-SoVITS 推理精度可选自动 / FP16 / FP32 / CPU，自动模式下启动器拉起引擎后先试合成一句，检测到静音自动切至 FP32 并记住结果。聊天记录存于本机 SQLite 与浏览器，每日自动生成校验快照，便携版附带恢复工具 `数据恢复.bat`，并支持完整聊天备份导出与导入。
- **内置离线体验**：无角色、无 API Key、无语音引擎时可在首页直接进入 30 秒离线演示，纯本地前端播放原创角色「澄川 栞」的 8 句日语台词、表情与特效切换、自动/快进与对话记录重播（零后端请求、零本地存储写入）。

### 工作原理

```mermaid
flowchart LR
    B["浏览器网页"] -- "输入（文字或语音）" --> S["Galgame2Voice<br/>FastAPI + SQLite"]
    S -- "人设 + 记忆 + 历史" --> L["对话模型<br/>云端 API / 本机 Ollama 等"]
    L -- "流式 JSON：中文、日文、情绪" --> S
    S -- "逐句日文 + 情绪参考音频" --> G["GPT-SoVITS<br/>api_v2"]
    G -- "WAV 音频" --> S
    S -- "SSE：字幕 + 音频片段 + 情绪" --> B
```

程序会在角色人设之后追加固定的逐句 JSON 回复协议：`lines` 里每句包含展示用的中文 `zh`、配音用的日语 `ja` 与情绪 `emotion`，并可附带表情/动作演出 `act` 及整段语速温度参数 `tts`。服务端边流式接收边解析，每收到完整一句即推送前端并送往 GPT-SoVITS 合成，由情绪决定参考音频与立绘表情。把角色的「配音语言」设为中文后，协议里没有 `ja`，直接用 `zh` 配音。

## 角色包制作与开发文档

### 角色包、立绘与背景包

第一次做角色包，建议照着[《角色创作指南》](docs/guides/character-creation.md)在网页里一步步完成；下面是文件格式的参考。

一个角色包就是 `characters/` 下的一个目录：

```text
characters/
└── 爱丽丝/
    ├── manifest.json        # 角色清单（必需）
    ├── system_prompt.txt    # 人设（可选；manifest 中 system_prompt 为空时读取）
    ├── gpt.ckpt             # GPT 权重
    ├── sovits.pth           # SoVITS 权重
    ├── refs/                # 各情绪参考音频（3–10 秒）
    │   ├── gentle.ogg
    │   ├── happy.ogg
    │   └── …
    └── portrait/            # 立绘（可选）
```

`manifest.json` 示例（路径均相对于角色包目录）：

```json
{
  "id": "alice",
  "name": "爱丽丝",
  "aliases": ["Alice"],
  "system_prompt": "你是爱丽丝……（身份、性格、口吻、对玩家的称呼）",
  "gpt_weights": "gpt.ckpt",
  "sovits_weights": "sovits.pth",
  "default_emotion": "gentle",
  "default_voice_params": { "speed": 1.0, "temperature": 0.8 },
  "emotions": {
    "gentle": { "audio": "refs/gentle.ogg", "text": "参考音频里说的日语原文。", "lang": "ja" },
    "happy": { "audio": "refs/happy.ogg", "text": "……", "lang": "ja" }
  }
}
```

- 情绪名使用 `gentle`、`happy`、`shy`、`tsundere`、`cool`、`sad`、`angry`（至少提供 1 种，建议 7 种齐全）。每段参考音频须为 **3–10 秒**，`text` 与音频内容一致，不同情绪不可复用同一段音频（按内容校验）。
- 人设只需写角色设定，程序会自动追加逐句 JSON 回复格式并以其为准；网页中修改的人设会写回角色包的 `manifest.json`。
- 导入方式：在「角色与会话」点「导入角色包」（`.zip`）、「选择文件夹」、直接拖入窗口，或手动放进 `characters/` 后点「扫描」（无需重启）；不合格的包会被拒绝或跳过并给出中文原因。也支持「兑换码」导入（粘贴 `G2V1.` 开头兑换码查询并下载导入，查询后自动清空输入框且不写入本机配置或浏览器存储）。

**立绘**：放在 `characters/<name>/portrait/`，支持三种格式（自动识别，无需手工转换）：

1. 简易按情绪映射 `portrait/manifest.json`（认情绪名及 `normal`、`smile`、`blush`、`pout` 等常见别名，缺少时回退默认表情）：

   ```json
   {
     "costumes": [{ "id": "uniform", "name": "制服" }],
     "sprites": {
       "uniform": {
         "gentle": { "file": "gentle.png" },
         "happy": { "file": "happy.png" }
       }
     }
   }
   ```

2. 编号组合表情差分 `portrait/expressions.json`：制作方法见 [立绘坐标与导出](docs/development/PORTRAIT_EXPORT.md)。
3. v3 分层立绘包 `portrait/layers.json`：可在 `looks[...].faces[id]` 设置可选布尔字段 `frameOnly: true`，将该 face 限定为同一 look 的眨眼、口型或组合动画帧（无需顶层 `faces` 元数据，不会作为表情被选中，不可作 `defaultFace`，无人引用时仅警告）。完整规则见 [v3 格式说明](docs/design/adv-ui.md#62-v3-manifest-schema-portraitlayersjson)。

**背景包**：按作品存放于 `backgrounds/<work>/`，目录内 `manifest.json` 写明作品 id（`work`，与目录名一致）、显示名、可选默认背景 `default` 及各时间差分相对路径：

```json
{
  "version": 1,
  "work": "cafe_stella",
  "name": "喫茶ステラ",
  "default": "cafe_hall",
  "backgrounds": [
    {
      "id": "cafe_hall",
      "name": "店内",
      "variants": { "day": "cafe_hall/day.webp", "night": "cafe_hall/night.webp" }
    }
  ]
}
```

角色包 `manifest.json` 填上相同的 `work` 后，背景选「自动（跟随剧情）」即从该作品默认背景开始（未写 `default` 时取第一个），聊天里去了别处会跟着换，重新打开也保持；手动选定背景后不再跟着换；角色包也可在自身 `background/` 目录附带作品背景作为兜底；选「无（天空）」只显示渐变天空；背景面板默认只列本作品，点「显示其他作品」可看全部。角色模型、参考音频、立绘与背景均已被 `.gitignore` 排除，仅供本地使用，**不要提交到 Git**。

### 命令行、环境自检与环境变量

#### 启动参数

`python scripts/run_server.py`、`启动.bat` 与便携版 `Galgame2Voice.exe` 接受相同参数：

| 参数 | 作用 |
| :--- | :--- |
| `--port PORT` | 监听端口，默认 `8080`；被占用时依次尝试 8081、8082、8085、8088、8888、18080、28080 |
| `--host HOST` | 监听地址，默认 `127.0.0.1`。改为其他地址时必须设置 `GALGAME2VOICE_AUTH_DISABLED=0` 启用访问令牌，否则拒绝启动 |
| `--fp16` / `--fp32` / `--cpu` | 指定推理精度，等同于 `--precision fp16\|fp32\|cpu`；`--precision auto` 为自动 |
| `--no-engine` | 不查找也不启动本机 GPT-SoVITS（引擎在别处运行时使用） |
| `--no-browser` | 启动后不自动打开浏览器 |
| `--check-only` | 只检查 Python 依赖和硬件，然后退出 |
| `--profile` | 打印每轮对话的延迟分解（首字、首句、合成、首个音频） |

#### 环境自检

服务异常时可运行内置巡检，逐项输出 `OK / WARN / FAIL / SKIP` 及修复建议（涵盖 Python 版本、数据目录与数据库、ffmpeg、监听地址与鉴权组合、代理环境变量、角色包数量、已配置模型与 GPT-SoVITS 连通性；无 `FAIL` 退出码为 0，否则为 1）：

```bash
python -m galgame2voice.main doctor            # 人工可读报告
python -m galgame2voice.main doctor --offline  # 跳过 GPT-SoVITS 连通性探测
python -m galgame2voice.main doctor --json     # 机器可读，方便贴进 issue
```

#### 环境变量

大多数设置在网页中完成；「`.env`」列打勾的变量可写入根目录 `.env`（参考 [`.env.example`](.env.example)），其余须在启动前设为系统环境变量。带 `GALGAME2VOICE_` 前缀的变量也接受去掉前缀的写法（如 `GPT_SOVITS_BASE_URL`）。

| 变量 | `.env` | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `GALGAME2VOICE_GPT_SOVITS_BASE_URL` | ✓ | `http://127.0.0.1:9880` | GPT-SoVITS 地址。优先级：系统环境变量 > 网页中保存的地址 > `.env` |
| `GPT_SOVITS_DIR` | | | 查找本机引擎时的候选目录；网页中保存的引擎目录优先 |
| `GPT_SOVITS_PRECISION` | | | 启动时的默认推理精度：`fp16`、`fp32` 或 `cpu`。网页「运行状态」手动切换并重启后，本次运行以网页选择为准；下次启动仍按环境变量或启动参数 |
| `GPT_SOVITS_DEVICE` | | | 设为 `cpu` 时等同于 `GPT_SOVITS_PRECISION=cpu`，仅作为启动默认值 |
| `GALGAME2VOICE_HOST` / `GALGAME2VOICE_PORT` | ✓ | `127.0.0.1` / `8080` | 监听地址和端口（`main`、启动脚本、便携版、Docker 均读取；启动参数 `--host` / `--port` 优先） |
| `GALGAME2VOICE_AUTH_DISABLED` | ✓ | `1` | 设为 `0` 启用访问令牌。本机默认免令牌，Docker 默认开启 |
| `GALGAME2VOICE_CONSOLE_TOKEN` | ✓ | 自动生成 | 访问令牌；留空时首次启动生成并写入 `data/.console_token` |
| `GALGAME2VOICE_AUDIO_RETENTION_MINUTES` | ✓ | `30` | 临时合成音频保留时间（分钟）的初始值，只在首次启动建立数据库时写入；之后以网页「语音服务」中的「临时语音保留时间」为准；语音缓存和重新生成的台词保留多久由同一页的「聊天语音保留多久」决定，默认 7 天，供「对话记录」重播 |
| `GALGAME2VOICE_PRIVACY_MODE` | ✓ | `false` | 关闭语音缓存：合成结果不写入也不复用磁盘缓存，网页也不把合成语音存进浏览器缓存（麦克风录音照常保存） |
| `GALGAME2VOICE_LOG_LEVEL` | ✓ | `INFO` | 日志级别：`DEBUG`、`INFO`、`WARNING`、`ERROR` 或 `CRITICAL`（不区分大小写；无法识别时按 `INFO` 并提示） |
| `GALGAME2VOICE_ENABLE_DOCS` | ✓ | `false` | 开放 `/docs`、`/redoc` 接口文档和 `/openapi.json`；关闭时三者均不提供 |
| `GALGAME2VOICE_SKIP_MEM_CHECK` | ✓ | | 设为 `1` 跳过切换角色前的内存检查；`0`、`false` 或留空时照常检查（系统环境变量优先于 `.env`） |

### 开发与文档索引

```text
galgame2voice/   后端（FastAPI）：routers/ 接口，services/ 对话、语音与角色，database/ SQLite
frontend/        网页（原生 JavaScript + Vite），构建后部署到 galgame2voice/static/
scripts/         启动器、便携版打包与校验、数据库恢复
tests/           pytest 后端测试与 Node 前端测试
docs/            使用说明、设计规格与开发文档（docs/development/）
```

```bash
uv sync --frozen --extra dev                 # 安装开发依赖
uv run pytest -q                             # 后端测试
uv run ruff check galgame2voice scripts      # 代码检查
npm --prefix frontend ci                     # 安装前端依赖
npm --prefix frontend test                   # 前端测试
npm --prefix frontend run deploy             # 构建网页并同步到 galgame2voice/static/
```

修改 `frontend/src` 后必须运行 `npm --prefix frontend run deploy` 并提交 `galgame2voice/static/` 的变更；切勿手动复制 `frontend/dist`，CI 会重新构建并校验提交产物是否一致。

#### 构建 Windows 便携版

```powershell
uv sync --frozen --extra desktop
uv run --frozen --extra desktop python scripts/build_windows_portable.py
```

产物输出至 `dist/`。发布前校验、冒烟与浏览器验收见 [发布验收清单](docs/development/RELEASE_ACCEPTANCE.md)。

**文档导航**：

- **使用指南**：[简明使用说明](使用说明.md) · [Windows 便携版使用说明](docs/WINDOWS_PORTABLE.md) · [文档总导航](docs/README.md) · [环境变量示例](.env.example)
- **架构与开发**：[项目架构与接口](docs/development/PROJECT.md) · [ADV 界面规格](docs/design/adv-ui.md) · [立绘坐标与导出](docs/development/PORTRAIT_EXPORT.md) · [测试规范](docs/development/TEST_INFRA.md) · [测试运行说明](docs/development/TEST_READY.md) · [更新记录](CHANGELOG.md)

## 隐私、开源许可与素材署名

### 数据与隐私

- **默认仅限本机**：服务默认监听 `127.0.0.1`，局域网内其他设备无法访问。
- **数据去向透明**：聊天内容（连同人设与相关记忆）仅发送给你配置的对话模型服务；角色语音由本机 GPT-SoVITS 合成，不经过第三方。
- **本地存储与加密**：全部用户数据位于安装目录：`data/`（数据库、设置、加密凭据、自动快照）、`audio/`（录音与合成语音）、`characters/`（角色包）、`logs/`（日志）。API Key 等凭据加密保存（Windows 使用绑定当前用户的 DPAPI，其他平台使用 AES-GCM 与 `data/.master_key`；换电脑或系统用户后需重新填写）。
- **浏览器同步迁移**：网页会话也会保存在浏览器本地，更换浏览器或端口前请在「设置中心 → 备份与更新」导出完整聊天备份，再到新页面导入。
- 安全设计与漏洞反馈见 [SECURITY.md](SECURITY.md)。

### 开源许可与素材署名

- 本项目源码以 [MIT License](LICENSE) 开源发布。
- Windows 便携包附带的 FFmpeg 以及内置离线体验素材的完整来源与许可证见 [docs/licenses/](docs/licenses/)。
- 内置离线体验模式的 8 句日语语音基于 **HTS Voice "Mei"**（MMDAgent Project Team / Nagoya Institute of Technology，[CC BY 3.0](https://creativecommons.org/licenses/by/3.0/)）合成；原创示例角色「澄川 栞」立绘、海边黄昏背景及本 README 使用的 `docs/images/` 截图均为本项目专用的原创 AI 生成素材（MIT 许可），完整署名见 [DEMO_ASSETS_LICENSE.txt](docs/licenses/DEMO_ASSETS_LICENSE.txt)。
- 第三方游戏角色模型、参考音频与立绘属于各自权利人，本项目不提供也不分发这些素材，请仅使用你有权使用的内容。

## 常见问题

### 有文字但没有声音

检查左上角语音按钮是否显示「语音：开」（与设置中心 →「聊天体验」中的「自动播放语音（全局）」同步）、「角色与会话」里是否选择了角色音色，并在设置中心 →「运行状态」确认 GPT-SoVITS 正在运行。浏览器拦截自动播放时，等本轮回复生成完点快捷菜单「重播」（`F9`）重播当前句，或点「记录」在「对话记录」中点该句的「语音」。

### 声音是静音或杂音

部分显卡在 FP16 下会输出静音。请在「设置中心 → 语音服务 → 计算方式」选择「FP32 单精度 · 兼容模式」，再到「运行状态」重启引擎（或使用 `--fp32` 启动；显存不足时改选「CPU 模式」或 `--cpu`）。

### 角色读出来的是中文，或读音明显不对

说明模型没有按中日双语 JSON 格式回复，日语台词为空时会回退用中文合成。人设缺少格式说明时程序已会自动补上；如仍反复出现，请更换指令遵循能力更强的模型。

### 本机的 Ollama / LM Studio 连不上

在「对话模型 → 更多设置」中勾选「允许连接本机或局域网的模型服务」，等保存成功后再测试连通性。该选项默认关闭，用于防止网页被用来访问内网服务。

### 新建音色时找不到模型文件

先在「语音服务」中保存引擎目录。程序会扫描引擎目录及本程序目录（自动跳过 `pretrained_models`、`g2pwmodel`、`uvr5_weights`、`runtime` 等内置目录及 `audio/cache`、`data/engine_cache` 缓存目录），列出 `.ckpt` 和 `.pth` 文件，每类最多 50 个。

### 切换角色时提示内存不足

加载新模型前程序会检查空闲内存以防引擎崩溃。请关闭其他占用内存的程序后重试；确认内存充足时，可在 `.env` 中加入 `GALGAME2VOICE_SKIP_MEM_CHECK=1`（或设为系统环境变量）跳过检查。

### 网页要求输入访问令牌

说明已启用访问令牌（Docker 或局域网访问模式）。令牌保存在 `data/.console_token`。

### 还是解决不了

运行 `python -m galgame2voice.main doctor`（便携版在程序目录运行 `.\Galgame2Voice.exe --check-only` 检查依赖与硬件），并查看 `logs/` 日志。提交问题时可附上日志，但**切勿附带 `data/` 目录、数据库或聊天备份**，其中包含聊天记录与加密凭据。
