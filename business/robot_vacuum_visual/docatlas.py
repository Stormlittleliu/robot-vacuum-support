# -*- coding: utf-8 -*-
"""Opt-in DocAtlas T4 document-understanding bridge.

This is the smallest useful pilot for the ``robot_vacuum_visual`` pack:

* it is enabled only when all three deployment environment variables are set
  to **absolute local file paths** (``RVS_DOCATLAS_T4_PDF``,
  ``RVS_DOCATLAS_BRIDGE_SCRIPT`` and ``RVS_DOCATLAS_PYTHON``); a partial
  configuration fails closed instead of silently falling back to the old
  stored procedure;
* the local PDF is pinned by SHA-256 to the known public official T4 manual;
* the bridge is invoked directly with an argv list, never through a shell and
  never with a user-supplied path;
* only a small OS/proxy/provider environment allowlist is inherited by the
  child process, and no stdout/stderr/credential is logged or echoed;
* only ``document-understanding.v1`` output is accepted. The answer digest must
  match both the configured local PDF and the pinned official hash for *both*
  exit-0 statuses (``answered`` and ``insufficient_evidence``).

The bridge is a local trusted file.  Its output is still treated as
untrusted input: unknown fields are dropped, statuses are validated, citation
pages/quotes are bounded, and configured local paths are redacted from the
answer before it can reach the assistant message.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

SCHEMA_VERSION = "document-understanding.v1"

#: Known public official Roborock T4 manual.
T4_PDF_SHA256 = "5e0b803d78a0a080a813131be0605a4423dca8a2d8ea2e3b7bfe398babb8376f"
OFFICIAL_T4_URL = (
    "https://files.roborock.com/uploadImages/images/upload/File/"
    "%E7%9F%B3%E5%A4%B4%E6%89%AB%E5%9C%B0%E6%9C%BA%E5%99%A8%E4%BA%BAT4.pdf"
)

PDF_ENV = "RVS_DOCATLAS_T4_PDF"
BRIDGE_ENV = "RVS_DOCATLAS_BRIDGE_SCRIPT"
PYTHON_ENV = "RVS_DOCATLAS_PYTHON"
CONFIG_ENVS = (PDF_ENV, BRIDGE_ENV, PYTHON_ENV)
PROVIDER_ENV = "DOCATLAS_BRIDGE_PROVIDER"

#: Exact bridge-control variables that may be inherited by the child.  There is
#: deliberately no ``DOCATLAS_*`` prefix forwarding.
BRIDGE_CONTROL_ENVS = frozenset(
    {
        "DOCATLAS_BRIDGE_CACHE",
        "DOCATLAS_BRIDGE_TREE_TIMEOUT_SECONDS",
        "DOCATLAS_BRIDGE_CHAT_TIMEOUT_SECONDS",
        "DOCATLAS_BRIDGE_READ_TIMEOUT_SECONDS",
        PROVIDER_ENV,
    }
)
_DEEPSEEK_PROVIDER_TOKENS = frozenset({"deepseek", "deep_seek"})

BRIDGE_TIMEOUT_SECONDS = 90
MAX_BRIDGE_OUTPUT_BYTES = 1_000_000
MAX_ANSWER_CHARS = 4000
MAX_CITATIONS = 25
MIN_CITATION_PAGE = 1
MAX_CITATION_PAGE = 25
MAX_CITATION_QUOTE_CHARS = 300

_HEX64_RE = re.compile(r"[0-9a-f]{64}")

#: Process/exception-shaped text that must never become an assistant answer or
#: an "exact" citation quote.
_OPERATIONAL_RE = (
    re.compile(r"traceback\s*\(most recent call last\)", re.IGNORECASE),
    re.compile(r"\b(?:stdout|stderr)\b", re.IGNORECASE),
    re.compile(r"\b(?:exit|return)\s*code\s*[:=]?\s*-?\d+", re.IGNORECASE),
    re.compile(r"\breturncode\b", re.IGNORECASE),
    re.compile(r"\bsubprocess\b", re.IGNORECASE),
    re.compile(r"\bcommand\s+line\b", re.IGNORECASE),
    re.compile(r"\bargv\b", re.IGNORECASE),
    re.compile(
        r"\b(?:FileNotFoundError|PermissionError|OSError|RuntimeError|"
        r"ValueError|TypeError|KeyError|AttributeError|ImportError|"
        r"ModuleNotFoundError|CalledProcessError|TimeoutExpired)\b"
    ),
    re.compile(r"\bcommand not found\b", re.IGNORECASE),
    re.compile(r"\bNo such file or directory\b", re.IGNORECASE),
    re.compile(r"\bPermission denied\b", re.IGNORECASE),
    re.compile(r"\bAccess is denied\b", re.IGNORECASE),
    re.compile(r"\bProcess\s+(?:exited|finished|failed|killed)\b", re.IGNORECASE),
)

#: Credential-shaped tokens.  This includes the generic ``sk-`` form even when
#: the exact provider is unknown.
_CREDENTIAL_RE = (
    re.compile(r"(?i)\bsk[_-][A-Za-z0-9_-]{2,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}=*"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(?i)\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|"
        r"client[_-]?secret|secret|password|passwd)\s*[:=]\s*\S+"
    ),
    re.compile(r"(?i)\bAuthorization\s*:\s*Basic\s+[A-Za-z0-9+/=]{8,}"),
    re.compile(r"(?i)\bBasic\s+(?=[A-Za-z0-9+/=]*[0-9=])[A-Za-z0-9+/=]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."),
)

_HTTP_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_LOCAL_PATH_RE = (
    re.compile(r"\bfile://[^\s<>\"']+", re.IGNORECASE),
    re.compile(r"\b[A-Za-z]:[\\/][^\s<>\"'，。；;]+"),
    re.compile(r"\\\\[A-Za-z0-9._-]+\\[^\s<>\"'，。；;]+"),
    re.compile(r"(?<![:\w])//[A-Za-z0-9._-]+/[^\s<>\"'，。；;]+"),
    re.compile(r"(?<![\w:])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+"),
    # Unicode and root-level POSIX absolute paths: /home/客服/内部诊断.log,
    # /private.log.  HTTP(S) URLs are removed before this pattern is applied.
    re.compile(r"(?<![\w:])/[^\s<>\"'，。；;]+"),
)
_SENSITIVE_ENV_NAME_RE = re.compile(
    r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.IGNORECASE
)

#: Minimal OS/runtime variables a Python child needs on Windows/POSIX.
_OS_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
        "LANG",
        "LC_ALL",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONDONTWRITEBYTECODE",
    }
)
_PROXY_ENV = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
)
_PROVIDER_PREFIXES = (
    "DASHSCOPE_",
    "OPENAI_",
    "ANTHROPIC_",
    "AZURE_",
    "GOOGLE_",
    "GEMINI_",
    "MOONSHOT_",
    "DEEPSEEK_",
    "ZHIPU_",
    "QWEN_",
    "SILICONFLOW_",
    "OPENROUTER_",
    "HF_",
    "HUGGINGFACE_",
    "MODELSCOPE_",
    "VOLCENGINE_",
    "ARK_",
    "BAILIAN_",
)

_ANSWER_STATUSES = frozenset({"answered", "insufficient_evidence"})

GENERIC_FAILURE_CODE = "docatlas_internal_error"

#: Bridge exit-2 metadata values this product is willing to turn into a safe
#: observable code.  Everything else is collapsed to ``docatlas_exit_nonzero``.
KNOWN_BRIDGE_ERROR_CODES = frozenset(
    {
        "provider_not_configured",
        "azure_auth_unavailable",
        "upstream_timeout",
        "upstream_chat_failed",
        "upstream_chat_empty",
        "upstream_launch_failed",
        "upstream_protocol_error",
        "tree_build_failed",
        "tree_state_lost",
        "internal_error",
        # DeepSeek adapter codes used by the newer bridge contract.
        "deepseek_auth_unavailable",
        "deepseek_auth_failed",
        "deepseek_provider_not_configured",
        "deepseek_not_configured",
        "deepseek_api_key_missing",
        "deepseek_timeout",
        "deepseek_upstream_timeout",
        "deepseek_chat_failed",
        "deepseek_upstream_chat_failed",
        "deepseek_chat_empty",
        "deepseek_upstream_chat_empty",
        "deepseek_launch_failed",
        "deepseek_upstream_launch_failed",
        "deepseek_protocol_error",
        "deepseek_upstream_protocol_error",
        "deepseek_tree_build_failed",
        "deepseek_tree_state_lost",
        "deepseek_internal_error",
        "deepseek_model_unavailable",
        "deepseek_model_not_found",
        "deepseek_rate_limited",
        "deepseek_http_error",
        "deepseek_request_failed",
        "deepseek_response_invalid",
    }
)

_LOCAL_FAILURE_CODES = frozenset(
    {
        "docatlas_config_incomplete",
        "docatlas_config_not_absolute",
        "docatlas_config_not_a_file",
        "docatlas_pdf_unreadable",
        "docatlas_unsafe_output",
        "docatlas_timeout",
        "docatlas_spawn_failed",
        "docatlas_exit_nonzero",
        "docatlas_invalid_output",
        "docatlas_output_too_large",
        "docatlas_invalid_json",
        "docatlas_invalid_contract",
        "docatlas_invalid_source",
        "docatlas_invalid_citation",
        "docatlas_invalid_answer",
        "docatlas_invalid_question",
        "docatlas_not_configured",
        "docatlas_pdf_hash_mismatch",
        "docatlas_invalid_schema",
        "docatlas_invalid_status",
        "docatlas_source_mismatch",
        GENERIC_FAILURE_CODE,
    }
)
SAFE_FAILURE_CODES = frozenset(
    set(_LOCAL_FAILURE_CODES)
    | {
        f"docatlas_bridge_{code}"
        for code in KNOWN_BRIDGE_ERROR_CODES
    }
)


def safe_failure_code(code: Any) -> str:
    """Return only a fixed allowlisted code, never arbitrary exception text."""
    value = str(code or "").strip()
    if value in SAFE_FAILURE_CODES:
        return value
    return GENERIC_FAILURE_CODE


class DocAtlasError(RuntimeError):
    """A safe, path-free failure code for the business layer to translate."""

    def __init__(self, code: str) -> None:
        super().__init__(str(code))
        self.code = str(code)


@dataclass(frozen=True)
class DocAtlasConfig:
    """The three deployment-owned, absolute local paths."""

    pdf_path: str
    bridge_script: str
    python: str


@dataclass(frozen=True)
class DocAtlasResult:
    """Validated exit-0 bridge result."""

    status: str
    source_sha256: str
    answer: str = ""
    citations: tuple[dict[str, Any], ...] = ()


def _env_text(value: Any) -> str:
    return str(value or "").strip()


def load_config(environ: Mapping[str, Any] | None = None) -> DocAtlasConfig | None:
    """Load the all-or-none local bridge configuration.

    ``None`` means the pilot is disabled.  A partial or unsafe configuration
    raises :class:`DocAtlasError` so a configured T4 route fails closed rather
    than silently using the old local answer.
    """
    env = os.environ if environ is None else environ
    raw = {name: _env_text(env.get(name)) for name in CONFIG_ENVS}
    present = [value for value in raw.values() if value]
    if not present:
        return None
    if len(present) != len(CONFIG_ENVS):
        raise DocAtlasError("docatlas_config_incomplete")

    resolved: dict[str, str] = {}
    for name, value in raw.items():
        path = Path(value)
        if not path.is_absolute():
            raise DocAtlasError("docatlas_config_not_absolute")
        if not path.is_file():
            raise DocAtlasError("docatlas_config_not_a_file")
        resolved[name] = value
    return DocAtlasConfig(
        pdf_path=resolved[PDF_ENV],
        bridge_script=resolved[BRIDGE_ENV],
        python=resolved[PYTHON_ENV],
    )


def _sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        raise DocAtlasError("docatlas_pdf_unreadable") from None
    return digest.hexdigest()


def _canonical_provider(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _bridge_env(
    environ: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Inherit only the OS/proxy/provider allowlist; never the whole env.

    An explicit ``DOCATLAS_BRIDGE_PROVIDER=deepseek`` is a strict adapter mode:
    only the exact ``DEEPSEEK_API_KEY`` plus OS/proxy/bridge-control variables
    are forwarded.  Every other provider credential/model variable is stripped
    so the bridge cannot auto-fallback to DashScope/Azure/OpenAI.
    """
    source = os.environ if environ is None else environ
    provider = _canonical_provider(source.get(PROVIDER_ENV))
    deepseek_mode = provider in _DEEPSEEK_PROVIDER_TOKENS

    env: dict[str, str] = {}
    for name, value in source.items():
        upper = name.upper()
        if (
            upper in _OS_ENV
            or upper in _PROXY_ENV
            or upper in BRIDGE_CONTROL_ENVS
        ):
            env[name] = value
        elif not deepseek_mode and upper.startswith(_PROVIDER_PREFIXES):
            env[name] = value

    if deepseek_mode:
        env[PROVIDER_ENV] = "deepseek"
        deepseek_key = source.get("DEEPSEEK_API_KEY")
        if isinstance(deepseek_key, str) and deepseek_key.strip():
            env["DEEPSEEK_API_KEY"] = deepseek_key

    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _sensitive_env_values(env: Mapping[str, Any]) -> tuple[str, ...]:
    """Return credential-shaped child env values without ever logging them."""
    values: list[str] = []
    for name, value in env.items():
        if (
            isinstance(value, str)
            and len(value) >= 8
            and _SENSITIVE_ENV_NAME_RE.search(str(name))
        ):
            values.append(value)
    return tuple(values)


