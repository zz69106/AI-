"""本机看板（路线图 §2.10）：独立进程、回环只读、口令换 HttpOnly cookie。

模块划分：

- ``auth``：一次性口令、会话 cookie、失败退避；
- ``reader``：只读查询（任务看板 / 待办 / 台账 / 备份健康 / 审计）；
- ``actions``：白名单四个任务动作 + 会话绑定写操作；
- ``spa``：单页应用（不引 CDN，样式与脚本全部内联）；
- ``startup``：口令落盘、旧进程判定、自动打开浏览器；
- ``server``：HTTP 服务与路由（除写操作外全部 GET）。
"""

from app.console.server import ConsoleServer, DEFAULT_HOST, DEFAULT_PORT, normalize_host

__all__ = ["ConsoleServer", "DEFAULT_HOST", "DEFAULT_PORT", "normalize_host"]
