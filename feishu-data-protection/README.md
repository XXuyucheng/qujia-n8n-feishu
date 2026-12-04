# 飞书多维表格数据保护

把发票申请、流水表、业务支出、业务收入记录的增删改收成快照，放在单独的 PostgreSQL 里。页面可以查询快照、预览后恢复、手动锁定，以及按表保存锁定条件和更新规则。

发票申请的自动锁定回写默认仍由已经启用的 n8n 工作流执行，本服务对这张表默认关闭自动回写，避免两边同时写同一条记录。其它已保护的表默认开启：记录处于锁定状态时，白名单以外的改动会写回上一版锁定快照。手动锁定本身只在快照库追加一版状态为「锁定」的记录，不改飞书字段。

## 结构

```text
飞书记录变更
    │
    ▼
feishu-listener
    ├─ continue_matching 旁路 ──► feishu-data-protection:8070/api/events
    │                                  │
    │                                  ├─ GET /api/meta、POST /api/parse
    │                                  │     feishu-field-parser:8020
    │                                  ▼
    │                             snapshot-postgres（库 feishu_snapshot）
    │
    └─ 随后仍命中原来的业务路由 ──► n8n
```

旁路写在 `feishu-listener/config.yaml` 里，位于字段变更路由之后、发票识别之前。四条路由都带 `continue_matching: true`，名字是 `snapshot-invoice-applications`、`snapshot-expense-records`、`snapshot-flow-records`、`snapshot-income-records`。监听器先把这些旁路发出去，再按原来的规则选出第一条普通路由。事件行上的 `route_name` 仍是那条普通路由；只有没有普通路由命中时才记旁路名。每条路由各自后台发送，快照服务慢不会拖住 n8n。

收入表的旁路不写 `app_token`，只按 `table_id` 匹配，避免把它当成默认 Base。

### 代码

| 文件 | 职责 |
| --- | --- |
| `app.py` | HTTP 入口、启动时建表、后台重放队列 |
| `service.py` | 入站、入队、重放、恢复确认、手动锁定、种入规则 |
| `ingest.py` | 从监听器正文抽出每条记录的动作 |
| `parser_client.py` | 调用字段解析服务 |
| `restore.py` | 区分能写回和不能写回的字段 |
| `feishu_write.py` | 用 `lark-oapi` 读取、更新、新建飞书记录 |
| `db.py` | `PostgresStore`；测试用同一套方法的 `MemoryStore` |
| `auth.py` | PBKDF2 口令和签名 cookie |
| `ui.py` | 服务端页面 |
| `config.yaml` | 四张表的 `table_id`、`app_token`、发票锁定基线 |
| `schema.sql` | 建表，启动时执行，可重复执行 |

表键与字段解析服务一致：`invoice_applications`、`flow_records`、`income_records`、`expense_records`。表 ID 和字段 ID 只放在 `config.yaml` 和监听器配置里。

### 库表

历史快照只追加。`record_latest` 与新快照在同一事务里更新，表示这条记录的当前状态。

| 表 | 内容 |
| --- | --- |
| `snapshot_event` | 每一版快照。`record_status` 为正常、锁定、更新中、已删除、恢复中 |
| `record_latest` | 每条记录的最新快照、字段、删除标记、状态 |
| `field_meta_version` | 从解析服务抄来的字段名单，供恢复时把字段名映射回字段 |
| `snapshot_parse_queue` | 元数据更新中或解析服务连不上时暂存的原始事件 |
| `protection_setting` | 每表一行：锁定条件、忽略字段、白名单 |
| `rollback_audit` | 一键恢复和手动锁定的操作记录 |
| `app_user` | 登录账号 |

同一条飞书事件对同一条记录只写一版。手动锁定和一键恢复没有事件 id，可以重复追加。

`lock_condition` 形状是 `{"field_name": "", "equals": ""}`。解析后的字段值相等时，这一版快照记为「锁定」。这只改变快照状态。`update_rule` 形状是 `{"ignore_field_names": []}`。编辑时如果变化字段全部落在这个列表里，或者根本没有字段变化，就不追加。新增和删除不因忽略列表跳过。

首次启动且该表还没有规则时，发票申请种入「开票状态 = 开票中禁止更改」。另外三张表种空规则。之后再启动不会覆盖已经保存的规则。

### 写入

`POST /api/events` 接受监听器现有正文 `{route_name, event}`。删除用 `before_value`，新增和编辑用 `after_value`。