def _assert_safe_text(
    text: str,
    *,
    config: DocAtlasConfig,
    child_env: Mapping[str, Any],
) -> None:
    """Fail closed on operational, credential, or local-path-shaped output.

    The check is intentionally on the exact accepted text: a sensitive citation
    quote is never redacted into something that looks safe.
    """
    for pattern in _OPERATIONAL_RE:
        if pattern.search(text):
            raise DocAtlasError("docatlas_unsafe_output")
    for pattern in _CREDENTIAL_RE:
        if pattern.search(text):
            raise DocAtlasError("docatlas_unsafe_output")
    for value in _sensitive_env_values(child_env):
        if value in text:
            raise DocAtlasError("docatlas_unsafe_output")

    configured_paths = (
        config.pdf_path,
        config.bridge_script,
        config.python,
    )
    for path in configured_paths:
        if path and path in text:
            raise DocAtlasError("docatlas_unsafe_output")

    # Reject credentials embedded as URL userinfo before normal HTTP links are
    # stripped from the local-path check.
    for match in _HTTP_URL_RE.finditer(text):
        candidate = match.group(0).rstrip(".,;:!?)]}>，。；：！？）】\"'")
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            raise DocAtlasError("docatlas_unsafe_output") from None
        if parsed.username is not None or parsed.password is not None:
            raise DocAtlasError("docatlas_unsafe_output")

    # HTTP links are normal manual output; only the remaining text is checked
    # for local paths (including file:// URLs and UNC paths).
    path_text = _HTTP_URL_RE.sub(" ", text)
    for pattern in _LOCAL_PATH_RE:
        if pattern.search(path_text):
            raise DocAtlasError("docatlas_unsafe_output")


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    """Return Windows hidden-window options without affecting POSIX."""
    if os.name != "nt":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)
    }
    startupinfo_factory = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_factory is not None:
        startupinfo = startupinfo_factory()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = startupinfo
    return kwargs


