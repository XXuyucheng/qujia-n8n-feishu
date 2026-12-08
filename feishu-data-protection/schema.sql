-- 纯粹快照。历史行只追加，不在更新语句里改写 snapshot_event。

CREATE TABLE IF NOT EXISTS snapshot_event (
    id bigserial PRIMARY KEY,
    table_key text NOT NULL,
    record_id text NOT NULL,
    raw_payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    fields jsonb NOT NULL DEFAULT '{}'::jsonb,
    changed_at timestamptz NOT NULL,
    changed_by text NOT NULL DEFAULT '',
    record_status text NOT NULL CHECK (record_status IN ('正常', '锁定', '更新中', '已删除', '恢复中', '管理员修改', '管理员删除')),
    event_type text NOT NULL CHECK (event_type IN ('新增', '更新', '删除', '恢复', '手动锁定', '手动解锁', '非法更改')),
    field_meta_version integer,
    source text NOT NULL CHECK (source IN ('事件', '定时同步', '手动锁定', '一键恢复')),
    feishu_deleted boolean NOT NULL DEFAULT false,
    predecessor_record_id text,
    received_at timestamptz NOT NULL,
    written_at timestamptz NOT NULL,
    source_event_id text
);

CREATE UNIQUE INDEX IF NOT EXISTS snapshot_event_source_record_uidx
    ON snapshot_event (source_event_id, record_id)
    WHERE source_event_id IS NOT NULL AND source_event_id <> '';

CREATE INDEX IF NOT EXISTS snapshot_event_record_time_idx
    ON snapshot_event (table_key, record_id, changed_at DESC);

CREATE INDEX IF NOT EXISTS snapshot_event_changed_at_idx
    ON snapshot_event (changed_at);

CREATE INDEX IF NOT EXISTS snapshot_event_predecessor_idx
    ON snapshot_event (predecessor_record_id);

CREATE TABLE IF NOT EXISTS record_latest (
    table_key text NOT NULL,
    record_id text NOT NULL,
    latest_snapshot_id bigint NOT NULL REFERENCES snapshot_event (id),
    latest_changed_at timestamptz NOT NULL,
    latest_fields jsonb NOT NULL DEFAULT '{}'::jsonb,
    feishu_deleted boolean NOT NULL DEFAULT false,
    record_status text NOT NULL CHECK (record_status IN ('正常', '锁定', '更新中', '已删除', '恢复中', '管理员修改', '管理员删除')),
    predecessor_record_id text,
    restore_basis_id bigint,
    manual_locked boolean NOT NULL DEFAULT false,
    PRIMARY KEY (table_key, record_id)
);

CREATE TABLE IF NOT EXISTS field_meta_version (
    table_key text NOT NULL,
    version integer NOT NULL,
    fields_meta jsonb NOT NULL,
    source text NOT NULL DEFAULT '',
    status text NOT NULL,
    started_at timestamptz,
    ready_at timestamptz,
    PRIMARY KEY (table_key, version)
);

CREATE TABLE IF NOT EXISTS snapshot_parse_queue (
    id bigserial PRIMARY KEY,
    table_key text NOT NULL,
    record_id text NOT NULL,
    raw_payload jsonb NOT NULL,
    changed_at timestamptz,
    changed_by text NOT NULL DEFAULT '',
    received_at timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('待处理', '已完成', '失败')),
    retry_count integer NOT NULL DEFAULT 0,
    error text,
    source_event_id text,
    event_type text NOT NULL,
    action text NOT NULL
);

CREATE INDEX IF NOT EXISTS snapshot_parse_queue_status_idx
    ON snapshot_parse_queue (status, table_key);

CREATE TABLE IF NOT EXISTS protection_setting (
    table_key text PRIMARY KEY,
    lock_condition jsonb NOT NULL DEFAULT '{}'::jsonb,
    update_rule jsonb NOT NULL DEFAULT '{"ignore_field_names": []}'::jsonb,
    whitelist jsonb NOT NULL DEFAULT '[]'::jsonb,
    lock_editors jsonb NOT NULL DEFAULT '[]'::jsonb,
    writeback_enabled boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL,
    updated_by text NOT NULL DEFAULT ''
);

ALTER TABLE protection_setting ADD COLUMN IF NOT EXISTS writeback_enabled boolean NOT NULL DEFAULT false;
ALTER TABLE protection_setting ADD COLUMN IF NOT EXISTS lock_editors jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE record_latest ADD COLUMN IF NOT EXISTS restore_basis_id bigint;
ALTER TABLE record_latest ADD COLUMN IF NOT EXISTS manual_locked boolean NOT NULL DEFAULT false;

ALTER TABLE snapshot_event DROP CONSTRAINT IF EXISTS snapshot_event_record_status_check;
ALTER TABLE snapshot_event ADD CONSTRAINT snapshot_event_record_status_check
    CHECK (record_status IN ('正常', '锁定', '更新中', '已删除', '恢复中', '管理员修改', '管理员删除'));
ALTER TABLE snapshot_event DROP CONSTRAINT IF EXISTS snapshot_event_event_type_check;
ALTER TABLE snapshot_event ADD CONSTRAINT snapshot_event_event_type_check
    CHECK (event_type IN ('新增', '更新', '删除', '恢复', '手动锁定', '手动解锁', '非法更改'));
ALTER TABLE record_latest DROP CONSTRAINT IF EXISTS record_latest_record_status_check;
ALTER TABLE record_latest ADD CONSTRAINT record_latest_record_status_check
    CHECK (record_status IN ('正常', '锁定', '更新中', '已删除', '恢复中', '管理员修改', '管理员删除'));

CREATE TABLE IF NOT EXISTS protected_table (
    table_key text PRIMARY KEY,
    name text NOT NULL,
    table_id text NOT NULL UNIQUE,
    app_token text NOT NULL DEFAULT '',
    source text NOT NULL DEFAULT 'config',
    updated_at timestamptz NOT NULL,
    updated_by text NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS rollback_audit (
    id bigserial PRIMARY KEY,
    table_key text NOT NULL,
    record_id text NOT NULL,
    new_record_id text,
    predecessor_record_id text,
    target_snapshot_id bigint,
    operator_name text NOT NULL,
    operated_at timestamptz NOT NULL,
    operation_type text NOT NULL CHECK (operation_type IN ('锁定回写', '一键恢复', '手动锁定', '手动解锁')),
    diff jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL,
    unwritable_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
    error text
);

ALTER TABLE rollback_audit DROP CONSTRAINT IF EXISTS rollback_audit_operation_type_check;
ALTER TABLE rollback_audit ADD CONSTRAINT rollback_audit_operation_type_check
    CHECK (operation_type IN ('锁定回写', '一键恢复', '手动锁定', '手动解锁'));

CREATE INDEX IF NOT EXISTS rollback_audit_record_idx
    ON rollback_audit (table_key, record_id, operated_at DESC);

CREATE TABLE IF NOT EXISTS user_name_cache (
    open_id text PRIMARY KEY,
    name text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS app_user (
    id bigserial PRIMARY KEY,
    username text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    role text NOT NULL CHECK (role IN ('viewer', 'operator', 'admin')),
    created_at timestamptz NOT NULL
);
