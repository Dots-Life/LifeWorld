"""Declarative templates receive values and no host call channel."""

from datetime import datetime
from zoneinfo import ZoneInfo

from jinja2 import (
    ChoiceLoader,
    FileSystemLoader,
    PrefixLoader,
    StrictUndefined,
    select_autoescape,
)
from jinja2.sandbox import SandboxedEnvironment


def execute(request):
    environment = SandboxedEnvironment(
        loader=ChoiceLoader(
            [
                PrefixLoader({"ui": FileSystemLoader("/components")}),
                FileSystemLoader("/client"),
            ]
        ),
        autoescape=select_autoescape(["html", "xml"]),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    timezone = ZoneInfo(request["timezone"])
    environment.filters["local_datetime"] = lambda value: (
        datetime.fromisoformat(value).astimezone(timezone).strftime("%Y-%m-%d %H:%M")
    )
    return environment.get_template(request["template"]).render(**request["context"])
