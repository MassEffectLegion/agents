# -*- coding: utf-8 -*-
"""path_guard.py — PathGuard для hive_agent.

Разрешены только каталоги из workdirs. Проверка после resolve() через
os.path.commonpath (НЕ startswith). Windows-регистронезависимость учтена.
Канон: f4469eda_s2v2_tools.md §0.3.
"""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path

__all__ = ["PathGuard", "PathDenied"]

# Запрещённые сегменты/маски (регистронезависимо, по любому сегменту пути и по имени)
_DENIED_SEGMENTS = {
    ".git", ".ssh", "keys", "key", "secrets", "credentials", ".env",
}
_DENIED_GLOBS = [
    "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "*secret*", "*token*",
    "*password*", "config.json", "hive.db*",
]


class PathDenied(Exception):
    """Отказ PathGuard с человекочитаемым текстом."""


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


class PathGuard:
    def __init__(self, workdirs, *, extra_denied=None, allow_self_db=False,
                 self_db_real=None):
        self.workdirs = []
        for wd in (workdirs or []):
            if not wd:
                continue
            try:
                self.workdirs.append(Path(os.path.realpath(str(wd))))
            except OSError:
                continue
        self.extra_denied = list(extra_denied or [])
        # 0.9.14 п.Б (HR 153b2681): служебная БД hive.db — расхождение
        # sqlite_list (allowed=true) vs sqlite_schema/query (DENIED по glob hive.db*).
        # allow_self_db + self_db_real (realpath) = точное исключение из glob'ов
        # (сам файл + WAL/SHM). Маски секретов и чужие *.db — НЕ трогаем.
        self._self_db_real = None
        if allow_self_db and self_db_real:
            try:
                self._self_db_real = os.path.normcase(os.path.realpath(str(self_db_real)))
            except OSError:
                self._self_db_real = None

    # -- внутреннее ---------------------------------------------------------
    def _denied_reason(self, p: Path) -> str | None:
        # 0.9.14 п.Б: служебная БД самого агента — разрешена, если человек включил
        # allow_self_db (совпадает с мягким оракулом extra_tools._sqlite_denied_reason).
        if self._self_db_real:
            real_low = os.path.normcase(str(p))
            if (real_low == self._self_db_real
                    or real_low.startswith(self._self_db_real + "-wal")
                    or real_low.startswith(self._self_db_real + "-shm")):
                return None
        parts = [s for s in p.parts if s not in ("", os.sep)]
        for seg in parts:
            low = seg.lower()
            if low in _DENIED_SEGMENTS:
                return "запрещённый сегмент пути: %s" % seg
            for pat in _DENIED_GLOBS:
                if fnmatch.fnmatch(low, pat):
                    return "запрещённый файл/маска: %s" % seg
        for pat in self.extra_denied:
            if fnmatch.fnmatch(str(p).lower(), pat.lower()):
                return "запрещено правилом: %s" % pat
        return None

    def is_denied(self, p: Path) -> str | None:
        return self._denied_reason(Path(p))

    def _inside(self, real: str) -> bool:
        for wd in self.workdirs:
            wd_real = _norm(wd)
            try:
                if os.path.commonpath([real, wd_real]) == wd_real:
                    return True
            except ValueError:
                # разные диски (Windows) -> не внутри
                continue
        return False

    # -- публичное ----------------------------------------------------------
    def resolve(self, path: str, base_first_workdir: bool = True) -> Path:
        if not self.workdirs:
            raise PathDenied("каталоги не выбраны — добавьте их в панели агента")
        if path is None or str(path).strip() == "":
            if base_first_workdir:
                path = str(self.workdirs[0])
            else:
                raise PathDenied("пустой путь")
        raw = str(path)
        if not os.path.isabs(raw):
            if not base_first_workdir:
                raise PathDenied("нужен абсолютный путь: %s" % raw)
            raw = os.path.join(str(self.workdirs[0]), raw)
        real = _norm(raw)
        if not self._inside(real):
            raise PathDenied("DENIED: путь вне разрешённых каталогов: %s" % real)
        reason = self._denied_reason(Path(real))
        if reason:
            raise PathDenied("DENIED: %s (%s)" % (reason, real))
        return Path(real)

    def require_allowed(self, p: Path) -> Path:
        real = _norm(str(p))
        if not self._inside(real):
            raise PathDenied("DENIED: путь вне разрешённых каталогов: %s" % real)
        reason = self._denied_reason(Path(real))
        if reason:
            raise PathDenied("DENIED: %s (%s)" % (reason, real))
        return Path(real)

    def is_allowed(self, p) -> bool:
        try:
            self.require_allowed(Path(p))
            return True
        except PathDenied:
            return False
