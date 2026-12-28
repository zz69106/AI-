"""M3 桩：柠檬云适配层假实现。

**不是**柠檬云调用。骨架只验证"编排 → 适配层 → 状态机"的接线，
真实实现要走 ``skill-launcher.exe → invoice-assistant.exe``（§2.3），并带 3 秒节流 + 5 分钟缓存。

返回值刻意可辨识（``STUB-`` 前缀），避免有人把假数据当成真实回执。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from app.orchestrator.ports import ConfirmRequest, ConfirmResult, QuoteResult


class LemonStub:
    def health(self) -> Mapping[str, Any]:
        return {"ok": True, "cli_version": "stub", "throttle_seconds": 3}

    def quote(self, request: Mapping[str, Any]) -> QuoteResult:
        seed = json.dumps(request, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        return QuoteResult(
            quote_id=f"STUB-Q-{digest}",
            payload={
                "amount_with_tax": request.get("amount_with_tax"),
                "tax_total": request.get("tax_total"),
                "validated": True,
                "provider": "stub",
            },
        )

    def draft(self, request: Mapping[str, Any]) -> str:
        seed = json.dumps(request, ensure_ascii=False, sort_keys=True, default=str)
        return "STUB-D-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]

    def confirm(self, request: ConfirmRequest) -> ConfirmResult:
        """桩不做真提交：明确返回「未提交」的确定失败，绝不伪造发票号。"""
        return ConfirmResult(
            outcome="FAILED_RETRYABLE",
            submitted=False,
            error_code="LM-STUB",
            message="当前是桩适配器，未调用柠檬云；真开票需配置 lemon CLI",
            raw={"provider": "stub", "task_id": request.task_id},
        )
