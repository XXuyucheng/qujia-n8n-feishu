# 飞书字段解析服务

这个服务做两件事：记住每张多维表格现在有哪些列，再把飞书事件里的 `field_id` / `field_value` 翻译成字段名和能看懂的内容。

删除留档仍调用原来的 `POST /api/parse`。本服务不保存业务快照，也不把拉到的字段写回 `config.yaml`。

## 它在链路里的位置

飞书把两类变化都推给 `feishu-listener` 的长连接。监听器按事件类型分开转发：

```mermaid
flowchart LR
  feishu[飞书多维表格]
  listener[feishu-listener]
  parser[字段解析服务 :8020]
  n8n[n8n]
  db[(data/parser_state.sqlite)]

  feishu -->|列被增删改| listener
  feishu -->|记录被增删改| listener
  listener -->|字段变更| parser
  listener -->|记录变更| n8n
  n8n -->|解析删除前的内容| parser
  parser -->|定时去拉最新列| feishu
  parser --> db
```

字段变更走监听器里的路由 `bitable-field-changed-to-parser`，只匹配 `drive.file.bitable_field_changed_v1`，转发到 `http://feishu-field-parser:8020/api/field-events`。记录变更仍走原来的路由，两边互不影响。

2026-11-30 在发票申请表上测过：删掉一列临时字段后，监听器收到删除事件并转发成功，这张表写出一份来源为 `event` 的新字段名单。新增列的事件可能晚一两分钟才到。列如果已经删掉，再收到新增事件时，拉下来的名单和当前名单一样，就不会再写一版。

## 字段名单放在哪里

每张表的「有哪些列、什么类型、选项叫什么、日期怎么显示」叫字段名单。解析时靠它把 `fld...` 对上「策划师」「开票金额」这种名字。

名单有两个存放处：

| 存放处                                            | 作用                                                                     |
| ------------------------------------------------- | ------------------------------------------------------------------------ |
| `config.yaml`                                   | 第一次启动时的表清单和字段引导。服务把它导入 SQLite 之后，以 SQLite 为准 |
| `data/parser_state.sqlite` 的 `tracked_table` | 当前要跟踪哪些表。调试页改的是这里                                       |
| 同文件的 `field_meta_version`                   | 每张表的字段名单。解析用最新一版状态为 `ready` 的                      |

服务启动时，YAML 里还没登记过的表会插入为启用。这张表如果还没有就绪版，就把 YAML 里的 `fields` 导入成第 1 版，来源记为 `yaml`。之后再拉到新名单，解析就用 SQLite 里的版本。程序不会把飞书上的列写回 YAML。在调试页移除的表会留下一条记录，重启时不会再从 YAML 自动加回来。

飞书官方接口返回的字段是下划线命名。入库前会转成解析器原来用的驼峰命名，例如 `field_id` 变成 `id`，日期格式和公式类型也会对齐。

## 名单什么时候更新

有两条更新路，最后都是「把这张表的列完整拉一遍，再和当前就绪版比较」：

1. **定时拉取**，默认每 600 秒一次，环境变量 `FIELD_PARSER_SYNC_INTERVAL_SECONDS` 可改。这是兜底，事件晚到或漏掉时靠它补上。
2. **字段变更事件**。有人在飞书里增删改列时，监听器把事件转过来。服务只把事件当成「这张表该重新拉一次」的信号，不会按事件里的前后差异去打补丁。

比较结果：

- 列没有变化：保持当前就绪版，不新开一版。
- 列有变化：先记一版 `updating`，拉完并转换成功后标成 `ready`。这一版的来源是 `scheduled_pull` 或 `event`。
- 拉取失败：这一版标成 `failed`。上一版 `ready` 还在，解析继续用它。定时循环会再试失败的表。某张表失败不影响其它表。
- 事件里的 `table_id` 不在启用名单里：忽略，并返回 `unknown_table`。停用的表也是这样。

同一张表如果已经有一版正在 `updating`，不会再平行开一版。

调试页 `GET /ui` 上方管理跟踪的表，解析下拉框只列出启用的表，并显示 `version N · 状态`。`GET /api/meta` 能看到每张启用的表当前用的是哪一版、从哪来的。

## 一次解析怎么走

调用方把一张表和一组 `field_id` / `field_value` 交给 `POST /api/parse`。服务找出这张表最新的 `ready` 名单，把值译成字段名对象；`format=text` 时再拼成可写入多行文本的几行字。

更新进行中时，默认仍用上一份 `ready` 立刻解析。删除留档就是这种用法，请求里不要带 `enqueue_if_updating`。

请求带上 `enqueue_if_updating=true`，并且这张表正处于 `updating`，服务先不解析，把原始记录放进 SQLite 队列表 `snapshot_parse_queue`，HTTP 返回 202。名单变为 `ready` 后，服务把这张表的待处理记录解析出来。失败的条目留在队列里并增加重试次数，不会删掉。

