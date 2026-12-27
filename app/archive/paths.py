"""存档路径推导（§4.2.5）：按年布局、用 ``task_id`` 派生文件名。

```
<storage.local_archive.path>/<YYYY>/<task_id>.pdf
<storage.local_archive.path>/<YYYY>/<task_id>.ofd
<storage.local_archive.path>/<YYYY>/<task_id>.xml
```

- 年份取 ``invoice_date``（开票日期）的年份，缺失时依次回落 ``terminal_at`` / ``created_at``；
- 文件名只用 ``task_id``，**不排序、不自增**：同一个任务无论重跑多少次都指向同一路径；
- 入库一律是相对路径（契约 ``relativePath`` 不允许绝对路径）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

KIND_EXT: dict[str, str] = {"pdf": "pdf", "ofd": "ofd", "xml": "xml"}

_YEAR = re.compile(r"^(\d{4})")


def _year_from(text: Any) -> int | None:
    if not isinstance(text, str) or not text:
        return None
    match = _YEAR.match(text)
    if match is None:
        return None
    year = int(match.group(1))
    return year if 2000 <= year <= 2999 else None


def archive_year(task: Mapping[str, Any], *, fallback_year: int) -> int:
    for field in ("invoice_date", "terminal_at", "created_at"):
        year = _year_from(task.get(field))
        if year is not None:
            return year
    return fallback_year


def rel_path(task_id: str, kind: str, year: int) -> str:
    """相对 ``storage.local_archive.path`` 的路径；``kind`` 只接受 pdf/ofd/xml。"""
    if kind not in KIND_EXT:
        raise ValueError(f"不支持的存档类型：{kind}")
    if not task_id:
        raise ValueError("task_id 不能为空")
    return f"{year}/{task_id}.{KIND_EXT[kind]}"


def absolute(root: Path, relative: str) -> Path:
    """相对路径 → 绝对路径；拒绝越出存档根目录的路径。"""
    target = (Path(root) / relative).resolve()
    base = Path(root).resolve()
    if base != target and base not in target.parents:
        raise ValueError(f"存档路径越出根目录：{relative!r}")
    return target
