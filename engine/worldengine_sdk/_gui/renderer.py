"""BaseRenderer — the contract every App GUI renderer implements.

A renderer is a thin adapter between the WorldMCPService (which holds the
world state) and the Jinja2 templates (which produce HTML). It does NOT hold
state of its own — it reads from the service and writes back through it.

Two entry points:

    render(page, **params)   → HTML string      (GET /gui/<app>/<page>)
    action(method, form)     → (result, redirect)  (POST /gui/<app>/<action>)

Actions always go through `self.call_tool()`, which routes through the shared
WorldMCPService application layer. Every GUI action therefore uses the same
validation, state transition, and persistence semantics.
"""

from __future__ import annotations

import hashlib
import html
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape


class BaseRenderer:
    """Base class for App GUI renderers.

    Subclasses set `app_id`, `pages`, and implement `render_<page>()` /
    `action_<method>()` methods.
    """

    app_id: str = ""
    pages: dict[str, str] = {}

    def __init__(self, context):
        self._protocol = context.protocol
        self.manifest = self.package = context.package
        self.product = context.product
        self._timezone_name = context.timezone_name
        self._env = Environment(
            loader=FileSystemLoader(context.template_roots),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=True,
        )
        self._public_view_cache = None
        self._observation_cache = None

    # ------------------------------------------------------------------
    # Tool access — always through the service, so GUI == CLI
    # ------------------------------------------------------------------

    def call_tool(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        *,
        request_id: str = "",
        source: str = "gui",
    ) -> Any:
        """Call an App command through the engine-owned service boundary."""
        if source != "gui":
            raise ValueError("renderer operations must use the GUI protocol source")
        try:
            app_id, action = tool_name.split(".", 1)
        except ValueError as exc:
            raise ValueError(f"invalid renderer operation: {tool_name!r}") from exc
        if app_id != self.app_id:
            raise ValueError(
                f"renderer cannot call another App: {self.app_id!r} -> {app_id!r}"
            )
        return self._protocol.execute(action, args, request_id=request_id)

    def operation_schemas(self) -> dict[str, dict[str, Any]]:
        return self._protocol.operation_schemas()

    def read_query(
        self, action: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return self._protocol.query(action, dict(payload or {}))

    def public_view(self) -> dict[str, Any]:
        if self._public_view_cache is None:
            self._public_view_cache = self._protocol.public_projection()
        return self._public_view_cache

    def public_collection(self, collection: str) -> Any:
        if collection not in self.manifest.interaction.public_collections:
            raise ValueError(
                f"{self.app_id}.{collection} is not a declared public collection"
            )
        value = self.public_view().get(collection)
        if value is None:
            raise ValueError(
                f"{self.app_id}.{collection} is absent from the public projection"
            )
        return value

    def observe(self):
        if self._observation_cache is None:
            self._observation_cache = self._protocol.observation()
        return self._observation_cache

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def render(self, page: str, **params: Any) -> str:
        """Render a page to HTML.

        Args:
            page: page name (key in self.pages)
            **params: query parameters (e.g. id, category)
        """
        self._public_view_cache = None
        self._observation_cache = None
        template_path = (
            self.product.template
            if page == "index" and self.product is not None
            else self.pages.get(page)
        )
        if template_path is None:
            return self._error_page(f"未知页面: {page}")
        method_name = f"render_{page}"
        method = getattr(self, method_name, None)
        if method is None:
            return self._error_page(f"未实现 render_{page}()")
        ctx = method(**params)
        ctx.setdefault("app_id", self.app_id)
        ctx.setdefault("app_name", self.manifest.display_name)
        ctx.setdefault("icon_url", f"/gui/assets/icons/{self.app_id}.svg")
        ctx.setdefault("app_category", self.manifest.category)
        observation = self.observe()
        ctx.setdefault("current_user", observation.current_user)
        ctx.setdefault("current_user_name", observation.current_user_name)
        ctx.setdefault(
            "product", self.product.metadata if self.product is not None else {}
        )
        rendered = self._env.get_template(template_path).render(**ctx)
        rendered = self._inject_product_update(rendered, ctx.get("product_update"))
        return (
            self._inject_product_behaviors(rendered)
            if self.package.ui.get("form_helpers", False)
            else rendered
        )

    def action(self, method: str, form: dict[str, Any]) -> tuple[Any, str]:
        """Handle a form POST.

        Args:
            method: action name (e.g. "book_hotel")
            form: parsed form data

        Returns:
            (result, redirect_url) — redirect_url is where to send the browser
        """
        handler_name = f"action_{method}"
        handler = getattr(self, handler_name, None)
        if handler is None:
            return {"error": f"未实现 action_{method}()"}, f"/gui/{self.app_id}/"
        return handler(form)

    def render_receipt(self, context: dict[str, Any]) -> str:
        if self.product is None or self.product.receipt_template is None:
            raise ValueError(f"{self.app_id} has no business receipt surface")
        return self._env.get_template(self.product.receipt_template).render(**context)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _inject_product_behaviors(rendered: str) -> str:
        """Install product-owned validation and confirmation on every App form."""
        if "</body>" not in rendered:
            return rendered
        behavior = r"""
<style>
.lw-inline-notice{margin:10px 0;padding:11px 13px;border:1px solid #e0b46d;border-radius:10px;background:#fff7e7;color:#654b22;font:600 13px/1.45 sans-serif}
</style>
<script>
(() => {
  const forms=[...document.querySelectorAll('form')];
  const isProductForm=form => (form.getAttribute('method') || 'get').toLowerCase() === 'post' && form.action.includes('/gui/');
  const show=(form,text) => {
    let note=form.querySelector('.lw-inline-notice');
    if (!note) {
      note=document.createElement('div');
      note.className='lw-inline-notice';
      note.setAttribute('role','status');
      const button=form.querySelector('button[type="submit"],input[type="submit"]');
      button ? button.insertAdjacentElement('afterend', note) : form.appendChild(note);
    }
    note.textContent=text;
  };
  forms.forEach(form => {
    if (!isProductForm(form)) return;
    form.noValidate=true;
    if (!form.dataset.confirm && form.querySelector('.confirm-note')) {
      form.dataset.confirm='true';
    }
    const reset=() => {
      if (form.dataset.lwConfirmed !== 'true') return;
      form.dataset.confirm=form.dataset.lwConfirmMode || 'true';
      delete form.dataset.lwConfirmed;
      form.querySelector('.lw-inline-notice')?.remove();
      const button=form.querySelector('button[type="submit"],input[type="submit"]');
      if (button?.dataset.lwOriginalLabel) button.textContent=button.dataset.lwOriginalLabel;
    };
    form.addEventListener('input',reset);
    form.addEventListener('change',reset);
  });
  document.addEventListener('submit',event => {
    const form=event.target;
    if (!(form instanceof HTMLFormElement) || !isProductForm(form)) return;
    const invalid=[...form.elements].find(field => field.willValidate && !field.checkValidity());
    if (invalid) {
      event.preventDefault();
      event.stopImmediatePropagation();
      const label=invalid.labels?.[0]?.textContent?.replace('*','').trim() || '必填信息';
      show(form,`请填写${label}`);
      invalid.focus();
      return;
    }
    const mode=form.dataset.confirm;
    if (mode && mode !== 'false' && form.dataset.lwConfirmed !== 'true') {
      event.preventDefault();
      event.stopImmediatePropagation();
      form.dataset.lwConfirmed='true';
      form.dataset.lwConfirmMode=mode;
      form.dataset.confirm='false';
      const message=form.dataset.confirmMessage || ((mode !== 'true' && mode !== 'command' && mode !== 'publish') ? mode : '') || '请核对以上信息；再次点击即可确认提交。';
      show(form,message);
      const button=form.querySelector('button[type="submit"],input[type="submit"]');
      if (button) {
        button.dataset.lwOriginalLabel=button.textContent || button.value || '';        button.textContent='确认并提交';
        button.focus();
      }
      return;
    }
    event.stopImmediatePropagation();
    form.querySelectorAll('button[type="submit"],input[type="submit"]').forEach(button => {
      button.disabled=true;
      button.setAttribute('aria-busy','true');
    });
    document.querySelectorAll('.loading').forEach(layer =>
      layer.classList.add('active','show','on'));
  },true);
})();
</script>
"""
        return rendered.replace("</body>", behavior + "</body>", 1)

    @staticmethod
    def _inject_product_update(rendered: str, update: Any) -> str:
        """Place a complete result inside the product's own page hierarchy."""
        if not isinstance(update, dict) or "</body>" not in rendered:
            return rendered
        presentation = update.get("presentation") or {}
        title = html.escape(str(presentation.get("result_title") or "已更新"))
        tone = str(presentation.get("result_tone") or "success")
        screen_id = html.escape(str(update.get("screen_id") or ""), quote=True)
        rows = presentation.get("result_rows") or []
        facts = []
        for row in rows[:24]:
            if not isinstance(row, dict):
                continue
            label = html.escape(str(row.get("label", "")))
            value = html.escape(str(row.get("value", "")))
            facts.append(f"<div><small>{label}</small><span>{value}</span></div>")
        detail = "".join(facts)
        summary = (
            "本次操作未能完成。请根据下方原因修改后重试。"
            if tone == "error"
            else "本次操作已完成；以下是应用返回的全部信息。"
        )
        banner = (
            f'<section class="lw-product-update" data-screen="{screen_id}" '
            'role="status" aria-live="polite">'
            "<style>.lw-product-update{position:relative;z-index:2;grid-column:1/-1;"
            "width:100%;margin:0 0 22px;padding:20px 22px;background:#fff;color:#17363a;"
            "border:1px solid #bdd8cf;border-left:5px solid #238b76;border-radius:14px;"
            "box-shadow:0 10px 30px #102b2e1f;font:14px/1.5 -apple-system,BlinkMacSystemFont,"
            "'Segoe UI','PingFang SC',sans-serif}.lw-product-update.error{border-color:#e6aaa2;"
            "border-left-color:#b94c43;background:#fffafa}.lw-product-update h2{font:800 "
            "20px/1.3 inherit;margin:0 38px 5px 0}.lw-product-update>p{margin:0 0 14px;"
            "color:#617874}.lw-product-update button{position:absolute;right:14px;top:12px;"
            "width:30px;height:30px;border:0;border-radius:50%;background:#edf4f1;"
            "color:#375d56;font-size:20px;line-height:28px;cursor:pointer}"
            ".lw-product-update .lw-update-facts{display:grid;gap:0}"
            ".lw-product-update .lw-update-facts>div{display:grid;"
            "grid-template-columns:minmax(110px,160px) minmax(0,1fr);gap:14px;"
            "padding:9px 0;border-top:1px solid #e5eeea}"
            ".lw-product-update small{color:#71847f}.lw-product-update span{font-weight:650;"
            "white-space:pre-line;overflow-wrap:anywhere}@media(max-width:640px){"
            ".lw-product-update .lw-update-facts>div{grid-template-columns:1fr;gap:2px}}</style>"
            '<button type="button" aria-label="关闭结果" '
            'onclick="this.parentElement.remove()">×</button>'
            f"<h2>{title}</h2><p>{summary}</p>"
            f'<div class="lw-update-facts">{detail}</div></section>'
            "<script>(()=>{const card=document.querySelector('.lw-product-update');"
            "if(!card)return;const screen=card.dataset.screen;"
            "const scopedAnchor=screen?document.querySelector("
            "'[data-product-update-anchor=\"'+screen+'\"]'):null;"
            "const anchor=scopedAnchor||document.querySelector("
            "'[data-product-update-anchor=\"\"]');"
            "const target=screen?document.getElementById('section-'+screen):null;"
            "const parent=anchor||target||document.querySelector('main')||document.body;"
            "parent.prepend(card);requestAnimationFrame(()=>card.scrollIntoView("
            "{block:'start',behavior:'auto'}));})();</script>"
        )
        if tone == "error":
            banner = banner.replace(
                'class="lw-product-update"', 'class="lw-product-update error"', 1
            )
        return rendered.replace("</body>", banner + "</body>", 1)

    def _action_token(self, method: str) -> str:
        value = f"{self.app_id}:{method}".encode()
        return hashlib.sha256(value).hexdigest()[:16]

    def _error_page(self, message: str) -> str:
        """Return a simple error page HTML."""
        escaped = html.escape(message)
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>错误</title>
<style>
body {{ font-family: -apple-system, sans-serif; text-align: center; padding: 60px; color: #666; }}
h1 {{ color: #ff4d4f; }}
</style>
</head>
<body>
<h1>⚠️ {escaped}</h1>
<p><a href="/gui/{self.app_id}/">返回首页</a></p>
</body>
</html>"""

    def _redirect(self, url: str) -> str:
        """Return a 302 redirect HTML page."""
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta http-equiv="refresh" content="0;url={url}">
<title>跳转中...</title>
</head>
<body>跳转中...</body>
</html>"""