队列排空后的默认去向是打一条日志，不写业务库。以后若要落快照，换掉这个写出步骤即可，版本闸门和队列不用改。

一张表从来没有过 `ready` 版时，解析退回 YAML 里的 `fields`。这时结果里 `field_meta_version` 为 `null`，`meta_status` 为 `yaml_fallback`。

## 代码、配置和数据各放哪

| 内容                     | 位置                                                                   | 改完怎么生效                                                                                          |
| ------------------------ | ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Python 代码              | 打进镜像                                                               | 在仓库根目录 `docker compose build feishu-field-parser && docker compose up -d feishu-field-parser` |
| 首次引导 `config.yaml` | 只读挂进容器                                                           | 改文件后重启该容器。已经导入或已经移除的表不会被这次修改覆盖                                          |
| 跟踪名单、字段名单和队列 | `feishu-field-parser/data/parser_state.sqlite`                       | 可写卷，已在 `.gitignore` 里。调试页直接改跟踪名单                                                  |
| 字段变更转发             | `feishu-listener/config.yaml` 的 `bitable-field-changed-to-parser` | 监听器每次处理事件都会重读配置，改路由不用重建监听器镜像                                              |

监听器要能收到字段事件，镜像里必须注册 `register_p2_drive_file_bitable_field_changed_v1`。不要再同时用自定义事件方式注册同一个类型，SDK 会报处理器重复并让长连接起不来。监听器代码同样打进镜像，改 `feishu-listener/app.py` 后要单独重建 `feishu-listener`。

没有 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 时，已有名单仍可解析，调试页仍可停用或移除。加入新表、读取 Base 里的数据表、以及同步接口返回 503，响应里不含密钥。定时拉取也不会跑。

## 启动和查看

```bash
docker compose up -d feishu-field-parser
```

国内拉 `python:3.12-slim` 超时时，构建默认走镜像站 `docker.1ms.run`，也可用环境变量 `FEISHU_FIELD_PARSER_BASE_IMAGE` 覆盖。

本机调试页：

```text
http://localhost:8020/ui
```

健康检查：

```bash
curl http://localhost:8020/health
```

ECS 上同样是 8020。不要把这个端口对公网开放。在自己的电脑上做 SSH 转发，隧道保持开着，再用本机浏览器打开。本机 8020 已被占用时，把本地端口改成 18020：

```bash
ssh -L 18020:127.0.0.1:8020 ubuntu@ECS公网IP
```

```text
http://localhost:18020/ui
```

本地不走 Docker：

```bash
cd feishu-field-parser
.venv/bin/pip install -r requirements.txt
FIELD_PARSER_CONFIG_PATH=./config.yaml \
FIELD_PARSER_DATA_DIR=./data \
FIELD_PARSER_SYNC_ENABLED=false \
.venv/bin/python app.py
```

## 管理要跟踪的表

打开调试页 `GET /ui`。上方的「跟踪的表」可以：

- 读取默认 Base 里的数据表，勾选并填写 `table_key` 后加入。加入后马上拉一次字段名单。
- 手工填写名称、`table_key`、`table_id`。另一个 Base 可以填它的 token，页面不会再把 token 显示出来。
- 停用：不再定时拉取，字段变更也忽略。已有名单仍可解析，避免误伤删除留档。解析下拉框不再列出它。
- 移除：解析和事件都不再认识这张表。字段名单的历史版本还留在 SQLite 里。

同一 Base 里新加的表，会被现有监听路由 `bitable-field-changed-to-parser` 覆盖。另一个 Base 只能靠定时拉取。

`config.yaml` 仍然是第一次启动的引导。`tables.<key>` 需要 `name`、`table_id`，`app_token` 可以不写。不写时用环境变量 `FEISHU_BASE_ID`。`fields` 只作为第一版引导。日常加表、停用和移除都在调试页完成。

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

当前登记的表：

| table_key                | 表名         | table_id         |
| ------------------------ | ------------ | ---------------- |
| `income_records`       | 业务收入记录 | tblABGfJ0B1sE5tV |
| `quote_records`        | 订单记录     | tbl91gZyDPCLhlva |
| `invoice_applications` | 发票申请表   | tbl1qdQwcE3jEjlR |
| `expense_records`      | 业务支出表   | tbl8jKSb6kHvKlCL |
| `flow_records`         | 流水表       | tblqObCmK0l85u9s |

日常改列不用再手工导出。`scripts/merge_table_fields.py` 只留给紧急情况：把一份导出的 fields JSON 合并进 YAML，给还没有就绪版的表当引导数据。

## 接口

列出表，含当前版本和状态：

```bash
curl http://localhost:8020/api/tables
```

按 `table_key` 解析：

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

按 `table_id` 解析。n8n 删除事件直接带表 ID 时用这个。两个都传时以 `table_key` 为准：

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

