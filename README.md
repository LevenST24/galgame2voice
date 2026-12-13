<div align="center">

# Galgame2Voice

**用中文聊天，听 Galgame 角色用日语原声回答。**

[![CI](https://github.com/LevenST24/galgame2voice/actions/workflows/ci.yml/badge.svg)](https://github.com/LevenST24/galgame2voice/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-3776ab)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-informational)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

Galgame2Voice 是一个运行在你自己电脑上的角色对话程序。对话由你配置的大模型生成，每条回复同时包含**中文字幕**和**日语台词**，日语逐句交给你自己的 [GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS) 引擎合成。默认的语音同步模式在对应声音开始时出字，「自动」会等本句读完再推进；也可以点击先看文字，或在没有语音时继续文字聊天。角色的情绪决定用哪段参考音频说话，也决定立绘换成什么表情。

程序本身**不附带任何游戏角色、模型权重或 API Key**，你需要准备：

- **对话模型**：云端 API（DeepSeek、Gemini、OpenAI 等），或本机运行的 Ollama / LM Studio；
- **角色语音（可选）**：GPT-SoVITS 引擎，以及你有权使用的角色模型（GPT `.ckpt`、SoVITS `.pth`）和参考音频。

没有 GPT-SoVITS 也能使用，只是只有文字、没有语音。

## 目录

- [功能](#功能)
- [工作原理](#工作原理)
- [快速开始](#快速开始)
- [第一次使用](#第一次使用)
- [ADV 界面与手机使用](#adv-界面与手机使用)
- [角色包](#角色包)
- [命令行与配置](#命令行与配置)
- [常见问题](#常见问题)
- [数据与隐私](#数据与隐私)
- [开发](#开发)
- [许可证](#许可证)

## ADV 界面与手机使用

应用以 ADV 舞台作为唯一界面，回复按句显示并播放语音。点击舞台、Enter 或 Space 推进（先显示完整台词，再进入下一句）；右键隐藏文本框，点击恢复；滚轮向上打开「记录」（「对话记录」面板），按住 Ctrl 临时快进，Esc 关闭当前面板、恢复文本框或停止生成。输入框内保留文字编辑操作，Enter 发送，Shift+Enter 换行。快捷菜单提供「自动」「快进」「记录」「重播」「背景」「隐藏」「设置」和模型状态指示；左上角提供「会话」「输入」、语音按钮（显示「语音：开」或「语音：关」）、「停止」和「首页」按钮。

本地素材需自行准备：v3 分层立绘包（`layers.json` 及其引用的图片）放在 `characters/<name>/portrait/`。可在 `looks[...].faces[id]` 设置可选布尔字段 `frameOnly: true`，将该 face 限定为同一 look 的眨眼、口型或组合动画帧，无需顶层 `faces` 元数据，也不会作为表情被选择；不能用作 `defaultFace`，无人引用时仅警告。完整规则见 [v3 格式说明](docs/design/adv-ui.md#62-v3-manifest-schema-portraitlayersjson)。背景按作品分包，每个作品一个目录 `backgrounds/<work>/`，目录里的 `manifest.json` 写明作品 id（`work`，与目录名相同）、显示名、可选的默认背景 `default`，以及每个背景白天／傍晚／夜晚图片的相对路径：

```json
{"version": 1, "work": "cafe_stella", "name": "喫茶ステラ", "default": "cafe_hall",
 "backgrounds": [{"id": "cafe_hall", "name": "店内",
   "variants": {"day": "cafe_hall/day.webp", "night": "cafe_hall/night.webp"}}]}
```

角色包的 `manifest.json` 填上同一个 `work`，背景选“自动（当前角色默认）”时就显示该作品的默认背景（没写 `default` 时用第一个）。角色包也可以在自己的 `background/` 文件夹里附带所属作品的背景包（格式同上），`backgrounds/` 里没有这个作品时就用它；选“无（天空）”只显示渐变天空。背景面板默认只列本作品的背景，点“显示其他作品”可看到全部。这些素材仅供本地使用，**不要提交到 Git**；程序不附带游戏图片。选择背景后会预加载其时间差分，下一句已排队时也会预加载其表情图层。

舞台在各种窗口比例下保持 16:9，空余区域显示黑边。触屏可点按推进，长按舞台相当于右键隐藏；界面遵循系统的减弱动态效果设置。

### 在手机上打开

手机或平板与电脑连着同一个 Wi-Fi 时，可以直接用手机浏览器聊天：

1. 在程序文件夹的 `.env` 里加入下面两行（没有这个文件就新建一个），然后重新启动：

   ```
   GALGAME2VOICE_HOST=0.0.0.0
   GALGAME2VOICE_AUTH_DISABLED=0
   ```

2. 启动窗口会显示「手机/平板在同一 Wi-Fi 下打开 http://192.168.x.x:端口/」，在手机浏览器里打开这个地址。
3. 第一次打开要输入访问令牌：在电脑上用记事本打开 `data/.console_token`，把里面的内容复制到手机上粘贴进去。
4. Windows 弹出防火墙提示时，勾选「专用网络」并点「允许访问」。

## 功能

**对话**

- 多会话：每个会话单独绑定角色和采样参数（人设跟随角色），切换回来时记录原样保留。
- 内置 10 个模型服务预设：OpenAI、Anthropic Claude、Google Gemini、DeepSeek、xAI Grok、智谱 GLM、通义千问、Moonshot Kimi、SiliconFlow，以及任意 OpenAI 兼容接口（Ollama、LM Studio、vLLM、中转网关）。
- 流式输出，字幕随生成实时显示；回复失败时在对话框和「对话记录」中说明原因，可点「重新发送」或「去设置」（已收到部分台词时为「继续」和「去设置」）。
- 长期记忆与好感度：自动记住你的称呼等信息；好感度随对话变化，并影响立绘的脸红差分。

**语音**

- 日语台词按句合成、排队播放，第一句合成好就开口，不必等整段回复结束。
- 7 种情绪（温柔、开心、害羞、傲娇、冷静、感伤、生气）：按情绪选择角色包中的参考音频；开启「自动调节语速与语气」时，按模型给出的情绪和参数调整每句的语速与温度。
- 推理精度可选 FP16 / FP32 / CPU。自动模式下，启动器拉起引擎后先试合成一句，检测到静音会自动改用 FP32 并记住结果。
- 合成结果有内存和磁盘两级缓存，重复的台词不会重新推理。
- 内置部分 Galgame 角色名的日语读音修正，并自动去掉「（微笑）」这类括号舞台提示。
- 语音输入使用浏览器自带的语音识别（Chrome、Edge 等），同时保留录音可回放。

**角色与立绘**

- 在「角色与会话」里点「导入角色包」（`.zip`）或「选择文件夹」，或直接拖进设置窗口即可使用；也可以手动把角色包放进 `characters/` 再点「扫描」，无需重启。
- 没有角色包时，可直接选择引擎目录里的模型权重和参考音频新建音色。
- ADV 立绘舞台：随每句台词的情绪切换表情，支持多套服装；没有立绘素材时仍可正常对话。

**数据与部署**

- 聊天记录保存在本机 SQLite 和浏览器中，可导出完整聊天备份并导入。
- 数据库每天自动生成校验过的快照；便携版附带恢复工具 `数据恢复.bat`。
- Windows 便携版自带 Python 和 FFmpeg，解压即用；也支持源码运行和 Docker。

## 工作原理

```mermaid
flowchart LR
    B["浏览器网页"] -- "输入（文字或语音）" --> S["Galgame2Voice<br/>FastAPI + SQLite"]
    S -- "人设 + 记忆 + 历史" --> L["对话模型<br/>云端 API / 本机 Ollama 等"]
    L -- "流式 JSON：中文、日文、情绪" --> S
    S -- "逐句日文 + 情绪参考音频" --> G["GPT-SoVITS<br/>api_v2"]
    G -- "WAV 音频" --> S
    S -- "SSE：字幕 + 音频片段 + 情绪" --> B
```

模型被要求按固定的 JSON 格式逐句回复：`lines` 里每一句都有给你看的中文 `zh`、用来配音的日语 `ja` 和情绪 `emotion`，还可以带表情、动作等演出 `act`；可选的 `tts` 用来统一调整整段的语速和温度。服务端边接收边解析：每收到完整的一句，就把它推送到网页并把日语送去合成，情绪决定参考音频和立绘表情。这个格式由程序追加在角色人设之后，并以它为准。

## 快速开始

### 方式一：Windows 便携版（推荐）

适合不想安装 Python 的用户。便携包文件名为 `galgame2voice-v<版本>-windows-x64.zip`，自带运行环境和 FFmpeg。

1. 右键「全部解压」到有写入权限的位置（例如「文档」）。不要放进 Program Files，也不要在压缩软件里直接运行。
2. 双击 `启动.bat`（或 `Galgame2Voice.exe`），服务就绪后浏览器会自动打开。
3. 按[第一次使用](#第一次使用)配置模型和语音。

更新、备份、数据恢复和启动故障排查见 [Windows 便携版使用说明](docs/WINDOWS_PORTABLE.md)。便携包由 Release 工作流在推送 `v*` 标签时构建，也可以[自己构建](#构建-windows-便携版)。

> 不带 `windows-x64` 的 `galgame2voice-v<版本>.zip` 是源码包，需要按方式二准备 Python 环境。

### 方式二：从源码运行

需要 Python 3.10–3.12（CI 在 3.10 和 3.12 上测试），建议在虚拟环境中安装。只有修改网页时才需要 Node.js；OGG/Opus 音频转码需要系统中有 `ffmpeg`。

```bash
git clone https://github.com/LevenST24/galgame2voice.git
cd galgame2voice
pip install -r requirements.txt
python scripts/run_server.py
```

- Windows 也可以直接双击 `启动.bat`：优先使用项目内 `.venv` 的 Python；没有虚拟环境时使用本机 Python，缺少依赖时会尝试自动安装。
- Linux 可运行 `bash run.sh`，它会创建 `.venv`、安装依赖并启动。
- 使用 [uv](https://docs.astral.sh/uv/) 时：`uv sync --frozen`，然后 `uv run python scripts/run_server.py`。

仓库里已包含构建好的网页（`galgame2voice/static/`），克隆后无需 Node.js 即可打开界面。

### 方式三：Docker

```bash
docker compose up -d --build
```

然后打开 <http://127.0.0.1:8080>。容器默认开启访问令牌：首次启动会生成令牌并写入 `./data/.console_token`，也可以通过环境变量 `GALGAME2VOICE_CONSOLE_TOKEN` 指定。

- GPT-SoVITS 运行在宿主机时，在 `docker-compose.yml` 中取消注释 `GPT_SOVITS_BASE_URL=http://host.docker.internal:9880`。语音引擎按文件路径读取模型和参考音频，宿主机上的引擎必须能在与容器相同的路径（如 `/app/characters/...`）读到这些文件，否则没有语音。
- `docker-compose.yml` 会把当前目录下的 `data`、`audio`、`logs`、`characters` 挂载进容器，并以只读方式挂载 `backgrounds`；角色包直接放进宿主机的 `./characters`，背景包放进 `./backgrounds` 即可。容器以 UID 1000 运行，宿主机用户 ID 不同时，请按 `Dockerfile` 中的说明重新构建。
- 容器默认使用北京时间（`Asia/Shanghai`），每日好感度上限在本地零点重置，备份和日志按本地时间命名。在其他时区游玩时，在 `.env` 中设置 `TZ`（如 `TZ=Asia/Tokyo`）后重新执行 `docker compose up -d`。

## 第一次使用

打开网页后先看到标题画面；第一次使用时，上面列出三件事（连接对话模型、连接语音引擎、选一个角色），点每一行右侧的按钮可直达对应设置。首页齿轮、聊天界面快捷菜单的「设置」按钮和聊天中按 F8 都会打开**设置中心**；同一窗口内的「聊天体验」分类调整字幕与播放，「角色与会话」分类配置角色音色、人设和采样参数。窗口顶部的「返回首页」以及聊天界面的「首页」按钮都保留聊天记录和输入草稿；Esc 关闭设置并返回原画面。未配置模型时，首页会显示「第一次使用」三步引导（点击对应按钮即可直达下面各设置页）：

1. **配置对话模型**：设置中心 →「对话模型」，在「模型服务」中选择服务，填写「API 密钥」和「模型名称」，点「测试连通性」，成功后点「保存并启用此模型」。
   - 本机或局域网模型（Ollama、LM Studio、vLLM）：选择「自定义 / 本地模型 (Ollama / vLLM)」，填写「接口地址」（Ollama 一般是 `http://127.0.0.1:11434/v1`，LM Studio 一般是 `http://127.0.0.1:1234/v1`），并勾选「允许连接本机或局域网的模型服务」，等待保存成功后再测试并启用模型。这个开关默认关闭，只用于你信任的地址。
2. **接入 GPT-SoVITS**（需要语音时）：设置中心 →「语音服务」，点「选择文件夹」，选中包含 `api_v2.py` 的 GPT-SoVITS 目录（选定后自动保存），然后在「运行状态」中点「启动 SoVITS 引擎」（引擎已在运行时按钮为「重启 SoVITS 引擎」）。如果引擎已经在别处运行，填写「语音服务地址」（默认 `http://127.0.0.1:9880`）即可，改完自动保存。
   - Windows 建议使用 [GPT-SoVITS 官方整合包](https://github.com/RVC-Boss/GPT-SoVITS#windows)（自带运行环境）。本项目通过 HTTP API 对接，按 V2 Pro Plus 整合包开发；CI 不运行真实引擎，其它版本只要提供同样的 API 通常也能使用。
3. **选择角色**：设置中心 →「角色与会话」→「角色音色」，点「导入角色包」（`.zip`）或「选择文件夹」，或直接把角色包拖进设置窗口（也可通过「兑换码」下载导入，或手动放进 `characters/` 后点「扫描」）；已有角色时直接在下拉框中选；没有角色包时选「＋ 新建自定义音色（选择 ckpt / pth / 参考音频）…」，填写「音色名称」，挑选 GPT 模型（`.ckpt`）、SoVITS 模型（`.pth`）、参考音频并填写「参考音频里说的话」，点「创建并绑定」。最后点「保存」。
4. **开始聊天**：在标题画面点「开始聊天」（有过对话后是「接着聊 →」）。轮到你时在文本框里输入，`Enter` 发送，`Shift + Enter` 换行，也可以点文本框里的「语音输入」（麦克风）说话。左上角的「语音：开」/「语音：关」按钮决定是否自动播放语音。推进、记录、快进等操作见上文「ADV 界面与手机使用」。

## 角色包

一个角色包就是 `characters/` 下的一个文件夹：

```text
characters/
└── 爱丽丝/
    ├── manifest.json        # 角色清单（必需）
    ├── system_prompt.txt    # 人设（可选；manifest 中 system_prompt 为空时读取）
    ├── gpt.ckpt             # GPT 权重
    ├── sovits.pth           # SoVITS 权重
    ├── refs/                # 各情绪的参考音频
    │   ├── gentle.ogg
    │   ├── happy.ogg
    │   └── …
    └── portrait/            # 立绘（可选）
```

`manifest.json` 示例（路径都相对于角色包目录）：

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

- 情绪名使用 `gentle`、`happy`、`shy`、`tsundere`、`cool`、`sad`、`angry`。至少需要一种，建议七种都提供。
- 每段参考音频必须是 **3–10 秒**，`text` 要与音频内容一致；不同情绪不能使用同一段音频（按内容校验）。
- 人设可以只写角色设定，不需要写输出格式。程序会在人设后面追加逐句 JSON 回复格式；人设里自带的输出格式会被它取代。
- 在「角色与会话」中点「导入角色包」（`.zip`）、「选择文件夹」或直接把角色包拖入窗口即可导入；若手动把角色包放进 `characters/`，点「扫描」即可，无需重启。不合格的角色包会被拒绝或跳过，并给出中文原因。
- 收到兑换码时：在「角色与会话」点「兑换码」，把以 `G2V1.` 开头的兑换码粘贴进去并点「查询」。每一行是一个可下载的角色包，点「下载并导入」，进度走完后新角色会在下拉框中自动选中，点「保存」即可使用，和「导入角色包」一样。兑换码里已经带了分发地址（例如 `https://example.com/_g2v`）。查询后输入框会被清空，兑换码不会写入本机设置或浏览器存储。
- 网页中修改的人设会写回角色包的 `manifest.json`。

**立绘**：在 `portrait/` 下为每套服装建一个文件夹，放入 PNG、WebP 或 JPG 图片，再写一个索引。最简单的写法是按情绪命名的 `portrait/manifest.json`：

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

表情名可以用情绪名，也认 `normal`、`smile`、`blush`、`pout` 等常见别名；缺少的情绪会退回默认表情。需要按编号组合的表情差分时改用 `portrait/expressions.json`，制作方法见[立绘坐标与导出](docs/development/PORTRAIT_EXPORT.md)。

角色模型、参考音频和立绘都已被 `.gitignore` 排除，不会进入仓库或发布包。

## 命令行与配置

### 启动参数

`python scripts/run_server.py`、`启动.bat` 和便携版的 `Galgame2Voice.exe` 接受相同的参数：

| 参数 | 作用 |
| :--- | :--- |
| `--port PORT` | 监听端口，默认 `8080`；被占用时依次尝试 8081、8082、8085、8088、8888、18080、28080 |
| `--host HOST` | 监听地址，默认 `127.0.0.1`。改为其他地址时必须设置 `GALGAME2VOICE_AUTH_DISABLED=0` 启用访问令牌，否则程序拒绝启动 |
| `--fp16` / `--fp32` / `--cpu` | 指定推理精度，等同于 `--precision fp16\|fp32\|cpu`；`--precision auto` 为自动 |
| `--no-engine` | 不查找也不启动本机 GPT-SoVITS（引擎在别处运行时使用） |
| `--no-browser` | 启动后不自动打开浏览器 |
| `--check-only` | 只检查 Python 依赖和硬件，然后退出 |
| `--profile` | 打印每轮对话的延迟分解（首字、首句、合成、首个音频） |

### 环境自检

服务不正常时，先运行内置巡检。它会逐项给出 `OK / WARN / FAIL / SKIP`，并附上修复建议：

```bash
python -m galgame2voice.main doctor            # 人工可读报告
python -m galgame2voice.main doctor --offline  # 跳过对 GPT-SoVITS 的连通性探测
python -m galgame2voice.main doctor --json     # 机器可读，方便贴进 issue
```

检查内容包括 Python 版本、数据目录与数据库、ffmpeg、监听地址与鉴权组合、代理环境变量、角色包数量、已配置的模型服务和 GPT-SoVITS 连通性。没有 `FAIL` 时退出码为 0，否则为 1。

### 环境变量

大多数设置在网页里完成。下表中「`.env`」列打勾的变量也可以写进项目根目录的 `.env`（参考 [`.env.example`](.env.example)），其余变量必须在启动前设为系统环境变量。带 `GALGAME2VOICE_` 前缀的变量也接受去掉前缀的写法（如 `GPT_SOVITS_BASE_URL`）。

| 变量 | `.env` | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `GALGAME2VOICE_GPT_SOVITS_BASE_URL` | ✓ | `http://127.0.0.1:9880` | GPT-SoVITS 地址。优先级：系统环境变量 > 网页中保存的地址 > `.env` |
| `GPT_SOVITS_DIR` | | | 查找本机引擎时的候选目录；网页中保存的引擎目录优先 |
| `GPT_SOVITS_PRECISION` | | | 启动时的默认推理精度：`fp16`、`fp32` 或 `cpu`。在网页「运行状态」手动切换精度并重启引擎后，本次运行以网页选择为准（本进程的该变量会被改写）；下次启动仍按环境变量或启动参数 |
| `GPT_SOVITS_DEVICE` | | | 设为 `cpu` 时等同于 `GPT_SOVITS_PRECISION=cpu`，同样只是启动时的默认值 |
| `GALGAME2VOICE_HOST` / `GALGAME2VOICE_PORT` | ✓ | `127.0.0.1` / `8080` | 监听地址和端口。`python -m galgame2voice.main`、启动脚本、便携版和 Docker 都会读取；启动参数 `--host` / `--port` 优先 |
| `GALGAME2VOICE_AUTH_DISABLED` | ✓ | `1` | 设为 `0` 启用访问令牌。本机默认免令牌，Docker 默认开启 |
| `GALGAME2VOICE_CONSOLE_TOKEN` | ✓ | 自动生成 | 访问令牌；留空时首次启动生成并写入 `data/.console_token` |
| `GALGAME2VOICE_AUDIO_RETENTION_MINUTES` | ✓ | `30` | 临时合成音频保留时间（分钟）的初始值，只在首次启动建立数据库时写入；之后以网页「语音服务」中的「临时语音保留时间」为准；语音缓存和重新生成的台词固定保留 7 天，供「对话记录」重播 |
| `GALGAME2VOICE_PRIVACY_MODE` | ✓ | `false` | 关闭语音缓存：合成结果不写入也不复用磁盘缓存，网页也不把合成语音存进浏览器缓存（麦克风录音照常保存） |
| `GALGAME2VOICE_LOG_LEVEL` | ✓ | `INFO` | 日志级别：`DEBUG`、`INFO`、`WARNING`、`ERROR` 或 `CRITICAL`，不区分大小写；无法识别时按 `INFO` 记录，并在日志开头提示 |
| `GALGAME2VOICE_ENABLE_DOCS` | ✓ | `false` | 开放 `/docs`、`/redoc` 接口文档和 `/openapi.json`；关闭时三者都不提供 |
| `GALGAME2VOICE_SKIP_MEM_CHECK` | ✓ | | 设为 `1` 跳过切换角色前的内存检查；`0`、`false` 或留空时照常检查。系统环境变量优先于 `.env` |

## 常见问题

### 有文字但没有声音

检查左上角的语音按钮是否显示「语音：开」（设置中心 →「聊天体验」里的「自动播放语音（全局）」是同一个开关）、「角色与会话」里是否选择了角色音色，并在设置中心 →「运行状态」确认 GPT-SoVITS 正在运行。浏览器拦截自动播放时，等这轮回复生成完，点快捷菜单的「重播」（F9）重播当前这句，或点「记录」在「对话记录」里点那句的「语音」。

### 声音是静音或杂音

部分显卡在 FP16 下会输出静音。请在「设置中心 → 语音服务 → 计算方式」选择「FP32 单精度 · 兼容模式」，再到「运行状态」重启引擎（或用 `--fp32` 启动；显存不足时可改选「CPU 模式」或用 `--cpu`）。

### 角色读出来的是中文，或读音明显不对

说明模型没有按中日双语 JSON 格式回复，日语台词为空时会改用中文去合成。人设缺少格式说明时程序已会自动补上；如果仍然出现，请换一个更能遵循指令的模型。

### 本机的 Ollama / LM Studio 连不上

在「对话模型」中开启「允许连接本机或局域网的模型服务」，提示保存成功后再测试。这类地址默认被拦截，以防止网页被用来访问内网服务。

### 新建音色时找不到模型文件

先在「语音服务」中保存引擎目录。程序会扫描引擎目录及本程序目录（自动跳过 `pretrained_models`、`g2pwmodel`、`uvr5_weights`、`runtime` 等内置目录，以及 `audio/cache`、`data/engine_cache` 缓存目录），找到的 `.ckpt` 和 `.pth` 文件都会列出，每类最多列出 50 个文件。

### 切换角色时提示内存不足

加载新模型前，程序会检查空闲内存，避免引擎崩溃。关闭其他程序后重试；确认内存够用时，可在程序目录的 `.env` 里写入一行 `GALGAME2VOICE_SKIP_MEM_CHECK=1`（或设为系统环境变量）跳过检查。

### 网页要求输入访问令牌

说明已启用访问令牌（Docker 或局域网访问时）。令牌保存在 `data/.console_token`。

### 还是解决不了

运行 `python -m galgame2voice.main doctor`（便携版可在程序目录运行 `.\Galgame2Voice.exe --check-only` 检查依赖与硬件），并查看 `logs/` 中的日志。提问时可以附上日志，但不要附带 `data` 目录、数据库或聊天备份，里面有你的聊天记录和凭据。

## 数据与隐私

- 默认只监听本机 `127.0.0.1`，局域网中的其他设备无法访问。
- 聊天内容（连同人设和相关记忆）会发送给你配置的对话模型服务；语音由本机的 GPT-SoVITS 合成，不经过第三方。
- 所有数据都在安装目录：`data/`（数据库、设置、加密的凭据、自动快照）、`audio/`（录音和合成语音）、`characters/`（角色包）、`logs/`（日志）。备份时保留这几个目录。
- API Key 等凭据加密保存：Windows 使用 DPAPI，绑定当前系统用户；其他平台使用 AES-GCM 和 `data/.master_key`。换电脑或换 Windows 用户后需要重新填写。
- 网页里的会话也保存在浏览器本地。更换浏览器或端口前，请在设置中心 →「备份与更新」导出完整聊天备份，再到新网页导入。

安全设计与漏洞报告方式见 [SECURITY.md](SECURITY.md)。

## 开发

```text
galgame2voice/   后端（FastAPI）：routers/ 接口，services/ 对话、语音与角色，database/ SQLite
frontend/        网页（原生 JavaScript + Vite），构建后部署到 galgame2voice/static/
scripts/         启动器、便携版打包与校验、数据库恢复
tests/           pytest 后端测试与 Node 前端测试
docs/            使用说明；开发文档在 docs/development/
```

```bash
uv sync --frozen --extra dev                 # 安装开发依赖
uv run pytest -q                             # 后端测试
uv run ruff check galgame2voice scripts      # 代码检查
npm --prefix frontend ci                     # 安装前端依赖
npm --prefix frontend test                   # 前端测试
npm --prefix frontend run deploy             # 构建网页并更新 galgame2voice/static/
```

修改 `frontend/src` 后必须运行 `npm run deploy`，并把 `galgame2voice/static/` 的变化一起提交；不要手动复制 `frontend/dist`，否则会残留旧的构建文件。CI 会重新构建并检查提交的网页文件是否一致。

### 构建 Windows 便携版

```powershell
uv sync --frozen --extra desktop
uv run --frozen --extra desktop python scripts/build_windows_portable.py
```

产物在 `dist/` 中。发布前的校验、冒烟测试和浏览器验收见[发布验收清单](docs/development/RELEASE_ACCEPTANCE.md)。

更多开发资料：[架构与接口](docs/development/PROJECT.md) · [测试规范](docs/development/TEST_INFRA.md) · [更新记录](CHANGELOG.md)

## 许可证

本项目以 [MIT License](LICENSE) 发布。Windows 便携包附带的 FFmpeg 以及内置离线体验演示素材的来源与许可证见 [docs/licenses](docs/licenses/)（其中离线体验语音基于 CC BY 3.0 的 HTS Voice "Mei" 合成，详见 [DEMO_ASSETS_LICENSE.txt](docs/licenses/DEMO_ASSETS_LICENSE.txt)）。

角色模型、参考音频和立绘属于各自的权利人，本项目不提供这些素材。请只使用你有权使用的内容。
