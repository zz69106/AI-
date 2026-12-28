"""首次配置向导：把企业 ID、机器人 Secret、模型 Key、柠檬云 Key 填进配置与凭据库。

为什么是命令行而不是看板页面：看板启动前必须先验签配置（``app.main.boot``），
没有配置就打不开看板，做成页面会变成"鸡生蛋"。向导不依赖配置，也不需要浏览器。

落盘规则（与契约一致，不发明字段）：

- ``config.json``：字段全部来自 ``config/config.example.json`` 模板，只替换值；
- ``config.key``：签名密钥（随机 32 字节，hex 文本），与配置同目录；
- ``secrets/secrets.json``：``wecom.secret`` / ``model.api_key`` / ``lemon.api_key`` /
  ``security.config_signing_key`` / ``backup.key``，用 ``DpapiSecretProvider`` 同一套密封
  （Windows DPAPI；非 Windows 降级本机密钥 + AES-256-GCM）；
- 最后签名并回读一次 ``config.json`` 验签，确保"写完就能启动"。

所有提示走"发生了什么 / 怎么办"的人话，不打印 Secret，不把 Secret 写进日志。
"""

from __future__ import annotations

import argparse
import getpass
import json
import re
import shutil
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from app.clock import iso, SystemClock
from app.deploy import paths
from app.security.secret_store import SecretStore

TEMPLATE_RELATIVE = Path("config") / "config.example.json"
CONFIG_NAME = "config.json"
KEY_NAME = "config.key"
SIGNING_KEY_REF = "security.config_signing_key"
BACKUP_KEY_REF = "backup.key"

WECOM_SECRET_REF = "wecom.secret"
MODEL_KEY_REF = "model.api_key"
LEMON_KEY_REF = "lemon.api_key"

CORPID_RE = re.compile(r"^ww[0-9A-Za-z]{6,}$")
DEMO_USER_IDS = {"zhangsan", "lisi"}


class WizardError(Exception):
    """向导失败：message 给用户看，fix 给下一步。"""

    def __init__(self, message: str, fix: str = "", exit_code: int = 2) -> None:
        self.message = message
        self.fix = fix
        self.exit_code = exit_code
        super().__init__(message)


@dataclass
class Answers:
    agency_name: str
    corpid: str
    bot_id: str
    bot_secret: str
    model_api_key: str
    model_name: str
    confirmer_ids: list[str]
    lemon_mode: str = "stub"
    lemon_launcher: str = ""
    lemon_runtime: str = ""
    lemon_api_key: str = ""
    console_port: int = paths.DEFAULT_PORT
    contact: str = ""


# ---------------------------------------------------------------------------
# 校验（每条都给人话，不返回错误码）
# ---------------------------------------------------------------------------


