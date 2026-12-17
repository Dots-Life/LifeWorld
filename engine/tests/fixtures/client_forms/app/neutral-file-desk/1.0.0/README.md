# 文件小桌：三种客户端，一个产品后端

中性文件传输样例；产品名「文件小桌」，软件 ID `neutral-file-desk`，App ID `neutral_file_desk`。网站 `client/`、独立 GTK/WebKit 桌面 `clients/web-desktop/`、真实 Tk 控件 GUI `clients/native/` 都调用同一文档后端，不维护各自的业务副本。

先上传本目录的源码 ZIP 并编译软件，再使用 `demo/task_packages/client-delivery/` 的三个独立 Task。Task 固定此软件源码摘要和对应客户端产物摘要；修改源码后，应在 Task 编辑器重新选择准确修订与客户端。`app.json` 是编译生成物，不需手写或打进源码 ZIP。

- 网站：原生 HTML/CSS/JavaScript，可换成自己构建的静态前端，使用同源 `./_api/`（根路由可用 `/app-api/`）。
- 网页技术桌面：包内网页由独立 GTK/WebKit 进程载入；使用相对 `./app-api/`，仅能请求绑定产品，没有 Python/OS 桥。
- 原生 GUI：`main.py` 使用 Tk/ttk、真实文件选择与保存对话框；运行时提供 `product`（查询、命令、上传/读取文件）与 `product_name`。不需要 import Engine 或 Harbor。

每次 GUI 安装实例选择一种入口。两个桌面适配器仅支持 Linux x86_64、系统 Python 3.10；Tk 8.6 或 GTK 3/WebKit2 4.1 由电脑镜像提供。只编译 Python 语法，不执行桌面作者代码；AST 检查不是沙箱。客户端第一次执行发生在普通用户点击图标之后。

文件通过普通 HTTP 产品接口传输，当前样例限制文件 512 KiB。原始文件确实从电脑读取；保存通过下载或文件对话框写入电脑。后端 Document System 会检查上传句柄所属用户与 App，拒绝跨 App 直接读取；另一个 App 接收文件需要用户下载后重新上传。

`list_documents` 读取统一文档记录，`register_document` 经授权 `document.register` 登记；重复相同 `request_id` 不重复提交。关闭客户端不会删除业务事实。运行时每个实例只开一个进程，崩溃释放 OS 文件锁，可重新打开；日志留在该实例普通用户数据目录。
