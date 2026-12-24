"""复用宿主 Vuetify JSON 表单，无独立前端依赖或额外 API。"""
from decimal import Decimal
import json
import re

from .core import MAX_TASKS, TASK_UNITS, UNITS, eta_text, format_bytes, window_text

# 未启用的面板仍在 DOM 中，最后一个可见面板不一定是 :last-child。
PANEL_FRAME = "border-radius: 20px; overflow: hidden"


def node(component, text=None, props=None, content=None):
    result = {"component": component}
    if text is not None:
        result["text"] = str(text)
    if props:
        result["props"] = props
    if content is not None:
        result["content"] = content
    return result


def col(component, width=6, small=12):
    return node("VCol", props={"cols": small, "md": width}, content=[component])


def vertex_fields(prefix, options):
    """每个监控任务使用一个链接，统一应用到勾选的 RSS。"""
    ids = prefix + "vertex_ids"
    feeds = json.dumps({item["value"]: item.get("feed") for item in options})
    items = [{"title": f"{item['title']} · {item['value']} · {'启用' if item['enabled'] else '停用'}",
              "value": item["value"]} for item in options]
    # Vuetify 按 modelValue 的顺序显示标签。仅调整展示顺序，保留暂时读不到的 ID。
    order = json.dumps([item["value"] for item in options])
    selected_ids = "{{ " + f"""(() => {{
        const order = {order};
        const selected = model.{ids} || [];
        return order.filter(id => selected.includes(id)).concat(selected.filter(id => !order.includes(id)));
    }})()""" + " }}"
    selection = col(node("VSelect", props={"modelValue": selected_ids, "items": items, "multiple": True,
                    "onUpdate:modelValue": f"""values => {{
                        const selected = values || [];
                        const feeds = {feeds};
                        const previous = model.{prefix}vertex_feeds || {{}};
                        model.{prefix}vertex_feeds = Object.fromEntries(selected.map(id => [id, previous[id] || feeds[id]]));
                        model.{ids} = selected;
                        if (!selected.length) model.{prefix}rss_url = '';
                    }}""",
                    "chips": True, "closable-chips": True, "clearable": True,
                    "label": "达标后停用的 Vertex RSS 任务", "no-data-text": "请先保存 Vertex 连接并重新打开配置"}), 12)
    selection["props"]["show"] = "{{ !!vertex_url || !!" + ids + "?.length }}"
    fields = [selection]
    if options:
        link = col(node("VTextField", props={
            "model": prefix + "rss_url", "label": "统一替换并启用 RSS（可选）",
            "type": "text", "autocomplete": "off", "spellcheck": False, "placeholder": "粘贴完整 RSS 链接",
            "hint": "保存后用此链接替换所有已选任务的订阅地址并启用。留空仅绑定。",
            "persistent-hint": True,
        }), 12)
        link["props"]["show"] = "{{ " + ids + "?.length }}"
        fields.append(link)
    return fields


def initial_field(prefix, config):
    """只缩短已回填的长小数，原始模型保留精确值，手动输入不受格式化影响。"""
    key = prefix + "initial"
    raw = config.get(key)
    props = {"label": "初始上传量", "placeholder": "留空自动读取", "type": "number", "min": 0, "step": "any"}
    if (isinstance(raw, str) and config.get(key + "_unit") == "TB"
            and re.fullmatch(r"[0-9]{1,8}\.[0-9]{4,40}", raw)
            and UNITS["TB"] % Decimal(raw).as_integer_ratio()[1] == 0):
        amount = Decimal(raw)
        places = max(3, 2 - amount.adjusted()) if amount else 3
        short = f"{amount:.{places}f}".rstrip("0").rstrip(".")
        props["modelValue"] = "{{ " + f"model.{key} === '{raw}' ? '{short}' : model.{key}" + " }}"
        props["onUpdate:modelValue"] = f"value => {{ model.{key} = value }}"
        props["hint"] = "仅简化显示，按原始精度计算"
    else:
        props["model"] = key
    return col(node("VTextField", props=props), 4, 8)


