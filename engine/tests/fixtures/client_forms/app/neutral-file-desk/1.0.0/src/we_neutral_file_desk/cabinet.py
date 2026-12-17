"""An application's own file index, backed by scoped immutable file bytes."""

from hashlib import sha256

from worldengine_sdk import Plugin, PluginError


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


TEXT = {"type": "string"}
FILE = obj(document_id=TEXT, display_name=TEXT, mime=TEXT, size={"type": "integer"},
           digest=TEXT, uploaded_at=TEXT)
DOCUMENT = obj(document_id=TEXT, owner_ref=TEXT, app_id=TEXT, name=TEXT,
               document_type=TEXT, document_handle=TEXT, file=FILE)
LIST = obj(documents=dict(type="array", items=DOCUMENT))
SAVE = obj(name={"type": "string", "minLength": 1, "maxLength": 255},
           document_handle={"type": "string", "minLength": 1})
RECEIPT = obj(status=TEXT, document_id=TEXT)


def records(ctx):
    offset = 0
    while True:
        rows = ctx.records.list("saved_files", where={"owner_ref": ctx.actor_id}, offset=offset, limit=100)
        yield from rows
        if len(rows) < 100:
            break
        offset += 100


def create_plugin():
    plugin = Plugin().record("saved_files", DOCUMENT)

    def check_session(ctx):
        if not ctx.actor_id or ctx.app_id != ctx.binding["app_id"]:
            raise PluginError("file_session_required", "请通过自己的文件小桌账户访问。")

    @plugin.view("file_desk.list", source_name="文件小桌", input_schema=obj(), output_schema=LIST)
    def list_files(ctx, request):
        check_session(ctx)
        return {"documents": [row.data for row in records(ctx)]}

    @plugin.command("file_desk.save", input_schema=SAVE, output_schema=RECEIPT)
    def save(ctx, request):
        check_session(ctx)
        name = request.payload["name"].strip()
        if not name:
            raise PluginError("file_name_required", "请填写文件名称。")
        try:
            file = ctx.files.get(request.payload["document_handle"])
            raw = ctx.files.read(request.payload["document_handle"])
        except PluginError as error:
            if error.code != "file_unavailable":
                raise
            raise PluginError("file_not_found", "未找到已上传的文件，请重新选择文件。") from error
        if file["size"] != len(raw) or file["digest"] != "sha256:" + sha256(raw).hexdigest():
            raise ValueError("File index metadata disagrees with the stored bytes")
        for prior in records(ctx):
            if prior.data["name"] == name and prior.data["file"]["digest"] == file["digest"]:
                return {"status": "saved", "document_id": prior.key}
        with ctx.transaction() as tx:
            key = ctx.new_id("document")
            tx.records.insert("saved_files", key, dict(
                document_id=key, owner_ref=ctx.actor_id, app_id=ctx.app_id, name=name,
                document_type="personal-file", document_handle=file["document_id"], file=file,
            ))
            return tx.finish(dict(status="saved", document_id=key))

    return plugin