| 字段                    | 必填   | 说明                                                           |
| ----------------------- | ------ | -------------------------------------------------------------- |
| `table_key`           | 二选一 | 配置里的 key，如 `quote_records`                             |
| `table_id`            | 二选一 | 飞书表 ID                                                      |
| `records`             | 是     | `before_value` / `after_value` 数组，或一段 JSON/JS 字符串 |
| `format`              | 否     | `object`（默认）或 `text`                                  |
| `enqueue_if_updating` | 否     | 为 `true` 且该表正在更新名单时，先入队并返回 202             |

`format=text` 的响应里多一个 `text`，适合写进飞书多行文本。响应还会带 `field_meta_version`、`meta_status`、`queued`。

其它接口：

| 方法   | 路径                                | 作用                                                                                        |
| ------ | ----------------------------------- | ------------------------------------------------------------------------------------------- |
| GET    | `/health`                         | 健康检查                                                                                    |
| GET    | `/ui`                             | 调试页：管理跟踪表，并手动解析                                                              |
| GET    | `/api/tracked-tables`             | 跟踪名单，含停用的表。不返回 token                                                          |
| POST   | `/api/tracked-tables`             | 加入一张表并立即拉名单。没有飞书凭据时返回 503，不写入                                      |
| PATCH  | `/api/tracked-tables/{table_key}` | 改名称或 `enabled`                                                                        |
| DELETE | `/api/tracked-tables/{table_key}` | 移除。历史字段版本保留                                                                      |
| GET    | `/api/feishu-tables`              | 列出默认 Base 里的数据表，并标出哪些已经在跟踪                                              |
| GET    | `/api/meta`                       | 每张启用的表的就绪版本、状态、字段数、来源                                                  |
| GET    | `/api/meta/versions?table_key=`   | 这张表的历史版本摘要                                                                        |
| GET    | `/api/meta/ready?table_key=`      | 当前解析用的字段名单。`status` 是最新版本的状态；正在更新时 `fields` 仍是上一份就绪名单 |
| POST   | `/api/meta/sync`                  | 立即拉名单。正文可带 `table_key` 或 `table_id`，省略则拉全部已登记的表                  |
| POST   | `/api/field-events`               | 接字段变更事件。监听器会包一层 `{route_name, event}`，这里会拆开                          |
| POST   | `/api/parse-queue`                | 把原始 `records` 写入队列                                                                 |
| GET    | `/api/parse-queue?table_key=`     | 看待处理和处理失败的条目                                                                    |

## 值会怎么翻译

- 空字符串变成 `null`。
- JSON 字符串会先解开。
- `{ "bus_type": [...], "data": [...] }` 取 `data` 里的实际值。
- 文本字段取出纯文字，不再留下 `{type, text}`。
- 单选、多选按选项 id 换成选项名称。
- 日期按 `property.dateFormat` 格式化，例如 `yyyy/MM/dd` 只输出日期。
- 人员优先用 `field_identity_value.users` 里的姓名，多人用逗号分隔。
- 名单里没有的字段放进 `_unknown_fields`。`format=text` 时追加在末尾，形如 `[未配置字段] fldXXX: ...`。

## 删除留档怎么接

记录删除仍由监听器转给 n8n，n8n 再来问本服务「删掉之前写了什么」：

1. Code 节点从 `event.raw.event` 取出 `table_id` 和 `action_list[].before_value`。
2. HTTP Request 调用 `http://feishu-field-parser:8020/api/parse`，正文是 `{ "table_id": "...", "records": [...], "format": "text" }`。
3. 把响应里的 `text` 写入备份表的「删除内容」。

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

这次调用不传 `enqueue_if_updating`。名单正在更新时，仍用上一份就绪名单马上译出文字。

## 以后要写快照时接哪里

本服务现在停在「译出可读内容」。译完的对象在 `POST /api/parse` 响应的 `object` 里，用的名单版本在 `field_meta_version` 里。

需要暂存的记录进本地表 `snapshot_parse_queue`。名单就绪后，`SyncService.drain_table` 调用 `ParsedSink.write_parsed(...)`。现在的 `LoggingParsedSink` 只写日志。以后的写入器沿用这个方法，把译出的对象、记录 ID、变更时间和名单版本写进当时定下的快照结构。

`FieldMetaStore` 和 `ParseQueue` 可以换成别的存储，方法名保持不变。换存储时，`ready` / `updating` / `failed` 的含义保持现在这样。

## 测试

```bash
cd feishu-field-parser
.venv/bin/python -m unittest discover -s . -p 'test_*.py' -v
```

单测关闭定时拉取，数据放临时目录，飞书客户端用假对象，不访问真实接口。

字段变更事件的官方说明：https://open.feishu.cn/document/server-docs/docs/drive-v1/event/list/bitable_field_changed?lang=zh-CN
