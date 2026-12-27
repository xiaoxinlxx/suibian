# 焚绝_0921 项目长期规则

## 用户固定要求（必须遵守）
- **每次改动源码或日志后，都要同步到 GitHub**（仓库 `xiaoxinlxx/maple`，用 `tools/sync_github.py`，严格白名单模式：只传 src/web/tools/tests + config.json + logs 四类扩展名）。改完代码/日志 → 跑同步脚本 → 汇报 commit 链接。C-283 起生效。

## 项目约定
- 门禁三件套：`python -m unittest discover -s tests`、`node --check web/static/app.js`、`tools/scan_boundaries.py`（禁用模式扫描）。
- 单测基线（2026-12-07 C-296）：Ran 525 / OK（skip 7）。
- **改文档前先确认 C-/D- 最新编号**：`grep -o "^| C-29[0-9]" STATUS.md`、`grep -o "D-2[0-9][0-9]" DECISIONS.md | sort -u | tail`
  —— 多会话并行时同一个号可能已被占用（C-296 就是差点撞上已存在的 C-295）。
- 文档同步套路：STATUS.md 加 C-xxx 行 + 更新单测基线 → DECISIONS.md 加 D-xxx → HANDOFF.md 速览 → 工作区记忆每日追加。
- 版本号口径：每轮改动 = C-28x（实现）/ D-23x（决策）。
- 遥测节流惯例：观测类日志 2s 节流、try 包裹不影响决策；`[skill] 统计` / `[potion]` 等前缀。
- 测试桩惯例：`ControlWorker.__new__` 桩没有 `log` 属性，新增日志调用必须防御；`_update_params` 走真实 load/save_config，测试需 monkeypatch `RE.load_config/save_config`。