def config_form(sites, error=None, options=(), config=None):
    """所有任务单独绑定站点；增删事件只改变当前表单模型。"""
    switches = [col(node("VSwitch", props={"model": key, "label": title, "color": "primary", "hide-details": True}), 4)
                for key, title in (("enabled", "启用插件"), ("notify", "定时推送进度"), ("onlyonce", "立即检查一次"))]
    panels = []
    for index in range(1, MAX_TASKS + 1):
        prefix = f"task_{index}_"
        fields = [
            col(node("VTextField", props={"model": prefix + "label", "label": "客户备注", "placeholder": "可选", "maxlength": 80}), 4),
            col(node("VTextField", props={"model": prefix + "uid", "label": "UID", "required": True, "inputmode": "numeric"}), 4),
            col(node("VSelect", props={"model": prefix + "site_id", "label": "绑定站点", "required": True, "items": sites, "clearable": True}), 4),
            initial_field(prefix, config or {}),
            col(node("VSelect", props={"model": prefix + "initial_unit", "label": "单位", "items": list(TASK_UNITS)}), 2, 4),
            col(node("VTextField", props={"model": prefix + "total", "label": "任务总量", "required": True, "type": "number", "min": 0, "step": "any"}), 4, 8),
            col(node("VSelect", props={"model": prefix + "total_unit", "label": "单位", "items": list(TASK_UNITS)}), 2, 4),
            *vertex_fields(prefix, options),
            col(node("VSwitch", props={"model": prefix + "enabled", "label": "监控此任务", "color": "primary", "hide-details": True}), 6),
            col(node("VBtn", "移除此任务", {"color": "error", "variant": "text", "onClick":
                f"() => {{ model.{prefix}visible = false; model.{prefix}uid = ''; model.{prefix}site_id = ''; model.{prefix}initial = ''; model.{prefix}total = ''; model.{prefix}label = ''; model.{prefix}initial_unit = 'TB'; model.{prefix}total_unit = 'TB'; model.{prefix}enabled = true; "
                f"model.{prefix}vertex_ids = []; model.{prefix}vertex_feeds = {{}}; model.{prefix}rss_url = ''; }}"}), 6),
        ]
        title = node("VExpansionPanelTitle", content=[node("div", props={"class": "d-flex align-center ga-3"}, content=[
            node("span", f"任务 {index}"), node("VChip", props={"size": "small", "variant": "tonal", "color": "primary"},
                content=[node("span", props={"textContent": "{{ " + prefix + "label || (" + prefix + "uid ? 'UID ' + " + prefix + "uid : '待配置') }}"})]),
        ])])
        panels.append(node("VExpansionPanel", props={"value": index, "show": "{{ " + prefix + "visible }}"},
                           content=[title, node("VExpansionPanelText", content=[node("VRow", content=fields)])]))
    add_task = "() => { for (let i = 1; i <= " + str(MAX_TASKS) + "; i++) { const key = 'task_' + i + '_'; if (!model[key + 'visible']) { model[key + 'visible'] = true; model.open_panels = [i]; break; } } }"
    content = [
        node("VRow", content=switches),
        node("VRow", content=[
            col(node("VCronField", props={"model": "check_cron", "label": "检查周期（北京时间）",
                     "hint": "默认每 15 分钟检查上传量并联动 Vertex", "persistent-hint": True})),
            col(node("VCronField", props={"model": "notify_cron", "label": "推送周期（北京时间）",
                     "hint": "默认每小时整点推送最新检查结果", "persistent-hint": True,
                     "disabled": "{{ !notify }}"})),
        ]),
        node("VExpansionPanels", props={"variant": "accordion", "class": "mt-3", "style": PANEL_FRAME}, content=[
            node("VExpansionPanel", content=[
                node("VExpansionPanelTitle", "Vertex 连接（可选）" + (f" · {len(options)} 条 RSS" if options else "")),
                node("VExpansionPanelText", content=[
                    node("VRow", content=[
                        col(node("VTextField", props={"model": "vertex_url", "label": "Vertex 服务地址",
                                 "disabled": "{{ Object.keys(model).some(k => k.endsWith('_vertex_ids') && model[k]?.length) }}",
                                 "placeholder": "https://vertex.example.com", "hint": "建议使用 HTTPS 或可信内网。更换地址前先取消全部 RSS 勾选。",
                                 "persistent-hint": True}), 12),
                        col(node("VTextField", props={"model": "vertex_username", "label": "用户名", "autocomplete": "off"})),
                        col(node("VTextField", props={"model": "vertex_password", "label": "密码", "type": "password", "autocomplete": "new-password"})),
                        col(node("VTextField", props={"model": "vertex_cookie", "label": "会话 Cookie（可选，优先使用）",
                                 "type": "text", "autocomplete": "off", "spellcheck": False, "placeholder": "connect.sid=…"}), 12),
                    ]),
                    node("div", "首次连接请先保存并重新打开配置，再到各监控任务中勾选 RSS。启用两步验证时请使用 Cookie。",
                         {"class": "text-caption text-medium-emphasis"}),
                ]),
            ]),
        ]),
        node("div", "初始量留空时，保存后自动查询并固定起点。目标上传量 = 初始上传量 + 任务总量。", {"class": "text-caption text-medium-emphasis my-3"}),
        node("VExpansionPanels", props={"model": "open_panels", "multiple": True, "variant": "accordion",
                                       "class": "mb-4", "style": PANEL_FRAME}, content=panels),
        node("VBtn", "添加监控任务", {"color": "primary", "variant": "tonal", "onClick": add_task,
             "disabled": "{{ Array.from({length: " + str(MAX_TASKS) + "}, (_, i) => model['task_' + (i + 1) + '_visible']).every(Boolean) }}"}),
        node("div", f"最多 {MAX_TASKS} 项，保存后生效。",
             {"class": "text-caption text-medium-emphasis mt-3"}),
    ]
    if not sites:
        content.insert(0, node("VAlert", props={"type": "warning", "variant": "tonal", "class": "mb-4",
                                              "text": "请先在 MP 站点管理中添加站点，并配置 API Key 或 Cookie。"}))
    if error:
        content.insert(0, node("VAlert", props={"type": "warning", "variant": "tonal", "class": "mb-4", "text": error}))
    return [node("VForm", props={"class": "pa-2"}, content=content)]


