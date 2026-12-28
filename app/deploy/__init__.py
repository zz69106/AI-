"""部署交付层：安装/升级/回滚、配置向导、启动器、自检、诊断包。

这一层只碰"进程与目录"，不改业务逻辑：
- ``paths``        目录规范与 install-state
- ``doctor``       装完/启动前的自检（人话输出 + 固定退出码）
- ``wizard``       首次配置向导（交互 + --answers）
- ``launcher``     双进程守护（单实例/端口/退避/日志轮转）
- ``diagnostics``  诊断包（后续交付）
"""

from __future__ import annotations

__all__ = ["paths", "doctor", "wizard", "launcher"]
