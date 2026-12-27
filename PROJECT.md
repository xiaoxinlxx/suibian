# PROJECT.md — 项目目标、需求、验收标准与冻结项

> 项目代号：**焚绝_0921**（冒险岛类 2D 横版卷轴全自动挂机系统）（2026-11-29 更新：小地图红点识别、坐标链重标定、全图路径执行器）
> 基线版本：v1.0 ｜ 建立日期：2026-11-27 ｜ 维护人：项目所有者（YG）
> 关联文档：`参考/00_系统架构与数据流总览.md`、`参考/01`~`05`、`参考/08`、`参考/小地图显示不全情况的世界坐标转换伪代码.md`；参考源码包 `参考/无黄点的定位算法_no_minimap_with_101000000_assets.zip`；参考脚本 `边缘检测.rar`；外部训练套件 [YOLO_SUITE.md](YOLO_SUITE.md)（`C:\Users\56993\Desktop\LXX\YOLOtrain`）

---

## 1. 项目目标

构建一套**基于 YOLO 视觉检测 + 键鼠模拟**的全自动打怪系统，运行环境为**冒险岛单机版（v83 类客户端）**：不读内存、不注入进程、不修改游戏数据，只依赖屏幕像素与输入模拟。

> 技术路线（2026-11-27 修正）：怪物识别主线采用 **YOLO**；`参考/` 目录内是他人已验证成功的**模板匹配 + 小地图定位**方案，作为算法经验、参数基线与兜底参考，不直接等同本项目实现。
>
> 运行基线（用户确认，2026-11-27）：**冒险岛单机版**，版本与**冒险岛怀旧服国服**一致（具体版本数字待确认，见 `ENVIRONMENT.md` §3.1）；**窗口 1366×768**；首个职业 **冰雷法师（群攻）**；推理保留 **CPU 与 GPU 双后端**，本机无 NVIDIA 只跑 CPU，训练放到有显卡的机器。
>
> 客户端口径（2026-12-06 实测补充，C-273 / D-222）：
> - **测试客户端**（开发自测、散装 `.img`）：`C:\Users\admin\Desktop\TLZ\BeiDou_Shapes_v4_Release\BeiDou-Client` → `config.client_root`
> - **实际运行客户端（怀旧服，Unity）**：`D:\MXD\冒险岛online\mxdclassic`（`app.info = Nexon / 冒险岛怀旧服`），地图数据是 `WZJS` 二进制 —— **2026-12-06 已解码（C-276 / D-225），它是新地图元数据的唯一来源**
> - **正式服 V229.3（打包 wz，BMS 密钥）**：`D:\MXD\mxd`（2026-12-06 后被所有者清理，仅剩 `Launcher3Configs`；`config.retro_client_root = D:\MXD` 仍在，但读图请改走怀旧服）
> - 三者地图**不是同一版**（101000000 小地图：怀旧服 174×310 / 测试客户端 179×322 / V229 100×150），禁止互换。
> - **新增地图一律从怀旧服取**：`python tools/extract_retro_maps.py --source unity --map-id <ID>`（D-225）。
> （2026-12-06 迁移后更新：控制机为 **i5-12600KF + RTX 2060 6GB**，推理走 **DirectML**；游戏改由旧机承载，双机拓扑见 §6。训练仍在外部显卡机。）
>
> 数据与模型来源（2026-11-27）：训练集由外部 `WZ_YOLO_Generator` 从 WZ 精灵**合成**（1366×768，见 `YOLO_SUITE.md`，已确认为本客户端专用）；训练由 `YOLO_Trainer_Lab` CLI 完成；本项目只消费 `best.onnx` + `model_meta.json`。地图信息（平台/梯绳/传送门/刷怪点）与怪物各动作帧以本地 WZ 直读为准（D-029/D-030，`tools/export_mob_frames.py`）。

闭环链路：

```
截图 → 小地图定位（世界坐标） → 主视口人物识别/朝向 → 多尺度怪物识别/MOT 追踪
     → 平台梯绳拓扑建模 → A* 路径规划 → 战斗/巡逻状态机 → 键鼠动作执行 → 回到截图
```

阶段目标：

| 阶段 | 目标 | 状态 |
| :--- | :--- | :--- |
| G1 定位可用 | 任意分辨率/DPI 下小地图内框锁定 + 黄点亚像素提取 + 世界坐标换算 | 文档完成，代码落地情况待确认 |
| G2 感知可用 | 主视口人物定位、朝向翻转 <4ms、多尺度怪物识别单帧 <4ms | 文档完成，代码落地情况待确认 |
| G3 建模可用 | Foothold/梯绳聚类、动作边自动生成、平台级 A*、跨图传送门图 | 文档完成，代码落地情况待确认 |
| G4 决策可用 | 双层状态机 + 高优先级攻击中断 + 卡死脱困 | 文档完成，代码落地情况待确认 |
| G5 稳定挂机 | 长时间无人值守：断线重连、梯绳抓附成功率达标、无幽灵框空挥 | 进行中（梯绳主视口对齐设计见 `08`） |

---

## 2. 需求

### 2.1 功能需求

1. **自适应小地图解析**：支持 1~3 行标题栏、不同 DPI、不同分辨率；输出 `inner_box`、黄点归一化坐标、卷轴偏移 `(offset_x, offset_y)`，并判定小地图形态：`inner == WZ canvas`（±2px）为**整图缩略图**（`full_thumb`，纯线性换算，不做模板匹配），明显更小才是**滚动视口**（`scrolled`）。
2. **卷轴逆解**：超长/超高地图（小地图只显示局部）必须通过完整 Canvas 模板匹配逆解当前窗口全局偏移；整图缩略图则按 `world = dot × (W_wz/inner) − center − x_offset` 直接换算，`x_offset` 按图存于 `config.minimap_calibration`（C-187 / D-135）。
3. **世界坐标换算与吸附**：映射到 Foothold 世界坐标；站台吸附 `snapped_y = platform.surface_y_at(x) - 45`；梯绳吸附 `snapped_x = ladder.x`。
4. **水平滤波**：以 `InputAwareHorizontalKalman` 为主输出，把方向键推力作为控制输入，抑制小地图量化抖动（1 小地图像素 ≈ 15~40 世界像素）。
5. **主视口人物识别**：名字牌颜色指纹 + 多部件重叠聚类 + 多玩家防误认 + 攻击动作锁 + 多模态朝向判定。
6. **怪物识别与追踪**：SoBel 锚点特征、金字塔粗精双层匹配、NMS、MOT（EMA + 惯性外推）、最优目标锁定与防抖保持。
7. **拓扑建模**：解析 WZ/JSON 的 Foothold 与 LadderRope，生成 `DOWN_JUMP` / `JUMP_LEFT` / `JUMP_RIGHT` / `CLIMB_UP` / `CLIMB_DOWN` 动作边。
8. **路径规划**：带动作时间开销的平台级 A*；闭环巡逻路线自动生成；跨地图仅以 `type=2` 传送门为出口。
9. **决策执行**：`CombatFSM` + `PlatformPatrolFSM` + `PlatformTransitionState` 三层状态机；攻击盒内怪物触发优先级中断。
10. **健壮性**：防跌落刹车、卡死检测与逃逸、失败边惩罚绕路、F6 断线视觉识别与重连（密码用 DPAPI 保护）。
11. **可视化**：Tkinter 暗黑控制台 + 实时 HUD + 调试仪表盘 + 拓扑图渲染。
12. **无黄点定位（G5 延伸）**：小地图黄点不可用时的替代定位方案，独立于主线（见 `DECISIONS.md` D-008）。

### 2.2 非功能需求

- 视觉主线程 ≥ 60 FPS 流畅感知，控制决策 30~50 Hz。
- 单帧怪物检测耗时 < 4ms（条件：分辨率、硬件、是否 CUDA —— 报数时必须标注）。
- 线程安全：快照式消费（Snapshot Isolation），UI 线程与输入/OCR 线程隔离。
- 可复现：拓扑缓存落盘可重启恢复；参数与阈值集中可查。
- **定位连续**（C-298 / D-246）：`scrolled` 图在"低分但先验有效"（`0.46 ≤ score < min_score` 且
  `_last_offset` 有效）时必须放行（`degraded_reason="scrolled_low_score_prior"`），不得让
  `world_fn()` 因 `pid=None`（挂绳中）连续断档到上层规划超时；`score < 0.46`、`full_thumb`、
  无先验三种情形一律不放行。
- **起跳保守**（C-298 / D-246）：首次起跳且绳在头顶、现量世界残差 ≤ `max(10, walk_tol)`、本会话
  未抓空过 → **只许纯垂直 `↑+跳`**，禁止 `offset` 大斜跳；空中横向保持时长必须按目标横移量
  收口（≤24px → 0.08~0.13s，>24px → 0.14~0.20s），不得一刀切。
- **统计可信**：跨层执行的"边完成/边失败"必须与实际结果一致 —— 判失败的边不得记成完成
  （D-124 起由 `_fail_edge` 统一分流，`edges_done` 只在 `VERIFY` 命中目标平台时 +1）。
- **定位可信**：世界坐标冻结（角色在动、`world_x` 不变 ≥1.5s）必须被检测并重置小地图缓存；
  低置信的交叉验证结果不得直接写入快照（错坐标比缺失坐标更危险）。
- **双机边界可执行**（C-277 / `SKILL.md` Step 1）：运行时生产代码必须满足 —— 零本地 Win32 合成输入
  （`SendInput`/`PostMessage`/`SetCursorPos`/`keybd_event`）、零本地抓屏（`mss`/`BitBlt`）、
  零 `ReadProcessMemory`、SHM 严格 `create=False`、采集与视觉入口 `cv2.setNumThreads(1)`、
  HID 输出全部 `try ... finally: release_all()`。门禁 = `python tools/scan_boundaries.py`（8/8）+ `tests/test_boundary_scan.py`。
- 版本与备份：**源代码与运行日志**同步至 GitHub 仓库 `xiaoxinlxx/maple`（main）。
  **同步口径（D-245，2026-12-07 起）**：改一次 → 同步一次 —— 只要本轮改了源代码或写了 `logs/`，
  收尾立刻增量同步（只传改动文件）；`--full` 仅用于首次上传/远端被清空。
  **仓库白名单（C-283）**：`src/ tools/ tests/ web/ config.json logs/*.log|*.jsonl|*.md|*.json`。
  白名单外的素材与文档（五件套 md、`参考/`、原型地图渲染图、驱动 exe、精灵帧 png、录像、模型权重、
  `assets/maps/` 分图缓存）只留本地，不入库。

---

## 3. 验收标准

> 指标为文档既有承诺值；标注"待确认"的条目需补测后落数。

