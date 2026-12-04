# n8n 飞书自动化

基于 Docker Compose 的 n8n 自动化栈，围绕飞书多维表格、发票 PDF 识别、合同/出团计划单生成、对话机器人等流程运行。

## 服务一览

| 服务 | 作用 | 端口 |
| --- | --- | --- |
| `n8n` | 工作流编排、凭据、Webhook、定时任务 | 5678 |
| `pdf-parser` | PDF 发票文本与字段解析 | 8000 |
| `feishu-listener` | 飞书事件长连接，转发 Webhook | 8010 |
| `feishu-field-parser` | 飞书多维表格字段解析 | 8020 |
| `feishu-files-generation` | 合同 / 出团计划单等文档生成 | 8030 |
| `feishu-bot` | 飞书对话机器人（Skill 平台） | 8040 |
| `feishu-cardbot` | 飞书卡片交互机器人（供应商录入；默认不启长连接） | 8050 |
| `docx-generation` | 本地 Word 占位符生成 | 8060 |
| `snapshot-postgres` | 数据保护快照库 | 5432（仅本机） |
| `feishu-data-protection` | 四张财务表的快照、恢复和锁定规则 | 8070 |

入口配置见 [`compose.yaml`](compose.yaml)。

## 目录说明

```text
compose.yaml          # Docker Compose 栈
.env.example          # 环境变量模板（复制为 .env）
deploy/               # 生产 nginx 配置（compose profile=prod）
pdf-parser/           # PDF 解析服务
feishu-listener/      # 飞书事件监听
feishu-field-parser/  # 字段解析
feishu-files-generation/
feishu-bot/           # 对话机器人（录入 Form Engine；查询转发 n8n）
feishu-bot/n8n/       # 查询 Agent / 知识库同步工作流模板（导入 n8n，勿当录入引擎）
feishu-cardbot/       # 卡片交互机器人（供应商录入；默认不启 WS）
docx-generation/      # 本地 Word 占位符生成
feishu-data-protection/ # 多维表格快照、恢复、手动锁定
```

工作流跑在 ECS 上的 n8n。本地 `workflows/` 只放待导入 ECS 的 JSON，不在本地 n8n 里改。服务源码改完再 push。

本地运行数据与其它不入库内容：

| 路径 | 说明 |
| --- | --- |
| `.env` | 密钥与环境变量 |
| `n8n-data/` | n8n 数据库、凭据、日志、工作流 |
| `files/` | n8n 共享挂载目录（runtime） |
| `*/data/` | 各服务本地 SQLite 等 |
| `workflows/`、`promet/` 等 | 待导入 ECS 的工作流 JSON 与设计稿，不入库，见 `.gitignore` |

## 本地启动

```bash
cp .env.example .env
# 编辑 .env，至少填入 N8N_ENCRYPTION_KEY 与飞书相关变量

docker compose up -d --build
```

- n8n 界面：http://localhost:5678
- 常用健康检查：`http://localhost:8000/health`、`http://localhost:8010/health` 等（见各服务 README）

停止：

```bash
docker compose down
```

## 配置要点

- 环境变量以 [`.env.example`](.env.example) 为准；`.env` 勿提交。
- 飞书监听路由见 [`feishu-listener/config.yaml`](feishu-listener/config.yaml)。
- 各服务细节见对应目录下的 `README.md`（`pdf-parser/`、`feishu-listener/`、`feishu-bot/` 等）。