1. 先看这张表的元数据。状态是 `updating`，或解析服务连不上，就把原始事件放进 `snapshot_parse_queue`，并返回 HTTP 200，避免监听器重试把事件丢掉。
2. 否则调用 `POST /api/parse`。不传 `enqueue_if_updating`，不使用解析服务自己的 SQLite 队列。
3. 解析成功后写入 `snapshot_event` 和 `record_latest`。本地还没有这个字段版本时，再读 `GET /api/meta/ready` 记下字段名单。
4. 后台大约每 15 秒重放队列。失败的行保留，重试次数增加。超过 20 次后停止自动重放，行仍在。规则页可以马上重放一轮。

### 页面与权限

必须登录。会话 cookie 签名密钥来自 `SNAPSHOT_SESSION_SECRET`，有效期 12 小时。库里没有用户时，用 `SNAPSHOT_ADMIN_USER`（默认 `admin`）和 `SNAPSHOT_ADMIN_PASSWORD` 创建第一个管理员。之后改环境变量不会改掉已有口令。

| 角色 | 能做的事 |
| --- | --- |
| `viewer` | 查询快照、看记录链、看操作记录 |
| `operator` | 再加一键恢复和手动锁定 |
| `admin` | 再加修改锁定条件、忽略字段、白名单、自动回写开关、新增保护的表，以及立即重放队列 |

`POST /api/events` 不登录，只给同一 compose 网络里的监听器调用。

查询页可按表、记录 id、变动人、时间筛选。记录历史页沿 `predecessor_record_id` 把恢复前后的 id 串成一条。

规则页把锁定条件、忽略字段和白名单分开。白名单是一行一个字段名，表示锁定期间允许留下的改动。锁定字段不在白名单里时，改走状态也会被打回。发票申请的自动回写默认关闭；流水、支出、收入以及页面上新加的表默认开启。发票申请要打开开关之前，先停掉 n8n 的发票锁定工作流。

「保护的表」页可以新增表。服务把表记入数据库，并在挂载的监听配置里追加一条 `continue_matching` 旁路。`app_token` 可以先空着，这时恢复和回写会失败并留下操作记录。

### 恢复与手动锁定

一键恢复先打开预览。确认之前不写飞书。

能写回的类型：文本、数字、单选、多选、日期、复选框、电话、超链接。单选和多选写选项名，日期尽量用原始毫秒时间戳。人员字段只有原始载荷里有 open_id 才写。

不写回：附件、关联、查找、公式、地理位置、自动编号、创建/修改时间、创建人/修改人。快照里没有的字段保持不动。记录还在则更新该 `record_id`；飞书里已经不存在则新建，新快照写 `predecessor_record_id`。写之前把当前状态标为「恢复中」，完成后追加一版来源为「一键恢复」的快照。新建成功后，旧记录回到恢复前的状态。全程写入 `rollback_audit`。

收入表没有 `app_token` 时，预览直接失败并留下操作记录，不会猜默认 Base。飞书凭据用现有的 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`。

手动锁定复制当前快照的字段，追加一版「锁定」，不调用飞书。

## 配置和数据放哪

| 内容 | 位置 | 改完怎么生效 |
| --- | --- | --- |
| Python 代码 | 打进镜像 | 仓库根目录 `docker compose build feishu-data-protection && docker compose up -d feishu-data-protection` |
| `config.yaml` | 只读挂进容器 | 重启 `feishu-data-protection` |
| 数据库口令、会话密钥、管理员口令 | 根目录 `.env`，不提交 | 改后重建容器。已有管理员口令不会被新的 `SNAPSHOT_ADMIN_PASSWORD` 覆盖 |
| 快照数据 | compose 卷 `feishu_snapshot_pgdata` | 不要执行 `docker compose down -v` |

## 本地运行

在仓库根目录的 `.env` 里设置：

```bash
SNAPSHOT_SESSION_SECRET=一串足够长的随机字符串
SNAPSHOT_ADMIN_PASSWORD=管理员口令
```

口令不要包含 `@`、`:`、`/`。compose 会把数据库口令拼进连接串，这些字符会把地址拆坏。默认数据库用户、库名和口令都是 `snapshot`，生产环境请改 `SNAPSHOT_POSTGRES_PASSWORD`。

```bash
docker compose up -d --build snapshot-postgres feishu-field-parser feishu-data-protection
```

国内拉镜像超时可以覆盖：

```bash
FEISHU_DATA_PROTECTION_BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
SNAPSHOT_POSTGRES_IMAGE=docker.m.daocloud.io/library/postgres:16-alpine
```

本机已经有 `postgres:16-alpine` 时，把 `SNAPSHOT_POSTGRES_IMAGE` 设为 `postgres:16-alpine` 即可，不必再拉镜像站。

- 健康检查：`http://localhost:8070/health`
- 页面：`http://localhost:8070/login`
- 监听器转发：`http://feishu-data-protection:8070/api/events`