| 编号 | 验收项 | 标准 | 现状 |
| :--- | :--- | :--- | :--- |
| A1 | 小地图内框锁定 | 任意分辨率/DPI/标题栏行数下像素级命中，无浅色边框混入 | 文档承诺，实测数据待确认 |
| A2 | 黄点提取 | 亚像素重心稳定；低饱和抗锯齿/平台线粘连/特效遮挡下不丢点 | 待确认 |
| A3 | 卷轴逆解 | 局部小地图下 `(offset_x, offset_y)` 与实际滚动一致，无累积漂移 | 待确认 |
| A4 | 世界坐标精度 | 静态站立重复测量抖动 ≤ 1 小地图像素对应世界误差；梯绳中轴对齐后偏差 ≤ 1~2px | 目标值，实测待确认 |
| A5 | 朝向判定 | 翻转延迟 < 4ms；技能光效期间不误翻（攻击动作锁生效） | 目标值，实测待确认 |
| A6 | 怪物识别 | 单帧 < 4ms；受击闪白不丢目标；死亡怪不产生幽灵框（`obs_age <= 0.50s` 且 `consecutive_full_scan_misses <= 20`） | **YOLO 已落地**：真机 375 帧 miss_flicker 0.35%、blip 0.53%、stability 97.4；CPU 推理 36.8ms/帧（K=3 降频） |
| A7 | 拓扑生成 | 动作边覆盖全部可达平台对；隐藏 `type/pt=1` 与普通 `type/pt=2` 传送点正确渲染，`type=0` 出生点不作为可触发点 | 文档承诺，待复核 |
| A8 | 巡逻稳定性 | 指定平台集合可闭环巡航 ≥ N 分钟无卡死；卡死后能自动脱困（N 待确认） | 部分实测：`#6` 单平台 73s 连续巡逻 0 掉层 0 卡死（C-164）；N 仍待确认 |
| A9 | 梯绳抓附 | 抓附成功率达标（阈值待确认），失败可重试且不无限原地起跳 | 进行中 |
| A10 | 断线恢复 | 连续两帧登录参考图确认后自动重连并恢复状态 | 文档承诺，待复核 |
| A11 | 数据一致性 | 任意时刻战斗判定不使用过期观测；UI 不跨线程直接操作控件 | 需代码审查确认 |
| A12 | **响应性：无犹豫切换** | 攻击范围清空到开始巡逻位移 ≤ 50ms（下一控制 tick 即动），无 `sleep` 空窗 | 待建 |
| A13 | **响应性：目标粘性** | 双目标场景下，单次交战内目标切换次数 ≤ 1（不左右横跳） | 待建 |
| A14 | **响应性：卡死自恢复** | 巡逻停滞 1.0~1.5s 内自动触发跳跃/反向，恢复成功率 ≥ 99% | 触发已实现、**恢复不达标**：世界坐标被定位缓存冻结时 `走位停滞` 每 1.1s 重试但角色不动（实测 150s，C-163）；已加缓存重校验（D-123），成功率待复测 |
| A15 | **解耦验证** | 人为把 YOLO 推理拖到 200ms/帧，控制线程仍保持 ≥ 30Hz 按键节奏、人物不静止 | 待建 |
| A16 | **定位精度（本客户端）** | 世界坐标误差 ≤ 8px（对照平台表面/梯绳中轴） | **已达标（均值）**：5 点实测平均 **7.6px**、最大 12.8px（浮点质心 + 1x 匹配，D-024）；梯绳抓附仍建议叠加主视口伺服 |

---

## 4. 不能修改的内容（冻结项）

> 以下条目为项目基石，任何 AI 员工不得自行更改。确需变更必须由项目所有者书面决定，并在 `DECISIONS.md` 记录"变更前后 + 原因 + 影响面"。

1. **坐标系定义**：四个坐标空间（主视口 PX / 小地图内画布 PX / 小地图 Canvas PX / 物理世界坐标）的语义与原点定义，以及 `00_系统架构与数据流总览.md` 第 2 节的换算链顺序。
2. **绝对坐标基准**：小地图黄点为全局定位 ground truth；主视口只做微观视觉伺服对齐，不承担全局定位。
3. **攻击时效硬门控**：`obs_age <= 0.50s` 与 `consecutive_full_scan_misses <= 20`，不得放宽或绕过。
4. **快照式消费模型**：`CombatFSM` 只读不可变快照，不持有视觉线程正在写的变量。
5. **跨图出口语义**：`WorldRoutePlanner` 只把 `type=2` 传送门作为跨图出口。
6. **平台吸附公式**：`snapped_y = platform.surface_y_at(x) - 45`；梯绳 `snapped_x = ladder.x`（磁吸式中轴对齐）。
7. **拓扑缓存格式**：版本 2 JSON 的字段语义与失效条件（源地图 JSON / 标定文件 / WZ 签名变化即废弃）。
8. **原始样本**：`无黄点的定位算法_no_minimap_with_101000000_assets.zip`、`边缘检测.rar` 保持只读，不得覆盖、不得重打包回原位。
9. **参数基线文件**：`最佳生成器参数_best_generator_job_config_map103000805.json` 为**某一地图的实测最优参数存档**，不得当作全局默认值，也不得在未备份的情况下就地改写。
10. **文档基线日期**：各模块文档顶部标注的"文档同步基线"不得静默改动。
11. **`参考/` 目录只读**：8 份经验文档、源码包、地图素材与 `边缘检测.rar` 只作查阅与对照，不得改写、不得删文件、不得把参考代码整包搬进主线。
12. **YOLO 主线不退回纯模板匹配**：怪物检测以 YOLO 为主；模板匹配仅作对照/兜底/冷启动，切换需在 `DECISIONS.md` 立项。
13. **控制线程不得等待推理**：任何"等 YOLO 出结果再动"的实现视为缺陷（AGENTS §5.1、D-018）。
14. **巡逻不得以 YOLO 为前置条件**：走位/巡航只认小地图黄点 + 拓扑（D-021）。

---

## 5. 范围外（当前不做）

- 读内存、注入、改包、协议模拟等非视觉途径（与"纯视觉 + 键鼠模拟"定位冲突）。
- 除冒险岛类 2D 横版以外的游戏适配。
- 多开/集群调度、账号批量管理（未列入本项目目标）。
- 具体目标地图清单与挂机时长指标：**待确认**（目前仅有 map103000805 的参数存档线索）。

## 地图数据来源（C-248）

- **唯一口径（C-277 / D-225）**：离线缓存必须来自**怀旧服 Unity 客户端**（`StreamingAssets/aa/w` 的 `WZJS`），
  即 `_source=retro_unity`、`_source_path=unity:<id>`、文件内不写绝对路径。测试客户端散装 `.img` 与
  正式服 V229 打包 wz **只是备用取证源**，三者的 `miniMap` 口径不同，混用会直接算错世界坐标。
- 离线资产：`assets/maps_offline.json`（每图一条：footholds/ladderRopes/portals/mobs/npcs/miniMap） + `assets/map_name_index.json`（`{地图名: map_id}` 反查表）。
- 新图接入：`python tools/extract_retro_maps.py --source unity --map-id <ID>`（支持 `--map-name 关键字` / `--all --limit N`；默认 `--merge` 合并并保留手动标定，`--overwrite` 强制覆盖）。
- **口径复核（改缓存后必跑）**：`python tools/diff_map_sources.py --all-cached` → 期望 5/5 一致；`run_grind` 遇到非 `retro_unity` 来源会打警告并给出重导命令。
- 图形入口：控制台「⑤ 怀旧服地图提取」（`tools/grind_ui.py`），目录记住在 `config.json.unity_client_root`（怀旧服）/ `retro_client_root`（V229 备用）。

## 资产目录约定（C-278 / D-227，C-279 / D-228）

> 可移植性：所有路径都相对工作区，`config.json` 里只存**相对路径**，不出现盘符或本机绝对路径。

- **多角色**：`assets/players/<角色名>/` —— `player_nametag.png`（必需，本端实机裁图）、
  `hat_left.png` / `hat_right.png`（建议）、`best.onnx`（**人物模型唯一存放处**，C-279 起）、
  `profile.json`（可选：`job` / `player_hat_to_feet` / `note`）。
  网页「玩家角色预设」下拉 = `config.player_profiles` ∪ 目录扫描；**只认带铭牌模板的目录**。
  模板与「端 + 角色名」强耦合：改名/换号必须重裁。
  `models/player/` 已删除（旧 8maps 权重对本端零检出，墓碑见 `logs/model_migration_20261206.md`）；
  `config.player_model_path` 留空 = 不再有全局兜底，角色没有 `best.onnx` 就只走铭牌。
- **地图缓存**：`assets/maps/<mapId>.json`（分图，**本地生成、不入库**）优先，
  `assets/maps_offline.json`（聚合基线，入库）兜底；分图损坏静默回退聚合。
- **野外图过滤**：`--field-only` = footholds + 小地图 + 刷怪。怀旧服 WZJS 目前只能给 `life` 条目数
  （值区未解码），所以城镇也会命中——属已知限制（D-227），不得据此宣称"已识别刷怪点"。

## 遥测与状态条约定（C-280 / D-229）

> 网页要看"机器人真正在看的画面"，但不能让网页拖慢主循环，也不能在没人看时白画。

- **三个旁路文件**（全部在 `logs/`，路径写进 `config.live_telemetry`，**只能是仓库相对路径**，运行期按工作区根展开）：
  | 文件 | 生产者 | 消费者 | 节拍 |
  | :--- | :--- | :--- | :--- |
  | `live_telemetry.json` | `run_grind` | 网页服务 | `hz=5`，`stale_sec=3` |
  | `live_preview.lease` | 网页服务（每次 `/api/frame` 续租） | `run_grind` | TTL `2.5s` |
  | `live_preview.jpg` | `run_grind`（**仅租约有效且未 override**） | 网页服务 | `hz=6` |
- **原子写**：先写 `.tmp` 再 `os.replace()`；读侧遇到缺失/截断/过期一律当"没有遥测"，**不抛异常**。
  （这三个文件已进 `.gitignore`，不进库。）
- **零空闲浪费**：主循环里 **先** 判 `lease.due(now)`，**后** 画标注帧 + 编码 JPEG。
  没有网页时只剩一次几十字节文件读；有测试锁死这个先后顺序（`due()` 行号必须在 `encode(` 之前）。
- **标注帧复用桌面那一套**：`live_preview.jpg` 由 `src/vision/debug_overlay.py` 的 `draw_debug()` 生成
  （攻击盒 / 后手盒 / 怪物框 / `fence_lo|fence_hi` / 屏蔽区 / 定位点），与 `--preview` 同源，
  避免网页和桌面两套画法互相打脸。缩放 `scale=0.75`、`quality=70`（1366×768 → 1024×576 ≈ 77KB / 13ms）。
- **回落**：网页只在「遥测未过期 + JPEG 新鲜（`max(0.35, 2/hz)`）」时转发主程序帧，否则回落自带抓屏，
  主程序没跑时行为与以前完全一致。`override_active` 时预览与喝药**都停**。
- **EXP OCR**（`config.status_bar_ocr`）：独立 daemon 线程，默认 `hz=1.0`，只读当前帧（帧龄 > `max_frame_age_sec=0.5` 跳过），
  **只认 EXP 行**（`ocr_hp_mp=false`），入口 `cv2.setNumThreads(1)`。
  `roi` 优先用配置值（1366×768 标定 `(460,726,520,42)`），缺省时由 `status_bars` 的 hp/mp/exp 三矩形并集推导
  （上扩 44 / 下扩 14 / 左右 10），并带 `frame_w/frame_h` 供换分辨率等比缩放。
  整图兜底 OCR 由 `full_ocr_fallback_sec=30` 限频；连续 `max_fail=5` 次失败置 `ok=false + reason`，**不编造 0**。
