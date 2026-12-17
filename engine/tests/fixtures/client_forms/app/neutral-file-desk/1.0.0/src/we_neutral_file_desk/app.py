"""The file cabinet's website and desktop clients share its private index."""

from worldengine_sdk.app import BaseApp, tool


class Application(BaseApp):
    app_id = "neutral_file_desk"
    name = "文件小桌"
    description = "上传个人文件，查看已保存的文档并下载副本。"

    @tool(description="查看我的文档")
    def list_documents(self):
        return self.ctx.plugins.query(self.ctx.backend_instance, "file_desk.list", {})

    @tool(description="保存已上传的文件")
    def register_document(self, name: str, document_handle: str):
        return self.ctx.plugins.command(
            self.ctx.backend_instance, "file_desk.save",
            {"name": name, "document_handle": document_handle},
        )
