# 项目配置

本机统一用 `./scripts/py.sh`，它固定使用 `~/.venvs/ai-image-pipeline`，任何 worktree 都一样，不需要再进 `.venv-face`。

每个项目一份 `<名字>.json`。所有项目命令都通过同一入口：

```bash
cd ai-image-pipeline

./scripts/py.sh -m app project list
./scripts/py.sh -m app project status  --project 12.8
./scripts/py.sh -m app project stage   --project 12.8 --force
./scripts/py.sh -m app project scan    --project 12.8
./scripts/py.sh -m app project prepare --project 12.8
./scripts/py.sh -m app project generate --project 12.8 --ids 1,2,3
./scripts/py.sh -m app project finalize --project 12.8 --ids 1,2,3
./scripts/py.sh -m app project publish  --project 12.8 --ids 1,2,3

# 一步跑完 generate → finalize → publish
./scripts/py.sh -m app project run --project 12.8 --ids 1,2,3
```

每个项目独立进程、独立端口：

```bash
./scripts/py.sh -m app project serve  --project 12.8
./scripts/py.sh -m app project review --project 12.8
```

## 模式

| mode | 用途 | 流程 |
|---|---|---|
| `generate` | 正常项目：生成换衣图 + 本地换脸 | stage → scan → prepare → generate → finalize → publish |
| `repair` | 已有换衣成品，补换脸 | `refresh_faces.py` → `apply_face_refresh.py` |

## 字段

| 字段 | 说明 |
|---|---|
| `name` | 项目名；也是 `run/projects/<name>/` 的目录名 |
| `mode` | `generate` / `repair` |
| `config` | 引擎配置路径（模型、阈值、root 等） |
| `source` | NAS 源项目根目录 |
| `run_dir` | 项目运行目录，默认 `run/projects/<name>` |
| `review.port` | 该项目的审核台端口；每个项目要不同 |
| `face_name` | 引擎配置 `<名字>.config.json` 里的字段；人脸库目录名前缀。项目目录名和人脸目录名不一致时用（如 `君君项目` → `君君人脸图` 填 `君君`） |
| `options.face_python` | 人脸流程用的 Python，默认 `~/.venvs/ai-image-pipeline/bin/python` |
| `options.stage` | 传给 `stage_project.py` 的参数 |
| `options.scan_projects` / `scan_skus` / `scan_dates` | 限定扫描的项目/货号/日期；`scan_skus`、`scan_dates` 不写表示该项目下全部货号/日期，适合每天新增目录的正式项目 |
| `options.prepare` | 传给 `prepare_tasks.py` 的参数 |
| `options.generate` | 传给 `run_front_only_batch.py` 的参数 |
| `options.finalize` | 传给 `finalize_with_inswapper.py` 的参数 |
| `options.publish` | `apply_project` 可指定写回时用的项目名 |

### finalize 增强

`options.finalize` 支持：

```json
"finalize": {
  "face_mode": "front",
  "sharpen": "light",
  "gpen": false
}
```

- `sharpen`：`off` / `light` / `strong`，默认 `light`；`light` 是轻量脸部锐化，`off` 可显式关闭。
- `gpen`：默认 `false`；设为 `true` 时在换脸后做 GPEN 增强，固定 50% 原图 + 50% 增强。
- GPEN 模型默认路径：`~/.insightface/models/gpen_bfr_256.onnx`；可用 `gpen_model` 覆盖，模型文件不入库。
- GPEN 只处理正常换脸任务；`skip_face` 仍然直接复制原图。
- GPEN 权重是非商用授权，只用于内部验证；商用发布前需确认授权，或换用商用友好的 GFPGAN 1.4。
- 修改 `sharpen` / `gpen` 默认值后，已有 `final.jpg` 不会自动重跑；旧批次需要 `--force` 或新的 `--out-dir`。

`stage` 会把源目录规范化到 `<run_dir>/staging/<project_name>/`；引擎配置里的 `root` 要指向这个 staging 目录。旧项目（12.8/12.9）继续用 `layout: "legacy"`，没有迁移。

## 新目录布局（layout: project_date）

```text
AI 项目/
├── 固定资料库/
│   ├── 人脸库/<项目名>人脸图/          # 逻辑上一张正面脸；多张会告警
│   ├── 详情页/<项目名>详情页(模板).psd  # 每项目一份
│   └── 主图比例/{1比1,3比4,9比16}.psd
├── <项目名>/<日期>/<货号-颜色>/
│   ├── 模特图/
│   ├── 衣服图/
│   │   ├── 上装/{白底图,细节/<角色>}
│   │   ├── 下装/{白底图,细节/<角色>}
│   │   ├── 上身效果/                 # 只用于分析衣长/腰线，不进生成参考
│   │   └── 详情页信息.xlsx
│   └── AI成品/{成功对比图,人工审核,需二次调整,确认图}
└── 历史记录/                          # 忽略
```

