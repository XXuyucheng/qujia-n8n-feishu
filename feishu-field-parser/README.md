# Feishu Field Parser

飞书多维表格字段内容解析工具：把飞书事件里的 `field_id` / `field_value` 数组，结合已就绪的字段元数据，解析为以字段名为 key 的可读对象或文本。`config.yaml` 是表注册表和首次引导；一旦某张表有就绪版本，解析以 `data/parser_state.sqlite` 里的版本为准。

## 启动

```bash
docker compose up -d feishu-field-parser
```

国内构建若出现 `load metadata for docker.io/library/python:3.12-slim` 超时，项目已默认使用镜像站 `docker.1ms.run`；也可在 `.env` 中设置 `FEISHU_FIELD_PARSER_BASE_IMAGE` 覆盖。

本地 UI：

```text
http://localhost:8020/ui
```

健康检查与同步：

```bash
curl http://localhost:8020/health
curl http://localhost:8020/api/meta
curl -X POST http://localhost:8020/api/meta/sync
curl -X POST http://localhost:8020/api/parse \
  -H 'Content-Type: application/json' \
  -d '{"table_key":"income_records","records":[]}'
```

没有 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 时，解析仍可用，`POST /api/meta/sync` 返回 503，错误信息里不会带密钥。定时拉取默认开启，间隔 `FIELD_PARSER_SYNC_INTERVAL_SECONDS`（默认 600 秒），作为字段变更事件的兜底。

本地不走 Docker：

```bash
cd feishu-field-parser
.venv/bin/pip install -r requirements.txt
FIELD_PARSER_CONFIG_PATH=./config.yaml \
FIELD_PARSER_DATA_DIR=./data \
FIELD_PARSER_SYNC_ENABLED=false \
.venv/bin/python app.py
```

## 配置

配置文件为 `feishu-field-parser/config.yaml`，在 Docker Compose 中只读挂载到 `/app/config.yaml`。版本库写到可写卷 `feishu-field-parser/data/`。`tables.<key>` 含 `name`、`table_id`、可选 `app_token`，以及作为引导的 `fields`。未写 `app_token` 时回退到环境变量 `FEISHU_BASE_ID`。程序不会把拉到的 fields 写回这份 YAML。

业务收入记录在 `feishu-listener` 里没有对应路由，不能假定它和另外四张表是同一个 Base。缺 token 或拉错 Base 时，只把该表记为 `failed`，其它表继续。

新增表格时，在 `tables` 下添加一个 key：

```yaml
tables:
  income_records:
    name: 业务收入记录
    table_id: tblABGfJ0B1sE5tV
    fields:
      - id: fldw9sa0WQ
        type: 3
        name: 类型
        property:
          options:
            - id: optgUHwD7r
              name: 业务收入-定金
```

解析器主要使用 `id`、`type`、`name`、`property.options` 和 `property.dateFormat`。其它飞书 meta 字段可以原样放入，解析器会忽略不需要的部分。

当前已配置的表格 key：

| table_key | 表名 | table_id |
| --- | --- | --- |
| `income_records` | 业务收入记录 | tblABGfJ0B1sE5tV |
| `quote_records` | 订单记录 | tbl91gZyDPCLhlva |
| `invoice_applications` | 发票申请表 | tbl1qdQwcE3jEjlR |
| `expense_records` | 业务支出表 | tbl8jKSb6kHvKlCL |
| `flow_records` | 流水表 | tblqObCmK0l85u9s |

日常字段变更不要再靠手工导出。`scripts/merge_table_fields.py` 只留给紧急离线合并：把导出的 fields JSON 写入 YAML，作为还没有就绪版本时的引导数据。

## API

列出表格：

```bash
curl http://localhost:8020/api/tables
```

解析字段数组（按 `table_key`）：

```bash
curl -X POST http://localhost:8020/api/parse \
  -H 'Content-Type: application/json' \
  -d '{
    "table_key": "income_records",
    "records": [
      { "field_id": "fldw9sa0WQ", "field_value": "optgUHwD7r" }
    ]
  }'
```

解析字段数组（按 `table_id`，适合 n8n 删除事件直接传 `table_id`）：

```bash
curl -X POST http://localhost:8020/api/parse \
  -H 'Content-Type: application/json' \
  -d '{
    "table_id": "tbl91gZyDPCLhlva",
    "records": [
      { "field_id": "fld6UQO969", "field_value": "{\"users\":[{\"name\":\"阿铭\"}]}" }
    ],
    "format": "text"
  }'
```

请求参数：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `table_key` | 二选一 | 配置中的表格 key，如 `quote_records` |
| `table_id` | 二选一 | 飞书表 ID，如 `tbl91gZyDPCLhlva`；与 `table_key` 同时传时优先 `table_key` |
| `records` | 是 | `before_value` / `after_value` 数组，或 JS/JSON 字符串 |
| `format` | 否 | `object`（默认）或 `text` |
| `enqueue_if_updating` | 否 | 为 `true` 且该表正在更新元数据时，不解析草稿，把记录写入本地队列并返回 202 |

`format=object` 返回示例：

```json
{
  "table_key": "quote_records",
  "table_name": "订单记录",
  "object": {
    "策划师": "阿铭",
    "客户需求": "客户想做一日团建，约30人"
  },
  "warnings": [],
  "field_meta_version": 1,
  "meta_status": "ready",
  "queued": false
}
```

`format=text` 额外返回 `text` 字段，适合直接写入飞书多行文本：

