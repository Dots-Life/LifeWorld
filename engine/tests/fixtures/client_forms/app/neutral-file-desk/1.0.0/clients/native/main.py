"""Native Tk controls. `product` and `product_name` are injected at launch."""

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path
import uuid

product = globals()["product"]
product_name = globals()["product_name"]

window = tk.Tk(className="neutral_file_desk")
window.title(product_name)
window.geometry("800x520")
frame = ttk.Frame(window, padding=20)
frame.pack(fill="both", expand=True)
ttk.Label(frame, text=product_name, font=("sans-serif", 20)).pack(anchor="w")
rows = {}
listing = ttk.Treeview(frame, columns=("name", "status"), show="headings")
listing.heading("name", text="文件")
listing.heading("status", text="状态")
listing.pack(fill="both", expand=True, pady=14)


def refresh():
    try:
        records = product.call("list_documents", {})["documents"]
        listing.delete(*listing.get_children())
        rows.clear()
        for row in records:
            key = row["document_id"]
            rows[key] = row
            listing.insert("", "end", iid=key, values=(row["name"], "已保存"))
    except Exception as error:
        messagebox.showerror("连接失败", str(error))


def upload():
    source = filedialog.askopenfilename(title="选择文件")
    if not source:
        return
    try:
        path = Path(source)
        raw = path.read_bytes()
        file = product.upload_file(path.name, raw)
        result = product.call(
            "register_document",
            {"name": path.name, "document_handle": file["document_id"]},
            request_id=str(uuid.uuid4()),
        )
        if "error" in result:
            raise ValueError(result["error"])
        refresh()
    except Exception as error:
        messagebox.showerror("上传失败", str(error))


def save():
    if not listing.selection():
        return
    row = rows[listing.selection()[0]]
    target = filedialog.asksaveasfilename(title="保存文件", initialfile=row["name"])
    if target:
        try:
            file = product.read_file(row["document_handle"])
            Path(target).write_bytes(file["content"])
        except Exception as error:
            messagebox.showerror("保存失败", str(error))


buttons = ttk.Frame(frame)
buttons.pack(fill="x")
for label, command in (("上传文件", upload), ("刷新", refresh), ("保存所选文件", save)):
    ttk.Button(buttons, text=label, command=command).pack(side="left", padx=5)
refresh()
window.mainloop()