def validate_agency_name(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise WizardError("机构名称不能为空", "客户在群里看到的就是这个名字，例如「杭州某某代理记账有限公司」。")
    if len(text) > 60:
        raise WizardError("机构名称太长（超过 60 个字）", "填简称即可，例如「某某代账」。")
    return text


def validate_corpid(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise WizardError(
            "企业 ID 不能为空",
            "在企业微信管理后台 →「我的企业」页面最下方可以复制「企业ID」，形如 ww1234567890abcdef。",
        )
    if not CORPID_RE.match(text):
        raise WizardError(
            f"企业 ID 格式不对：{text}",
            "它一定是 ww 开头、后面跟一串字母数字（例如 ww1234567890abcdef）。"
            "别把「应用 AgentId」或「机器人 Bot ID」填到这里。",
        )
    return text


def validate_bot_id(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise WizardError(
            "机器人 Bot ID 不能为空",
            "在企业微信里打开智能机器人 →「开发配置」可以看到 Bot ID；它不是应用 AgentId。",
        )
    if re.search(r"\s", text):
        raise WizardError("Bot ID 里不能有空格", "重新复制一次，注意别把前后的空格带进来。")
    if len(text) < 3:
        raise WizardError(f"Bot ID 太短：{text}", "确认复制的是完整 Bot ID。")
    return text


def validate_secret(value: str, *, what: str = "Secret") -> str:
    text = str(value or "").strip()
    if not text:
        raise WizardError(f"{what} 不能为空", "重新复制一次；Secret 只在向导里输入，保存后不再明文落盘。")
    if len(text) < 8:
        raise WizardError(f"{what} 太短（{len(text)} 个字符）", "多半是没复制全，请回到后台重新复制。")
    if re.search(r"\s", text):
        raise WizardError(f"{what} 里不能有空格", "重新复制一次，注意别带多余空白。")
    return text


def validate_user_ids(value: str | list[str]) -> list[str]:
    raw = value if isinstance(value, list) else re.split(r"[,，;；\s]+", str(value or ""))
    ids = [str(item).strip() for item in raw if str(item).strip()]
    if not ids:
        raise WizardError(
            "至少要有一位确认人",
            "确认人是能在群里批准开票的人的企业微信 userid（不是姓名），多个用逗号隔开。",
        )
    demo = sorted(set(ids) & DEMO_USER_IDS)
    if demo:
        raise WizardError(
            "确认人还是示例值：" + "、".join(demo),
            "示例 userid 不能上线；请在通讯录里查真实 userid（企微管理后台 → 通讯录 → 成员 → 账号）。",
        )
    return ids


def validate_port(value: int | str) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise WizardError(f"端口不是数字：{value!r}", "填 1024–65535 之间的整数，例如 8720。") from None
    if not 1024 <= port <= 65535:
        raise WizardError(f"端口 {port} 超出范围", "填 1024–65535 之间的整数，例如 8720。")
    return port


def port_available(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def suggest_port(preferred: int, host: str = "127.0.0.1") -> int:
    for candidate in range(preferred, min(preferred + 80, 65536)):
        if port_available(candidate, host):
            return candidate
    return preferred


def validate_lemon(
    mode: str, launcher_path: str, runtime_dir: str, api_key: str
) -> tuple[str, str, str]:
    normalized = (mode or "stub").strip().lower()
    if normalized not in ("stub", "real"):
        raise WizardError(f"柠檬云模式只能是 stub 或 real：{mode!r}", "一般客户机器选 real；没有装柠檬云 CLI 时先用 stub 试跑。")
    if normalized == "stub":
        return normalized, "", ""
    launcher = str(launcher_path or "").strip()
    if not launcher:
        raise WizardError(
            "选了接真柠檬云，但没填 skill-launcher.exe 的路径",
            "在安装柠檬云 CLI 的目录里找到 launchers\\windows-amd64\\skill-launcher.exe，把完整路径填进来（要带 .exe）。",
        )
    path = Path(launcher)
    if not path.is_file():
        raise WizardError(
            f"这个路径下没有 skill-launcher.exe：{path}",
            "请选到 exe 文件本身，而不是它所在的文件夹；路径里有中文或空格都可以，不要加引号。",
        )
    runtime = str(runtime_dir or "").strip()
    if not runtime:
        # 官方目录结构：...\invoice-issue\launchers\windows-amd64\skill-launcher.exe
        candidate = path.parents[2] / "runtime" if len(path.parents) >= 3 else Path()
        runtime = str(candidate) if candidate.is_dir() else ""
    if not runtime:
        raise WizardError(
            "找不到柠檬云 CLI 的 runtime 目录",
            "通常是 launchers\\windows-amd64 往上两级的 runtime 目录；请手工填完整路径。",
        )
    if not Path(runtime).is_dir():
        raise WizardError(f"runtime 目录不存在：{runtime}", "确认柠檬云 CLI 解压完整，再填一次这个目录。")
    validate_secret(api_key, what="柠檬云 API Key")
    return normalized, str(path), str(Path(runtime))


# ---------------------------------------------------------------------------
# 生成配置
# ---------------------------------------------------------------------------


def load_template() -> dict[str, Any]:
    template_path = Path(__file__).resolve().parents[2] / TEMPLATE_RELATIVE
    if not template_path.is_file():
        raise WizardError(
            f"安装包缺少配置模板：{template_path}",
            "安装包不完整，请重新运行安装程序（同版本会修复缺失文件，不动数据）。",
        )
    return json.loads(template_path.read_text(encoding="utf-8"))


def build_document(
    template: Mapping[str, Any],
    answers: Answers,
    *,
    data_dir: Path,
    tenant_id: str | None = None,
    signed_at: str | None = None,
) -> dict[str, Any]:
    """只替换模板里的值，不新增字段（配置契约只增不改）。"""
    document = json.loads(json.dumps(template))
    corpid = validate_corpid(answers.corpid)
    document["tenant_id"] = tenant_id or "tenant-" + re.sub(r"[^0-9a-z]+", "", corpid.lower())
    document["agency"]["name"] = validate_agency_name(answers.agency_name)
    document["agency"]["contact"] = str(answers.contact or document["agency"].get("contact") or "").strip()

    document["wecom"]["corpid"] = corpid
    document["wecom"]["agent_id"] = validate_bot_id(answers.bot_id)
    document["wecom"]["secret_ref"] = WECOM_SECRET_REF

    document["model"]["model_name"] = str(answers.model_name or document["model"].get("model_name")).strip()
    document["model"]["api_key_ref"] = MODEL_KEY_REF

    mode, launcher, runtime = validate_lemon(
        answers.lemon_mode, answers.lemon_launcher, answers.lemon_runtime, answers.lemon_api_key
    )
    document["lemon"]["mode"] = mode
    document["lemon"]["launcher_path"] = launcher
    document["lemon"]["runtime_dir"] = runtime
    document["lemon"]["workspace_dir"] = str(data_dir / "lemon-workspace")
    document["lemon"]["cache_dir"] = str(data_dir / "lemon-cache")
    document["lemon"]["api_key_ref"] = LEMON_KEY_REF
    document["lemon"]["allow_confirm"] = False

    document["invoice"]["authorized_confirmer_ids"] = validate_user_ids(answers.confirmer_ids)

    document["storage"]["local_runtime"]["path"] = str(data_dir / "runtime.db")
    document["storage"]["local_archive"]["path"] = str(data_dir / "archive")
    document["security"]["config_signature"]["signed_at"] = signed_at or iso(SystemClock().now())
    return document


def write_secrets(
    store: SecretStore, answers: Answers, signing_key_hex: str, backup_key_hex: str
) -> None:
    values = {
        WECOM_SECRET_REF: validate_secret(answers.bot_secret, what="机器人 Secret"),
        MODEL_KEY_REF: validate_secret(answers.model_api_key, what="模型 Key"),
        SIGNING_KEY_REF: signing_key_hex,
        # 备份密钥必须稳定：重新配置时沿用旧值，否则历史备份解不开
        BACKUP_KEY_REF: backup_key_hex,
    }
    if (answers.lemon_mode or "stub") == "real":
        values[LEMON_KEY_REF] = validate_secret(answers.lemon_api_key, what="柠檬云 API Key")
    store.set_many(values)


def apply(
    answers: Answers,
    *,
    root: Path,
    data: Path,
    store: SecretStore | None = None,
    overwrite_key: bool = False,
) -> dict[str, Any]:
    """写入配置 + 凭据 + 签名，最后回读验签。返回摘要（不含任何 Secret）。"""
    from app.config.loader import load_config
    from app.config.signature import sign_file

    config_dir = paths.config_dir(data)
    config_dir.mkdir(parents=True, exist_ok=True)
    for name in ("secrets", "logs", "archive", "backups"):
        (data / name).mkdir(parents=True, exist_ok=True)

    template = load_template()
    existing_tenant = None
    config_path = config_dir / CONFIG_NAME
    if config_path.is_file():
        try:
            existing_tenant = json.loads(config_path.read_text(encoding="utf-8")).get("tenant_id")
        except json.JSONDecodeError:
            existing_tenant = None

    document = build_document(template, answers, data_dir=data, tenant_id=existing_tenant)

    key_path = config_dir / KEY_NAME
    if overwrite_key or not key_path.is_file():
        key_hex = _random_hex()
        key_path.write_text(key_hex + "\n", encoding="ascii")
    else:
        key_hex = key_path.read_text(encoding="ascii").strip()
    key = bytes.fromhex(key_hex) if len(key_hex) == 64 else key_hex.encode("utf-8")

    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    if config_path.is_file():
        backup = config_path.with_name(f"{CONFIG_NAME}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copyfile(config_path, backup)
    config_path.write_text(text, encoding="utf-8")

    secret_store = store or SecretStore(paths.secrets_dir(data) / "secrets.json")
    backup_key_hex = _existing_secret(secret_store, BACKUP_KEY_REF) or _random_hex()
    write_secrets(secret_store, answers, key_hex, backup_key_hex)

    sign_file(config_path, key)
    loaded = load_config(config_path, key_file=key_path, provider=None)

    paths.write_state(root, {"console_port": validate_port(answers.console_port)})
    return {
        "config": str(config_path),
        "key": str(key_path),
        "secrets": str(secret_store.path),
        "tenant_id": loaded.settings.tenant_id,
        "corpid": loaded.settings.corpid,
        "bot_id": loaded.settings.agent_id,
        "lemon_mode": loaded.settings.lemon_mode,
        "confirmers": list(loaded.settings.authorized_confirmer_ids),
        "data_dir": str(data),
    }


def _random_hex() -> str:
    import secrets as py_secrets

    return py_secrets.token_bytes(32).hex()


def _existing_secret(store: SecretStore, ref: str) -> str:
    """重新配置时沿用已有密钥（备份密钥换了，历史备份就解不开）。"""
    try:
        return store.get(ref)
    except Exception:  # noqa: BLE001 - 没有/解不开都按"没有"处理，由调用方生成新的
        return ""


# ---------------------------------------------------------------------------
# 交互
# ---------------------------------------------------------------------------


class Prompter:
    """提问器；交互实现与"答案文件"实现共用同一套流程。"""

    def text(self, label: str, default: str = "", *, secret: bool = False) -> str:
        raise NotImplementedError

    def yes_no(self, label: str, default: bool = False) -> bool:
        raise NotImplementedError


class ConsolePrompter(Prompter):
    def text(self, label: str, default: str = "", *, secret: bool = False) -> str:
        suffix = f"（默认 {default}）" if default and not secret else ""
        prompt = f"{label}{suffix}："
        if secret:
            if sys.stdin is not None and sys.stdin.isatty():
                value = getpass.getpass(prompt)
            else:
                value = input(prompt)
        else:
            value = input(prompt)
        return value.strip() or default

    def yes_no(self, label: str, default: bool = False) -> bool:
        hint = "Y/n" if default else "y/N"
        value = input(f"{label}（{hint}）：").strip().lower()
        if not value:
            return default
        return value in ("y", "yes", "是", "1")


class MappingPrompter(Prompter):
    """给测试与无人值守用：按 label 前缀取答案，缺省用 default。"""

    def __init__(self, answers: Mapping[str, Any]) -> None:
        self.answers = dict(answers)

    def text(self, label: str, default: str = "", *, secret: bool = False) -> str:
        for key, value in self.answers.items():
            if label.startswith(key):
                return str(value)
        return default

    def yes_no(self, label: str, default: bool = False) -> bool:
        for key, value in self.answers.items():
            if label.startswith(key):
                if isinstance(value, bool):
                    return value
                return str(value).strip().lower() in ("y", "yes", "是", "1", "true")
        return default


def collect(prompter: Prompter, *, defaults: Answers) -> Answers:
    print("")
    print("请按提示填写。方括号里是默认值，直接回车就用默认；Secret 不会回显。")
    print("")
    agency_name = validate_agency_name(prompter.text("机构名称", defaults.agency_name))
    corpid = validate_corpid(prompter.text("企业 ID（ww 开头）", defaults.corpid))
    bot_id = validate_bot_id(prompter.text("机器人 Bot ID", defaults.bot_id))
    bot_secret = validate_secret(
        prompter.text("机器人 Secret", "", secret=True) or defaults.bot_secret, what="机器人 Secret"
    )
    model_name = prompter.text("模型名称", defaults.model_name)
    model_api_key = validate_secret(
        prompter.text("模型 Key", "", secret=True) or defaults.model_api_key, what="模型 Key"
    )
    confirmer_ids = validate_user_ids(
        prompter.text("开票确认人 userid（多个用逗号隔开）", ",".join(defaults.confirmer_ids))
    )

    lemon_mode = defaults.lemon_mode
    if prompter.yes_no("现在接入真柠檬云开票 CLI 吗（否则先用 stub 试跑）", lemon_mode == "real"):
        lemon_mode = "real"
    lemon_launcher = ""
    lemon_runtime = ""
    lemon_api_key = ""
    if lemon_mode == "real":
        lemon_launcher = prompter.text("skill-launcher.exe 完整路径", defaults.lemon_launcher)
        lemon_runtime = prompter.text("柠檬云 runtime 目录（不确定就直接回车）", defaults.lemon_runtime)
        lemon_api_key = prompter.text("柠檬云 API Key", "", secret=True) or defaults.lemon_api_key

    port_default = defaults.console_port
    if not port_available(port_default):
        suggested = suggest_port(port_default)
        print(f"[!] 端口 {port_default} 被别的程序占用，建议改用 {suggested}。")
        port_default = suggested
    console_port = validate_port(prompter.text("看板端口", str(port_default)))

    return Answers(
        agency_name=agency_name,
        corpid=corpid,
        bot_id=bot_id,
        bot_secret=bot_secret,
        model_api_key=model_api_key,
        model_name=model_name,
        confirmer_ids=confirmer_ids,
        lemon_mode=lemon_mode,
        lemon_launcher=lemon_launcher,
        lemon_runtime=lemon_runtime,
        lemon_api_key=lemon_api_key,
        console_port=console_port,
        contact=defaults.contact,
    )


def defaults_from(template: Mapping[str, Any], data: Path, root: Path) -> Answers:
    invoice = template.get("invoice", {})
    return Answers(
        agency_name=str(template.get("agency", {}).get("name") or "").strip(),
        corpid="",
        bot_id="",
        bot_secret="",
        model_api_key="",
        model_name=str(template.get("model", {}).get("model_name") or "deepseek-chat"),
        confirmer_ids=[
            item
            for item in (invoice.get("authorized_confirmer_ids") or [])
            if str(item).strip() and str(item).strip() not in DEMO_USER_IDS
        ],
        lemon_mode="stub",
        lemon_launcher="",
        lemon_runtime="",
        lemon_api_key="",
        console_port=paths.console_port(root),
        contact=str(template.get("agency", {}).get("contact") or ""),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.deploy.wizard", description="AI 自动开票系统 · 首次配置向导")
    parser.add_argument("--root", help="安装根目录（默认 %%LOCALAPPDATA%%\\AIInvoice）")
    parser.add_argument("--data-dir", help="数据目录（默认取 install-state.json）")
    parser.add_argument("--answers", help="答案 JSON 文件（无人值守/联调用；缺项走默认）")
    parser.add_argument("--force", action="store_true", help="已有配置时直接覆盖（先自动备份 .bak-时间戳）")
    parser.add_argument("--no-input", action="store_true", help="没有 --answers 时不做交互，直接报错")
    args = parser.parse_args(argv)

    root = Path(args.root) if args.root else paths.default_install_root()
    data = paths.data_dir(root, args.data_dir)
    print("AI 自动开票系统 · 配置向导")
    print(f"安装根：{root}")
    print(f"数据目录：{data}")

    config_path = paths.config_dir(data) / CONFIG_NAME
    if config_path.is_file() and not args.force:
        prompter = MappingPrompter({}) if args.no_input else ConsolePrompter()
        if not prompter.yes_no("检测到已有配置，要重新配置吗（旧配置会先备份）", False):
            print("已取消：没有改动任何文件。")
            return 0

    try:
        template = load_template()
        defaults = defaults_from(template, data, root)
        if args.answers:
            answers_data = json.loads(Path(args.answers).read_text(encoding="utf-8"))
            answers = collect(MappingPrompter(answers_data), defaults=defaults)
        elif args.no_input:
            raise WizardError(
                "没有提供答案，也没有交互终端",
                "带 --answers 答案文件运行，或在 Windows 的 cmd 窗口里直接运行 bin\\setup-config.cmd。",
            )
        else:
            answers = collect(ConsolePrompter(), defaults=defaults)
        summary = apply(answers, root=root, data=data)
    except WizardError as exc:
        print("")
        print(f"[X] 配置没有完成：{exc.message}")
        if exc.fix:
            print(f"  怎么办：{exc.fix}")
        return exc.exit_code
    except (OSError, json.JSONDecodeError) as exc:
        print("")
        print(f"[X] 配置没有完成：{exc}")
        print("  怎么办：确认数据目录可写（别放在 OneDrive 同步目录），再运行一次向导。")
        return 2

    print("")
    print("[OK] 配置已写入并验签通过")
    print(f"  配置：{summary['config']}")
    print(f"  凭据：{summary['secrets']}（只有密文，绑定当前 Windows 用户）")
    print(f"  企业 ID：{summary['corpid']}  机器人：{summary['bot_id']}  柠檬云：{summary['lemon_mode']}")
    print(f"  确认人：{'、'.join(summary['confirmers'])}")
    print("")
    print("下一步：双击桌面「AI 自动开票系统」启动；打不开就看 data\\logs 与 install.log。")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