def _exit2_error_code(text: str) -> str:
    """Extract only an allowlisted exit-2 bridge error code.

    Malformed JSON, a wrong schema version, missing metadata, or an unknown
    error code all collapse to ``docatlas_exit_nonzero``.
    """
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return "docatlas_exit_nonzero"
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != SCHEMA_VERSION
    ):
        return "docatlas_exit_nonzero"
    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping):
        return "docatlas_exit_nonzero"
    code = metadata.get("error_code")
    if not isinstance(code, str) or code not in KNOWN_BRIDGE_ERROR_CODES:
        return "docatlas_exit_nonzero"
    return f"docatlas_bridge_{code}"


def _invoke_bridge(
    config: DocAtlasConfig,
    question: str,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Call the trusted local bridge with a direct argv list, never a shell."""
    argv = [
        config.python,
        config.bridge_script,
        "--pdf",
        config.pdf_path,
        "--question",
        question,
    ]
    try:
        with tempfile.TemporaryFile(mode="w+b") as stdout:
            try:
                completed = subprocess.run(
                    argv,
                    stdin=subprocess.DEVNULL,
                    # A Windows grandchild can inherit a PIPE handle and keep
                    # ``subprocess.run`` from returning; a real temporary file
                    # has no reader-thread/pipe wait of its own.
                    stdout=stdout,
                    # The bridge's diagnostics are never logged or echoed.
                    # Discarding stderr means a provider/key cannot reach a
                    # server log by accident.
                    stderr=subprocess.DEVNULL,
                    timeout=BRIDGE_TIMEOUT_SECONDS,
                    check=False,
                    shell=False,
                    env=dict(env) if env is not None else _bridge_env(),
                    **_hidden_subprocess_kwargs(),
                )
            except subprocess.TimeoutExpired:
                # Do not chain the raw exception: TimeoutExpired can carry
                # output.
                raise DocAtlasError("docatlas_timeout") from None
            except OSError:
                raise DocAtlasError("docatlas_spawn_failed") from None

            returncode = getattr(completed, "returncode", None)
            if returncode not in (0, 2):
                raise DocAtlasError("docatlas_exit_nonzero")

            try:
                stdout.seek(0)
                raw = stdout.read(MAX_BRIDGE_OUTPUT_BYTES + 1)
            except (OSError, ValueError):
                raise DocAtlasError("docatlas_spawn_failed") from None
    except OSError:
        # TemporaryFile creation/close failure is a safe spawn failure.
        raise DocAtlasError("docatlas_spawn_failed") from None

    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise DocAtlasError(
            "docatlas_exit_nonzero"
            if returncode == 2
            else "docatlas_invalid_output"
        )
    data = bytes(raw)
    if len(data) > MAX_BRIDGE_OUTPUT_BYTES:
        raise DocAtlasError(
            "docatlas_exit_nonzero"
            if returncode == 2
            else "docatlas_output_too_large"
        )
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DocAtlasError(
            "docatlas_exit_nonzero"
            if returncode == 2
            else "docatlas_invalid_output"
        ) from None
    if len(text.encode("utf-8", errors="replace")) > MAX_BRIDGE_OUTPUT_BYTES:
        raise DocAtlasError(
            "docatlas_exit_nonzero"
            if returncode == 2
            else "docatlas_output_too_large"
        )
    if returncode == 2:
        raise DocAtlasError(_exit2_error_code(text))
    return text


def _parse_payload(text: str) -> dict[str, Any]:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        raise DocAtlasError("docatlas_invalid_json") from None
    if not isinstance(payload, dict):
        raise DocAtlasError("docatlas_invalid_contract")
    return payload


def _normalise_digest(value: Any) -> str:
    if not isinstance(value, str):
        raise DocAtlasError("docatlas_invalid_source")
    digest = value.strip().lower()
    if not _HEX64_RE.fullmatch(digest):
        raise DocAtlasError("docatlas_invalid_source")
    return digest


def _citation_page(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DocAtlasError("docatlas_invalid_citation")
    if not MIN_CITATION_PAGE <= value <= MAX_CITATION_PAGE:
        raise DocAtlasError("docatlas_invalid_citation")
    return value


def _citation_quote(value: Any) -> str:
    if not isinstance(value, str):
        raise DocAtlasError("docatlas_invalid_citation")
    quote = " ".join(value.split())
    if not quote or len(quote) > MAX_CITATION_QUOTE_CHARS:
        raise DocAtlasError("docatlas_invalid_citation")
    return quote


def _citations(raw: Any, *, required: bool) -> tuple[dict[str, Any], ...]:
    if raw is None:
        if required:
            raise DocAtlasError("docatlas_invalid_citation")
        return ()
    if not isinstance(raw, (list, tuple)):
        raise DocAtlasError("docatlas_invalid_citation")
    if required and not raw:
        raise DocAtlasError("docatlas_invalid_citation")
    if len(raw) > MAX_CITATIONS:
        raise DocAtlasError("docatlas_invalid_citation")
    parsed: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise DocAtlasError("docatlas_invalid_citation")
        parsed.append(
            {
                "page": _citation_page(item.get("page")),
                "quote": _citation_quote(item.get("quote")),
            }
        )
    return tuple(parsed)


def _clean_answer(value: Any) -> str:
    if not isinstance(value, str):
        raise DocAtlasError("docatlas_invalid_answer")
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        character
        for character in text
        if character in "\n\t" or ord(character) >= 32
    ).strip()
    if not text or len(text) > MAX_ANSWER_CHARS:
        raise DocAtlasError("docatlas_invalid_answer")
    return text


def _redact_configured_paths(text: str, config: DocAtlasConfig) -> str:
    """Never let a configured local path appear in the user-facing answer."""
    replacements = (
        (config.pdf_path, "[本地文档]"),
        (config.bridge_script, "[本地脚本]"),
        (config.python, "[本地解释器]"),
    )
    for path, replacement in replacements:
        variants = {
            path,
            path.replace("\\", "/"),
            path.replace("/", "\\"),
            str(Path(path)),
        }
        for variant in variants:
            if variant:
                text = re.sub(
                    re.escape(variant), replacement, text, flags=re.IGNORECASE
                )
    return text


def query_t4(
    question: str,
    *,
    config: DocAtlasConfig | None = None,
) -> DocAtlasResult:
    """Run one T4 question through the configured local DocAtlas bridge.

    Raises :class:`DocAtlasError` for configuration, hash, process, or contract
    failures.  ``insufficient_evidence`` is a successful exit-0 status and is
    returned as a result so the caller can answer explicitly without citations.
    """
    if not isinstance(question, str) or not question.strip():
        raise DocAtlasError("docatlas_invalid_question")

    active = config if config is not None else load_config()
    if active is None:
        raise DocAtlasError("docatlas_not_configured")

    local_digest = _sha256_file(active.pdf_path)
    if not hmac.compare_digest(local_digest, T4_PDF_SHA256):
        raise DocAtlasError("docatlas_pdf_hash_mismatch")

    # Use exactly the same narrow child environment for credential scanning
    # that the bridge process receives.
    child_env = _bridge_env()
    payload = _parse_payload(_invoke_bridge(active, question, env=child_env))
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise DocAtlasError("docatlas_invalid_schema")

    status = payload.get("status")
    if not isinstance(status, str) or status not in _ANSWER_STATUSES:
        raise DocAtlasError("docatlas_invalid_status")

    source = payload.get("source")
    if not isinstance(source, Mapping):
        raise DocAtlasError("docatlas_invalid_source")
    remote_digest = _normalise_digest(source.get("sha256"))
    if not hmac.compare_digest(remote_digest, local_digest):
        raise DocAtlasError("docatlas_source_mismatch")

    if status == "insufficient_evidence":
        # No citations are used or forwarded for this exit-0 branch.
        return DocAtlasResult(
            status=status,
            source_sha256=local_digest,
        )

    citations = _citations(payload.get("citations"), required=True)

    # The configured local paths may still be redacted from the answer (an
    # existing test relies on that convenience), but a citation quote is exact:
    # sensitive output there fails closed and is never rewritten to look safe.
    answer = _redact_configured_paths(_clean_answer(payload.get("answer")), active)
    _assert_safe_text(answer, config=active, child_env=child_env)
    for citation in citations:
        _assert_safe_text(
            citation["quote"],
            config=active,
            child_env=child_env,
        )

    return DocAtlasResult(
        status=status,
        source_sha256=local_digest,
        answer=answer,
        citations=citations,
    )


__all__ = [
    "BRIDGE_CONTROL_ENVS",
    "BRIDGE_ENV",
    "BRIDGE_TIMEOUT_SECONDS",
    "CONFIG_ENVS",
    "DocAtlasConfig",
    "DocAtlasError",
    "DocAtlasResult",
    "GENERIC_FAILURE_CODE",
    "KNOWN_BRIDGE_ERROR_CODES",
    "MAX_CITATION_PAGE",
    "MAX_CITATION_QUOTE_CHARS",
    "MAX_CITATIONS",
    "MIN_CITATION_PAGE",
    "OFFICIAL_T4_URL",
    "PDF_ENV",
    "PROVIDER_ENV",
    "PYTHON_ENV",
    "SAFE_FAILURE_CODES",
    "SCHEMA_VERSION",
    "T4_PDF_SHA256",
    "load_config",
    "query_t4",
    "safe_failure_code",
]
