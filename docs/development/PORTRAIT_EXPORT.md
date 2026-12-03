# 立绘坐标与导出

网页收到的是已经合成的完整 PNG/WebP，不能通过移动整个图片修正里面的眼睛和嘴巴。
同一服装的表情应共享身体图层的画布，每个表情图层使用自己的 `left`、`top` 和尺寸。
合成完全部图层后再统一缩放；不要先裁掉各表情的透明边缘再放到固定脸部坐标。
前发覆盖层必须在表情上方，并且与当前服装及姿态相符。

`scripts/tools/compose_portrait_layers.py` 可从原始坐标表重新导出。素材制作需要 Pillow，
正常运行程序无需安装它。坐标表按姿态保存 `layers`，每个图层包含 `layer_id`、
`z_order` 和 `hd: {left, top, width, height}`；切片文件名为 `姿态名_图层编号.png`。
工具先核对全部切片尺寸，拒绝混用不同分辨率，按 `z_order` 合成，并输出坐标与源文件哈希记录。

导出计划示例（编号需要替换成自己的原始图层编号）：

```json
{
  "costumes": [{
    "id": "uniform",
    "pose": "pose_a",
    "frame_layer": 10,
    "sprites": {
      "gentle": [10, 20, 30],
      "happy": [10, 21, 30]
    }
  }]
}
```

这里 `10` 是身体和共享画布，`20`/`21` 是不同表情，`30` 是前发覆盖图层。
输出目录必须不存在，工具不会直接覆盖安装好的角色包。

```powershell
python scripts/tools/compose_portrait_layers.py --coordinates coordinates.json --plan plan.json --slices slices --output .local/verification/portrait-export
```

安装前备份角色包中的整个 `portrait/`，放大检查所有表情后再替换。
保留 `composition.json`，并将 `manifest.json` 或 `expressions.json` 中的宽高与导出结果对应。
角色包中的图片仍是用户素材，单独分发；不随程序仓库或普通便携包发布。

## `expressions.json` 写法

导出的表情图放在 `portrait/<服装 id>/` 下，再在 `portrait/expressions.json` 中登记。最小可用示例：

```json
{
  "default_costume": "uniform",
  "costumes": {
    "uniform": {
      "name": "制服",
      "icon": "🎒",
      "sprites": {
        "01": { "file": "01.png", "width": 351, "height": 1080 },
        "02": { "file": "02.png", "width": 351, "height": 1080 },
        "03": { "file": "03.png", "width": 351, "height": 1080 }
      }
    }
  },
  "faces": {
    "01": { "label": "平常", "parts": [{ "romaji": "eyes_open" }], "blush": "03" },
    "02": { "label": "微笑", "parts": [{ "romaji": "eyes_open" }] },
    "03": { "label": "脸红", "parts": [{ "romaji": "eyes_open" }] }
  },
  "expression_sets": {
    "gentle": [{ "id": "01", "strength": 2 }],
    "happy": [{ "id": "02", "strength": 2 }, { "id": "01", "strength": 1 }],
    "shy": [{ "id": "03", "strength": 2 }]
  }
}
```

- `costumes` 是对象，键为服装 id，也就是 `portrait/` 下的文件夹名；`name` 是显示名称，`icon` 可省略。
  `sprites` 的键是表情编号，`file` 是该文件夹中的图片文件名，`width`/`height` 填导出结果的宽高。
- `faces` 为每个表情编号写中文 `label`。`parts` 可省略，每项为 `{ "romaji": "部件名" }`，换表情时优先选部件相近的；
  `blush` 可省略，指定好感度高时换用的脸红差分编号。
- `expression_sets` 按情绪（`gentle`、`happy`、`shy`、`tsundere`、`cool`、`sad`、`angry`）列出表情编号，
  `strength` 越大越优先。缺少的情绪退回 `gentle`，所以 `gentle` 最好写上。
- `costumes`、`faces`、`expression_sets` 必须都是对象。缺少任意一项，或把 `costumes` 写成数组，
  整个文件会被忽略，角色不显示立绘；图片不存在的编号会被跳过。

图片接口的 URL 带有文件版本参数。重新导出后，新加载的角色清单会使用新的 URL，
避免浏览器和预加载逻辑继续沿用同名旧 PNG。已经打开的网页需要重新加载角色或刷新页面。
