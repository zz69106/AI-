"""写侧适配层：真提交开票（柠檬云官方 CLI）。

与只读侧 ``app/adapters/lemon_cli.py`` 分开两个模块，是因为两侧的失败语义不同：
只读侧「出错就抛异常」最省事，写侧必须把「到底提交了没有」分出来（``submitted``），
不能让异常吞掉「可能已开票」这个事实。两侧共用同一个配置来源与同一条 argv 形态。

argv 形态照搬 legacy ``lemoncli_mcp.py`` 的 ``lemon_confirm_invoice``：

    skill-launcher.exe run --workspace <ws> --cache-dir <cache> --target-version <v>
        --runtime-dir <runtime> --
        issue-from-output --task-file <task_file> --confirm-preview --pretty --api-key <key>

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
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from app.orchestrator.ports import ConfirmRequest, ConfirmResult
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
