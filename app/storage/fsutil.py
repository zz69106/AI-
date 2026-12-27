"""文件系统小工具：写原子替换、哈希、回读。

存档与备份都要"写一半不能算写完"，所以这里只提供一种写法：
同目录临时文件 → fsync → ``os.replace``。``read_back`` 单独成函数，
方便测试把"回读"注入成损坏内容来验证校验逻辑。
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def read_back(path: Path) -> bytes:
    return path.read_bytes()