```json
{
  "table_key": "quote_records",
  "table_name": "订单记录",
  "object": { "...": "..." },
  "text": "策划师: 阿铭\n客户需求: 客户想做一日团建，约30人",
  "warnings": [],
  "field_meta_version": 1,
  "meta_status": "ready",
  "queued": false
}
```

`records` 也可以传字符串形式的 JS/JSON 数组，方便从飞书日志或 n8n 里直接复制粘贴。

## 解析说明

- 空字符串解析为 `null`。
- JSON 字符串会自动解析。
- `{ "bus_type": [...], "data": [...] }` 会优先取 `data` 的实际值。
- 文本字段会提取 `[{"type":"text","text":"..."}]` 中的纯文本，不再输出 `{type, text}` 结构。
- 单选/多选字段会根据 `property.options[].id` 转成选项名称。
- 日期字段支持毫秒/秒时间戳、已有日期字符串，并按 `property.dateFormat` 格式化（如 `yyyy/MM/dd` 仅输出日期）。
- 人员字段优先使用 `field_identity_value.users`，输出为姓名；多人用逗号分隔，如 `徐雅琪, 魏航杰`。
- 未在 meta 中找到的字段会放在 `_unknown_fields`；`format=text` 时以 `[未配置字段] fldXXX: ...` 追加在末尾。

## n8n 删除留档工作流建议

删除事件经 `feishu-listener` 转发后，可在 n8n 中按以下方式调用：

1. **Code 节点**：从 `event.raw.event` 提取 `table_id` 与 `action_list[].before_value`。
2. **HTTP Request 节点**：
   - URL: `http://feishu-field-parser:8020/api/parse`
   - Body: `{ "table_id": "...", "records": [...], "format": "text" }`
3. **飞书写回**：将响应中的 `text` 写入备份表的「删除内容」字段。

Code 节点提取示例：

```javascript
const event = $json.body?.event || $json.event || $json;
const raw = event.raw?.event || {};
const action = (raw.action_list || []).find(a => a.action === 'record_deleted') || {};
return [{
  table_id: raw.table_id,
  record_id: action.record_id,
  before_value: action.before_value || [],
}];
```

注意：删除留档不传 `enqueue_if_updating`。表正在更新时，这次调用仍用上一份已就绪元数据即时解析。没有任何就绪版本时回退 YAML，`field_meta_version` 为 `null`，`meta_status` 为 `yaml_fallback`。

其它接口：

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/meta` | 每张表的就绪版本、状态、字段数、来源 |
| GET | `/api/meta/versions?table_key=` | 历史版本摘要，不含密钥 |
| POST | `/api/meta/sync` | 可选 `table_key` 或 `table_id`；省略则拉全部已注册表 |
| POST | `/api/field-events` | 接收字段变更事件，或 listener 再包一层 `body` 的转发 |
| POST | `/api/parse-queue` | 把原始 `records` 写入持久队列 |
| GET | `/api/parse-queue?table_key=` | 查看 pending/failed 摘要 |

无变化的拉取不进入更新闸门。拉取失败只把该表标为 `failed` 并保留队列，定时循环会再试。

## 字段变更事件

结论：**未接通**。本机这次升级没有改开发者后台，也没有改 `feishu-listener` 或公网 Webhook。定时拉取仍然是兜底。`POST /api/field-events` 可以单测和手工触发。

核对清单（做完再改接线，不要先改监听路由）：

| 步骤 | 状态 |
| --- | --- |
| 开发者后台添加并发布 `drive.file.bitable_field_changed_v1` | 未做 |
| 开通列出字段和订阅所需权限（`base:field:read` 或 `bitable:app`；应用身份订阅时同时要有应用身份和用户身份的 `bitable:app` 或 `drive:drive`） | 未做 |
| 应用是被监测多维表格的管理员 | 未做 |
| 按 Base 调用订阅，`file_type=bitable`，非文件夹不传 `event_type` | 未做 |
| 实测长连接能否收到该事件 | 未做 |
| 若长连接可用，再给 listener 增加只匹配该 `event_type` 的路由，转发到 `http://feishu-field-parser:8020/api/field-events` | 未做 |
| 若只有 Webhook 可用，再为本服务增加带 challenge 验签的入口 | 未做 |

现有 listener 只注册了 `drive.file.bitable_record_changed_v1`。字段变更是另一种 `event_type`，以后若接线，不要占用记录变更路由。文档：https://open.feishu.cn/document/server-docs/docs/drive-v1/event/list/bitable_field_changed?lang=zh-CN

## 以后快照写入器怎么接

本切片不写项目快照库。

- `POST /api/parse` 的 `object` 是以字段名为键的可读值，`field_meta_version` 是这次用的元数据版本。
- 更新期间要留待解析的记录：请求带 `enqueue_if_updating=true`，或调用 `POST /api/parse-queue`。数据进本地 SQLite 表 `snapshot_parse_queue`。
- 该表元数据就绪后，`SyncService.drain_table` 调用 `ParsedSink.write_parsed(item, parsed, field_meta_version)`。默认实现是 `LoggingParsedSink`，只打日志。以后的写入器注入自己的 sink，把 `parsed["object"]`、`item.record_id`、`item.changed_at`、`item.changed_by` 和 `field_meta_version` 写进当时已确认的快照结构。
- `FieldMetaStore` 和 `ParseQueue` 可以换成别的存储，方法名不变。是否改用 PostgreSQL 还没定，换存储时不要改闸门语义。

## 测试

```bash
cd feishu-field-parser
.venv/bin/python -m unittest discover -s . -p 'test_*.py' -v
```

单测把 `FIELD_PARSER_SYNC_ENABLED` 设为 `false`，数据目录用临时目录，飞书客户端用假对象，不打真实 API。
