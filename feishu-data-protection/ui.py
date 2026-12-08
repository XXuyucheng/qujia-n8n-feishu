from __future__ import annotations

import json
from datetime import datetime, timezone
from html import escape
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ingest import coerce_time, lock_rule

SHANGHAI = ZoneInfo("Asia/Shanghai")

STYLE = """
body { margin: 0; font: 14px/1.5 "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; color: #1f2329; background: #f5f6f7; }
header { display: flex; justify-content: space-between; gap: 16px; align-items: center; padding: 0 20px; height: 56px; background: #fff; border-bottom: 1px solid #dee0e3; }
header strong { font-size: 16px; }
nav { display: flex; align-items: center; gap: 4px; }
nav a { color: #1f2329; text-decoration: none; padding: 6px 10px; border-radius: 6px; }
nav a:hover { background: #f2f3f5; }
main { max-width: 1180px; margin: 0 auto; padding: 20px; }
h1 { font-size: 20px; font-weight: 600; margin: 0 0 12px; }
h2 { font-size: 16px; margin: 20px 0 8px; }
.card { background: #fff; border: 1px solid #dee0e3; border-radius: 8px; padding: 16px; margin: 0 0 16px; overflow-x: auto; }
.toolbar { display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end; margin-bottom: 12px; }
table { width: 100%; border-collapse: collapse; background: #fff; }
th, td { border-bottom: 1px solid #eff0f1; text-align: left; padding: 8px 10px; vertical-align: middle; white-space: nowrap; }
th { position: sticky; top: 0; background: #f5f6f7; color: #646a73; font-weight: 500; font-size: 12px; }
tr:hover td { background: #f8f9fa; }
a { color: #3370ff; }
label { display: flex; flex-direction: column; gap: 6px; font-size: 13px; color: #646a73; min-width: 180px; }
input, select, textarea { font: inherit; color: #1f2329; padding: 7px 8px; border: 1px solid #dee0e3; border-radius: 6px; background: #fff; }
textarea { min-height: 88px; resize: vertical; }
button, .button { background: #3370ff; color: #fff; border: 0; border-radius: 6px; padding: 7px 12px; text-decoration: none; display: inline-block; cursor: pointer; }
button.ghost { background: #fff; color: #1f2329; border: 1px solid #dee0e3; }
.warn { background: #fff7e8; border: 1px solid #ffd599; border-radius: 6px; padding: 12px; }
.error { background: #fef0f0; border: 1px solid #f7c1c1; border-radius: 6px; padding: 12px; color: #d83931; }
.ok { background: #f0fbef; border: 1px solid #c3e7b4; border-radius: 6px; padding: 12px; }
pre { white-space: pre-wrap; word-break: break-word; background: #f8f9fa; border-radius: 6px; padding: 12px; }
.muted { color: #8f959e; }
nav .muted { margin-left: 8px; }
.pill { display: inline-block; border-radius: 10px; padding: 0 8px; font-size: 12px; line-height: 20px; background: #f2f3f5; }
.pill.lock { background: #fff3e8; color: #de7802; }
.pill.deleted { background: #fef0f0; color: #d83931; }
.pill.ok { background: #e8f7e8; color: #2ea121; }
.section { display: grid; gap: 12px; margin-top: 8px; }
.check { flex-direction: row; align-items: center; color: #1f2329; min-width: 0; }
"""