监听器要收到旁路，还要重建并重启 `feishu-listener`。顺序见下面的 ECS 一节；本地同样适用。

## 手动测试

下面的步骤假设三个容器已经起来，并且用管理员登录。确认写回会改飞书里的真实记录。预览可以看，不要对随手编的记录 id 点确认：飞书里找不到这条记录时，确认会新建一条。

### 1. 服务本身

```bash
curl -sS http://localhost:8070/health
```

应返回 `{"status":"ok"}`。

浏览器打开 `http://localhost:8070/login`。未登录访问 `/` 会回到登录页。口令错误时页面显示「账号或口令不对」。用 `.env` 里的管理员登录后，应看到快照列表，导航里有快照、操作记录、手动锁定、规则。

打开规则页。发票申请的锁定字段是「开票状态」，取值是「开票中禁止更改」。切到业务收入记录，锁定字段和取值都是空的。页面写明这些规则只记在快照里，不会自动回写飞书。

### 2. 投一条事件

把 `TABLE_ID` 换成 `config.yaml` 里发票申请的 `table_id`。`FIELD_ID` 用解析服务已经认识的一个文本或单选字段。记录 id 用一条测试记录，或者用一个不会拿去确认恢复的假 id。

```bash
curl -sS -X POST http://localhost:8070/api/events \
  -H 'Content-Type: application/json' \
  -d '{
    "route_name": "snapshot-invoice-applications",
    "event": {
      "event_id": "manual-snap-1",
      "raw": {
        "header": {"event_id": "manual-snap-1"},
        "event": {
          "table_id": "TABLE_ID",
          "update_time": 1700000000000,
          "operator_id": {"name": "手动测试"},
          "action_list": [{
            "action": "record_edited",
            "record_id": "recManual1",
            "before_value": [{"field_id": "FIELD_ID", "field_value": "旧值"}],
            "after_value": [{"field_id": "FIELD_ID", "field_value": "新值"}]
          }]
        }
      }
    }
  }'
```

解析服务正常时，返回里 `written` 为 1。刷新快照列表，能按变动人「手动测试」找到这版。同一条命令再发一次，`duplicate` 为 1，列表不增加。

把解析服务停掉再发一个新的 `event_id`，应返回 `queued` 为 1，规则页的解析队列出现「待处理」。把解析服务拉起来，等大约 15 秒，或在规则页点「立即重放队列」，该行变为已完成，快照列表出现对应记录。

### 3. 手动锁定

在手动锁定页选择发票申请，填上一步的记录 id，提交。新开的快照页应显示「手动锁定」和「锁定」。到飞书里看这条记录，字段应保持原样。操作记录页有一条「手动锁定」且状态为成功。

### 4. 恢复预览

从快照页打开「预览恢复」。页面应写明：

- 只写回可写字段
- 自动编号新建时用新号
- 快照里没有的字段不会被改
- 写回会覆盖中间改动，成功后难以完全撤销

没有飞书凭据、或收入表没有 `app_token` 时，预览给出明确错误，并且没有确认按钮。不要在这一步对假记录 id 确认。

要用真实记录做一次写回时，先在飞书里改一个可写字段，等快照出现，再把飞书改成别的值，然后只对那一版快照确认恢复。确认后飞书里的可写字段回到该版，自动编号、附件和关联保持不动。操作记录状态为成功。已删除的记录会新建，历史页同时出现旧 id 和新 id。

### 5. 旁路没有截走旧路由

重建并重启监听器后，在发票申请上改一条会触发锁定的记录。监听器页面里，这条事件的路由仍是原来的 `invoice-lock-protect`、`invoice-lock-status-changed` 或 `invoice-lock-deleted`。尝试记录里同时有 `snapshot-invoice-applications` 和原来的 n8n Webhook。快照列表出现这版记录，n8n 里的发票锁定工作流也照常执行。

