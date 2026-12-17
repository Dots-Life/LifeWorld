"""Read ordinary user folders with no symlink traversal or executable input."""

import base64
import json
import os
from pathlib import PurePosixPath
import stat
import sys

MAX_BYTES = 8 * 1024 * 1024


def read_user_files(home, request):
    if type(request) is not dict or set(request) != {"path", "mode"} or request["mode"] not in {"list", "read"}:
        raise ValueError("invalid user file request")
    raw = request["path"]
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or "\x00" in raw:
        raise ValueError("invalid user path")
    path = PurePosixPath(raw)
    if not path.parts or path.is_absolute() or path.parts[0] not in {"Documents", "Desktop", "Downloads"} or any(part in {"", ".", ".."} for part in raw.split("/")):
        raise ValueError("file access is limited to ordinary user folders")
    directory = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in path.parts[:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if request["mode"] == "list":
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError("requested path is not a directory")
                entries = []
                with os.scandir(fd) as iterator:
                    for entry in iterator:
                        if len(entries) == 500:
                            return {"kind":"directory", "path":raw, "entries":entries, "truncated":True}
                        metadata = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode):
                            entries.append({"name":entry.name,"kind":"directory" if stat.S_ISDIR(metadata.st_mode) else "file","bytes":metadata.st_size})
                return {"kind":"directory","path":raw,"entries":sorted(entries,key=lambda item:item['name']),"truncated":False}
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise ValueError("download requires a regular file no larger than 8 MiB")
            content = bytearray()
            while block := os.read(fd, min(65536, MAX_BYTES + 1 - len(content))):
                content.extend(block)
                if len(content) > MAX_BYTES:
                    raise ValueError("file grew beyond the download limit")
            return {"kind":"file","path":raw,"name":path.name,"bytes":len(content),"content_b64":base64.b64encode(content).decode()}
        finally:
            os.close(fd)
    finally:
        os.close(directory)


if __name__ == "__main__":
    print(json.dumps(read_user_files("/home/user", json.loads(sys.argv[1])), ensure_ascii=False))
