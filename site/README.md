# 项目介绍网页

`index.html` 是 Galgame2Voice 的介绍网页（单文件，无构建步骤），由 `.github/workflows/pages.yml` 发布到 GitHub Pages。

有声演示的配音在 `voice/`（GPT-SoVITS 以つくよみちゃんコーパス为参考音频合成，不适用 MIT，见 `voice/LICENSE.txt`）。立绘和背景复用内置离线体验的素材（`frontend/public/demo/`，许可见 `docs/licenses/DEMO_ASSETS_LICENSE.txt`），不在 `site/` 里另存一份，发布时由工作流复制到 `demo/`。

本地预览：

```bash
mkdir -p site/demo
cp -R frontend/public/demo/sprites frontend/public/demo/bg.webp site/demo/
python -m http.server -d site 8000   # 打开 http://127.0.0.1:8000
```

`site/demo/` 已在 `.gitignore` 里，不会被提交。
