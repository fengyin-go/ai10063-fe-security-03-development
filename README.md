# AI 智能合同审查台

AI 识别合同条款并标注风险点，支持人工复核与审查批次管理。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 合同登记 | `contract` | 合同登记 | 合同名称、签署方、签署日期 |
| 条款字典 | `clause_dict` | 条款字典 | 条款类别、判定说明、风险等级 |
| 风险标注 | `risk_label` | 风险标注 | 风险类别、标注依据、涉及条款 |
| 审查记录 | `review_log` | 审查记录 | 审查编号、审查人员、审查日期 |
| 审查批次 | `review_batch` | 审查批次 | 批次编号、进入日期、合同范围 |
| 审查规则 | `rule_dict` | 审查规则 | 规则名称、适用类别、生效日期 |
| 比对报告 | `compare_report` | 比对报告 | 原合同号、新合同号、差异摘要 |
| 签署人审核 | `signer_audit` | 签署人审核 | 签署人名称、审核结果、审核日期 |
| 法规库维护 | `law_library` | 法规库维护 | 法规编号、生效日期、适用范围 |
| 合规检查 | `compliance` | 合规检查 | 检查项名称、合规结果、检查日期 |
| 审查统计 | `review_stats` | 审查统计 | 统计周期、风险分布、审查通过 |
| 修订建议 | `revision` | 修订建议 | 建议编号、涉及条款、修订内容 |
| 归档管理 | `archive` | 归档管理 | 归档编号、归档日期、合同范围 |
| 通知模板 | `notify_tmpl` | 通知模板 | 模板名称、通知类型、触发条件 |
| 访问控制 | `access_ctrl1` | 访问控制 | 角色名称、模块范围、数据边界 |
| 操作日志 | `audit_log` | 操作日志 | 操作用户、操作模块、操作时间 |
| 规则版本 | `rule_ver` | 规则版本 | 版本编号、生效日期、变更说明 |
| 版本发布 | `release_mgmt` | 版本发布 | 发布说明、审核人员、回退版本 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。

## 联合发布验收

反馈台（`frontend/public/desk/` 静态目录）与业务入口（Vite 打包资产）走不同构建路径，
由不同人员独立交付，在同一发布号下做联合预检与双通道审核：两份清单均合格才原子联合激活，
含测试映射或打包失败的替换不得影响上一成功版本。接口、规则与端到端演练见
[`backend/release_acceptance.md`](backend/release_acceptance.md)，一键演练：`make release-acceptance`。
