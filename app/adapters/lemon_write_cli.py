"""写侧适配层：真草稿（预览）与真提交开票（柠檬云官方 CLI）。

与只读侧 ``app/adapters/lemon_cli.py`` 分开两个模块，是因为两侧的失败语义不同：
只读侧「出错就抛异常」最省事，写侧必须把「到底提交了没有」分出来（``submitted``），
不能让异常吞掉「可能已开票」这个事实。两侧共用同一个配置来源与同一条 argv 形态。

草稿 argv 照搬 legacy ``lemoncli_mcp.py`` 的 ``lemon_draft_invoice``：

    skill-launcher.exe run --workspace <ws> --cache-dir <cache> --target-version <v>
        --runtime-dir <runtime> --
        issue-batch-invoice-info-check --input <draft-input.json> --pretty --api-key <key>

提交 argv 照搬 legacy 的 ``lemon_confirm_invoice``：

    ... -- issue-from-output --task-file <task_file> --confirm-preview --pretty --api-key <key>

草稿与提交的**分工**：草稿只生成预览与任务文件（``task_file``），不开发票；
提交拿同一个 ``task_file`` 才真正开票。因此草稿失败可以随便重试，提交失败不能。

与 legacy 的差异（都是踩过的坑）：

1. **超时不是成功**：legacy ``_run`` 超时返回 ``-1``，旧代码仍报 ``ok:True``。这里超时/无法解析一律
   ``UNKNOWN``，且 ``submitted=True``，上层禁止自动重试；
2. **42902 不是异常**：表现为企业列表为空，这里识别为「限流」→ 确定失败（未提交），等窗口后人工重试；
3. **登录失效**：``login_required`` 说明这次没提交 → ``NEED_AUTH``（``submitted=False``）；
4. **有发票号就是事实成功**：即使退出码非 0 或超时，只要回执里出现发票号，就按成功落定——
   此时再“重试”等于重复开票；
5. 路径、API Key 全部来自配置，不写死 ``E:\\其他软件\\自动开票\\``。

本适配器**只做调用与解析**：闸门（allow_confirm / 授权确认 / 幂等锁）在编排层，状态迁移在状态机。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from app.orchestrator.ports import ConfirmRequest, ConfirmResult, DraftRequest, DraftResult
from app.security.redact import redact

Runner = Callable[[Sequence[str], int], tuple[int, str, str]]
Fetcher = Callable[[str, Path], bytes]

EXIT_TIMEOUT = -1
EXIT_LAUNCH_FAILED = -2

_RATE_LIMIT_MARKERS = ("42902", "42901", "重复请求", "请求过于频繁")
_RELOGIN_MARKERS = (
    "login_required",
    "login readiness failed",
    "quick_login",
    "登录已过期",
    "登录失效",
    "未发起登录任务",
    "登录状态未知",
    "需要登录",
)
# 只有这些「提交前就被拒」的原因才允许判为确定失败；其余一律 UNKNOWN
_DEFINITE_REJECT_MARKERS = (
    "校验",
    "参数",
    "税号",
    "购方",
    "销售方",
    "金额",
    "税率",
    "商品编码",
    "数量",
    "防重复",
    "重复提交",
    "未配置",
    "未授权",
)


def _default_runner(cmd: Sequence[str], timeout: int) -> tuple[int, str, str]:
    """执行 CLI；超时与启动失败用可区分的负退出码返回，绝不抛异常。"""
    try:
        completed = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return completed.returncode, completed.stdout or "", completed.stderr or ""
    except subprocess.TimeoutExpired:
        return EXIT_TIMEOUT, "", f"命令超时（{timeout}s）"
    except OSError as exc:
        return EXIT_LAUNCH_FAILED, "", f"启动 CLI 失败：{type(exc).__name__}"


def _default_fetcher(url: str, _dest: Path) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=90) as response:
        return response.read()


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _rate_limited(*texts: Any) -> bool:
    blob = " ".join(str(text or "") for text in texts)
    return any(marker in blob for marker in _RATE_LIMIT_MARKERS)


def _needs_relogin(*texts: Any) -> bool:
    blob = " ".join(str(text or "") for text in texts).lower()
    return any(marker in blob for marker in _RELOGIN_MARKERS)


def _invoice_rows(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """兼容 legacy 的两种回执形态：``data.sdphm`` 与顶层 ``fphm`` / ``invoiceNo``。"""
    issue_result = document.get("issue_result") or {}
    if not isinstance(issue_result, Mapping):
        return []
    response = issue_result.get("issue_status_response") or {}
    data = response.get("data") if isinstance(response, Mapping) else None
    if not isinstance(data, Mapping):
        return []
    rows: list[dict[str, Any]] = []
    for item in data.get("list") or []:
        if not isinstance(item, Mapping):
            continue
        inner = item.get("data") if isinstance(item.get("data"), Mapping) else {}
        files = item.get("file") if isinstance(item.get("file"), Mapping) else {}
        invoice_no = inner.get("sdphm") or inner.get("fphm") or item.get("fphm") or item.get("invoiceNo")
        invoice_date = inner.get("kprq") or item.get("kprq") or item.get("invoiceDate")
        rows.append(
            {
                "invoice_no": str(invoice_no or "").strip(),
                "invoice_date": str(invoice_date or "").strip(),
                "pdf_url": str(files.get("pdf") or "").strip(),
                "ofd_url": str(files.get("ofd") or "").strip(),
                "result_code": item.get("resultCode"),
                "reason": item.get("reason"),
            }
        )
    return rows


def _safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\-]+", "", value)
    return cleaned or "invoice"


# --- 草稿（预览）辅助 -------------------------------------------------------

# CLI 把任务文件路径打在 stdout 的一行里（legacy 同款正则）
_DRAFT_TASK_RE = re.compile(r"任务状态已保存到\s+(\S+?\.json)")

# 购方查不到属于「确定失败」：改参数之前重试多少次都一样
_BUYER_NOT_FOUND_MARKERS = (
    "购方不存在",
    "购买方不存在",
    "企业不存在",
    "未找到该企业",
    "未查询到购方",
    "查无此企业",
    "纳税人识别号不存在",
    "客户不存在",
)

# 数电票种 → 柠檬云 CLI 接受的 invoiceType
_INVOICE_TYPE_OF_CLI = {
    "数电专票": "增值税专用发票",
    "数电普票": "普通发票",
}


def _stdout_json(stdout: str) -> dict[str, Any] | None:
    """CLI 有时直接输出 JSON，有时前面混着提示文字，尽量取第一段完整 JSON（legacy 同款）。"""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        document = json.loads(text)
        return document if isinstance(document, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for index in range(start, len(text)):
        char = text[index]
        if in_str:
            if esc:
                esc = False
            elif char == "\\":
                esc = True
            elif char == '"':
                in_str = False
            continue
        if char == '"':
            in_str = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(text[start : index + 1])
                except ValueError:
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None


def _extract_task_file(
    stdout: str, document: Mapping[str, Any] | None, workspace: Path
) -> str:
    """任务文件路径：先读 stdout 那行提示，再看回执字段，最后兜底读 workspace 的当前指针。"""
    match = _DRAFT_TASK_RE.search(stdout or "")
    if match:
        return match.group(1).strip()
    for key in ("task_file", "task_file_path", "taskFile"):
        value = (document or {}).get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    pointer = workspace / "invoice-issue" / "tasks" / "current-task-path.json"
    try:
        payload = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    value = payload.get("task_file_path") if isinstance(payload, Mapping) else None
    return str(value or "").strip()


def _invoice_type_of_cli(invoice_type: str) -> str:
    return _INVOICE_TYPE_OF_CLI.get(invoice_type.strip(), "普通发票")


def _tax_rate_text(value: Any) -> str:
    """0.06 → "6%"；"0.06" → "6%"；"6%" 原样保留。税率空 → 返回空串（由调用方判参数不全）。"""
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            return text
        try:
            value = float(text)
        except ValueError:
            return ""
    try:
        rate = float(value) * 100
    except (TypeError, ValueError):
        return ""
    return f"{rate:.4f}".rstrip("0").rstrip(".") + "%"


def _amount_text(cents: Any) -> str:
    return f"{Decimal(int(cents or 0)) / 100:.2f}"


def _draft_payload(request: DraftRequest) -> dict[str, Any]:
    """槽位 → 柠檬云 ``issue-batch-invoice-info-check`` 的入参（字段名照 legacy）。"""
    details: list[dict[str, Any]] = []
    for item in request.items:
        net = int(item.get("amount") or 0)
        tax = int(item.get("tax_amount") or 0)
        detail: dict[str, Any] = {
            "projectName": str(item.get("name") or ""),
            "taxInclusiveAmount": _amount_text(net + tax),
            "taxRate": _tax_rate_text(item.get("tax_rate")),
        }
        quantity = item.get("qty")
        if quantity not in (None, ""):
            detail["quantity"] = str(quantity)
        unit = item.get("unit")
        if unit not in (None, ""):
            detail["unit"] = str(unit)
        details.append(detail)

    purchaser: dict[str, Any] = {"isNaturePerson": False, "name": request.buyer_name}
    if request.buyer_tax_no.strip():
        purchaser["uscc"] = request.buyer_tax_no.strip()

    return {
        "uscc": request.seller_tax_no.strip(),
        "invoices": [
            {
                "invoiceType": _invoice_type_of_cli(request.invoice_type),
                "purchaserInfo": purchaser,
                "details": details,
            }
        ],
    }


@dataclass(frozen=True)
class LemonWriteConfig:
    launcher: str
    runtime_dir: str
    workspace_dir: str
    cache_dir: str
    target_version: str
    api_key: str
    timeout_seconds: int = 420
    throttle_seconds: float = 3.0

    @property
    def ready(self) -> bool:
        return all(
            (
                self.launcher.strip(),
                self.runtime_dir.strip(),
                self.workspace_dir.strip(),
                self.cache_dir.strip(),
                self.api_key.strip(),
            )
        )


class LemonWriteCli:
    """真提交开票适配器；``runner`` / ``fetcher`` 可注入，便于单测不联网、不起子进程。"""

    def __init__(
        self,
        config: LemonWriteConfig,
        *,
        runner: Runner | None = None,
        fetcher: Fetcher | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._runner = runner or _default_runner
        self._fetcher = fetcher or _default_fetcher
        self._sleep = sleeper
        self._monotonic = monotonic
        self._last_call = 0.0

    # --- 健康 ---------------------------------------------------------------

    def health(self) -> Mapping[str, Any]:
        launcher = Path(self.config.launcher)
        dirs = [Path(p) for p in (self.config.runtime_dir, self.config.workspace_dir, self.config.cache_dir)]
        return {
            "ok": self.config.ready and launcher.exists() and all(p.exists() for p in dirs),
            "provider": "lemon-cli",
            "launcher_exists": launcher.exists(),
            "throttle_seconds": self.config.throttle_seconds,
        }

    # --- 草稿（只出预览与任务文件，不开发票）--------------------------------

    def draft(self, request: DraftRequest) -> DraftResult:
        """生成预览与任务文件。

        三类结果严格分开，避免"参数写错却一直重试"或"CLI 抖一下就让人改数据"：

        - ``INVALID_ARGUMENT`` / ``BUYER_NOT_FOUND``：确定失败（``retryable=False``），
          必须回去补槽位或换客户；
        - ``RATE_LIMITED`` / ``CLI_FAILURE``：环境故障（``retryable=True``），原样重试即可；
        - ``DRAFTED``：``task_file`` 已落盘，提交阶段必须复用它。
        """
        preflight = self._draft_preflight(request)
        if preflight is not None:
            return preflight

        payload = _draft_payload(request)
        input_path = Path(request.input_path)
        try:
            input_path.parent.mkdir(parents=True, exist_ok=True)
            input_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            return DraftResult(
                outcome="CLI_FAILURE",
                retryable=True,
                error_code="LM-DIO",
                message=f"草稿入参写盘失败：{type(exc).__name__}",
                raw={"stage": "draft_prepare"},
            )

        args = [
            "issue-batch-invoice-info-check",
            "--input",
            str(input_path),
            "--pretty",
            "--api-key",
            self.config.api_key,
        ]
        self._throttle()
        code, stdout, stderr = self._runner(self._command(args), self.config.timeout_seconds)
        self._last_call = self._monotonic()

        timed_out = code == EXIT_TIMEOUT or "命令超时" in (stderr or "")
        document = _stdout_json(stdout)
        task_file = _extract_task_file(stdout, document, Path(self.config.workspace_dir))
        return self._classify_draft(
            request=request,
            code=code,
            stdout=stdout,
            stderr=stderr,
            document=document,
            task_file=task_file,
            timed_out=timed_out,
        )

    def _draft_preflight(self, request: DraftRequest) -> DraftResult | None:
        if not self.config.ready:
            return DraftResult(
                outcome="CLI_FAILURE",
                retryable=True,
                error_code="LM-CONFIG",
                message="柠檬云 CLI 配置不完整（launcher/runtime/workspace/cache/api_key）",
                raw={"stage": "preflight", "reason": "config_incomplete"},
            )
        if not Path(self.config.launcher).exists():
            return DraftResult(
                outcome="CLI_FAILURE",
                retryable=True,
                error_code="LM-LAUNCH",
                message="柠檬云 launcher 不存在",
                raw={"stage": "preflight", "reason": "launcher_missing"},
            )
        missing: list[str] = []
        if not request.seller_tax_no.strip():
            missing.append("seller_tax_no")
        if not request.buyer_name.strip():
            missing.append("buyer_name")
        if not request.items:
            missing.append("items")
        if request.amount_with_tax <= 0:
            missing.append("amount_with_tax")
        if request.invoice_type == "数电专票" and not request.buyer_tax_no.strip():
            missing.append("buyer_tax_no")
        if missing:
            return DraftResult(
                outcome="INVALID_ARGUMENT",
                retryable=False,
                error_code="LM-DPARAM",
                message="草稿参数不全：" + "、".join(missing),
                raw={"stage": "preflight", "reason": "param_missing"},
            )
        return None

    def _classify_draft(
        self,
        *,
        request: DraftRequest,
        code: int,
        stdout: str,
        stderr: str,
        document: Mapping[str, Any] | None,
        task_file: str,
        timed_out: bool,
    ) -> DraftResult:
        check = (document or {}).get("check_result") or {}
        if not isinstance(check, Mapping):
            check = {}
        errors = [str(item) for item in (check.get("validation_errors") or []) if str(item).strip()]
        passed = bool(check.get("validation_passed"))
        preview_md = str(check.get("invoice_preview_markdown") or "")
        raw = redact(
            {
                "exit_code": code,
                "timed_out": timed_out,
                "task_status": (document or {}).get("task_status", ""),
                "validation_passed": passed,
                "validation_errors": errors[:5],
                "stdout": (stdout or "")[:400],
                "stderr": (stderr or "")[:400],
            }
        )
        preview = {
            "amount_with_tax": request.amount_with_tax,
            "item_count": len(request.items),
            "task_file": task_file,
            "validation_passed": passed,
            "validation_error_count": len(errors),
            "preview_sha256": (
                hashlib.sha256(preview_md.encode("utf-8")).hexdigest() if preview_md else ""
            ),
        }

        # 1) 限流：没生成任务文件，等窗口后重试
        if _rate_limited(stdout, stderr, json.dumps(document or {}, ensure_ascii=False)):
            return DraftResult(
                outcome="RATE_LIMITED",
                retryable=True,
                error_code="LM-42902",
                message="柠檬云限流（42902）：本次未生成任务文件，等 60 秒后重试",
                raw=raw,
                preview_summary=preview,
                exit_code=code,
            )

        # 2) 超时：无法确定是否已生成，但仍按可重试处理（草稿不触发票）
        if timed_out:
            return DraftResult(
                outcome="CLI_FAILURE",
                retryable=True,
                error_code="LM-TIMEOUT",
                message=f"CLI 超时（{self.config.timeout_seconds}s），未拿到任务文件",
                raw=raw,
                preview_summary=preview,
                exit_code=code,
                timed_out=True,
            )

        # 3) 启动失败：压根没跑到 CLI
        if code == EXIT_LAUNCH_FAILED:
            return DraftResult(
                outcome="CLI_FAILURE",
                retryable=True,
                error_code="LM-LAUNCH",
                message="柠檬云 CLI 启动失败，本次未生成任务文件",
                raw=raw,
                preview_summary=preview,
                exit_code=code,
            )

        # 4) 校验通过且拿到任务文件 = 草稿成功
        if passed and task_file:
            return DraftResult(
                outcome="DRAFTED",
                retryable=True,
                draft_ref=task_file,
                task_file=task_file,
                validation_passed=True,
                message="草稿已生成",
                raw=raw,
                preview_summary=preview,
                exit_code=code,
            )

        # 5) 校验不通过：区分「购方查不到」与「参数不全」——两者都不该重试
        if not passed and (errors or document is not None):
            blob = " ".join([*errors, stdout or "", stderr or ""])
            if any(marker in blob for marker in _BUYER_NOT_FOUND_MARKERS):
                return DraftResult(
                    outcome="BUYER_NOT_FOUND",
                    retryable=False,
                    error_code="LM-DBUYER",
                    message="购方信息在柠檬云查不到：" + (errors[0] if errors else "请核对名称与税号"),
                    validation_passed=False,
                    validation_errors=tuple(errors[:5]),
                    raw=raw,
                    preview_summary=preview,
                    exit_code=code,
                )
            return DraftResult(
                outcome="INVALID_ARGUMENT",
                retryable=False,
                error_code="LM-DPARAM",
                message="草稿校验未通过：" + (errors[0] if errors else "参数不完整或不合法"),
                validation_passed=False,
                validation_errors=tuple(errors[:5]),
                raw=raw,
                preview_summary=preview,
                exit_code=code,
            )

        # 6) 校验通过但没有任务文件、或回执不可解析：当 CLI 故障（可重试）
        return DraftResult(
            outcome="CLI_FAILURE",
            retryable=True,
            error_code="LM-DTASK" if passed else "LM-DPARSE",
            message=(
                "校验通过但没拿到任务文件路径"
                if passed
                else "草稿回执无法解析（未拿到校验结论）"
            ),
            raw=raw,
            preview_summary=preview,
            exit_code=code,
        )

    # --- 提交 ---------------------------------------------------------------

    def confirm(self, request: ConfirmRequest) -> ConfirmResult:
        preflight = self._preflight(request)
        if preflight is not None:
            return preflight

        args = [
            "issue-from-output",
            "--task-file",
            request.task_file,
            "--confirm-preview",
            "--pretty",
            "--api-key",
            self.config.api_key,
        ]
        self._throttle()
        code, stdout, stderr = self._runner(self._command(args), self.config.timeout_seconds)
        self._last_call = self._monotonic()

        timed_out = code == EXIT_TIMEOUT or "命令超时" in (stderr or "")
        document = _read_json(Path(request.task_file)) or {}
        return self._classify(
            request=request,
            code=code,
            stdout=stdout,
            stderr=stderr,
            document=document,
            timed_out=timed_out,
        )

    # --- 内部 ---------------------------------------------------------------

    def _preflight(self, request: ConfirmRequest) -> ConfirmResult | None:
        """本地前置检查：不满足就**不提交**，也不改状态（由编排层决定落哪个状态）。"""
        if not self.config.ready:
            return ConfirmResult(
                outcome="FAILED_RETRYABLE",
                submitted=False,
                error_code="LM-CONFIG",
                message="柠檬云 CLI 配置不完整（launcher/runtime/workspace/cache/api_key）",
                raw={"stage": "preflight", "reason": "config_incomplete"},
            )
        if not Path(self.config.launcher).exists():
            return ConfirmResult(
                outcome="FAILED_RETRYABLE",
                submitted=False,
                error_code="LM-LAUNCH",
                message="柠檬云 launcher 不存在",
                raw={"stage": "preflight", "reason": "launcher_missing"},
            )
        if not request.task_file or not Path(request.task_file).is_file():
            return ConfirmResult(
                outcome="FAILED_RETRYABLE",
                submitted=False,
                error_code="LM-TASKFILE",
                message="柠檬云任务文件不存在：请先用真实 draft 生成 task_file，不能拿预览引用直接提交",
                raw={"stage": "preflight", "reason": "task_file_missing"},
            )
        return None

    def _throttle(self) -> None:
        """3 秒节流（§2.3）：与 legacy ``_MIN_INTERVAL`` 一致，避免触发 42902。"""
        gap = self._monotonic() - self._last_call
        if self._last_call and gap < self.config.throttle_seconds:
            self._sleep(self.config.throttle_seconds - gap)

    def _command(self, args: Sequence[str]) -> list[str]:
        return [
            self.config.launcher,
            "run",
            "--workspace",
            self.config.workspace_dir,
            "--cache-dir",
            self.config.cache_dir,
            "--target-version",
            self.config.target_version,
            "--runtime-dir",
            self.config.runtime_dir,
            "--",
            *args,
        ]

    def _classify(
        self,
        *,
        request: ConfirmRequest,
        code: int,
        stdout: str,
        stderr: str,
        document: Mapping[str, Any],
        timed_out: bool,
    ) -> ConfirmResult:
        issue_result = document.get("issue_result") or {}
        if not isinstance(issue_result, Mapping):
            issue_result = {}
        response = issue_result.get("issue_status_response") or {}
        data = response.get("data") if isinstance(response, Mapping) else None
        completed = bool((issue_result.get("issue_status_result") or {}).get("completed"))
        rows = _invoice_rows(document)
        with_invoice = [row for row in rows if row["invoice_no"]]
        raw: dict[str, Any] = redact(
            {
                "exit_code": code,
                "timed_out": timed_out,
                "task_status": document.get("task_status", ""),
                "result_code": response.get("code") if isinstance(response, Mapping) else None,
                "result_status": data.get("status") if isinstance(data, Mapping) else None,
                "completed": completed,
                "invoice_numbers": [row["invoice_no"] for row in with_invoice],
                "error_message": issue_result.get("error_message", ""),
                "stdout": (stdout or "")[:400],
                "stderr": (stderr or "")[:400],
            }
        )

        # 1) 有发票号 = 事实成功（哪怕 CLI 后来崩了/超时了，都不能再提交一次）
        if with_invoice:
            return self._success(request, with_invoice[0], raw=raw, code=code, timed_out=timed_out)

        # 2) 超时 / 退出码异常且无发票号 = 不确定
        if timed_out:
            return ConfirmResult(
                outcome="UNKNOWN",
                submitted=True,
                error_code="LM-TIMEOUT",
                message=f"CLI 超时（{self.config.timeout_seconds}s），无法确定是否已提交",
                raw=raw,
                exit_code=code,
                timed_out=True,
            )

        # 3) 42902：限流发生在读取企业列表阶段，本次未提交
        if _rate_limited(stdout, stderr, json.dumps(data or {}, ensure_ascii=False)):
            return ConfirmResult(
                outcome="FAILED_RETRYABLE",
                submitted=False,
                error_code="LM-42902",
                message="柠檬云限流（42902）：本次未提交成功，等 60 秒后人工重试",
                raw=raw,
                exit_code=code,
            )

        # 4) 回执自称完成但没有发票号：不能当成功，也不能当失败
        if completed:
            return ConfirmResult(
                outcome="UNKNOWN",
                submitted=True,
                error_code="LM-NOINVOICE",
                message="回执标记 completed 但取不到发票号，需人工对账",
                raw=raw,
                exit_code=code,
            )

        # 5) 登录失效：提交前就被拦下，本次未开票
        if _needs_relogin(document.get("task_status", ""), issue_result, stdout, stderr):
            return ConfirmResult(
                outcome="NEED_AUTH",
                submitted=False,
                error_code="LM-AUTH",
                message="电子税局登录失效：本次未提交开票，需重新登录后再确认",
                raw=raw,
                exit_code=code,
            )

        # 6) 启动失败：没跑到 CLI
        if code == EXIT_LAUNCH_FAILED:
            return ConfirmResult(
                outcome="FAILED_RETRYABLE",
                submitted=False,
                error_code="LM-LAUNCH",
                message="柠檬云 CLI 启动失败，本次未提交",
                raw=raw,
                exit_code=code,
            )

        # 7) 非 0 退出且无回执：不确定
        if code != 0:
            return ConfirmResult(
                outcome="UNKNOWN",
                submitted=True,
                error_code="LM-EXIT",
                message=f"CLI 退出码 {code} 且回执无法解析，无法确定是否已提交",
                raw=raw,
                exit_code=code,
            )

        # 8) 明确被拒（校验/参数/税号/防重复…）：未开票，可人工修数据后重试
        error_text = " ".join(
            str(x or "")
            for x in (
                issue_result.get("error_message"),
                document.get("task_status"),
                stderr,
                stdout[:800],
            )
        )
        if issue_result.get("issue_failed") or issue_result.get("duplicate_guard"):
            if issue_result.get("duplicate_guard") or any(m in error_text for m in _DEFINITE_REJECT_MARKERS):
                return ConfirmResult(
                    outcome="FAILED_RETRYABLE",
                    submitted=False,
                    error_code="LM-DUPLICATE" if issue_result.get("duplicate_guard") else "LM-REJECT",
                    message=(str(issue_result.get("error_message") or "开票请求被拒绝（确定未开票）"))[:200],
                    raw=raw,
                    exit_code=code,
                )

        # 9) 其余：无法判断
        return ConfirmResult(
            outcome="UNKNOWN",
            submitted=True,
            error_code="LM-UNPARSED",
            message="回执无法判定成功或失败，禁止自动重试，请人工对账",
            raw=raw,
            exit_code=code,
        )

    def _success(
        self,
        request: ConfirmRequest,
        row: Mapping[str, Any],
        *,
        raw: Mapping[str, Any],
        code: int,
        timed_out: bool,
    ) -> ConfirmResult:
        invoice_no = str(row.get("invoice_no") or "").strip()
        invoice_date = str(row.get("invoice_date") or "").strip()
        missing: list[str] = []
        if not invoice_date:
            missing.append("invoice_date")

        pdf_path = self._download(request, invoice_no, "pdf", str(row.get("pdf_url") or ""))
        ofd_path = self._download(request, invoice_no, "ofd", str(row.get("ofd_url") or ""))
        if not pdf_path:
            missing.append("pdf")

        sha = ""
        if pdf_path:
            try:
                sha = hashlib.sha256(Path(pdf_path).read_bytes()).hexdigest()
            except OSError:
                missing.append("pdf_sha256")

        return ConfirmResult(
            outcome="SUCCEEDED",
            submitted=True,
            invoice_no=invoice_no,
            invoice_date=invoice_date,
            pdf_path=pdf_path,
            ofd_path=ofd_path,
            pdf_sha256=sha,
            error_code="" if not missing else "LM-FILE",
            message="" if not missing else "发票已开具，但部分产物未落地：" + "、".join(missing),
            raw=raw,
            exit_code=code,
            timed_out=timed_out,
            missing_fields=tuple(missing),
        )

    def _download(self, request: ConfirmRequest, invoice_no: str, kind: str, url: str) -> str:
        """OSS 预签名链接约 1 小时失效，成功回执必须立刻落地；失败返回空串（不改变成功结论）。"""
        if not url:
            return ""
        dest = Path(request.download_dir) / f"{_safe_filename(invoice_no)}.{kind}"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            blob = self._fetcher(url, dest)
            dest.write_bytes(blob)
        except (OSError, ValueError):
            return ""
        return str(dest.resolve())