墨镜：保留原图镜框，换镜片后的五官/肤色，结果进人工审核；普通眼镜或眼睛因其他原因不可见：保留原图遮挡物，不换脸。

引擎配置加两项：

```json
{
  "layout": "project_date",
  "fixed_library": "/Volumes/AI作图/内部项目/AI 项目/固定资料库",
  "face_name": "君君",
  "min_face_images": 1
}
```

`详情页信息.xlsx`（每货号一份）：

- A 列参数，B 列内容；
- `产品文案` → PSD `文案` 组里最长的文本层；
- `产品信息图` → 文字，按行 `【 颜色 】: ...`、`【 尺码选择 】: ...` 匹配 PSD 文本层；是图片则忽略；
- `尺寸图...` → B 列的截图（支持 WPS `DISPIMG`）；多张先上下拼成一张，再贴到 PSD `尺码表` 组。单张和多图都会按图片宽度自动加高尺码区，并把下方板块整体下移；无图货号保持原版式；空值保持 PSD 默认。

君君详情页模板 `固定资料库/详情页/君君详情页(模板).psb` 的对应关系：

| 数据 | 模板位置 |
|---|---|
| B2 产品文案 | `品牌理念` 组文字层，生成段落文本，字体 `AlibabaPuHuiTi_3_65_Medium` |
| B3 产品信息图 | 渲染成 1460×853 图片，放 `颜色信息/面料信息` 组 |
| B4/B5 尺寸图 | 上下拼成一张，放 `尺码参考` 组；单张/多图都按宽度加高 |
| 确认图第 1 张 | `模特展示1`（首屏） |
| 确认图第 2..N 张 | `模特展示2`..`15`；不足时隐藏多余槽位并裁掉空白 |
| `衣服图/.../细节` | `平铺展示1`..`4` |

君君页面较高：成品高度 ≤30000px 输出 `.psd`，超过 30000px 输出 `.psb`。模板和输出都会自动识别 `.psd` / `.psb`。

水印审计（先文本检查，只有 flagged 才进 `需二次调整/` 付图片编辑费）：

```bash
./scripts/py.sh scripts/confirm_workflow.py \
  --source "/Volumes/AI作图/内部项目/AI 项目/浪清/12.8测试" \
  --skus DA244q43205p --stage watermark-audit \
  --config projects/langqing.config.json

# 也审计 人工审核/；--dry-run 只看候选，不调用模型
# --include-review --dry-run
```

去耳饰逻辑已移除；`需二次调整/` 处理 `_AI_去水印`（API 图片编辑）和 `_AI_换人脸`（本地 inswapper_128，不走图片 API）。

详情页/主图比例：

```bash
./scripts/py.sh scripts/confirm_workflow.py \
  --source "/Volumes/AI作图/内部项目/AI 项目/浪清/12.8测试" \
  --skus DA244q43205p --stage detail --font "Alibaba PuHuiTi"

./scripts/py.sh scripts/confirm_workflow.py \
  --source "/Volumes/AI作图/内部项目/AI 项目/浪清/12.8测试" \
  --skus DA244q43205p --stage ratios
```

`--detail-template` 可覆盖项目详情页 PSD；`--font` 留给阿里巴巴普惠体，字体未安装时先传空字符串。

## 完整链路（新结构）

```bash
# 1) 换衣：只生成衣服/姿势/背景，不换脸
./scripts/py.sh -m app project generate --project langqing --ids 1,2,3
# 2) 本地换脸 + 最终 QC
./scripts/py.sh -m app project finalize --project langqing --ids 1,2,3
# 3) 写回货号 AI成品：pass -> 成功对比图；manual/skip_face/qc_unknown -> 人工审核
./scripts/py.sh -m app project publish  --project langqing --ids 1,2,3
# 停，等人工审核
```

`publish` 后任务保持 `NEEDS_REVIEW`，不会自动进 `确认图`。人工审核后：

```bash
# 4) 可选：水印审计，只把 flagged 图放进 需二次调整/
./scripts/py.sh scripts/confirm_workflow.py --source ".../浪清/<日期>" --skus ... \
  --stage watermark-audit --config projects/langqing.config.json
# 5) 处理 需二次调整/（去水印 / 本地换脸）
./scripts/py.sh scripts/confirm_workflow.py --source ".../浪清/<日期>" --skus ... \
  --stage second --config projects/langqing.config.json
# 6) 主图比例 / 详情页 / 切片
./scripts/py.sh scripts/confirm_workflow.py --source ".../浪清/<日期>" --skus ... --stage ratios
./scripts/py.sh scripts/confirm_workflow.py --source ".../浪清/<日期>" --skus ... --stage detail --font "Alibaba PuHuiTi"
./scripts/py.sh scripts/confirm_workflow.py --source ".../浪清/<日期>" --skus ... --stage slice
```
