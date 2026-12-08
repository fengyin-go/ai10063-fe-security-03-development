# 联合发布验收（release-room）

反馈台与业务入口是两条独立的前端交付路径，必须放在同一份发布验收里联合校验：

| 入口 | channel key | 构建来源 | 公开形态 |
| --- | --- | --- | --- |
| 反馈台静态目录 | `desk` | `frontend/public/desk/`，构建时原样拷贝 | `/live/desk/` |
| 业务入口打包资产 | `app` | `frontend/src/` 经 Vite 打包，入口引用带哈希的 `assets/` | `/live/app/` |

发布人员看到的“主入口脚本映射 404、反馈台测试映射仍 200”，根因就是两处资产
走不同路径却缺少联合校验。本模块把两类文件纳入同一发布号下的两份清单管理。

## 核心规则

1. **联合预检**：`POST /api/release-room/preflight` 解析 HTML/JS/CSS 中的
   `src`、`href`、`import`、`url()` 本地引用，逐份核对交付文件集；缺失的映射
   以 `MAPPING_404` 点名具体文件，并在 `manifest` 中给出每份将被公开的静态文件
   及其 `/live/...` URL（含 sha256、大小）。无扩展名的 SPA 路由（如 `/contract`）
   不算文件映射，不会误报。
2. **测试映射**：文件名含 `test-mapping` / `测试映射` 标记的修订会被识别。
   测试映射只允许出现在试建包；线上已有版本时，含测试映射的联合激活会被拒绝
   （`TEST_MAPPING_BLOCKS_REPLACEMENT`），两个页面保持上一获准版本。
3. **私有附件隔离**：内部排障附件进 `quarantine/`，不进入公开清单；与公开文件
   同名的附件单独隔离交付并标记撞名，公开文件保持原样。
4. **打包失败保版本**：`simulate_pack_failure=true` 时不落任何待审文件、不动
   活动修订指针；线上经符号链接 `live/current` 指向上一成功版本，文件集完整保留。
5. **独立交付不互相覆盖**：同一发布号下两方各自重传，只取代本方修订，另一方
   已批准的清单原样保留。并发提交后，只有两边当前修订均“已批准”才允许联合激活。
6. **审核席位可追溯**：操作前 `GET .../seat` 即可见谁能批准（`who_may_approve`）、
   谁具备接手资格、能否移交。补传后可由甲保留席位重新批准，也可把未生效修订的
   复核完整移给具备资格的乙；移席后甲只能查证旧签，对新修订的批准尝试按冒签
   拦截（`APPROVER_FORBIDDEN`）并写入审计日志。
7. **联合激活原子化**：两份清单都合格才生成 `versions/jN/` 联合版本（含
   `joint-manifest.json`），用 `os.replace` 原子切换 `live/current`。

## 主要接口

```text
POST   /api/release-room/releases                                  开启发布号
GET    /api/release-room/releases/{release}                        双通道状态视图
POST   /api/release-room/preflight?package_dir=...                 试建包联合预检
POST   /api/release-room/releases/{r}/channels/{ch}/submissions    交付/重传（可带隔离附件、模拟打包失败）
GET    /api/release-room/releases/{r}/channels/{ch}/seat           审核席位（操作前可见）
POST   /api/release-room/releases/{r}/channels/{ch}/seat/eligible  授予接手资格
POST   /api/release-room/releases/{r}/channels/{ch}/seat/transfer  移交复核席位
POST   /api/release-room/releases/{r}/channels/{ch}/approvals      席位持有人批准
POST   /api/release-room/releases/{r}/activate                     两边均通过后联合激活
GET    /api/release-room/releases/{r}/live-manifest                值班人核对联合生效的两份清单
GET    /api/release-room/audit?release=&channel=&actor=            审计/发布记录
```

## 端到端演练

先在 `frontend/` 执行默认构建作为对照，再运行（只使用虚构文件名与无害说明）：

```bash
cd backend
RELEASE_ROOM_ROOT=runtime/release-room-e2e \
  .venv/bin/python -I tests/e2e_release_room.py
```

演练覆盖：坏包 404 点名、默认构建对照、测试映射拦截、附件隔离与同名撞名、
打包失败保版本、独立重传互不覆盖、并发提交联合激活、甲保留席位/移席乙两种
审核路径与冒签留痕，并对真实 uvicorn 上的 `/live/desk/` 与 `/live/app/`
逐条验证 HTTP 状态码。全部状态落盘（`state.json`、`audit.log.jsonl`、
符号链接），服务重启后线上版本与发布记录保持不变。