- **经验三指标**：`total_gain`（本次总经验）、`avg_exp_per_hour`（全程平均）、`realtime_exp_per_hour`（滑动窗口，默认 300s）。
  窗口**只保留窗口内样本**，不足 2 个才借一个更早锚点；跨度小于 `min_span_sec=5s` 一律返回 `None`。
- **喝药保护**（`config.grind.potions`）：`eval_hz=10` 的纯逻辑层，依次过 `override` → `dead` → 快照过期 → 通道异常四道闸；
  通道连续 `anomaly_frames=5` 次异常悬挂、连续 `recover_frames=3` 次正常恢复；`dry_run` 只写 `[potion][dry]` 日志不按键。

---

## 6. 运行拓扑（双机，C-271 / D-219；C-299 / D-247 增硬件 HID 输出；C-300 / D-248 增 UVC 采集卡帧源）

> 2026-12-06 起：旧电脑**只作纯游戏主机**（不安装本项目代码、不跑控制台），新电脑作**开发 + 控制运行机**。
> 2026-12-07 起输入侧多了一条**纯硬件**路径：控制机串口 → ESP32-S3 → USB HID → 游戏机。
> 2026-12-08 起画面侧新增 **Route 1 USB HDMI 采集卡直连**（`UvcFrameSource`），配合 `SerialHidSink` 实现**游戏机侧零软件**的纯硬件双机拓扑。

```
[游戏机 旧PC]                                     [控制机 新PC]
 客户端 1366×768                                   ├─ Route 1（纯硬件，游戏机零软件）：
   ├─ HDMI ──▶ USB 采集卡(DirectShow) ─────────────┼─▶ UvcFrameSource ──▶ RemoteScreenCapture ──▶ VisionWorker
   └─ (备用) host_agent.py ── 帧(JPEG/TCP 8765) ───┴─▶ TcpFrameSource ──┘
                                                      ControlWorker ─┐
                                                                     ├─ TcpHidSink ──▶ 游戏机 agent 注入
                                                                     └─ SerialHidSink ─串口921600─▶ ESP32-S3
                                                                          └─ USB OTG HID ──▶ 游戏机（键盘+鼠标）
```

- **三条帧来源互斥**（`config.capture_source` / `--capture-source`）：`local`（本机窗口抓屏）、`tcp`（游戏机 agent 拉帧）、**`uvc`（USB HDMI 采集卡 DirectShow 直连，`UvcFrameSource` + `RemoteScreenCapture`，支持 `crop=(x,y,w,h)` 与断线自动释放重连）**。`uvc` 与 `tcp` 一样跳过本地 `WindowManager` 与 `ScreenCapture`，退出时在 `finally` 中 `close()` 释放采集卡并 `release_all_keys()`。
- **三条键鼠出口互斥**（`config.input_sink` / `--input-sink`）：`local`（本机驱动）、
  `tcp`（游戏机 agent 注入）、**`serial`（ESP32-S3 硬件 HID，固件 `firmware/esp32s3_hid/`）**。
  `serial` 与 `tcp` 一样跳过本地窗口绑定与 UIPI 检查。
- **串口 HID 的硬约束**：OTG 口只开 HID（无 CDC/MSC）；串口 **DTR/RTS 必须保持释放**
  （否则 ESP32 两管自动复位电路会把芯片按进下载模式）；固件 **1500ms** 看门狗无指令即全松。
- **UVC 采集卡硬约束**：独立守护线程拉帧并复用 `LatestFrame` 丢旧留新（`read()` 永不阻塞）；入口必须 `cv2.setNumThreads(1)`；断线/无信号重连期间清空最新帧使 `read()` 返回 `None`；支持 `auto_crop` 首帧自动定位游戏客户区框（`detect_game_client_rect()`，纯 OpenCV/NumPy 免疫游戏窗口位置变化与彩色壁纸，默认 `config.uvc.auto_crop=true`）、手动 `crop=(x,y,w,h)` 兜底与 `output_size=(w,h)` 还原（`--uvc-output-size 1366x768`）；严禁任何本地抓屏 API（`BitBlt`/`mss`/`ImageGrab`）。
- **接管低功耗休眠与点按脉冲闭环（C-301 / D-249，对照 `SKILL.md` Phase 1/2/6）**：小游戏高优接管期间，`ControlWorker._poll_override` 同步暂停 `VisionWorker`（转发至 `UvcFrameSource`/`TcpFrameSource.set_paused(True)`，不关闭采集设备、`stalled=False`、`capture_fps=0.0`）与 `StatusOcrWorker`（不累计假失败）；接管结束自动恢复并清空陈旧脉冲。横向短点按（≤250ms）经 `KeySink.consume_tap_impulse` / `VisionWorker.record_tap_impulse` 原子注入 `MinimapLocator.apply_tap_impulse`。
- **高优接管 TCP 服务端 + 1D 扫描线群攻站位 + Web 双机配置卡片（C-302 / D-250，对照 `SKILL.md` Phase 5/6/7）**：
  - `src/net/override_server.py` 提供仅绑 `127.0.0.1:24910` 的明文 NDJSON TCP 接管通道（拒绝非回环、`TCP_NODELAY=1`、`px_to_hid16`、60Hz 最新优先合并 `KvmOverrideMover`、`start` 抢占递增 `session_seq`、30ms TTL 看门狗与断线 `finally` 自动全松并恢复主循环）；
  - `src/engine/skill_select.py::find_best_aoe_stand_x()` 以 $O(N \log N)$ 一维扫描线求最大群攻命中簇站位并接入 `ControlWorker` 的 `approach_for_aoe` 分支；
  - `web/static/index.html` 与 `web/static/app.js` 在「视觉与按键」页新增「双机采集与硬件输出」卡片，可视化读写 `capture_source/input_sink/uvc/serial`。
- **采集卡快速排查工具**：只读 `tools/probe_uvc.py` 枚举 DirectShow 设备、测实测 FPS 并自动推荐去黑边 `--capture-crop`。

- **为什么不用共享内存**：SHM 只在同机进程间有效，跨机必须走网络或采集卡。
- **"游戏机零残留"的边界**：Route 1（`--capture-source uvc --input-sink serial`）下游戏机侧**零本项目软件**（只接 HDMI 线与 ESP32-S3 USB OTG）；若走 TCP 帧源/HID，则游戏机上仍需单文件 `host_agent.py`。
- **安全阀**：HID 通道断线重连后、或指令队列积压 > 1.0s，一律先 `RELEASE_ALL` 再继续；
  绝不允许方向键卡在按下状态（那会让角色一直撞墙）。
- **默认仍是单机**：`config.capture_source=local` / `input_sink=local`。切双机 = 改这两项 + `uvc`/`serial`/`net`
  （`web/runtime_engine.py` 启动 `run_grind.py` 时通过 `build_dual_machine_args()` 透传双机参数；CLI 也可用 `--capture-source uvc --input-sink serial` 显式覆盖）。
