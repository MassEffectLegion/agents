# -*- coding: utf-8 -*-
"""hive_agent.mcp.config — конфиг-секция mcp, валидация, env-изоляция, маскирование.

Задача 47aa6c4c-MCPIMPL (HTQ 92a75c99), релиз 0.9.0 (P0 = mcp_bridge).
Спека: shared/artifacts/47aa6c4c_mcp_spec/final.md §3.7, §3.8 + senior_review_alfa.md (A1-A7).

Модуль САМОДОСТАТОЧЕН: только stdlib, ничего из hive_agent не импортирует —
чтобы python -m hive_agent.mcp.selftest работал на голом пакете.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- #
# Константы протокола / клиента
# --------------------------------------------------------------------------- #
PROTOCOL_VERSION = "2025-06-18"
CLIENT_NAME = "hive"
CLIENT_VERSION = "0.9.0"
MCP_PREFIX = "mcp:"

# --------------------------------------------------------------------------- #
# Backoff (спека §3.6)
# --------------------------------------------------------------------------- #
BACKOFF_BASE_SEC = 1.0
BACKOFF_FACTOR = 2.0
BACKOFF_CAP_SEC = 30.0
RESTART_MAX_ATTEMPTS = 5
RESTART_RESET_UPTIME_SEC = 60.0

# --------------------------------------------------------------------------- #
# Лимиты (спека §3.8.5)
# --------------------------------------------------------------------------- #
MAX_FRAME_BYTES = 1048576          # 1 МиБ — кадр NDJSON
MAX_RESPONSE_BYTES = 1048576       # 1 МиБ — ответ tools/call
MAX_CONTENT_CHARS = 20000          # суммарный текст content[]
MAX_ARGS_CHARS = 4096              # суммарная длина args сервера
MAX_CMD_CHARS = 8192               # command + args
STDERR_RING_BYTES = 65536          # кольцо stderr 64 КБ
MAX_TOOLS_PER_SERVER = 64          # Q5
MAX_TOOL_NAME_LEN = 64             # лимит OpenAI function-name
MAX_DESC_CHARS = 1024              # обрезка описания инструмента (R8)
MAX_APPROVE_ARGS_CHARS = 4096      # обрезка args в approve-блоке
BAD_FRAMES_LIMIT = 3               # >=3 битых кадра подряд -> failed
PING_FAIL_LIMIT = 2                # 2 неудачных ping подряд -> restart
WATCHDOG_TICK_SEC = 1.0
LIST_CHANGED_DEBOUNCE_SEC = 2.0
LOG_MAX_BYTES = 5 * 1024 * 1024    # Q8: ротация 5 МБ x 3
LOG_BACKUPS = 3

# --------------------------------------------------------------------------- #
# Таймауты (спека §3.6): дефолт и потолок
# --------------------------------------------------------------------------- #
TIMEOUT_DEFAULTS = {
    "initialize": 30.0,
    "list": 30.0,
    "call": 60.0,
    "shutdown": 5.0,
    "ping": 5.0,
}
TIMEOUT_CAPS = {
    "initialize": 120.0,
    "list": 120.0,
    "call": 600.0,
    "shutdown": 30.0,
    "ping": 30.0,
}
CONFIRM_TIMEOUT_DEFAULT = 120.0
CONFIRM_TIMEOUT_CAP = 600.0
PING_INTERVAL_SEC = 30.0

# --------------------------------------------------------------------------- #
# env-изоляция (спека §3.8.1)
# --------------------------------------------------------------------------- #
ENV_WHITELIST = (
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS", "OS", "PATHEXT", "LANG", "LC_ALL",
)
ENV_WHITELIST_UPPER = frozenset(k.upper() for k in ENV_WHITELIST)
ENV_FORCED = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}

# --------------------------------------------------------------------------- #
# Регулярки
# --------------------------------------------------------------------------- #
SECRET_KEY_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|authorization|cookie|credential)")
SECRET_VALUE_RE = re.compile(r"(?i)^(sk-|ghp_|xoxb-|Bearer\s)")
SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
# shell-метасимволы: & | ; > < $ обратная-кавычка \n \r
SHELL_META_RE = re.compile("[&|;><$\x60\n\r]")
ENV_REF_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
TOOL_BAD_CHARS_RE = re.compile(r"[^A-Za-z0-9_.\-]")

_TOKEN_VALUE_RE = re.compile(
    r"(?i)\b(sk-[A-Za-z0-9_\-]{4,}|ghp_[A-Za-z0-9]{4,}|xoxb-[A-Za-z0-9\-]{4,}"
    r"|Bearer\s+[A-Za-z0-9._\-]{4,})")
_KV_RE = re.compile(
    r'(?i)("?(?:token|secret|password|passwd|api[_-]?key|authorization|cookie'
    r'|credential)"?\s*[:=]\s*)("?)([^"\s,}]+)')


# --------------------------------------------------------------------------- #
# Маскирование (спека §3.5, §3.8.2)
# --------------------------------------------------------------------------- #
def mask_text(text) -> str:
    """Маскирует значения-секреты в строке (логи, approve, события)."""
    if text is None:
        return ""
    s = str(text)
    try:
        s = _KV_RE.sub(lambda m: m.group(1) + m.group(2) + "***", s)
        s = _TOKEN_VALUE_RE.sub("***", s)
    except Exception:
        pass
    return s


def mask_obj(obj):
    """Рекурсивно маскирует dict/list: ключи-секреты -> ***, значения-токены -> ***."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and SECRET_KEY_RE.search(k):
                out[k] = "***"
            else:
                out[k] = mask_obj(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [mask_obj(v) for v in obj]
    if isinstance(obj, str):
        if SECRET_VALUE_RE.search(obj):
            return "***"
        return obj
    return obj


# --------------------------------------------------------------------------- #
# env-изоляция
# --------------------------------------------------------------------------- #
def resolve_env_value(value, base_env=None):
    """Ссылка $VAR -> значение из окружения клиента; литерал -> как есть."""
    base = os.environ if base_env is None else base_env
    if not isinstance(value, str):
        return ""
    m = ENV_REF_RE.match(value.strip())
    if m:
        return base.get(m.group(1), "")
    return value


def build_child_env(spec_env=None, base_env=None) -> dict:
    """Окружение дочернего процесса: белый список + принудительный UTF-8 + spec.env.

    Всё, что не в белом списке, вырезается (в т.ч. любые секретные переменные).
    """
    base = os.environ if base_env is None else base_env
    out = {}
    for k, v in base.items():
        if not isinstance(k, str):
            continue
        if k.upper() in ENV_WHITELIST_UPPER:
            out[k] = v
    out.update(ENV_FORCED)
    for k, v in (spec_env or {}).items():
        if not isinstance(k, str) or not k:
            continue
        out[k] = resolve_env_value(v, base)
    return out


# --------------------------------------------------------------------------- #
# sha256-гейт бинарника (A6)
# --------------------------------------------------------------------------- #
def sha256_file(path):
    """sha256 файла или None (нет файла / не читается)."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Модель конфига
# --------------------------------------------------------------------------- #
@dataclass
class ServerSpec:
    name: str
    command: str
    args: list = field(default_factory=list)
    cwd: str = None
    env: dict = field(default_factory=dict)
    allow: list = field(default_factory=list)
    deny: list = field(default_factory=list)
    enabled: bool = True
    timeouts: dict = field(default_factory=dict)
    sha256: str = None
    warnings: list = field(default_factory=list)

    def timeout(self, key: str) -> float:
        return float(self.timeouts.get(key, TIMEOUT_DEFAULTS.get(key, 30.0)))

    def public(self) -> dict:
        """Для UI (agent_settings -> mcp_servers[]). Секреты не отдаём."""
        return {
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "cwd": self.cwd,
            "allow": list(self.allow),
            "deny": list(self.deny),
            "enabled": bool(self.enabled),
            "sha256": self.sha256,
            "timeouts": dict(self.timeouts),
        }


@dataclass
class McpConfig:
    servers: list = field(default_factory=list)      # list[ServerSpec]
    max_frame_bytes: int = MAX_FRAME_BYTES
    max_response_bytes: int = MAX_RESPONSE_BYTES
    max_content_chars: int = MAX_CONTENT_CHARS
    ping_interval_sec: float = PING_INTERVAL_SEC
    mcp_confirm_timeout_sec: float = CONFIRM_TIMEOUT_DEFAULT
    warnings: list = field(default_factory=list)
    invalid: bool = False

    @classmethod
    def from_dict(cls, raw) -> "McpConfig":
        """Строит McpConfig из секции mcp config.json. Никогда не бросает."""
        cfg = cls()
        if raw is None:
            return cfg
        if not isinstance(raw, dict):
            cfg.invalid = True
            cfg.warnings.append("секция mcp не объект — игнорируется целиком")
            return cfg
        servers_raw = raw.get("servers", [])
        if servers_raw is None:
            servers_raw = []
        # 0.9.18 P-MCP: app_settings (key-value, dotted-пути) хранит серверы
        # ОБЪЕКТОМ {name: {...}}, config.json — МАССИВОМ. Принимаем оба вида:
        # объект -> массив, имя берётся из ключа, если не задано в теле.
        if isinstance(servers_raw, dict):
            _conv = []
            for _nm, _body in servers_raw.items():
                if isinstance(_body, dict):
                    _it = dict(_body)
                    _it.setdefault("name", _nm)
                    _conv.append(_it)
            servers_raw = _conv
        if not isinstance(servers_raw, list):
            cfg.invalid = True
            cfg.warnings.append("mcp.servers не массив — секция игнорируется целиком")
            return cfg

        cfg.max_frame_bytes = _int_or(raw.get("max_frame_bytes"), MAX_FRAME_BYTES, 1024, 64 * 1024 * 1024)
        cfg.max_response_bytes = _int_or(raw.get("max_response_bytes"), MAX_RESPONSE_BYTES, 1024, 64 * 1024 * 1024)
        cfg.max_content_chars = _int_or(raw.get("max_content_chars"), MAX_CONTENT_CHARS, 256, 1000000)
        cfg.ping_interval_sec = _float_or(raw.get("ping_interval_sec"), PING_INTERVAL_SEC, 1.0, 3600.0)
        cfg.mcp_confirm_timeout_sec = _float_or(
            raw.get("mcp_confirm_timeout_sec"), CONFIRM_TIMEOUT_DEFAULT, 1.0, CONFIRM_TIMEOUT_CAP)

        seen = set()
        for i, item in enumerate(servers_raw):
            spec, err = validate_server_spec(item, i)
            if err:
                # невалидный сервер не роняет клиент: failed с причиной (см. bridge)
                cfg.warnings.append("mcp.servers[%d]: %s" % (i, err))
                if spec is not None:
                    spec.warnings.append(err)
                    cfg.servers.append(spec)
                continue
            if spec.name in seen:
                spec.warnings.append("дублирующееся имя сервера: %s" % spec.name)
                cfg.warnings.append("mcp.servers[%d]: дублирующееся имя сервера %s" % (i, spec.name))
                cfg.servers.append(spec)
                continue
            seen.add(spec.name)
            cfg.servers.append(spec)
        return cfg

    def server(self, name):
        for s in self.servers:
            if s.name == name:
                return s
        return None


def _int_or(v, default, lo, hi):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _float_or(v, default, lo, hi):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _parse_timeouts(raw, warnings):
    """timeout_sec: число -> call; объект -> по ключам; кламп к [1, потолок]."""
    out = dict(TIMEOUT_DEFAULTS)
    if raw is None:
        return out
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        out["call"] = _clamp_timeout("call", raw)
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k not in TIMEOUT_DEFAULTS:
                warnings.append("timeout_sec: неизвестный ключ %r — игнорируется" % k)
                continue
            out[k] = _clamp_timeout(k, v)
        return out
    warnings.append("timeout_sec: не число и не объект — дефолты")
    return out


def _clamp_timeout(key, v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return TIMEOUT_DEFAULTS[key]
    if v <= 0:
        return TIMEOUT_DEFAULTS[key]
    return max(1.0, min(TIMEOUT_CAPS[key], v))


KNOWN_SPEC_KEYS = frozenset({
    "name", "command", "args", "cwd", "env", "allow", "deny",
    "enabled", "timeout_sec", "sha256",
})


def validate_server_spec(raw, index=0):
    """(ServerSpec|None, error|None). Невалидный сервер -> failed, клиент жив."""
    warnings = []
    if not isinstance(raw, dict):
        return None, "элемент не объект"

    for k in raw.keys():
        if k not in KNOWN_SPEC_KEYS:
            warnings.append("неизвестный ключ %r — игнорируется" % k)

    name = raw.get("name")
    if not isinstance(name, str) or not SERVER_NAME_RE.match(name or ""):
        return None, "невалидное имя сервера (нужно ^[a-z0-9][a-z0-9_-]{0,31}$)"

    command = raw.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, "command пустой"
    if SHELL_META_RE.search(command):
        return None, "command содержит shell-метасимволы (запрещено, shell=False)"

    args = raw.get("args", [])
    if args is None:
        args = []
    if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
        return None, "args должен быть массивом строк"
    args_total = sum(len(a) for a in args)
    if args_total > MAX_ARGS_CHARS:
        return None, "args: суммарная длина %d > %d" % (args_total, MAX_ARGS_CHARS)
    cmd_total = len(command) + sum(len(a) + 1 for a in args)
    if cmd_total > MAX_CMD_CHARS:
        return None, "command+args: длина %d > %d" % (cmd_total, MAX_CMD_CHARS)

    cwd = raw.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or not os.path.isdir(cwd):
            return None, "cwd не существует: %r" % (cwd,)

    env = raw.get("env", {})
    if env is None:
        env = {}
    if not isinstance(env, dict):
        return None, "env должен быть объектом"
    for k, v in env.items():
        if not isinstance(k, str) or not k:
            return None, "env: пустой ключ"
        if not isinstance(v, str):
            return None, "env[%s]: значение должно быть строкой" % k
        if SECRET_KEY_RE.search(k) and not ENV_REF_RE.match(v.strip()):
            return None, ("секрет в конфиге недопустим, используйте $VAR "
                          "(env[%s])" % k)

    allow = raw.get("allow", [])
    deny = raw.get("deny", [])
    for label, lst in (("allow", allow), ("deny", deny)):
        if lst is None:
            continue
        if not isinstance(lst, list) or any(not isinstance(x, str) for x in lst):
            return None, "%s должен быть массивом строк" % label
    allow = list(allow or [])
    deny = list(deny or [])

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        enabled = bool(enabled)

    sha = raw.get("sha256")
    if sha is not None:
        if not isinstance(sha, str) or not SHA256_RE.match(sha):
            return None, "sha256 должен быть hex-строкой из 64 символов"

    timeouts = _parse_timeouts(raw.get("timeout_sec"), warnings)

    spec = ServerSpec(
        name=name, command=command, args=list(args), cwd=cwd, env=dict(env),
        allow=allow, deny=deny, enabled=enabled, timeouts=timeouts,
        sha256=sha, warnings=warnings,
    )
    return spec, None


def tool_allowed(spec: ServerSpec, tool_name: str) -> bool:
    """allow/deny: пустой allow = ничего; deny приоритетнее (спека §3.8.4)."""
    if not tool_name:
        return False
    if tool_name in (spec.deny or []):
        return False
    if not (spec.allow or []):
        return False
    return tool_name in spec.allow