流水表、支出表做一次同样的检查：原有业务路由仍是事件行上的路由，快照旁路只出现在尝试记录里。

### 6. 自动化测试

```bash
cd feishu-data-protection
python3 -m unittest discover -v
```

连上本机 PostgreSQL 时再跑库测试：

```bash
SNAPSHOT_TEST_DATABASE_URL=postgresql://snapshot:snapshot@127.0.0.1:5432/feishu_snapshot \
  python3 -m unittest test_db.py test_service.py -v
```

未设置这个变量时，库测试会跳过。监听器和字段解析的回归：

```bash
cd feishu-listener && LISTENER_DB_PATH=./data/test-events.sqlite python3 -m unittest test_routes.py -v
cd feishu-field-parser && python3 -m unittest test_app_meta_api.py -v
```

## 备份

在仓库根目录执行：

```bash
feishu-data-protection/scripts/backup-snapshot-db.sh
```

导出文件在 `feishu-data-protection/backups/`，该目录不入库。这一步不会在 ECS 上自动定时执行。需要恢复时，先停 `feishu-data-protection`，再把 SQL 灌回 `snapshot-postgres`，然后启动服务。

## ECS 部署

工作流仍在 ECS 的 n8n 上跑。这个服务跟着同一套 compose 部署，不改发票锁定工作流，也不把快照写进飞书的数据保护表或删除存档表。

### 上线顺序

监听器每次处理事件都会重读挂载的 `config.yaml`。新配置把四条旁路放在业务路由前面。旧镜像不认识 `continue_matching`，会把旁路当成第一条命中并停在那里，发票锁定和流水、支出上的现有工作流就收不到事件。

在 ECS 上按这个顺序做：

1. 先停监听器：`docker compose stop feishu-listener`。
2. 拉取包含本服务、监听器代码和四条旁路配置的版本。
3. 在 `.env` 写入 `SNAPSHOT_SESSION_SECRET`、`SNAPSHOT_ADMIN_PASSWORD`。生产库口令改掉默认的 `snapshot`，并避开 `@`、`:`、`/`。`FEISHU_APP_ID` 和 `FEISHU_APP_SECRET` 沿用现有值，恢复写回要用它们。
4. 构建并启动解析服务、数据库和本服务：

```bash
docker compose up -d --build feishu-field-parser snapshot-postgres feishu-data-protection
```

5. 确认 `curl -sS http://127.0.0.1:8070/health` 返回 ok，并且 `curl -sS http://127.0.0.1:8020/api/meta/ready?table_key=invoice_applications` 能返回字段名单。解析服务还是旧镜像时，事件会堆在队列里，快照先写不出来。
6. 再构建并启动监听器：`docker compose up -d --build feishu-listener`。
7. 用上一节的第 5 步看一条真实变更：旧路由仍在，旁路也有尝试记录。

只改 `feishu-data-protection/config.yaml` 时，重启本服务即可。改 Python 或 `schema.sql` 要重新构建镜像。`schema.sql` 只会补不存在的表，不会改已经存在的列。

### 端口和入口

`deploy/nginx.conf` 只反代 n8n，不要把 8070 或 `/api/events` 加进去。`POST /api/events` 没有登录。

安全组不要放行 **8070** 和 **5432**。5432 在 compose 里已经绑在 `127.0.0.1`。8070 目前映射的是宿主机所有网卡，所以要靠安全组挡住。自己查看页面时用 SSH 转发：

```bash
ssh -L 18070:127.0.0.1:8070 ubuntu@ECS公网IP
```

浏览器打开 `http://localhost:18070/login`。本机 8070 没有被占用时，可以把本地端口改成 8070。

### 数据和回退

快照在命名卷 `feishu_snapshot_pgdata`。`docker compose down` 不会删卷；`docker compose down -v` 会。升级前先跑备份脚本。

本阶段不安装定时备份。磁盘要留给 PostgreSQL 卷，四张表的历史会持续追加。

回退时先停监听器，再撤掉四条 `snapshot-*` 路由或恢复旧的监听配置，然后启动旧的监听器镜像。不要只撤本服务而留着旧镜像加新配置。停掉本服务后，监听器对旁路的转发会失败并按该路由的重试次数重试，业务路由仍会发送。

收入表在确认所属 Base 之前不要补 `app_token`。补错会把恢复写到别的多维表格。