- **纯硬件双机真机击杀 + EXP 闭环 + 魔法密林 4000px 超高图登顶 `#85` 实测通过（C-303~C-305 / D-251~D-253，2026-12-08）**：
  - 采集端：`index=0` 实测 **1920×1080 @ 60 FPS**（MJPG）；游戏机切 1920×1080 后实测 `crop=[345,208,1229,768]` + `output_size=[1366,768]`（Y 轴 1:1，X 轴由 0.90× 还原，已写入 `config.uvc`），单帧定位分 `0.826`、人物 YOLO `0.919`、血蓝条 `98.2%/98.8%`；
  - 键鼠端：ESP32-S3 在 `COM3 @ 921600` 握手 `ID=OK ST=OK PONG=OK` 且 **`mounted=1`**（游戏机识别为 Dell KB216 HID 键鼠）；
  - 60s 战斗实跑（[grind_20261208_193508.log](file:///c:/Users/admin/Desktop/TLZ/The_Hand_of_the_Discussion_Group/logs/grind_20261208_193508.log)，104040000 射手训练场Ⅰ，带 `--preview`）：`视觉帧=2714`（**45.2 FPS**）、`定位失败=0`、`动作=230`、控制 tick 均值 `1.21ms / P95 2.02ms (>30ms=0/261)`、MP `98.8%→74.9%`、EXP OCR `250475 → 250564`（**`total_gain=+89`**，`5380 EXP/h`，`ocr_ms=1.2ms`，`samples=55/61`）；
  - 超高纵向滚动图寻路一次性登顶实跑（C-305~C-306，101000000 魔法密林 `#3 → #85`，垂直跨度 4083px）：按 `SKILL.md` Phase 2 §2 为 Unity alpha 裁边小地图补齐 `2^mag` 严格换算 + 自动裁边原点恢复（`trim=(3.0, 9.0)`）并叠加 `auto_crop=true` 首帧自动找游戏框（`crop=(347,208,1227,767) → 1366×768`）；实跑 [grind_20261208_212026.log](file:///c:/Users/admin/Desktop/TLZ/The_Hand_of_the_Discussion_Group/logs/grind_20261208_212026.log) **一次连续登顶 `#3 → #85`**（用时 `223.1s`、23 步、`8489 帧`、**`定位失败=0`**、`慢路径占比=0%`、`PathFSM ok=True`，终点稳站 `#85` 中央 `(-232,-3731)`）。
  - **待确认**：长时间（5~10 分钟）带怪图的连续跨层/喝药稳定性，以及 `OverrideServer` 小游戏接管实机联调。

## Web 地图选择约定（C-288 / D-236）

> 操作员不该背地图编号：网页选择器负责「找到图」，但**编号仍是唯一硬通货**。

- **数据源**：`GET /api/maps` 返回 `[{id,name,street,street_src,has_model}]`，由
  `src/vision/offline_maps.py::list_offline_maps()` 生成——只读 `assets/maps/*.json` 的文件名与
  `name`/`streetName` 字段、聚合 `assets/maps_offline.json` 的键、以及 `assets/map_name_index.json`。
  **禁止**为了这张清单构造 `UnityMapReader`、解析 foothold、或 `b64decode` `miniMap.canvas`。
- **名字口径**：中文名来自名表；`Map_<id>` / `UNITY` 是导出占位，一律当"没有"。
  地区名优先真 `streetName`；没有则按「区域城镇 id」（`211040000 → 211000000`）推定，
  返回 `street_src="town"`，前端显示「·推定」——**推定值不许当事实写进文档或日志**。
- **交互口径**：`#inMap`（总览）与 `#topoMap`（拓扑）是同一个可搜索组合框的双实例；
  选中项只回填**纯 `map_id`**，`btnStart` / 载入地图 / `custom_fence_bounds` 一律经
  `mapIdFromInput()` 解析；纯数字输入原样保留，允许尚未导出离线数据的新图直接跑。
- **防覆盖**：`APP.mapTouched` + `document.activeElement` 为真时，`pullState` 不得改输入框；
  `#topoMap` 只在自己"空"或"原本跟着后端"时才跟随运行图（允许临时看别的图）。
- **一致性**：选中/切换时 `#inMap`、`#topoMap`、`#pillMap` 三处同步；`set_map` 与 `_start`
  都会把 `map_id/map_name/map_street` 写进 `state`；`map_name` 查不到就留空（前端显示编号）。


## 攀爬/崖边/定位/规划四条硬约定（C-289 / D-237）

> 魔法密林（101000000）实测：越扫越远、贴边掉空、100% 慢路径、边缘连跳长链。
> 这四条是"不许再退回去"的底线，改相关模块前先读。

- **扫绳方向必须带语义**：`RECEDE` 若是因为残差大而"朝绳单向走近"（`_scan_toward_rope=True`），
  起跳就必须**继续朝绳**，严禁按 `_scan_prev_dir` 反向抛物线 —— 那是把刚走近的位移原地抵消。
  只有"小残差交替微扫"才允许反向横穿绳轴。连续两轮 |resid| 单调增大 >90px 直接 abort 交回 PathFSM。
- **崖边安全距是硬门控**（`SKILL.md` Phase 3 的 8.5~11.5px）：`aim` 方向剩余台面 ≤8.5px 时
  **不得**按同向方向键（预压 50ms 也能把人推下去）；已在沿外（≤0）先向台内退 80ms，
  退不了就 `_fail_edge`，绝不"再点一下试试"。
- **丢坐标不许原地罚站**：RECOVER 期间世界坐标连续丢失 >4s → 清 locator 快路径缓存
  （`reset_fast_path()` 连 `_last_scale` 一起清）→ 朝 home 中心轻点 150ms + 停稳 0.4s →
  最多 3 轮后 5s 冷却。禁止无限 `世界坐标丢失，等待恢复`。
- **快路径阈值分级，不搞一刀切**：`scrolled` 才降（0.62→0.57，需已有连续 fast 轨迹）；
  观测框顶到画布左右尽头再降到 0.52；横移超过半个搜索窗时不降（那是"锁到别处"的形态）。
- **连跳风险要计价**：目标宽 <70px 且贴地图 X 极值的窄台，连续水平跳 ≥3 步加罚 3.0s；
  走路速度恒 125×`movement_speed_percent`，**不得**因为启用瞬移就按 250 算（重复计价）。


## 瞬移与脱困的硬约定（C-290 / D-238）

> 这两块都出现过"日志说做了、其实没做"的问题，所以写成可检查的底线。

- **cfg 口径只能有一个**：`ControlWorker` 收到的是**扁平 `grind` 子字典**（`run_grind` 传 `dict(cfg["grind"])`）。
  读配置一律走 `_cfg_section(name)`，禁止再写 `self.cfg["grind"]`（那是 C-265 瞬移从上线起就没生效的根因）。
- **瞬移只有一个开关**：`config.grind.teleport_enabled`（默认 true）+ CLI `--teleport/--no-teleport`（三态，不传跟随 config）。
  关闭时：`PlatformGraphBuilder` 不生成 `TELEPORT_*` 边、`PathFSM._teleport_ready()` false、`_teleport_cfg()` 返回 None。
  **不得**用职业名当开关（`job == "ice_lightning"` 已移除）；无瞬移职业要么关开关，要么留空 `teleport_key`。
- **脱困脉冲必须真的按住**：`world is None` 分支在 `_world_escape_release_at > 0` 期间**禁止** `_release_moves()`
  （否则日志写 150ms、实际 20ms，属虚假遥测）。纵向键（up/down）由 `_world_escape_keys` 自己记账并松。
- **挂绳时纯横向无效**：脱困动作必须包含"方向+跳"或 `up`（脱挂）。任何"只发方向键就想离开绳子"的实现都视为缺陷。
- **快路径阈值不能要求"先有连续命中"**：scrolled 下慢路径成功即置 `_fast_warm`，首帧就能用放宽阈值；
  横移 > `MATCH_WINDOW/2` 时仍回严格值（那是"锁到别处"的形态）。

## 瞬移方向键 / 地图记忆 / 爬绳连赌的硬约定（C-291 / D-239）

> 这三条都是"日志显示做了、实际没做"或"同一姿势重复赌"的高发区。

- **`TELEPORT_UP` / `TELEPORT_DOWN` 必须 `dir + teleport`**：先 `key_down("up"|"down")`，再按瞬移键，
  stage 2 一起释放（`SKILL.md` Phase 1 的原子组合）。**只按瞬移键不按方向 = 原地空按**，
  实机表现为 `落点不符 … Y幅度=0px`。新增/修改瞬移相位时必须同时覆盖四个方向。
- **垂直瞬移的拓扑门控**：起止平台在 `trigger_x` 处要有足够重叠安全区
  （长平台分支 ≥24px；节点级 ≥40px 且 `trigger_x` 双向留 12px），且基础 cost 必须**高于** `JUMP_UP`(0.55)，
  否则 A* 会在"跳得到"的情况下乱切瞬移（瞬移带冷却，落点是点对点，更硬）。
- **上次所选地图记两份**：后端 `config.last_map_id`（`set_map` / `_start` 落盘，重启恢复）+
  前端 `localStorage: maple_last_map_id`（只存这一条 UI 偏好）。前端回填**只在输入框为空且未聚焦**时发生，
  绝不覆盖正在进行的搜索。落盘一律用**整份配置**，禁止拿 `RuntimeEngine(cfg=部分字段)` 的字典直接 `save_config`。
- **同一姿势不许连赌**：上一轮是纯垂直 `↑+跳`、本轮又抓空且世界残差变化 ≤4px → 必须换成交替抛物线（≥30px 横穿绳轴）。
- **`rope_above=None` 时 60% 不算到顶**：无视觉绳列时须 ≥`span*0.80` 才允许按停滞认到顶
  （跳跃本身 ~80px，短绳 60% 会在地面罚站）；`rope_above=True` 仍继续按住 ↑。
- **踏出前必须量台沿**：`_tick_verify` 切 `STEP_OFF` 前算 `step_dir` 方向余量，<25px 轻踏 0.05s、<8px 跳过踏出。
- **崖边越界先走回去，WALK 停滞先换路**：`_edge_room≤0` 且内侧 ≥20px → 回 `WALK`（上限 2 次）而不是 `_fail_edge`；
  WALK 连续停滞 3 次且距目标 >120px → 提前 `PLAN`（按边计数，上限 2 次）。

## 记忆首帧 / 停滞计时 / 瞬移物理上限 / 台沿位置的硬约定（C-292 / D-240）

- **前端"记住"必须赢在首帧**：`pullState()` 里先 `maybeRestoreMapMemory(st)` 再 `syncMapInputs()`。
  反过来（先 sync 后 restore）→ 后端默认值先填满输入框，restore 看到"非空"就跳过，记忆失效。
  已提交但后端未回显的窗口用 `APP.mapPending` 挡，别让旧快照盖回来。
- **`syncMapInputs()` 只在"输入框空 / 后端确实换图 / 正在运行"时覆写**；`prevMapId` 为空
  （第一份快照）一律按"没换图"处理。
- **停滞计时永远独立于 `st.last_progress`**：那个字段会被多处（尤其"60% 兜底"分支）主动刷新，
  拿它判停滞等于自己给自己续命。要判"人没在动"就单独记 `wy` + 锚点 y。
- **`rope_above` 绳列匹配容差 ≥28px**（小地图一档 16px，斜跳后差半档是常态）。
- **垂直瞬移跨度封顶 `min(配置, 145px)`**，起跳/落点投影必须距平台两端 ≥15px；
  施法时序是"方向预压 40ms → 瞬移键 80ms → 先松瞬移键再松方向键"。失败 +30s 加罚。
- **台沿一律用 `_eff_wx`（滞后补偿）判**，别用观测 `wx`：真实位置超前 ≈14px，
  用观测值永远差半格。
- **`_walk_reversal_commit` 的越界拦截必须放在 `_room >= 10` 之前**：越界时 `_room` 为负，
  先返回 False 就永远走不到拦截；量余量要按**起跳方向**单独算，不能取两侧最小值。

## 点击拟人化 / 接缝合并 / 绳列兜底 / 瞬移硬惩罚的硬约定（C-293 / D-241）

- **本地鼠标点击一律走"相对分段 + 缓动"，不用一步绝对瞬移**：`click_client()` 内部
  `GetCursorPos`（只读）→ 抖动（夹客户区）→ `MOUSE_MOVE_RELATIVE` 多段 → 停顿 → 按下。
  **禁止**为此引入 `SendInput` / `SetCursorPos` / `mss` / `ReadProcessMemory`
  （`scan_boundaries` A/B/C 类会直接判定失败）。拿不到光标位置才退回 `move_to_screen()`。
- **驱动能力差异要显式兜底**：`click_client(x, y, humanize=...)` 是本项目扩展签名，
  老驱动（Win32）不接受 → 调用方必须 `try: ... except TypeError: clicker(x, y)`
  （已封装为 `GrindBot._click_client_humanized()`）。总开关 `config.click_humanize`。
- **平台边界一律用"合并接缝后的联合区间"**：`_plat_bounds()` / `_plat_x_range()` 共用
  `_merged_bounds()`；合并条件是 `seam_peers` 命中 **且** 接缝表面高差 ≤56px。
  只取单节点 `[x_min,x_max]` 会把斜坡接缝当台沿 → 提前松键 / 反向扫绳 / 原地打转。
- **斜坡上的落差取大的**：站立抓判据用 `_conservative_gap()`（`max(surface(wp[0]),
  surface(rope_x)) - bottom_y`）；起跳偏置优先**高坡侧**（`_higher_side()`）。
  取偏小的落差 = 把"必须跳"判成"站着抓" = 按住 ↑ 三秒 `rise=0px`。
- **踏出方向靠前馈**：`_start_climb()` 写 `rc.hint_dir`（下一段路线方向），爬升结束清空。
  禁止依赖"朝平台中心"当兜底方向。
- **斜坡 `JUMP_UP` 的内缩要复核**：三条同时成立才挪起跳点（表面下移 >20px、抬升
  ≥0.85×`peak_height()`、距台沿仍 ≥12px）；平地不动，别为几像素牺牲跳距。
- **`TELEPORT_UP` 累计失败 ≥2 次 = 这个位形物理不可达**：冷却窗内 `+2000s` 重罚，
  过期回落 120s。只针对 `TELEPORT*_UP`，`JUMP_UP` 不受影响。
- **单测不许写仓库配置**：任何 `command("start")` / `set_map` / `set_skill` 路径都会
  `load_config → save_config`。测试必须 monkeypatch `load_config/save_config`（内存口径），
  跑完核对 `config.json` 哈希不变（C-293 就是在这里抓到 `reach 320→150` 的）。

## 点击限速 / 闭环微调 / 焦点点击非阻塞的硬约定（C-294 / D-242）

- **鼠标相对移动一律受"瞬时速度上限"约束**：`plan_relative_moves()` 的总耗时
  `total ≥ 1.5·dist/MOVE_MAX_SPEED_PX_S`（smoothstep 导数峰值 = 1.5·dist/total），
  且每一段还要夹 `delay ≥ 段长/peak`。**禁止**回到"所有距离一个固定时长/固定段数"，
  1200px 给 0.35s 等于 5143 px/s（实机 `grind_20261207_172043.log` 的起点）。
- **分段数按距离算**：`steps = clamp(ceil(dist/MOVE_MAX_STEP_PX=32), 8, 48)`。
  `MOVE_MAX_STEP_PX` 是**平均**单步上限，缓动峰值段 ≈1.5 倍（38 段走 1200px → 峰值 47px）。
- **主段之后必须闭环微调**：残差 >3px 且 ≤48px → 用 420px/s 限速补 ≤2 次；
  **>48px 必须放弃**（不是加速度问题，追着跑就是死循环）。修正失败不回退绝对移屏。
- **`_click_game_view()` 必须非阻塞**：主环只记账 + 推 `focus_settle_until`，
  真正点击交后台单线程（队列容量 1，连续请求合并）。**禁止**在控制环里
  `time.sleep(任何值)` 或同步做拟人分段移动。
- **重复点击必须有冷却**：`focus_click_cooldown_sec`（默认 9s）。`_check_stuck` 可以
  每次卡死都请求，但冷却由 `_click_game_view` 单一出口把关。
- **焦点窗口内禁止发移动键**：`_focus_click_busy` 或 `now < focus_settle_until` 时
  `_hold_dir` 直接返回（不留 `_held_dir` 假状态）；`_release_moves` 的松开不受限制。

## 点击包的标志位 / 自动点击开关的硬约定（C-296 / D-244）

- **左键/右键包只能带"相对"标志**：`state=MOUSE_LEFT_DOWN/UP` 的包一律
  `flags=MOUSE_MOVE_RELATIVE, x=0, y=0`。**严禁** `MOUSE_MOVE_ABSOLUTE` —— 不带
  `MOUSE_VIRTUAL_DESKTOP` 时 x/y 是 0~65535 归一化全屏坐标，`(0,0)` = 屏幕左上角，
  驱动会在按键同一包里把光标瞬移过去（实机"鼠标飞走"Bug）。
  绝对移屏只有 `move_to_screen()` 该用，且必须带 `MOUSE_VIRTUAL_DESKTOP`。
- **"本进程是否允许碰鼠标"由配置决定，不由代码默认拍板**：`grind.focus_click_mode`
  = `off`（默认）/ `startup` / `auto`。**非法值一律回落 `off`**（宁可少点一次）。
- **`off` 模式的早退必须在 `_click_game_view()` 第一行**：不 `getattr(driver, "click_client")`、
  不起后台线程、不推 `_focus_settle_until`（推了会白阻 0.25s 方向键）。启动提示**只打一条**。
- **`startup` 模式用 `_focus_click_boot_done` 一次性记账**：不要靠 `reason == "启动"` 字符串
  判断（`_focus_if_needed` 是唯一启动点，但 `_check_stuck` 也可能先到）。
- **死亡复活的"确定"不属于这个开关**：它是业务必要动作（不点永远卡在死亡界面），
  必须保持可用，别因为"怕抢鼠标"把它一起关掉。
- **回归测试必须覆盖"点击路径无绝对包"**：`HumanizedClickTest.test_a10` 会遍历
  `humanize` 两态的所有鼠标包，出现一个 `MOUSE_MOVE_ABSOLUTE` 就红。

## 地图记忆的唯一真值口径（C-295 / D-243）

- **输入框不许写死任何地图编号**（尤其 `#topoMap` 的 `value="211040000"`）。
  HTML 里的默认值会被 `syncMapInputs` 的"用户在拓扑页选了别的图"保护当成用户输入，
  记忆值永远填不进来 —— 这是"后端明明对、页面却显示结冰的平原Ⅱ"的根因。
- **`maple_last_map_id` 只记"运行图"**：由 `applyMapPick`（选图）与 `#btnStart`
  （开始运行成功）写。**「载入地图」不写** —— 载入拓扑只是看，不等于选运行图。
- **真值优先级**：后端 `config.last_map_id` 若非兜底默认（`MAP_FALLBACK_ID`）→ 它赢，
  并反过来纠正浏览器里的旧记忆；只有后端等于兜底默认时，才允许浏览器记忆赢（C-292 场景）。
  `MAP_FALLBACK_ID` 必须与 `web/runtime_engine.py` 的 `or "211040000"` 一致（有测试比对）。
- **运行中一律不动**：`st.running` 时以实测地图为准，既不改显示也不改记忆。
- **首帧必须对齐输入框**：`maybeRestoreMapMemory` 在 `id === backId` 时也要
  `restoreRememberedMap(true)`（`mapInputBusy()` 时让位）。这是唯一能安全强写的时机。

## `run_grind` 扁平 `grind` 配置组装约定（C-290 / C-307 / D-255）

- `ControlWorker` 接收的是扁平的 `grind` 子字典而非完整 `config.json`；任何 `ControlWorker` 依赖的顶层配置节（当前为 `physics` 与 `skills`）必须经 `tools/run_grind.py::assemble_grind_config(cfg)` 通过 `setdefault` 显式挂入，不得静默漏传导致回退到 `grind.attack_key` 或 `0` 瞬移距离。

## EXP 经验收益统计的离群与回卷硬约定（C-308 / D-256）

- `StatusBarReader.parse_ocr_lines` 严禁在缺少 `[` / 空白分隔符时对粘连数字（如 `EXP117766627.05%`）做贪婪拆分；`-.`/`-` 等小数点 OCR 噪声只在百分比组内归一。
- `ExperienceRateTracker` 的升级回卷仅允许在 `last_percent >= 85%` 且 `exp_percent <= 25%` 时触发；实机量级（`last_exp >= 10,000`）必须做同级 `implied_max = exp / (pct / 100)` 守恒与百分比增量一致性校验，异常丢位或死亡掉经验一律不得产生假增量（连续 3 帧一致才零增量重锚定）。

## 双机传输接口约定（C-309 / C-313 / D-257 / D-261）

- 供图与接管都已写成**通用接口**：共享内存 `LocalKVM_Frame_v1`（外部进程只读订阅，`OpenFileMapping(FILE_MAP_READ)`，零 `create=True`/零 `unlink`）+ 回环 NDJSON `127.0.0.1:24910`（暂停挂机 / 相对控鼠 `move_rel` / 按键 `key_tap`，`noreply=True`）。
- 帧头 64B `<4sIIIIIIIQQI12x>` + 无锁双缓冲、优雅退出写 `writer_pid=0`、接管态仅休眠打怪与识别而底层持续出帧（防 `SHM_STALL`）。
- 完整约定（含 `moves` 计数、Web `pullState` 顺序等）见 `_local/ARCHIVE_20261210_external_subscriber.md`（本地保留，不入库）。

## 非阻塞拟人化硬约定（C-310 / D-258）

- 40Hz 控制环与状态机内所有拟人停顿（`_fidget_until`）、冷却容差（`cd_extra()`）、按键驻留（`_dwell_ms()`）、爬绳时序微抖动（`ClimbSession._sample_climb_timings()`）、战斗收手余量（50~200ms）与喝药阈值长周期漂移（10~20 分钟）均必须纯时间戳驱动，严禁阻塞式 `time.sleep`。

## Web 双机 `uvc.auto_crop` 控制面约定（C-311 / D-259）

- Web「双机采集与硬件输出」卡片通过 `#inUvcAutoCrop` 显式控制 `config.uvc.auto_crop`（受 `dualTouched` 保护）；`auto_crop=true` 时首帧自动定位游戏框且禁用手动裁剪输入框，`auto_crop=false` 时 `build_dual_machine_args` 绝不传 `--capture-crop auto`（仅在手动 `crop` 非空时传 `x,y,w,h`）。

## UVC 客户区手动框选与 1366×768 校验工具（C-312 / D-260）

- 独立标定工具 `tools/pick_uvc_crop.py` 复用 `UvcFrameSource`（`cv2.setNumThreads(1)`、零本地抓屏），支持实时定格、4× 角点放大镜与 1px 键盘微调、1366×768 参考框叠加校验及原子更新 `config.json["uvc"]["crop"]`（可选关闭 `uvc.auto_crop`）。

## 双机双进程解耦（C-313 / D-261）

- 外部订阅进程与挂机主程序保持**双进程解耦**，只经上面两个通用接口互通；主程序不把任何识别栈合入单进程。完整约定见 `_local/ARCHIVE_20261210_external_subscriber.md`（本地保留，不入库）。

## ESP32-S3 硬件 HID 与游戏机零残留约定（C-299 / C-316 / D-264）

- `firmware/esp32s3_hid/` 保持原版双接口 `Dell KB216`（`0x413C:0x2113`，`CONFIG_TINYUSB_HID_COUNT=2`，EP `0x81` 键盘 + EP `0x82` 相对鼠标）；已在清除 `Interception` 的游戏机 `北斗` 游戏窗内实测通过（D-263 单接口/改 ID 试验方案已回退）。
- Route 1 纯硬件双机下，游戏机严禁残留 `Interception`（`mouse.sys` / `keyboard.sys`）过滤驱动（否则会静默吞掉热插拔 USB HID 鼠标报告并引入反作弊风险）。

## 非阻塞定期休息（Rest Mode）硬约定（C-320 / D-267）
- `src/engine/rest_mode.py` 及 `ControlWorker` 休息状态机（`GRIND` / `REST_SEEK` / `RESTING` / `REST_EXIT` / `REST_RETURN`）严禁在 40Hz 控制环内调用 `time.sleep`；所有寻路超时、休息倒计时、挂绳与下绳脱离均走时间戳驱动。
- 休息期间必须暂停攻击、巡逻与 `_check_stuck` 卡死检测，但必须保持 `_maybe_drink` 自动喝药与外部接管（`127.0.0.1:24910`）兼容；恢复时按模式分流（`auto_switch.enabled=True` 就近恢复，固定平台先走 `REST_RETURN` 返回原平台）。

## 全图寻怪多因子调度与 `home_pid` 边界约定（C-321 / D-268）
- `grind.mode == "map"` 时禁用基于初始 `home_pid` 的 `_recover_step` 强制拉回，切层到达后同步更新 `home_pid`；固定平台回位仅在 `patrol` 模式生效。
- 视野怪归属候选平台必须走「角色锚点像素差 → 世界坐标」换算，严禁把视口绝对坐标直接与平台世界坐标混算。

### 接管提示音约定（C-322 / D-269）

- 提示音**只能**在 `False→True` 的边沿触发；`True→True` 必须被忽略（识别端重复 `start`/重连不得连响）。
- 发声**只能**在 daemon 线程里做；`_on_override_change` 内禁止出现 `Beep`/`PlaySound`/`sleep`/文件 IO（回调可能在 `_state_lock` 路径上）。
- 发声失败必须静默（吞异常 + 记 `last_error`），**不得**影响接管态切换与挂机。
- `config.override_server` 只允许新增 `alert_enabled` / `alert_wav`；**不得**写 `enabled` 键（会改掉“双机模式默认开启服务”的判定）。

### 按键审计约定（C-324 / D-271）

- 审计**只允许**在 `KeyAuditSink` 这一层做（包装 driver）；不得在驱动里加回调、不得在 FSM/控制环里散落埋点。
- 调用侧**只准** `put_nowait`；禁止在 `key_down/key_up/press_key` 里做文件 IO、`sleep`、`flush`。
- `seq`、持仓表、`last_down` 必须同一把锁保护，且 `put_nowait` 在锁内 —— 保证 JSONL 的 `seq` 顺序 == 写盘顺序。
- `press_key(duration_ms=None)` 必须兼容三种驱动语义（本地阻塞随机 / Serial·Tcp 非阻塞 60ms / 显式值），不得抛 `TypeError`。
- `release_all_keys` 必须给每个持仓键补 `up(hold_ms, reason=release_all)`；空表不写 `release_all`。
- 审计文件**不入库**（`.gitignore`: `logs/key_audit_*.jsonl`）；只记键盘，禁止接入任何文本输入路径。

### 锚点巡逻范围约定（C-325 / D-272）

- **只在 `patrol` 模式生效**（`_anchor_mode()`）；`map` 模式不得启用（切层会改 `home_pid`，语义冲突）。
- 中点**只能**来自 `locate_ok` 且同平台的稳定 `world_x`；未锁定时只准 `WAIT_ANCHOR` 原地停稳，禁止先走再锁。
- 区间**必须**先与平台安全边界取交集并保证宽度；退化时回退整段安全区，禁止产出 `lo >= hi`。
- 围栏、回撤目标、巡逻折返点**必须**用同一份区间（`_resolve_world_fence_bounds` → `_fence_center_x` → `_patrol_step`）。
- 锚点模式 `_patrol_step()` **不得**再叠加 `_safe_band()` 的 `_edge_margin_rand`（二次压缩/倒置）。
- 滞回余量在锚点模式下**必须**按区间宽度封顶（`min(extra, max(10, 0.4*宽))`）。
- 重设中点**只准**置标志位（请求文件 / stdin），禁止阻塞控制线程或重启进程；写 stdin 必须加锁 + flush + 异常兜底。

### 定位冻结与回位宽限约定（C-326 / D-273）

- **画面差分不得单独构成冻结证据**：锚点净位移 < `min_scene_anchor_px`(10px) 或本轮无移动/爬绳指令时，
  只能凭"锚点明显位移 + 坐标冻结"判定；清理 `_loc_cache` / 进滚动匹配是有代价的动作，必须证据充分。
- **PLAN 与执行阶段宽限必须分开**：仅 `PathFSM.state == "PLAN"` 可用 `world_stale_grace_plan_sec`（默认 6s）；
  `WALK`/`VERIFY`/`_world_fence` 一律实时口径，非 PLAN 不得读取旧坐标。
- **启动跨层路径前必须刷新最近坐标**（`start_path()`），掉层瞬间的坐标窗口很窄。
- **跨层跳变判定只看 Y 跨度**（`#1/#2/#9/#13` 同 X）；要求二次确认，第一帧挂起、第二帧一致才采信。
- **"拿不到平台"必须区分** `wp is None` 与「有坐标但 `platform_of` 认不出」，日志与中止原因都要写明。

### 纵向标定与走位漂移约定（C-327 / D-274）

- **按图标定优先**：某张图出现系统性 y 偏差时，只加 `minimap_calibration[<map>].y_offset`，**不得改全局** `minimap_feet_offset_world`。
- 标定值必须由「实机采样 + 地图 footholds 拟合」得出，并在 `y_note` 写清推导（哪条日志、哪几个点、拟合公式）。
- **X 方向同样要防跳图**：`|Δx|>500px 且 Δt≤0.5s` 视为物理不可能，必须二次确认后才采信。
- **WALK 三条铁律**：检测到漂移/越走越远 → 先 `_release_walk_key()`，再请求全局重定位，最后 `_fail_edge` 交回 PLAN；
  禁止在坐标可疑时继续按着单方向键。
- 单测不得依赖仓库里可变的状态（真实 `config.json`、`logs/live_telemetry.json`）：构造临时配置或屏蔽遥测合并。

### 发键时序约定（C-329 / D-276）

- **决策线程不得为"等一会儿再按键"而 sleep**：定时松键/延迟补按一律交给 `KeyScheduler`（或时间戳队列）。
- **同一状态保持期间不得每 tick 重复发同键**：`_hold_dir()` 是差量语义，调用方必须先判 `_held_dir != 目标方向`。
- **幂等/最小脉宽/最小重按是发键层的硬约束**（35ms 下界），上层不得假设"我说松就立刻松"。
- 一切"固定毫秒模板"（转身窗、技能重触发、换向间隙）必须来自 `humanize` 的分布，禁止写死常数。
- `key_timing.enabled=false` 必须能完整退回旧行为（回滚开关）。

### 围栏锁定与掉层出口约定（C-330 / D-277）

- 围栏可以锁定触发平台（C-249），但**必须**有"确认掉层"的出口：Y 高度差超限，或连续 ≥2 帧
  落在非锁定平台（≥0.35s）；**单帧平台跳变不算掉层**。
- 单次 FENCE **不得超过 4.5s**；超时说明被判据/地形卡住，必须强制退出并写告警日志。
- 任何强制退出都必须三件套：**松方向键 → 清 `_wfence_*` 与判据状态 → 返回 False**，
  保证同一 tick 内 `_recover_step()` 能接管。
- 判据全部走时间戳，**禁止 `time.sleep`**；不得为了"等回撤"阻塞控制环。

### 发键微时序约定（C-331 / D-278）

- **任何"并发/下限"判定都必须放在最终派发前**（`_dispatch`），入队时判会漏掉出队路径。
- 最小脉宽、最小重按、错峰量一律**每次采样**（38~58ms / 5~22ms），禁止写死常数当地板。
- 约 5% 的"自然同步"（1~3ms）必须保留：100% 错峰本身就是机器特征。
- 方向点按 50~95ms、转身保护窗 28~78ms、技能跨段下限 300~420ms —— 三者**独立采样**，不得复用一个随机数。
- 技能下限只拦"跨 ATTACK 段"；段内的长按重按与 tap 节奏由配置的 `attack_interval_sec`/冷却决定。
- `key_timing.enabled=false` 时必须**同步直发**（没有调度线程，重排队会丢键）。

### 爬绳首跳与扫绳闭环约定（C-332 / D-279）

- **首跳只认 ALIGN 的结论**：ALIGN 结束时 `_jump_world_resid ≤ walk_tol` 即视为「在绳下」；进 JUMP 后的现量残差允许
  `FIRST_JUMP_QUANT_TOL=28px` 的量化余量。首次起跳 + 已对齐 + 无视野 → **一律纯垂直**，禁止抛物线/跑跳。
- 横向纠偏只发生在：视野明确偏（|Δ|>10px）、或抓空后的扫绳轮次（`_grab_retry>0`）。
- **ALIGN 起跳前必须停稳**：`_align_settle_sec()` 220~280ms + 世界 X 连续 2 帧（±2px）稳定；视野确认正中可免等。
  该门控必须放在「绳不在视野 → 先走近」判定**之后**。
- **扫绳位移必须延迟采样**（180~240ms）；反号或 |实测|>3×|期望| 一律不采信，连续 2 次重置增益 1.0。
- **远距回 WALK 需「越扫越远」证据**：`|resid|>45px` 且比上一轮更远（+3px）；不得只按绝对距离判失败。

### 自动换台约定（C-333 / D-280）

- **「本台有没有怪」必须按平台归属算**：`_cur_platform_has_targets()` 三态（True/False/None），
  禁止用 `_same_level_targets()` 的全屏兜底判「有怪」（会把上下层与围栏外的怪算进来）。
- **单台驻留上限 `max_stay_sec`（默认 30s）**：超时必须换台；只在**施法锁内**让路（`now < _chase.cast_until`）。
  强制换台要同时松方向键与攻击键。
- 驻留计时只在「平台变化 / PathFSM 到达 / home_pid 跟随」处刷新，禁止按 tick 重置。
- 评分必须**归一化饥饿度**并惩罚「刚离开就回去」与「近访平台」，避免两点往返；`fail_backoff_sec` 是硬过滤，不得放宽。
- 换台判定全程时间戳驱动，单次判定 <1ms，禁止任何 `time.sleep`。

### 去特征化约定（C-334 / D-281）

- 进程启动即申请 1ms 定时器精度（`TimerResolution`），退出必须还原；**任何末段自旋都不得持锁**。
- 发键层必须保证 **left/right 互斥**（入队登记 + 派发前收口双保险），禁止出现左右同按。
- 同方向**禁止**"松开再点"：已面向且正按住 → 不动键；面向过期（>0.45s 且未按住）才补点一次。
- 状态切换的等待时长必须用**右偏分布**（对数正态等），禁止固定毫秒；紧急路径（FENCE/掉层）必须绕过这些等待。
- 走位远距用**连续按住**，近距才脉冲，且每次时长独立采样、下一拍从松键后重新计时；禁止固定截止点。
- 爬绳只允许拟人化「等多久」（预压/停顿），**不得**改动决定落点的物理参数（air_hold 等）。

### 视觉线程禁同步 OCR / 首跳与抓空约定（C-335 / D-282）

- **视觉线程内禁止任何同步 OCR / 模型加载**：死亡检测等重型识别必须走「缩图门限 + 后台线程 + 限频」，
  模型加载只在启动阶段 `warmup()`；单次判定必须毫秒级（实测 p95 <3ms）。
- **首跳**：`|resid| ≤ 6px` 纯垂直；否则朝绳轴 **75~105ms 微抛物线**（≈15~22px）。禁止首跳使用 200ms 大斜跳。
- **ALIGN 目标点**：默认对齐 `rope_world_x`（绳轴中心）；只有绳离台沿 >25px（走不到）才退回 10px 夹紧点。
- **抓空回退区间**：≤45px 先扫一次；45~90px 且 `_grab_retry ≥ 2` 直接回 WALK；>90px 交给「越扫越远 → abort」。
  三段互不重叠，新增判据不得打破 c289/c257 的既有契约。

### 启动期代码约定（C-336 / D-283）

- 库类（`VisionWorker`/`ControlWorker`/`PathFSM`/`ClimbSession`）内读配置：只用 `getattr(self, "cfg", None)` 或构造参数，
  **禁止**假定调用方存在同名局部变量。
- 任何"可选启动预热/自检"必须**整段**（含 `if` 判断）包进 `try/except`，失败只降级并记一条日志。
- 改动启动路径后必须**实跑**一次（`.venv\Scripts\python.exe tools\run_grind.py --map ... --seconds 8 --dry-run`）
  并检查 stderr 为空，单测通过不等于能启动。

### 跨对象回调与「静默降级」约定（C-338 / D-285）

- 跨对象取方法/回调：`getattr(obj, "name", None)` + `callable()` 校验，**允许 None 降级**，不要在构造期抛。
- 启动/接线类函数必须有**实例化单测**：真建对象，断言依赖的 `__self__`/`__func__`/返回值，而不是只 grep 源码字符串。
- `try/except` 兜底降级时，日志必须写明**缺了什么**（例如"VisionWorker 无 snapshot 可复用"），否则静默降级难察觉。

### 绳梯模板与匹配约定（C-339 / D-286）

- 绳梯识别**优先用客户端自带 Alpha 模板**（`assets/templates/ropes/<map_id>/` + `index.json`），
  禁止再靠"某张图的颜色阈值"硬编码。
- 匹配一律在**梯度域**（|Sobel_x|）做，模板用 `alpha>128` 掩码；分类器用 `TM_CCOEFF_NORMED`。
- 必须**局部 ROI**（`expect_x ±120px`）+ **半分辨率**，单次 <5ms；全图扫描只允许出现在离线工具里。
- 回退链固定为：专属模板 → 通用模板 → 颜色掩码 → 纵向边缘投影，任一失败都不得抛异常。
- 模板提取只用 `--from-png-dir`（Harepacker 导出）或真实 WZ；`--synthetic` 只用于测试与链路验证，产物不得当作正式模板。

### 绳梯分级索引约定（C-340 / D-287）

- 模板**按贴图唯一键去重**（`imgs/<oS_l0_l1_l2>.png`），不按地图存副本。
- `index.json` 必须是 v2 三段：`templates` / `maps` / `regions`；`maps[map_id].ropes[rope_id]` 的值是 **template_id 字符串**。
- 运行时解析顺序固定：**rope_id → 该图 default_* → 地区前缀 → common**；每一级都可能为空，不得抛异常。
- 模板相对路径以 **index.json 所在目录**为基准解析，禁止硬编码仓库根。
- 每图最多加载 3 张模板；10Hz 后台匹配单次 <5ms（局部 ROI ±120px + 半分辨率 + 梯度域）。

### 禁止假绑定（C-341 / D-288）

- `maps[map_id].ropes[rope_id]` **只允许**由真实交叉匹配写入：`|Obj.x - rope.x| ≤ 120px`、`Obj.y ∈ 绳梯区间 ±60px`、
  且该 `oS_l0_l1_l2` 在 `templates` 表存在。三条缺一律**留空**。
- 禁止任何「按序号/类型轮流分配」的占位绑定；宁可没有映射，让运行时走 该图 default_* → 地区 → 通用 的兜底链。
- 解析出来的 Obj 记录必须通过合理性校验（token 形态、`oS != map_id`、坐标 |v| ≤ 100000、落在梯绳包围盒 ±400px），
  未验证的编码（WZJS slot 语义）默认**不采信**，需显式 `--trust-obj`。
- 索引写入默认**安全合并**；`--overwrite` 才全量重建，防止批量提取误删手动标定项。

## `_tick_jump` 空中补按门禁、`retry≥1` 近距两段式与 `HeadRopeHit` 约定（C-361 / D-308）
- `ClimbSession._tick_jump` 在 `_air_press_key` 或 `_air_key` 任一非空期间严禁切入 `HOLD`；`retry >= 1` 且 `|残差| <= 45px` 必须在 `_scan_round` 入口走两段式（`<=12px` 纯垂直，`12~45px` 延迟 200~300ms 补按 75~110ms），严禁被 200ms `_parabola_plan` 提前截走。
- `RopeSensor._rope_near_anchor()` 命中头顶安全 ROI 时必须返回具 `.x` 属性的 `HeadRopeHit`，确保 `_visual_dx()` 与 `_rope_above()` 均能消费主视口屏幕差。

## 双机 UVC 血蓝条识别、标定与自动喝药安全门控（C-362 / D-309）
- `status_bars.read_bars()` 必须在 `< 3ms`（`cv2.setNumThreads(1)`）内完成，同时穿透「白字+黑边」数字遮挡与 MJPG 边缘模糊，遇到纯黑帧、均匀亮白或异色弹窗遮挡必须严格返回 `None`，不得伪造 `0%`。
- `tools/calibrate_status_bars.py --uvc` 仅允许通过 `UvcFrameSource` 取帧（零本地抓屏 API），写回 `config.json` 时必须合并保留 `exp_rect` 等既有字段，且严禁越权自动开启 `grind.potions.enabled`（需实机确认误差 `≤ 2%` 后手动打开）。

## 智能刷怪调度与安全边界约定（C-363 / D-310）
- 黄金重心 1D 扫描线（`find_best_weighted_stand_x` / `MobHeatmap`）必须保持纯逻辑、`O(N log N)`、单次 `< 0.5ms`，站位与蹲点全部夹在当前平台安全围栏 `[lo, hi]` 内。
- 预演瞬移无论由距离触发还是由增伤覆盖触发，放行前**必须**通过 `_tp_safe` 悬崖+围栏护栏；新鲜帧解锁仅在真实视觉关键帧到达且 `world_x` 有效位移后触发，全程零 `time.sleep`。

## 高低频融合导航定位与离线寻路仿真约定（C-364 / D-311）
- 统一导航估计（`UnifiedNavEstimator` + `CameraDeadzoneProjector`）必须坚持四坐标系隔离：在未取得有效背景相机位移 `cam_dx_screen`（`estimate_bg_cam_dx()`）且处于居中跟随区时，**严禁**将视口 `player_anchor` 位移直接作为世界位移，必须退回纯小地图 + 点按冲量预测。
- 微观锚点融合必须零额外 YOLO 推理开销并复用既有 `player_anchor`（含 Self 连续性跳锁防护），同帧联合 `update_macro` + `update_micro` 时以 `_prev_anchor_wx` 基准隔离位移避免重复预测。
- 起跳可行性门控（`evaluate_jump_feasibility()`）与走廊微修（`_corridor_micro_fix()`）必须零阻塞且受最大等待上限（`FEASIBILITY_MAX_WAIT_SEC=0.35s`）约束，防止高余速场景无限期卡住状态机；离线回归与边权重调优统一使用 `tools/simulate_pathfinding.py`。

## 控制线程异常可观测性与起跳前 `dxs` 判空约定（C-365 / D-312）
- `ClimbSession._tick_jump` 内凡是将 `dxs` 清零为 `None`（如扫绳后视野不可信、台旁/已对准/反向跳过）之后，任何使用 `dxs` 做浮点换算或 `_pre_adj_dir_ok()`/`_pre_adj_room()` 的后续分支必须由 `if dxs is not None:` 显式守护。
- `ControlWorker.run()` 主循环外层必须捕获未预期异常并打印 `[ctrl][FATAL]` 完整 `traceback`（记录于 `last_exception` / `last_traceback`），并在 `finally` 中安全释放方向/攻击键与硬件全部按键，严禁子线程因未捕获异常静默终止且残留粘键。

- **爬绳真抛物线斜跳与水平标定约定（C-366 / D-313）**
- 怀旧服中只有起跳帧本身携带方向输入才能起出水平抛物线；禁止采用「先纯垂直离地、空中延迟 200~320ms 再补按方向键」的伪斜跳策略。
- `ClimbSession._tick_jump` 执行 `_pending_air_key` 斜跳时必须**先 `_hold(_pk)` 后 `drv.key_down(jump_key)`**；首跳视觉偏差 `> 8px` / 无视觉 `> 10px` 走 `85~140ms` 起跳带方向微抛物线，重抓轮次（`retry >= 1`）一律走 `_parabola_plan` + `_pending_air_key` 横穿绳轴并在 `|残差| <= 6px` 时自动左右交替（`_retry_alt_dir`），严禁重抓轮次反复原地纯垂直。
- `config.minimap_calibration["211040000"].x_offset` 按 4 次物理上绳实测残差均值 `-24.1px` 校准为 `-35.7`（保留 `y_offset=-54.0`）。

## 发键调度防粘键、围栏反向漂移与爬绳状态复位约定（C-367 / D-314）
- `KeyScheduler.cancel_moves` / `key_up` 必须同时检查 `_held` 与 `_disp_held`，禁止因 SOCD 提前 pop `_held` 导致删堆后漏发硬件 `KU`；`key_down` 期间若队列中存在同键待派发 `up`，必须撤销该 `up` 并保持按下态。
- `ControlWorker._world_fence` 期间距离安全中心反向漂移 `> 35px` 持续 `≥ 0.8s` 时，必须走 `_force_release_moves(release_all=True)` 硬件全松并重发方向；`_fence_force_exit` 连续超时必须升级至 `RA` 及反方向轻点释放，严禁死循环 4.5s 超时。
- `ClimbSession._goto("WALK", ...)` 必须清空旧扫绳记忆（`_scan_*`），进入 `HOLD`/`WALK`/`JUMP`/`RECEDE` 必须重置独立 `wy`/锚点停滞计时，且 `>45px` 反号击退与首跳 `settle` 击退 `>45px` 必须退回 `WALK` 走近。

## 40px 绳梯切片真 Alpha 与梯度边缘隔离约定（C-368 / D-315）
- `tools/extract_rope_templates.py` `middle_segment()` 默认导出高度固定为 `40px`（32~48px 短切片区间），导出与手工修图后的绳梯模板必须保证**真透明 Alpha**（透明背景像素 `alpha=0`，严禁把黑色垫边设成 `alpha=255`）。
- `src/vision/masked_template.py` `_tpl_assets()` 计算 `_grad()` 前必须将透明区（`alpha <= ALPHA_MIN`）填入中性灰 `(160, 160, 160)`（仅作用于临时副本 `tpl._grad_base`，不改动 `tpl.image`），避免透明衬底在 Sobel 核内制造伪边界梯度。

## 微观融合抗外推过冲、爬绳重抓短跳与窄台脉冲收窄约定（C-370 / D-317）
- `UnifiedNavEstimator.update_micro()` 在 `cd.valid == False`（无高可信锚点或跟随区无背景相机位移）时严禁外推积分位置，只做速度阻尼，偏离宏观 `> max(20px, 1.5*quant_step)` 立刻复位回 `macro_wx`；纯 `hat` 模板严禁进入微观融合（仅 `yolo`/`nametag`/`nametag_hat` 且分数 `>= 0.65` 放行）。
- `ALIGN` / `PathFSM` 仅在 `micro_active == True` 时采信 `NavState.vx`；已做水平标定（`minimap_x_offset != 0`）地图的爬绳不再叠加默认 `rope_x_bias=6.5`，宽台爬绳近绳脉冲门槛收窄到 `24px`（非窄台→窄台跳跃边 `28px`）。
- `config.minimap_calibration["101000000"].x_offset` 按实机 7 次物理挂绳平均残差校准为 `-20.3`（保留 `y_offset=0.0`）。（**C-372 / D-319 标注废弃**：该 `-20.3` 实为测试端 `179×322` WZ 误覆盖怀旧服 `174×310` `trim=(3,9)` 导致的系统偏差，现已恢复 `0.0`。）

## 宏观滤波防滞后、宽台近绳脉冲与斜跳早松键约定（C-371 / D-318）
- `XKalman` 默认宏观测量方差收紧为 `32.0**2`，且 `UnifiedNavEstimator.update_micro()` 在 `cd.valid == False` 无微观测分支**严禁改写 `self.kf.t`**（独立维护 `_last_idle_ts` 做 `kf.v` 阻尼），保证 5Hz `update_macro()` 获真实 `dt` 收敛。
- `ClimbSession._tick_walk()` 与 `_tick_align()` 对近绳残差（WALK `<=24px`、ALIGN `<=40px`）统一走非阻塞短脉冲与过零阻尼收口；`_goto("WALK")` 必须清零 `_world_bias`。
- 常规跨度（`24 < want <= 50px`）斜跳抓绳横向键保持收口至 `[0.14, 0.16]s` 早松；`[26, 45]px` 黄金距抓空直接跳过地面走近直跳（同侧连续失败一次后退回 `RECEDE`）；首跳刚完成 `_micro_key` 微修正后禁止叠加同向斜跳。

## 怀旧服地图源优先、串键清零、斜跳黄金区与怪撞击飞恢复约定（C-372 / D-319）
- `offline_maps.load_map_dict()` 对 `_source == "retro_unity"` 的已提取本地缓存必须在 `allow_wz` 之前返回，严禁测试端 `BeiDou-Client` WZ 静默覆盖怀旧服（`174×310` 等）地图拓扑与小地图画布；`101000000.x_offset` 复原为 `0.0`。
- `ClimbSession._tick_jump()` 在 `_micro_key` 未释放前严禁进入按 `up` 起跳步（防微调与斜跳叠发），`_just_micro` 判断严格统一使用传入单调时基 `now` 且校验 `_micro_done_at > 0`。
- `ALIGN` 世界+视野双重居中时忽略 `hat >12px` 瞬时噪点；经 `WALK→ALIGN` 重对齐且正对绳轴（`|Δx|<=10px`）允许走纯垂直重抓；小残差 `RECEDE` 首轮优先退向宽侧并拉出 `>=30px` 黄金斜跳起跳距。
- 怪物碰撞击飞必须全程非阻塞闭环恢复：空中停跳等待落地（`0.20s`）、落地后利用 `1.4s` 无敌窗按距离直进 `JUMP`/`WALK`，持续爬升中遭撞落立即中断 `HOLD` 重抓。

## 宽台黄金斜跳起跳距、`101000000 -7.5px` 校准与悬崖/假撞落防护约定（C-373 / D-320）
- `config.minimap_calibration["101000000"].x_offset` 在 `retro_unity (174×310)` 口径下按 7 根绳 15 帧物理爬升实测均值校准为 `-7.5`（`y_offset=0.0`）。
- 宽台安全绳（台宽 `>=180px` 且绳距台沿两端 `>=65px`）交接容差放宽至 `40px` 且首跳支持 `[24,44]px` 黄金斜跳起跳区，严禁先逼入 `0~15px` 飞越死区后再起斜跳；抓空小残差宽台主动退步受 `RETREAT_HOLD_MAX=0.28s` 约束（朝绳扫绳仍受 `SCAN_HOLD_MAX=0.15s` 约束）；`_scan_round` 禁用与世界残差（`>=20px`）反号的噪点视野，斜跳抓空扫正至 `±6px` 后转纯垂直。
- `ClimbSession.start()` 对起步低于绳底 `>110px` 及 `WALK`/`ALIGN` 连续 2 帧掉层 `>72px` 立即中止；台旁窄台脉冲冷却 `>=0.22s`、远侧容差收紧到 `<=7px`。
- `_climbed_on_rope` / `_was_climbing` 门槛固定高于普通跳跃顶点（`rise_now >= 88px` 且 `rise >= 108px` 或高持 `>= 0.85s`），防止 82px 普通跳空误判撞落；旁侧小台阶 `|dx| >= 24px` 停滞允许重试抓空。

## 双机闭环 50 轮爬绳压测与短绳滞留安全门控（C-374 / D-321）
- 双机场景爬绳压测**严禁使用单机旧脚本 `tools/test_rope_grab_rate.py`**，必须通过 `src/engine/dual_rope_bench.py`（`DualRopeBenchFSM`）与 `tools/bench_rope_grab_dual.py` 走完整双机纯硬件链路（`UvcFrameSource` + `SerialHidSink`/`KeyScheduler` + `VisionWorker` + `RopeSensor` + `ClimbSession`）。
- 压测状态机全程坚持 40Hz 非阻塞（零 `time.sleep`）与最小脉宽约束，时钟统一使用与 `ClimbSession`/`PathFSM` 同源的 `time.perf_counter()`，失败归因严格区分 `knockback_interrupted`（疑似受击击退）与纯算法失败（`miss_grab` / `fell_off` / `vision_reanchor_overflow` / `timeout`）。
- `ClimbSession._tick_hold()` 滞留 60% 认顶分支仅在实时上爬净高度 `rise_now >= max(45.0, cfg.grab_rise_min)` 时允许切入 `TOP_HOLD`，严禁跳跃落回地面后把最高瞬时 `rise` 误判为爬到顶。

## 默认关闭宽台黄金斜跳、已标定无模板地图抗颜色掩码误导约定（C-375 / D-322）
- `PathFSM` 与 `DualBenchConfig` 默认 `golden_diag_approach=False`（宽台交接保持 `22.0px` 先停稳再按残差决策，仅显式传 `golden_diag_approach=True` 时走 `40.0px`）；`101000000` 实机 `L#20` 38 轮对照证明运动中 `24~44px` 黄金斜跳 `0/42`，而停稳后垂直/微调明显更高。
- 对已做水平标定（`abs(minimap_x_offset) > 1e-3`）且无头顶模板命中（`_sensor_head_ok(now) is not True`）的地图，`ClimbSession._tick_jump` 在世界已对齐或重抓轮次（`retry >= 1`）期间禁止颜色掩码触发起跳前地推或覆写首跳微抛物线；`_scan_round` 屏蔽与世界残差偏差 `>20px` 的颜色掩码视野，并在斜跳抓空后已居中 `±8px` 时改走纯垂直 `↑+跳`。

## `211040000` 怀旧服纵向重校与 UVC 40px 变体切片约定（C-376 / D-323）
- `config.minimap_calibration["211040000"]` 在 `retro_unity (209×91)` 口径下保留 `x_offset=-35.7` 并将 `y_offset` 重校为 `-4.0`（废弃 C-327 测试端 `-54.0`）。（**C-377 / D-324 标注废弃 `x_offset=-35.7`**：实机挂 `L#4` 抓帧重校为 `x_offset=-15.3`。）
- `src/vision/masked_template.py` `resolve_templates()` 对精确命中 `rope_id` 的模板条目支持加载其 `variants` 变体列表（不超过 `limit`），以便同一绳位同时兼容本机直抓与双机 UVC 压缩纹理。

## 宽头顶 ROI、多帧共识与 ALIGN 视觉最高优先级约定（C-377 / C-378 / C-380 / C-381 / C-382 / D-324 / D-325 / D-327 / D-328 / D-329）
- `src/vision/masked_template.py` 固定 `HEAD_ROI_DX = 85`（`HEAD_ROI_W = 170`）、`HEAD_ROI_TOP = 170`、`HEAD_ROI_BOTTOM = 50`（`HEAD_ROI_H = 120`，覆盖高悬 `gap=54~94px` 绳梯中段），并在 `match_head_roi()` 中对 `expected_x ± 18px` 内 `>= 0.70` 高分真绳给予近距优先防邻绳抢锁，其余 `>= 0.64` 候选按轻微距离偏置（`0.002/px`）决胜。
- `RopeSensor`（`src/engine/rope_sensor.py`）同时支持单帧 `>= 0.70` 与多帧共识（`0.60s` 窗内连续 `2` 帧 `>= 0.64` 且 `Δdx <= 6px`）采信，并支持 `clear_head_consensus(min_ts)` 在脉冲移动后清空旧缓存且过滤移动前时间戳，供 `ClimbSession._sensor_head_ok()` / `_head_verified_dx()` 与 `DualRopeBenchFSM` 共识率统计消费（C-379 新增的 `_head_tpl_available` 已随 C-380 回退移除）。
- `tools/run_grind.py` 与 `ControlWorker`（`src/engine/grind_bot.py`）必须向 `RopeSensor` 正确透传 `map_id`（`grind["map_id"]` 及 `graph.map_id` 兜底）与动态 `rope_id_fn=self._active_rope_id`（读取 `path_fsm.edge.ladder_id` / `climb_sess.ladder_id`），确保打怪主链路同样走主界面头顶安全 ROI 专属短绳切片（不退化为 0 模板盲跳）。
- `ClimbSession._tick_align`（非台旁绳 `|off_edge_dx| <= 15px`）以稳定采信的 `vis_dx` 为最高优先级，但必须通过世界坐标一致性护栏（`|vis_dx - _world_resid| <= 45px` 且不可在 `|_world_resid| <= 12px` 时报 `|vis_dx| > 45px`）：`|vis_dx| > 8px` 时严禁进入 `JUMP`，每次脉冲发出与松键结束均清空共识缓存并刷新 `min_ts`，逼近至 `<= 6px` 再起跳（C-379 新增的 `0.32s` 静态等待窗与 `_align_exit_near()` 已于 C-380 / D-327 回退，恢复 C-378 既有行为）。
- 角色移速：按实机 `105%` 移速将 `config.movement_speed_percent` 与 `physics.speed_pct` 统一设为 `105` / `105.0`，`ClimbCfg.speed_pct` 由 `PathFSM` 与 `DualRopeBenchFSM` 从 `graph.character_speed_pct * 100.0` 透传。
- `config.minimap_calibration["211040000"].x_offset` 按 `L#4` 实机挂绳抓帧实测校准为 `-15.3`（保留 `y_offset = -4.0`、`potions.enabled = false`）。

## 爬绳运动原语约定（C-383 / D-330）
- `ClimbCfg.momentum_edge_enabled` 默认 `False`：头顶绳（`|off_edge_dx|<=15`）实机惯性直跳 11/11 飞离，必须保持「走近 → `ALIGN` 视觉脉冲 → 纯垂直」；仅显式开启做对比实验，且 `_grab_retry>0` 时不触发。
- 到顶判定必须同时支持有符号高度区间 `(dst_y-24) <= feet_wy <= (dst_y+8)` 与平台归属（`dst_pid` 兜底），`PathFSM` / `DualRopeBenchFSM` 调 `ClimbSession.start()` 时必须透传 `dst_y`、`dst_pid`。
- 脱困跳统一走 `STUCK_JUMP_WAIT`（`0.38s` 保护窗、跳键 `>=38ms`、错峰 `25ms`），窗内禁止 `PLAN` 与 `release_all()`；撞墙反拉（`0.70s` 内 `<5px` → 反向 `0.20s`）在 WALK 入场 `0.9s`、受击/无敌帧/落地硬直、距绳 `<=45px` 时禁止判定。
- 重抓轮次若 `ALIGN` 出口已确认居中（`|屏幕差|<=6` 且 `|世界|<=12`，头顶绳），必须纯垂直起跳，禁止抛物线斜跳。
