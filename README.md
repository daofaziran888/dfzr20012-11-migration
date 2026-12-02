# 合同风险条款审查台

法务、业务人员和签约方在审查台中对合同条款进行文本比对、风险提示和条款修正，系统基于本地规则匹配识别常见条款陷阱并提供替换建议。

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
| 合同登记 | `contract` | 合同 | 合同名称、签约主体、合同金额 |
| 条款扫描 | `clause_scanner` | 扫描报告 | 被扫合同、扫描范围、扫描结果 |
| 风险记录 | `risk_entry` | 风险条目 | 风险类型、涉及条款、严重程度 |
| 修正建议 | `replacement` | 建议条目 | 原文摘录、风险说明、修正方案 |
| 审查规则 | `rule_set` | 规则 | 规则名称、适用情形、触发条件 |
| 模板管理 | `template` | 模板 | 模板名称、合同类型、版本号 |
| 版本比对 | `compare` | 比对记录 | 基准版本、对比版本、差异数量 |
| 审批流程 | `approval` | 审批节点 | 审批人、审批意见、审批时间、送审证据清单 |
| 签章管理 | `stamp` | 签章记录 | 签章类型、用章时间、用章人员、送审证据清单 |
| 送审证据清单 | `evidence` | 证据清单 | 审批编号、建议编号、风险版本、扫描命中 |
| 签约方信息 | `party_info` | 签约方 | 主体名称、统一代码、法定代表人 |
| 归档记录 | `archive` | 归档 | 归档分类、保存位置、保管期限 |
| 到期提醒 | `expiry` | 提醒记录 | 关联合同、到期性质、提醒日期 |
| 条款冲突 | `conflict` | 冲突记录 | 冲突条款、冲突根源、协商方案 |
| 补充协议 | `amendment` | 补充协议 | 原始合同、补充内容、签署日期 |
| 争议案件 | `dispute` | 案件 | 案由、涉案合同、标的金额 |
| 风险统计 | `statistics` | 统计报告 | 统计周期、合同总数、风险合同数 |
| 外聘意见 | `external_opinion` | 意见书 | 律所名称、出具日期、法律意见 |
| 案例库 | `knowledge` | 案例 | 案例名称、案由分类、裁判结果 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 送审来源协议（submission-source/v2）

修正建议采纳时，不再只把内部建议编号和方案摘要交给审批：审批节点会同时固定
建议实际使用的风险记录、扫描报告和扫描命中。相关实现在
`app/evidence_model.py`、`app/deploy.py`、`app/services/evidence.py`。

- 启动时 `app/deploy.py` 会执行一次可重复的迁移，把存量库里的建议来源、
  审批关系和签章回执核清；回执通过 `GET /api/bootstrap` 查看。
- 每个审批固定绑定一份 `EVID-xxxx` 送审证据清单；清单记录扫描命中、改写来源、
  风险版本和来源状态，审批通过前由 `核对送审证据` 核对建议里使用的风险版本。
- 来源只有三档：`已接收`（生成时随建议交付，可核验）、`回查补证`（按旧编号
  回查，只能标“历史回查（未核验）”）、`来源无法补证`（只保留旧方案摘要，不能
  标成已核验）。部署后的新扫描不会补写成旧证据。
- 同一条原建议的复核重做版本与旧审批各自绑定自己的来源；两个版本都会标记
  “责任范围冲突（待核对）”，但不会互相覆盖确认，也不会共用一份签章。
- 从旧通知恢复审批是幂等的：同一旧回执只承接一份签章申请；版本不一致的旧
  凭据保持“未关联”，不会被挂到新版本。
- 专用接口：`POST /api/submission/approvals/{id}/restore`、
  `POST /api/submission/evidence/{id}/review`、
  `GET /api/submission/approvals/{id}`、
  `GET /api/submission/stamps/{id}/source`。