def fmt_dt(value: Any) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, datetime):
        parsed = coerce_time(value)
        if parsed is None:
            return escape(str(value))
        value = parsed
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return escape(value.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"))


def page(title: str, body: str, user: Optional[Dict[str, Any]]) -> str:
    nav = ""
    if user is not None:
        nav = (
            "<nav>"
            "<a href='/'>快照</a>"
            "<a href='/tables'>保护的表</a>"
            "<a href='/settings'>规则</a>"
            + ("<a href='/lock'>手动锁定</a>" if user.get("role") == "admin" else "")
            + "<a href='/audits'>操作记录</a>"
            f"<span class='muted'>{escape(user['username'])} · {escape(user['role'])}</span>"
            "<form method='post' action='/logout' style='display:inline'>"
            "<button class='ghost' type='submit'>退出</button></form>"
            "</nav>"
        )
    return (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        f"<title>{escape(title)}</title><style>{STYLE}</style></head><body>"
        f"<header><strong>数据快照</strong>{nav}</header><main>{body}</main></body></html>"
    )


def login_page(error: str = "") -> str:
    message = f"<p class='error'>{escape(error)}</p>" if error else ""
    body = (
        "<h1>登录</h1>"
        + message
        + "<form method='post' action='/login' class='stack'>"
        "<label>账号<input name='username' autocomplete='username'></label>"
        "<label>口令<input name='password' type='password' autocomplete='current-password'></label>"
        "<button type='submit'>登录</button></form>"
    )
    return page("登录", body, None)


def status_pill(value: str) -> str:
    text = str(value or "")
    kind = "ok" if text == "正常" else "lock" if text in {"锁定", "管理员修改"} else "deleted" if text in {"已删除", "管理员删除"} else ""
    return f"<span class='pill {kind}'>{escape(text)}</span>"


def snapshot_list_page(
    user: Dict[str, Any],
    rows: List[Dict[str, Any]],
    tables: List[Dict[str, str]],
    filters: Dict[str, str],
) -> str:
    options = ["<option value=''>全部表</option>"]
    for table in tables:
        selected = " selected" if filters.get("table_key") == table["key"] else ""
        options.append(
            f"<option value='{escape(table['key'])}'{selected}>{escape(table['name'])}</option>"
        )
    body = [
        "<h1>快照</h1>",
        "<div class='card'><form class='toolbar' method='get' action='/'>",
        f"<label>表<select name='table_key'>{''.join(options)}</select></label>",
        f"<label>记录<input name='record_id' value='{escape(filters.get('record_id', ''))}'></label>",
        f"<label>变动人<input name='changed_by' value='{escape(filters.get('changed_by', ''))}'></label>",
        f"<label>从<input type='datetime-local' name='changed_from' value='{escape(filters.get('changed_from', ''))}'></label>",
        f"<label>到<input type='datetime-local' name='changed_to' value='{escape(filters.get('changed_to', ''))}'></label>",
        "<button type='submit'>查找</button></form>",
        "<table><tr><th>时间</th><th>表</th><th>记录</th><th>类型</th><th>状态</th><th>变动人</th><th></th></tr>",
    ]
    for row in rows:
        record_href = f"/records/{quote(row['table_key'])}/{quote(row['record_id'])}"
        body.append(
            "<tr>"
            f"<td>{fmt_dt(row.get('changed_at'))}</td>"
            f"<td>{escape(row['table_key'])}</td>"
            f"<td><a href='{record_href}'>{escape(row['record_id'])}</a></td>"
            f"<td>{escape(row.get('event_type') or '')}</td>"
            f"<td>{status_pill(row.get('record_status') or '')}</td>"
            f"<td>{escape(row.get('changed_by_label') or row.get('changed_by') or '')}</td>"
            f"<td><a href='/snapshots/{row['id']}'>打开</a></td>"
            "</tr>"
        )
    if not rows:
        body.append("<tr><td colspan='7'>没有符合条件的快照</td></tr>")
    body.append("</table></div>")
    return page("快照", "".join(body), user)


def snapshot_detail_page(user: Dict[str, Any], row: Dict[str, Any], can_restore: bool) -> str:
    restore = ""
    if can_restore:
        restore = f"<p><a class='button' href='/restore/{row['id']}'>预览恢复</a></p>"
    history_href = f"/records/{quote(row['table_key'])}/{quote(row['record_id'])}"
    raw = json.dumps(row.get("raw_payload") or {}, ensure_ascii=False, indent=2, default=str)
    fields = json.dumps(row.get("fields") or {}, ensure_ascii=False, indent=2, default=str)
    predecessor = row.get("predecessor_record_id") or ""
    pred = ""
    if predecessor:
        pred = (
            f"<p>承接旧记录 <a href='/records/{quote(row['table_key'])}/{quote(predecessor)}'>"
            f"{escape(predecessor)}</a></p>"
        )
    body = (
        f"<h1>快照 {row['id']}</h1>"
        f"<p>{escape(row['table_key'])} · {escape(row['record_id'])} · "
        f"{escape(row.get('event_type') or '')} · {escape(row.get('record_status') or '')}</p>"
        f"<p>变动人 {escape(row.get('changed_by_label') or row.get('changed_by') or '')} · {fmt_dt(row.get('changed_at'))} · "
        f"来源 {escape(row.get('source') or '')}</p>"
        f"<p><a href='{history_href}'>这条记录的历史</a></p>"
        + pred
        + restore
        + "<h2>解析记录</h2>"
        + f"<pre>{escape(fields)}</pre>"
        + "<h2>原始数据</h2>"
        + f"<pre>{escape(raw)}</pre>"
    )
    return page(f"快照 {row['id']}", body, user)


def history_page(user: Dict[str, Any], table_key: str, record_id: str, rows: List[Dict[str, Any]]) -> str:
    body = [
        f"<h1>{escape(table_key)} · {escape(record_id)}</h1>",
        "<p>这里把旧记录 id 和新记录 id 串成一条历史。</p>",
        "<table><tr><th>时间</th><th>记录</th><th>旧记录</th><th>类型</th><th>状态</th><th>变动人</th><th></th></tr>",
    ]
    for row in rows:
        body.append(
            "<tr>"
            f"<td>{fmt_dt(row.get('changed_at'))}</td>"
            f"<td>{escape(row['record_id'])}</td>"
            f"<td>{escape(row.get('predecessor_record_id') or '')}</td>"
            f"<td>{escape(row.get('event_type') or '')}</td>"
            f"<td>{escape(row.get('record_status') or '')}</td>"
            f"<td>{escape(row.get('changed_by_label') or row.get('changed_by') or '')}</td>"
            f"<td><a href='/snapshots/{row['id']}'>打开</a></td>"
            "</tr>"
        )
    if not rows:
        body.append("<tr><td colspan='7'>还没有快照</td></tr>")
    body.append("</table>")
    return page("记录历史", "".join(body), user)


def restore_page(user: Dict[str, Any], preview: Dict[str, Any], snapshot_id: int) -> str:
    warnings = "".join(f"<li>{escape(item)}</li>" for item in preview.get("warnings") or [])
    error = preview.get("error") or ""
    error_html = f"<p class='error'>{escape(error)}</p>" if error else ""
    rows = ["<table><tr><th>字段</th><th>快照</th><th>当前飞书</th><th>是否变化</th></tr>"]
    for change in preview.get("changes") or []:
        rows.append(
            "<tr>"
            f"<td>{escape(str(change['name']))}</td>"
            f"<td><pre>{escape(json.dumps(change.get('snapshot'), ensure_ascii=False, default=str))}</pre></td>"
            f"<td><pre>{escape(json.dumps(change.get('current'), ensure_ascii=False, default=str))}</pre></td>"
            f"<td>{'是' if change.get('changed') else '否'}</td>"
            "</tr>"
        )
    rows.append("</table>")
    skipped = ["<h2>不能写回</h2><ul>"]
    for item in preview.get("skipped") or []:
        skipped.append(f"<li>{escape(item.get('name') or '')}：{escape(item.get('reason') or '')}</li>")
    skipped.append("</ul>")
    mode = "新建一条记录" if preview.get("mode") == "create" else "更新现有记录"
    button = ""
    if not error:
        button = (
            f"<form method='post' action='/restore/{snapshot_id}'>"
            "<button type='submit'>确认写回</button></form>"
        )
    body = (
        f"<h1>恢复预览 · 快照 {snapshot_id}</h1>"
        f"<p>将要{escape(mode)}。</p>"
        + error_html
        + f"<div class='warn'><ul>{warnings}</ul></div>"
        + "".join(rows)
        + "".join(skipped)
        + button
    )
    return page("恢复预览", body, user)


def lock_page(
    user: Dict[str, Any],
    tables: List[Dict[str, str]],
    error: str = "",
    locks: Optional[List[Dict[str, Any]]] = None,
) -> str:
    options = []
    for table in tables:
        options.append(f"<option value='{escape(table['key'])}'>{escape(table['name'])}</option>")
    message = f"<p class='error'>{escape(error)}</p>" if error else ""
    names = {table["key"]: table["name"] for table in tables}
    held = list(locks or [])
    if held:
        lock_rows = []
        for row in held:
            table_key = str(row.get("table_key") or "")
            record_id = str(row.get("record_id") or "")
            href = f"/records/{quote(table_key)}/{quote(record_id)}"
            lock_rows.append(
                "<tr>"
                f"<td>{escape(names.get(table_key, table_key))}</td>"
                f"<td><a href='{href}'>{escape(record_id)}</a></td>"
                f"<td>{status_pill(str(row.get('record_status') or ''))}</td>"
                f"<td>{fmt_dt(row.get('latest_changed_at'))}</td>"
                "<td><form method='post' action='/lock/unlock'>"
                f"<input type='hidden' name='table_key' value='{escape(table_key)}'>"
                f"<input type='hidden' name='record_id' value='{escape(record_id)}'>"
                "<button type='submit'>解锁</button></form></td>"
                "</tr>"
            )
        lock_table = "".join(lock_rows)
    else:
        lock_table = "<tr><td colspan='5'>没有手动锁定的记录</td></tr>"
    body = (
        "<h1>手动锁定</h1>"
        "<p>手动锁定的锁定角色是管理员。锁定只写在快照库里，不改飞书字段。"
        "可修改锁定记录的人员可以修改或删除这条记录：修改记为管理员修改，删除记为管理员删除且不会重建。"
        "其他人的改动和删除会按锁定版本打回，即使这张表没有打开自动回写。"
        "字段不再满足锁定条件也不会解除，只能在下面手动解锁。</p>"
        + message
        + "<div class='card'><h2>已手动锁定</h2>"
        "<table><tr><th>表</th><th>记录</th><th>状态</th><th>最近变动</th><th></th></tr>"
        + lock_table
        + "</table></div>"
        + "<div class='card'><h2>锁定</h2><form method='post' action='/lock' class='stack'>"
        f"<label>表<select name='table_key'>{''.join(options)}</select></label>"
        "<label>记录 id<input name='record_id'></label>"
        "<button type='submit'>锁定</button></form></div>"
        "<div class='card'><h2>手动解锁</h2>"
        "<form method='post' action='/lock/unlock' class='stack'>"
        f"<label>表<select name='table_key'>{''.join(options)}</select></label>"
        "<label>记录 id<input name='record_id'></label>"
        "<button type='submit'>解锁</button></form></div>"
    )
    return page("手动锁定", body, user)


def _rule_items(items: List[Any]) -> str:
    names = [str(item).strip() for item in items if str(item).strip()]
    if not names:
        return "<p>未设置</p>"
    return "<ul>" + "".join(f"<li>{escape(name)}</li>" for name in names) + "</ul>"


def settings_page(
    user: Dict[str, Any],
    tables: List[Dict[str, str]],
    setting: Optional[Dict[str, Any]],
    selected: str,
    queue_rows: List[Dict[str, Any]],
    can_edit: bool,
    message: str = "",
) -> str:
    options = []
    for table in tables:
        selected_attr = " selected" if table["key"] == selected else ""
        options.append(
            f"<option value='{escape(table['key'])}'{selected_attr}>{escape(table['name'])}</option>"
        )
    lock_match, lock_items = lock_rule((setting or {}).get("lock_condition") or {})
    lock_lines = "\n".join(f"{item['field_name']}={item['equals']}" for item in lock_items)
    all_selected = " selected" if lock_match != "any" else ""
    any_selected = " selected" if lock_match == "any" else ""
    rule = (setting or {}).get("update_rule") or {}
    ignore = "\n".join(str(item) for item in (rule.get("ignore_field_names") or []))
    whitelist = "\n".join(str(item) for item in ((setting or {}).get("whitelist") or []))
    editors = "\n".join(str(item) for item in ((setting or {}).get("lock_editors") or []))
    checked = " checked" if (setting or {}).get("writeback_enabled") else ""
    notice = f"<p class='ok'>{escape(message)}</p>" if message else ""
    invoice_note = ""
    if selected == "invoice_applications":
        invoice_note = (
            "<p class='warn'>发票申请的自动回写默认关闭。n8n 的发票锁定工作流还在写同一条记录，"
            "两边同时开启会互相抢写，飞书会返回 Data not ready。要在这里开启之前，先停掉那条工作流。</p>"
        )
    switch = (
        "<div class='card'><form class='toolbar' method='get' action='/settings'>"
        f"<label>查看<select name='table_key'>{''.join(options)}</select></label>"
        "<button class='ghost' type='submit'>查看</button></form></div>"
    )
    if can_edit:
        form = (
            f"<form method='post' action='/settings' class='section'>"
            f"<input type='hidden' name='table_key' value='{escape(selected)}'>"
            f"<p class='muted'>正在编辑 {escape(selected)}</p>"
            "<div class='card'><h2>锁定条件</h2>"
            "<div class='toolbar'>"
            "<label>满足方式<select name='lock_match'>"
            f"<option value='all'{all_selected}>同时满足</option>"
            f"<option value='any'{any_selected}>满足任一</option>"
            "</select></label></div>"
            f"<label>一行一条，字段名=值<textarea name='lock_conditions'>{escape(lock_lines)}</textarea></label>"
            "<p class='muted'>同时满足时每条都相等才锁定；满足任一时有一条相等就锁定。没有有效条件时不锁定。这本身不修改飞书。手动锁定不受这些条件影响，只能在手动锁定页面解除。</p></div>"
            "<div class='card'><h2>更新规则</h2>"
            f"<label>一行一个字段名<textarea name='ignore_field_names'>{escape(ignore)}</textarea></label>"
            "<p class='muted'>只改了这些字段时不追加新快照。新增和删除仍会记录。</p></div>"
            "<div class='card'><h2>字段白名单</h2>"
            f"<label>一行一个字段名<textarea name='whitelist'>{escape(whitelist)}</textarea></label>"
            "<p class='muted'>记录已锁定时，只有这些字段的改动会留下，并成为新的恢复目标。锁定字段不在字段白名单里时，把它改走也会被打回。</p></div>"
            "<div class='card'><h2>可修改锁定记录的人员</h2>"
            f"<label>一行一个 open_id 或姓名<textarea name='lock_editors'>{escape(editors)}</textarea></label>"
            "<p class='muted'>名单里的人修改锁定记录时会留下，这条快照记为管理员修改，并成为之后的恢复目标。名单内的人删除锁定记录时记为管理员删除，不重建；其他人的删除仍会重建。手动锁定也按这套规则处理。</p></div>"
            "<div class='card'><h2>自动锁定回写</h2>"
            f"<label class='check'><input type='checkbox' name='writeback_enabled' value='1'{checked}>开启后，人员名单之外、字段白名单之外的改动，以及人员名单以外的删除，会写回恢复目标</label>"
            "<p class='muted'>手动锁定不看这个开关。锁定之后，名单以外的改动和删除仍会写回。</p>"
            + invoice_note
            + "<p><button type='submit'>保存</button></p></div></form>"
        )
    else:
        form = "<div class='card'><p>当前账号只能查看规则。</p></div>"
    if lock_items:
        mode = "满足任一" if lock_match == "any" else "同时满足"
        lock_text = f"<p>{escape(mode)}</p>" + _rule_items(
            [f"{item['field_name']} 等于 {item['equals']}" for item in lock_items]
        )
    else:
        lock_text = "<p>未设置</p>"
    readonly = (
        "<div class='card'><h2>锁定条件</h2>"
        + lock_text
        + "<p class='muted'>字段值等于这里时，新快照记为锁定。这本身不修改飞书。手动锁定不受这些条件影响，只能在手动锁定页面解除。</p></div>"
        "<div class='card'><h2>更新规则</h2>"
        + _rule_items(rule.get("ignore_field_names") or [])
        + "<p class='muted'>只改了这些字段时不追加新快照。新增和删除仍会记录。</p></div>"
        "<div class='card'><h2>字段白名单</h2>"
        + _rule_items((setting or {}).get("whitelist") or [])
        + "<p class='muted'>记录已锁定时，只有这些字段的改动会留下，并成为新的恢复目标。锁定字段不在字段白名单里时，把它改走也会被打回。</p></div>"
        "<div class='card'><h2>可修改锁定记录的人员</h2>"
        + _rule_items((setting or {}).get("lock_editors") or [])
        + "<p class='muted'>名单里的人修改锁定记录时会留下，这条快照记为管理员修改，并成为之后的恢复目标。名单内的人删除锁定记录时记为管理员删除，不重建；其他人的删除仍会重建。手动锁定也按这套规则处理。</p></div>"
    )
    queue = ["<h2>解析队列</h2><table><tr><th>id</th><th>表</th><th>记录</th><th>状态</th><th>重试</th><th>错误</th></tr>"]
    for row in queue_rows:
        queue.append(
            "<tr>"
            f"<td>{row['id']}</td>"
            f"<td>{escape(row['table_key'])}</td>"
            f"<td>{escape(row['record_id'])}</td>"
            f"<td>{escape(row['status'])}</td>"
            f"<td>{int(row.get('retry_count') or 0)}</td>"
            f"<td>{escape(row.get('error') or '')}</td>"
            "</tr>"
        )
    if not queue_rows:
        queue.append("<tr><td colspan='6'>没有待处理或失败的条目</td></tr>")
    queue.append("</table>")
    drain = ""
    if can_edit:
        drain = "<form method='post' action='/queue/drain'><button type='submit'>立即重放队列</button></form>"
    body = (
        "<h1>锁定与更新规则</h1>"
        + notice
        + switch
        + readonly
        + form
        + "<div class='card'>"
        + "".join(queue)
        + drain
        + "</div>"
    )
    return page("规则", body, user)


def tables_page(user: Dict[str, Any], rows: List[Dict[str, Any]], can_edit: bool, message: str = "") -> str:
    notice = ""
    if message:
        kind = "error" if "缺少" in message or "只能" in message or "已经" in message else "ok"
        notice = f"<p class='{kind}'>{escape(message)}</p>"
    body = ["<h1>保护的表</h1>", notice, "<div class='card'><table><tr><th>名称</th><th>表键</th><th>table_id</th><th>app_token</th><th>来源</th></tr>"]
    for row in rows:
        token = row.get("app_token") or ""
        shown = (token[:6] + "…") if len(token) > 8 else (token or "未配置")
        body.append(
            "<tr>"
            f"<td>{escape(row.get('name') or '')}</td>"
            f"<td>{escape(row['table_key'])}</td>"
            f"<td>{escape(row['table_id'])}</td>"
            f"<td>{escape(shown)}</td>"
            f"<td>{escape(row.get('source') or '')}</td>"
            "</tr>"
        )
    if not rows:
        body.append("<tr><td colspan='5'>还没有保护的表</td></tr>")
    body.append("</table></div>")
    if can_edit:
        body.append(
            "<div class='card'><h2>新增</h2>"
            "<form method='post' action='/tables' class='toolbar'>"
            "<label>显示名<input name='name'></label>"
            "<label>表键<input name='table_key' placeholder='flow_records'></label>"
            "<label>table_id<input name='table_id' placeholder='tbl...'></label>"
            "<label>app_token<input name='app_token'></label>"
            "<button type='submit'>加入保护</button></form>"
            "<p class='muted'>app_token 可以先空着。空着时恢复和自动回写会失败并记入操作记录，不会猜默认 Base。</p>"
            "</div>"
        )
    else:
        body.append("<div class='card'><p>当前账号不能新增保护的表。</p></div>")
    return page("保护的表", "".join(body), user)


def audits_page(user: Dict[str, Any], rows: List[Dict[str, Any]]) -> str:
    body = ["<h1>操作记录</h1><table><tr><th>时间</th><th>操作</th><th>表</th><th>记录</th><th>新记录</th><th>操作人</th><th>状态</th><th>错误</th></tr>"]
    for row in rows:
        body.append(
            "<tr>"
            f"<td>{fmt_dt(row.get('operated_at'))}</td>"
            f"<td>{escape(row.get('operation_type') or '')}</td>"
            f"<td>{escape(row['table_key'])}</td>"
            f"<td>{escape(row['record_id'])}</td>"
            f"<td>{escape(row.get('new_record_id') or '')}</td>"
            f"<td>{escape(row.get('operator_name') or '')}</td>"
            f"<td>{escape(row.get('status') or '')}</td>"
            f"<td>{escape(row.get('error') or '')}</td>"
            "</tr>"
        )
    if not rows:
        body.append("<tr><td colspan='8'>还没有操作记录</td></tr>")
    body.append("</table>")
    return page("操作记录", "".join(body), user)


def message_page(user: Optional[Dict[str, Any]], title: str, message: str) -> str:
    return page(title, f"<h1>{escape(title)}</h1><p class='error'>{escape(message)}</p>", user)
