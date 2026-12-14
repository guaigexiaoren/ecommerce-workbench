# 项目执行对话规则

本仓库是统一流水线代码。项目执行对话只跑项目，不改代码。

## 每次开始项目任务前必须做

1. 先暂停当前项目的流水线任务，确认当前 worktree 没有正在跑的 generate/finalize/second 进程；其他项目、其他 worktree 在跑不影响。
2. 在本目录运行：

   ```bash
   ./scripts/sync_baseline.sh
   ```

   脚本会：
   - 检查工作区是否干净；
   - 检查是否有流水线进程在跑；
   - 把当前 worktree 切到 `refactor/unify-projects` 的最新提交；
   - 打印当前提交；
   - 跑单元测试。

3. 如果同步失败，停止，不要继续跑任务。
4. 记录当前提交：

   ```bash
   git log -1 --oneline
   ```

5. 备份项目数据库：

   ```bash
   cp run/projects/<项目>/state.db \
      run/projects/<项目>/state.db.bak_$(date +%Y%m%d_%H%M%S)
   ```

6. 所有 Python 命令统一用：

   ```bash
   ./scripts/py.sh
   ```

## 代码和规范边界

- 项目执行对话**不改代码、不改通用规范**。
- 代码、通用配置、通用规范只在“统一改造对话”修改并提交。
- 项目差异只放在：
  - `projects/<项目>.json`
  - `projects/<项目>.config.json`
  - `run/projects/<项目>/`
- 不要为项目新建代码分支；项目窗口固定到统一提交即可。

## 标准执行顺序

```text
preflight → scan → prepare → generate → finalize → publish
→ 停，等人工审核
→ （人工通知后）watermark-audit → second → ratios → detail → slice
```

- 默认并发 4；`finalize` 是本地顺序执行。
- `publish` 后任务保持 `NEEDS_REVIEW`。
- 人工审核前不要跑 `second / ratios / detail / slice`。
- 失败重试统一由 `app/api88.py::paid_chat` 处理；超时默认不重试，批次层只重试快速、已知失败。

## 任务范围

- 每次只操作当前项目，不碰其他项目、其他 worktree、其他 `run/projects/`。
- 批量任务先验证 1 个任务，再跑剩余。
- 具体批次的项目/日期/货号/任务范围，以项目执行手册为准。