def _window_cell(row, key):
    stalled = key == "hour" and row.get("stalled")
    color = "text-error" if stalled else "text-success" if row.get(key + "_bytes") else ""
    lines = [node("div", window_text(row, key), {"class": color})]
    if stalled:
        lines.append(node("div", "1 小时无增长", {"class": "text-caption text-error font-weight-medium"}))
    return node("td", props={"class": "text-no-wrap"}, content=lines)


def _card(content):
    return node("VCard", props={"variant": "outlined", "rounded": "lg", "class": "mb-4 overflow-hidden"},
                content=content)


def _heading(title, badge, color):
    return node("div", props={"class": "d-flex align-center ga-2"}, content=[
        node("div", title, {"class": "text-subtitle-1 font-weight-bold"}),
        node("VChip", badge, {"size": "small", "color": color, "variant": "tonal"}),
    ])


def _table_card(title, badge, color, columns, rows):
    """外层卡片统一裁剪表头和悬停底色，窄屏横向滚动交给 VTable。"""
    headers = [node("th", name, {"class": "text-start text-no-wrap"}) for name in columns]
    for cells in [headers, *(row["content"] for row in rows)]:
        for index, cell in enumerate(cells):
            padding = "pl-4 pl-sm-5 pr-2" if index == 0 else "pl-2 pr-4 pr-sm-5" if index == len(cells) - 1 else "px-2"
            props = cell.setdefault("props", {})
            props["class"] = (padding + " " + props.get("class", "")).strip()
    return _card([
        node("div", props={"class": "px-4 px-sm-5 py-3"}, content=[_heading(title, badge, color)]),
        node("VTable", props={"density": "compact", "hover": True}, content=[
            node("thead", content=[node("tr", content=headers)]),
            node("tbody", content=rows),
        ]),
    ])


