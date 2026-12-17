"""Readable static author catalog, generated from the same runtime contracts."""

import html
import json


def render_catalog(catalog):
    def esc(value):
        return html.escape(str(value))

    def fields(schema, prefix=""):
        rows = []
        for name, spec in schema.get("properties", {}).items():
            path = prefix + name
            limits = {
                k: v
                for k, v in spec.items()
                if k
                in {
                    "minimum",
                    "maximum",
                    "enum",
                    "minLength",
                    "maxLength",
                    "unit",
                    "reference_kind",
                }
            }
            rows.append(
                "<tr><td><code>"
                + esc(path)
                + "</code></td><td>"
                + esc(spec.get("type"))
                + "</td><td>"
                + ("必填" if name in schema.get("required", []) else "可省略")
                + "</td><td>"
                + esc(spec.get("description", ""))
                + " "
                + esc(json.dumps(limits, ensure_ascii=False) if limits else "")
                + "</td></tr>"
            )
            rows.extend(fields(spec, path + "."))
            if "items" in spec:
                rows.extend(fields(spec["items"], path + "[]."))
        return rows

    sections = []
    for cap in catalog["capabilities"]:
        tables = []
        for label, key in [("输入", "input_schema"), ("输出", "output_schema")]:
            tables.append(
                "<h3>"
                + label
                + "</h3><table><tr><th>字段</th><th>类型</th><th>是否必填</th><th>约束 / 单位</th></tr>"
                + "".join(fields(cap[key]))
                + "</table>"
            )
        sections.append(
            "<article><h2>"
            + esc(cap["capability"])
            + "</h2><p>"
            + esc(cap["description"])
            + "</p><p>类型："
            + esc(cap["kind"])
            + " · 事实所有者："
            + esc(cap["owner"])
            + "</p>"
            + "".join(tables)
            + "<p>资源授权依据："
            + esc(json.dumps(cap["resource_inputs"], ensure_ascii=False))
            + "</p><p>已登记业务拒绝："
            + esc(", ".join(cap["errors"]) or "请结合场景和领域拒绝结果验收")
            + "</p><details><summary>完整机器契约</summary><pre>"
            + esc(json.dumps(cap, ensure_ascii=False, indent=2))
            + "</pre></details></article>"
        )
    for name, label in [
        ("collections", "世界数据字段与引用"),
        ("events", "事件、生产者、消费者和可见范围"),
        ("business_records", "评分可读取的业务记录"),
        ("internal_operations", "尚未向作者发布的内部操作"),
    ]:
        sections.append(
            "<article><h2>"
            + label
            + "</h2><details><summary>展开同源目录</summary><pre>"
            + esc(json.dumps(catalog[name], ensure_ascii=False, indent=2))
            + "</pre></details></article>"
        )
    return (
        """<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>LifeWorld 内容作者能力目录</title><style>body{max-width:1160px;margin:32px auto;padding:0 20px;font:16px/1.6 system-ui;color:#203934;background:#f4f7f5}article{padding:24px;background:white;border:1px solid #dbe5de;border-radius:12px;margin:24px 0}input{font:inherit;padding:12px;width:calc(100% - 28px)}table{width:100%;border-collapse:collapse}th,td{text-align:left;vertical-align:top;padding:9px;border-bottom:1px solid #e3ebe6}pre{white-space:pre-wrap;overflow-wrap:anywhere}code{overflow-wrap:anywhere}summary{cursor:pointer}h2{overflow-wrap:anywhere}@media(max-width:600px){table{font-size:12px}article{padding:12px}}</style><h1>内容作者能力目录</h1><p>从当前 Engine 的发布契约生成。查询读取领域事实，命令提交真实业务事务；未发布操作不能由内容包自行绑定。新增业务语义先提交机制需求并由 owner 实现。</p><input id="filter" aria-label="搜索能力" placeholder="搜索业务、字段、owner 或能力名称">"""
        + "".join(sections)
        + """<script>document.querySelector('#filter').addEventListener('input',e=>{const q=e.target.value.toLowerCase();document.querySelectorAll('article').forEach(a=>a.hidden=!a.textContent.toLowerCase().includes(q));});</script></html>"""
    )
