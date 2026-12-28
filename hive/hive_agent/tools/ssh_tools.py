# -*- coding: utf-8 -*-
"""hive_agent/tools/ssh_tools.py — SSH/SFTP-инструменты (paramiko).

execute_ssh_command / execute_ssh_command_home / ssh_execute_on_all_servers /
download_file_from_server / upload_file_to_server.

Креды ТОЛЬКО из config.json (секции ssh / ssh_home); в аргументах/логах — нет.
Без секции конфига -> человекочитаемая ошибка «конфиг не задан».
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor

from .helpers import ok, err, clamp, save_full_output

MAX_OUT = 200000  # потолок 200 КБ/хост


def _server_cfg(ctx, host: str | None):
    """Вернуть (server_dict, error). server_dict: host/port/user/key_path/password."""
    ssh = ctx["cfg"].ssh
    if not ssh:
        return None, err("конфиг не задан: ssh — заполните секцию ssh в config.json")
    servers = ssh.get("servers") or {}
    if isinstance(servers, list):
        servers = {s.get("host") or s.get("name"): s for s in servers}
    name = host or ssh.get("default_home_host")
    if not name:
        return None, err("конфиг не задан: ssh — укажите host или default_home_host")
    srv = servers.get(name)
    if not srv:
        return None, err(f"сервер '{name}' не найден в config.ssh.servers")
    return srv, None


def _client(srv, timeout=15):
    import paramiko
    cli = paramiko.SSHClient()
    cli.load_system_host_keys()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = {"hostname": srv["host"], "port": int(srv.get("port", 22)),
              "username": srv.get("user"), "timeout": timeout}
    if srv.get("key_path"):
        kwargs["key_filename"] = srv["key_path"]
    elif srv.get("password"):
        kwargs["password"] = srv["password"]
    else:
        raise RuntimeError("конфиг сервера: нет key_path и password")
    cli.connect(**kwargs)
    return cli


def _run_one(ctx, srv, command, timeout_sec, output_handling, save_path=None):
    t0 = time.monotonic()
    cli = _client(srv)
    try:
        stdin, stdout, stderr = cli.exec_command(command, timeout=timeout_sec)
        out = stdout.read().decode("utf-8", "replace")
        errtxt = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
    finally:
        cli.close()
    latency_ms = int((time.monotonic() - t0) * 1000)
    full = f"--- stdout ---\n{out}\n--- stderr ---\n{errtxt}"
    res = {"host": srv["host"], "ok": rc == 0, "exit_code": rc,
           "latency_ms": latency_ms}
    if output_handling == "full":
        res["stdout"] = out[:MAX_OUT]
        res["stderr"] = errtxt[:MAX_OUT]
    elif output_handling == "save_to_file" and save_path:
        with open(save_path, "w", encoding="utf-8", errors="replace") as f:
            f.write(full)
        res["saved_to"] = save_path
        res["stdout"] = out[:2000]
    else:  # auto / smart
        if len(full) > MAX_OUT:
            logs_dir = os.path.join(ctx["cfg"].workdirs[0] if ctx["cfg"].workdirs else ".", "logs")
            res["full_output_path"] = save_full_output(logs_dir, "ssh", full)
            res["stdout"] = out[:MAX_OUT // 2]
            res["stderr"] = errtxt[:2000]
            res["truncated"] = True
        else:
            res["stdout"] = out
            res["stderr"] = errtxt
    return res


def execute_ssh_command(ctx, args: dict) -> str:
    try:
        command = args.get("command") or ""
        if not command:
            return err("не задана command")
        srv, e = _server_cfg(ctx, args.get("host"))
        if e:
            return e
        timeout_sec = clamp(args.get("timeout_sec", 60), 5, 300, 60)
        handling = args.get("output_handling", "auto")
        save_path = None
        if handling == "save_to_file":
            from ..path_guard import PathGuard
            g = PathGuard(ctx["cfg"].workdirs)
            save_path = str(g.resolve(args.get("save_path") or "ssh_output.txt"))
        res = _run_one(ctx, srv, command, timeout_sec, handling, save_path)
        return ok(**res)
    except Exception as ex:
        return err(f"execute_ssh_command: {type(ex).__name__}: {ex}")


def execute_ssh_command_home(ctx, args: dict) -> str:
    try:
        command = args.get("command") or ""
        if not command:
            return err("не задана command")
        home = ctx["cfg"].ssh_home
        if not home:
            return err("конфиг не задан: ssh_home — заполните секцию ssh_home "
                       "(ip/port/user/креды) в config.json")
        srv = {"host": home.get("ip") or home.get("host"),
               "port": home.get("port", 22), "user": home.get("user"),
               "key_path": home.get("key_path"), "password": home.get("password")}
        if not srv["host"]:
            return err("конфиг ssh_home: не задан ip/host")
        timeout_sec = clamp(args.get("timeout_sec", 60), 5, 300, 60)
        handling = args.get("output_handling", "auto")
        save_path = None
        if handling == "save_to_file":
            from ..path_guard import PathGuard
            g = PathGuard(ctx["cfg"].workdirs)
            d = args.get("save_dir") or "logs"
            save_path = str(g.resolve(os.path.join(d, "ssh_home_output.txt")))
        res = _run_one(ctx, srv, command, timeout_sec, handling, save_path)
        return ok(**res)
    except Exception as ex:
        return err(f"execute_ssh_command_home: {type(ex).__name__}: {ex}")


def ssh_execute_on_all_servers(ctx, args: dict) -> str:
    try:
        command = args.get("command") or ""
        if not command:
            return err("не задана command")
        ssh = ctx["cfg"].ssh
        servers = args.get("servers") or (ssh or {}).get("servers")
        if not servers:
            return err("конфиг не задан: ssh — заполните config.ssh.servers")
        if isinstance(servers, dict):
            servers = list(servers.values())
        timeout_sec = clamp(args.get("timeout_per_server", 60), 5, 300, 60)
        mode = args.get("output_mode", "smart")
        handling = {"smart": "auto", "full": "full", "save_to_file": "save_to_file",
                    "errors_only": "auto", "stats_only": "stats"}.get(mode, "auto")
        results = []
        with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
            futs = []
            for srv in servers:
                save_path = None
                if handling == "save_to_file":
                    from ..path_guard import PathGuard
                    g = PathGuard(ctx["cfg"].workdirs)
                    save_path = str(g.resolve(
                        os.path.join("logs", f"ssh_{srv.get('host','host')}.log")))
                futs.append(pool.submit(_run_one, ctx, srv, command,
                                        timeout_sec, handling, save_path))
            for f in futs:
                try:
                    results.append(f.result())
                except Exception as ex:
                    results.append({"ok": False, "error": f"{type(ex).__name__}: {ex}"})
        if mode == "stats_only":
            results = [{"host": r.get("host"), "ok": r.get("ok"),
                        "exit_code": r.get("exit_code"),
                        "latency_ms": r.get("latency_ms")} for r in results]
        elif mode == "errors_only":
            results = [r for r in results if not r.get("ok") or r.get("stderr")]
        return ok(count=len(results), results=results)
    except Exception as ex:
        return err(f"ssh_execute_on_all_servers: {type(ex).__name__}: {ex}")


def download_file_from_server(ctx, args: dict) -> str:
    try:
        remote = args.get("remote_path") or ""
        local = args.get("local_path") or ""
        if not remote or not local:
            return err("не заданы remote_path/local_path")
        from ..path_guard import PathGuard
        g = PathGuard(ctx["cfg"].workdirs)
        lp = g.resolve(local)
        overwrite = bool(args.get("overwrite", False))
        if lp.exists() and not overwrite:
            return err(f"файл уже существует (overwrite=false): {lp}")
        srv, e = _server_cfg(ctx, args.get("host"))
        if e:
            return e
        max_bytes = int((ctx["cfg"].ssh or {}).get("max_download_bytes", 50 * 1024 * 1024))
        os.makedirs(lp.parent, exist_ok=True)
        cli = _client(srv)
        try:
            sftp = cli.open_sftp()
            try:
                st = sftp.stat(remote)
                if st.st_size > max_bytes:
                    return err(f"файл {st.st_size} байт превышает лимит {max_bytes}")
                sftp.get(remote, str(lp))
            finally:
                sftp.close()
        finally:
            cli.close()
        return ok(local_path=str(lp), bytes=lp.stat().st_size)
    except Exception as ex:
        return err(f"download_file_from_server: {type(ex).__name__}: {ex}")


def upload_file_to_server(ctx, args: dict) -> str:
    try:
        local = args.get("local_path") or ""
        remote = args.get("remote_path") or ""
        if not local or not remote:
            return err("не заданы local_path/remote_path")
        from ..path_guard import PathGuard
        g = PathGuard(ctx["cfg"].workdirs)
        lp = g.resolve(local)
        if not lp.is_file():
            return err(f"локальный файл не найден: {lp}")
        srv, e = _server_cfg(ctx, args.get("host"))
        if e:
            return e
        upload_dirs = (ctx["cfg"].ssh or {}).get("upload_dirs")
        if upload_dirs and not any(remote.startswith(d) for d in upload_dirs):
            return err(f"удалённая запись вне разрешённых каталогов (config.ssh.upload_dirs)")
        overwrite = bool(args.get("overwrite", False))
        cli = _client(srv)
        try:
            sftp = cli.open_sftp()
            try:
                if overwrite:
                    sftp.put(str(lp), remote)
                else:
                    try:
                        sftp.stat(remote)
                        return err(f"удалённый файл существует (overwrite=false): {remote}")
                    except IOError:
                        try:
                            sftp.makedirs(os.path.dirname(remote))
                        except Exception:
                            pass
                        sftp.put(str(lp), remote)
            finally:
                sftp.close()
        finally:
            cli.close()
        return ok(remote_path=remote, local_path=str(lp))
    except Exception as ex:
        return err(f"upload_file_to_server: {type(ex).__name__}: {ex}")