def details_page(result, error=None, options=(), tasks=()):
    """按待完成、已完成和查询失败分组展示，陈旧结果明确标注。"""
    rows = result.get("rows", [])
    status, color = {"running": ("检查中", "primary"), "completed": ("本轮已检查", "success"),
                     "failed": ("本轮失败", "error"), "stopped": ("已停止", "warning")}.get(result.get("status"), ("尚未检查", "secondary"))
    counts = {key: sum(row["status"] == key for row in rows) for key in ("pending", "completed", "error")}
    summary = []
    for title, count, css in (("待完成", counts["pending"], "text-warning"), ("已完成", counts["completed"], "text-success"),
                               ("查询失败", counts["error"], "text-error"), ("监控任务", result.get("total", 0), "text-primary")):
        summary.append(col(node("div", content=[node("div", title, {"class": "text-caption text-medium-emphasis mb-1"}),
                                                   node("div", count, {"class": "text-h5 font-weight-bold " + css})]), 3))
        summary[-1]["props"]["cols"] = 6
    checked = f" · 已检查 {len(rows)}/{result.get('total', 0)} 项" if result.get("status") == "running" else ""
    details = [node("div", props={"class": "d-flex flex-wrap align-center justify-space-between ga-2 mb-4"}, content=[
        _heading("上传任务进度", status, color),
        node("div", f"最近检查：{result.get('updated_at', '—')}{checked}", {"class": "text-caption text-medium-emphasis"}),
    ]), node("VRow", content=summary)]
    if result.get("status") == "running":
        details.extend([node("VProgressLinear", props={"color": "primary", "height": 6, "rounded": True, "class": "mt-4 mb-3",
                        "model-value": len(rows) * 100 / result["total"] if result.get("total") else 0}),
                        node("div", result.get("stage", "正在检查"), {"class": "text-body-2 mb-3"})])
    content = [_card([node("VCardText", props={"class": "pa-4 pa-sm-5"}, content=details)])]
    if error or result.get("error"):
        content.append(node("VAlert", props={"type": "warning", "variant": "tonal", "class": "mb-4", "text": error or result["error"]}))
    elif not result:
        content.append(node("VAlert", props={"type": "info", "variant": "tonal", "class": "mb-4",
                                            "text": "在配置页添加用户、绑定站点并填写初始上传量和任务总量；保存后可立即检查。"}))
    if options:
        owners = {i: task["label"] or f"UID {task['uid']}" for task in tasks for i in task["vertex_ids"]}
        rss_rows = [
            node("tr", content=[
                node("td", item["title"]), node("td", item["value"]),
                node("td", content=[node("VChip", {True: "启用", False: "停用", None: "缺失"}[item["enabled"]],
                     {"size": "small", "color": "success" if item["enabled"] else "secondary"})]),
                node("td", owners.get(item["value"], "—")),
                node("td", item.get("note", ""), {"class": "text-warning"}),
            ]) for item in options
        ]
        statuses = [i["enabled"] for i in options if i["enabled"] is not None]
        content.append(_table_card("Vertex RSS", f"{sum(statuses)}/{len(statuses)} 启用", "primary",
                                   ("任务别名", "ID", "当前状态", "关联监控", "提示"), rss_rows))
    for key, title, section_color in (("pending", "待完成", "warning"), ("completed", "已完成", "success"), ("error", "查询失败", "error")):
        matching = [row for row in rows if row["status"] == key]
        if not matching:
            continue
        table_rows = []
        for row in matching:
            account = [node("div", row.get("label") or row.get("username") or "—", {"class": "font-weight-medium"}),
                       node("div", f"UID {row['uid']}" + (f" · {row['username']}" if row.get("label") and row.get("username") else ""),
                            {"class": "text-caption text-medium-emphasis"})]
            if key == "error":
                current = [node("div", row["error"], {"class": "text-error text-body-2"})]
                if row.get("last_uploaded_bytes") is not None:
                    current.append(node("div", f"上次成功：{format_bytes(row['last_uploaded_bytes'])}", {"class": "text-caption text-medium-emphasis"}))
                progress_cell = [node("span", "—")]
            else:
                current = [node("div", format_bytes(row["uploaded_bytes"]), {"class": "text-no-wrap"})]
                progress_cell = [node("div", f"{row['percent']}%", {"class": "text-body-2 mb-1"}),
                                 node("VProgressLinear", props={"model-value": row["percent"], "height": 5, "rounded": True, "color": section_color}),
                                 node("div", f"剩余 {format_bytes(row['remaining_bytes'])}" if key == "pending" else f"发现达标：{row.get('completed_at') or '—'}",
                                      {"class": "text-caption text-medium-emphasis mt-1"})]
                if row.get("warning"):
                    current.append(node("div", row["warning"], {"class": "text-caption text-warning"}))
            for message in row.get("vertex", []):
                progress_cell.append(node("div", "Vertex · " + message,
                                     {"class": "text-caption " + ("text-error" if "失败" in message else "text-medium-emphasis")}))
            cells = [node("td", props={"class": "py-3"}, content=account), node("td", row["site_name"]),
                     node("td", content=current), node("td", format_bytes(row["target_bytes"]), {"class": "text-no-wrap"}),
                     node("td", props={"style": "min-width: 145px"}, content=progress_cell),
                     _window_cell(row, "hour"), _window_cell(row, "day"),
                     node("td", eta_text(row), {"style": "min-width: 108px"})]
            table_rows.append(node("tr", content=cells))
        content.append(_table_card(title, len(matching), section_color,
                                   ("监控用户", "绑定站点", "当前上传量", "目标上传量", "进度", "近 1 小时", "近 24 小时", "预计完成"),
                                   table_rows))
    return [node("div", props={"class": "px-sm-3 pt-sm-2 pb-8"}, content=content)]
