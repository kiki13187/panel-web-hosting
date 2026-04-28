import os
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import tempfile
import zipfile
from zoneinfo import ZoneInfo

import psutil
import requests
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask import after_this_request
from werkzeug.utils import secure_filename
from flask_socketio import SocketIO, join_room, leave_room


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _panel_home() -> Path:
    home = os.getenv("BOT_PANEL_HOME") or str(Path(__file__).resolve().parents[2])
    return Path(home).resolve()


def _db_path() -> Path:
    return _panel_home() / "data" / "panel.db"


def _ensure_dirs() -> None:
    home = _panel_home()
    (home / "data").mkdir(parents=True, exist_ok=True)
    (home / "botdata").mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(parents=True, exist_ok=True)
    (home / "static" / "branding").mkdir(parents=True, exist_ok=True)


def _bot_root(port: int) -> Path:
    return (_panel_home() / "botdata" / str(port)).resolve()


def _ensure_bot_dirs(port: int) -> None:
    root = _bot_root(port)
    root.mkdir(parents=True, exist_ok=True)
    (root / "data").mkdir(parents=True, exist_ok=True)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def _init_db() -> None:
    _ensure_dirs()
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              username TEXT UNIQUE NOT NULL,
              password TEXT NOT NULL,
              role TEXT NOT NULL DEFAULT 'user',
              created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS bots (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL,
              token_enc TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'stopped',
              port INTEGER UNIQUE,
              bot_type TEXT NOT NULL DEFAULT 'discord',
              user_id INTEGER,
              created_at TEXT NOT NULL,
              last_start TEXT
            );

            CREATE TABLE IF NOT EXISTS logs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              bot_id INTEGER,
              level TEXT NOT NULL,
              message TEXT NOT NULL,
              timestamp TEXT NOT NULL,
              FOREIGN KEY(bot_id) REFERENCES bots(id)
            );

            CREATE TABLE IF NOT EXISTS settings (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            );

            """
        )
        _migrate_db(conn)
        _ensure_default_settings(conn)
    _ensure_admin_user()


def _migrate_db(conn: sqlite3.Connection) -> None:
    # Lightweight migration for older DBs.
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "role" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
            conn.commit()
    except Exception:
        pass

    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "email" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
            conn.commit()
    except Exception:
        pass

    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(bots)").fetchall()]
        if "user_id" not in cols:
            conn.execute("ALTER TABLE bots ADD COLUMN user_id INTEGER")
            conn.commit()
    except Exception:
        pass

    # sites table migrations can be added later (keep simple)

    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(bots)").fetchall()]
        if "memory_limit_mb" not in cols:
            conn.execute("ALTER TABLE bots ADD COLUMN memory_limit_mb INTEGER NOT NULL DEFAULT 256")
            conn.commit()
        if "cpu_limit_percent" not in cols:
            conn.execute("ALTER TABLE bots ADD COLUMN cpu_limit_percent INTEGER NOT NULL DEFAULT 50")
            conn.commit()
        if "disk_limit_mb" not in cols:
            conn.execute("ALTER TABLE bots ADD COLUMN disk_limit_mb INTEGER NOT NULL DEFAULT 1024")
            conn.commit()
        if "desired_state" not in cols:
            conn.execute("ALTER TABLE bots ADD COLUMN desired_state TEXT NOT NULL DEFAULT 'stopped'")
            conn.commit()
    except Exception:
        pass


def _ensure_default_settings(conn: sqlite3.Connection) -> None:
    defaults = {
        "org_name": "Bot Panel",
        "org_tagline": "Open source bot hosting",
        "org_logo": "",
        "default_memory_mb": "256",
        "default_cpu_percent": "50",
        "default_disk_mb": "1024",
        "quiet_hours_enabled": "1",
        "quiet_start": "22:00",
        "quiet_end": "09:00",
        "quiet_tz": "Europe/Paris",
        "ai_provider": "mistral",
        "mistral_api_key_enc": "",
        "mistral_model": "mistral-small-latest",
        "allow_registration": "0",
    }
    for k, v in defaults.items():
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
            (k, v),
        )
    conn.commit()


def _get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _branding() -> Dict[str, str]:
    with _connect() as conn:
        org_name = _get_setting(conn, "org_name", "Bot Panel")
        org_tagline = _get_setting(conn, "org_tagline", "")
        logo = _get_setting(conn, "org_logo", "")
    logo_url = f"/static/branding/{logo}" if logo else ""
    return {"org_name": org_name, "org_tagline": org_tagline, "org_logo_url": logo_url}


def _allowed_logo_ext(filename: str) -> bool:
    ext = Path(filename).suffix.lower()
    return ext in {".png", ".jpg", ".jpeg", ".webp", ".svg"}


def _set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


class MistralClient:
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key.strip()
        if not self.api_key:
            raise RuntimeError("Missing Mistral API key")
        self.base = "https://api.mistral.ai/v1"

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def chat(self, model: str, messages: List[Dict[str, str]], max_tokens: int = 1400, temperature: float = 0.2) -> str:
        url = f"{self.base}/chat/completions"
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        resp = requests.post(url, headers=self._headers(), json=payload, timeout=45)
        data = resp.json() if resp.content else {}
        if resp.status_code >= 300:
            msg = ""
            if isinstance(data, dict) and data.get("error"):
                msg = str(data["error"])
            raise RuntimeError(f"Mistral API error ({resp.status_code}): {msg or 'unknown'}")
        try:
            return str(data["choices"][0]["message"]["content"])
        except Exception:
            raise RuntimeError("Invalid Mistral response")


def _ensure_admin_user() -> None:
    username = (os.getenv("ADMIN_USERNAME") or "admin").strip() or "admin"
    password = (os.getenv("ADMIN_PASSWORD") or "").strip()
    if not password:
        return

    from werkzeug.security import check_password_hash, generate_password_hash

    with _connect() as conn:
        row = conn.execute("SELECT id, password FROM users WHERE username=?", (username,)).fetchone()
        if row:
            # If the env password matches, keep as-is. If it doesn't match, don't auto-rotate.
            if check_password_hash(row["password"], password):
                return
            return

        conn.execute(
            "INSERT INTO users (username, password, role, created_at) VALUES (?, ?, 'admin', ?)",
            (username, generate_password_hash(password), _utc_now_iso()),
        )
        conn.commit()


def _token_cipher() -> Fernet:
    key_hex = os.getenv("TOKEN_ENC_KEY", "")
    if not key_hex:
        raise RuntimeError("TOKEN_ENC_KEY manquant dans .env")
    raw = bytes.fromhex(key_hex)
    # Fernet wants a base64 urlsafe key of 32 bytes.
    import base64

    return Fernet(base64.urlsafe_b64encode(raw))


def _encrypt_token(token: str) -> str:
    return _token_cipher().encrypt(token.encode("utf-8")).decode("utf-8")


def _decrypt_token(token_enc: str) -> str:
    return _token_cipher().decrypt(token_enc.encode("utf-8")).decode("utf-8")


def _encrypt_secret(value: str) -> str:
    return _encrypt_token(value)


def _decrypt_secret(value_enc: str) -> str:
    return _decrypt_token(value_enc)


def _pm2_json() -> List[Dict[str, Any]]:
    try:
        res = subprocess.run(
            ["pm2", "jlist"],
            check=True,
            capture_output=True,
            text=True,
        )
        import json

        return json.loads(res.stdout or "[]")
    except Exception:
        return []


def _pm2_describe(proc_name: str) -> Optional[Dict[str, Any]]:
    item = _pm2_find(proc_name)
    return item


def _executor_mode() -> str:
    # pm2 (default) or docker
    return (os.getenv("BOT_EXECUTOR") or "pm2").strip().lower()


def _docker_bin() -> str:
    return os.getenv("DOCKER_BIN", "docker")


def _docker_image() -> str:
    return os.getenv("BOT_DOCKER_IMAGE", "python:3.11-slim")


def _docker_name(port: int) -> str:
    return f"bot_{port}"


def _docker_is_available() -> bool:
    try:
        res = subprocess.run([_docker_bin(), "version"], capture_output=True, text=True)
        return res.returncode == 0
    except Exception:
        return False


def _docker_logs(name: str, lines: int, since: Optional[str] = None) -> List[str]:
    cmd = [_docker_bin(), "logs", "--tail", str(max(1, lines))]
    if since:
        cmd.extend(["--since", since])
    cmd.append(name)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        out = (res.stdout or "") + (res.stderr or "")
        return [ln for ln in out.splitlines() if ln.strip()]
    except Exception:
        return []


def _pm2_find(proc_name: str) -> Optional[Dict[str, Any]]:
    for item in _pm2_json():
        if item.get("name") == proc_name:
            return item
    return None


def _pm2_home() -> Path:
    pm2_home = os.getenv("PM2_HOME")
    if pm2_home:
        return Path(pm2_home).expanduser().resolve()
    # systemd can omit HOME; Path.home() may become "/"
    try:
        home = Path(os.path.expanduser("~")).resolve()
        if str(home) in ("/", "") and os.getuid() != 0:
            import pwd

            home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        return (home / ".pm2").resolve()
    except Exception:
        return (Path.cwd() / ".pm2").resolve()


def _pm2_log_paths(proc_name: str) -> Tuple[Path, Path]:
    # Prefer PM2-provided paths (more reliable than guessing PM2_HOME).
    item = _pm2_find(proc_name)
    try:
        env = (item or {}).get("pm2_env") or {}
        out_p = env.get("pm_out_log_path")
        err_p = env.get("pm_err_log_path")
        if out_p and err_p:
            return (Path(str(out_p)).expanduser().resolve(), Path(str(err_p)).expanduser().resolve())
    except Exception:
        pass
    logs_dir = _pm2_home() / "logs"
    return (logs_dir / f"{proc_name}-out.log", logs_dir / f"{proc_name}-error.log")


def _tail_lines(path: Path, max_lines: int) -> List[str]:
    if max_lines <= 0:
        return []
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = 4096
            data = b""
            pos = size
            while pos > 0 and data.count(b"\n") <= max_lines:
                pos = max(0, pos - block)
                f.seek(pos)
                data = f.read(size - pos) + data
                size = pos
            lines = data.splitlines()[-max_lines:]
            out: List[str] = []
            for ln in lines:
                try:
                    out.append(ln.decode("utf-8", errors="replace"))
                except Exception:
                    out.append(str(ln))
            return out
    except FileNotFoundError:
        return []
    except Exception:
        return []


def _run_cmd_stream(
    socketio: SocketIO,
    bot_id: int,
    cwd: Path,
    cmd: List[str],
    room: str,
    timeout_sec: int = 900,
) -> int:
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except Exception as e:
        socketio.emit(
            "console_append",
            {"bot_id": bot_id, "stream": "err", "lines": [f"Failed to start: {e}"]},
            room=room,
        )
        return 1

    start = time.time()
    try:
        while True:
            if proc.stdout:
                line = proc.stdout.readline()
                if line:
                    socketio.emit(
                        "console_append",
                        {"bot_id": bot_id, "stream": "out", "lines": [line.rstrip("\n")],},
                        room=room,
                    )
            if proc.poll() is not None:
                break
            if time.time() - start > timeout_sec:
                proc.kill()
                socketio.emit(
                    "console_append",
                    {"bot_id": bot_id, "stream": "err", "lines": ["Command timeout"]},
                    room=room,
                )
                return 124
            time.sleep(0.05)
    finally:
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass

    return int(proc.returncode or 0)


def _safe_int(val: Any) -> Optional[int]:
    try:
        if val is None or val == "":
            return None
        return int(val)
    except Exception:
        return None


def _normalize_rel_path(p: str) -> str:
    p = (p or "").replace("\\", "/").strip()
    p = p.lstrip("/")
    return p


def _resolve_under(root: Path, rel_path: str) -> Path:
    rel = _normalize_rel_path(rel_path)
    target = (root / rel).resolve()
    root_res = root.resolve()
    if target == root_res:
        return target
    if root_res not in target.parents:
        raise ValueError("Invalid path")
    return target


def _is_text_file(path: Path) -> bool:
    # Best-effort: treat common editable files as text.
    ext = path.suffix.lower()
    return ext in {
        ".js",
        ".mjs",
        ".cjs",
        ".json",
        ".txt",
        ".md",
        ".env",
        ".yml",
        ".yaml",
        ".toml",
        ".ini",
        ".log",
        ".py",
        ".ts",
        ".tsx",
        ".html",
        ".css",
    }


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            try:
                if p.is_file() and not p.is_symlink():
                    total += int(p.stat().st_size)
            except Exception:
                continue
    except Exception:
        return 0
    return total


def _write_env_file(path: Path, env: Dict[str, str]) -> None:
    lines = []
    for k, v in env.items():
        key = str(k).strip()
        if not key:
            continue
        val = str(v)
        # Basic escaping: wrap in quotes if spaces or special chars
        if any(ch in val for ch in (" ", "\t", "\n", '"', "'")):
            val = val.replace('"', '\\"')
            val = f"\"{val}\""
        lines.append(f"{key}={val}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def _read_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        if not path.exists():
            return out
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip()
            if val.startswith('"') and val.endswith('"') and len(val) >= 2:
                val = val[1:-1].replace('\\"', '"')
            out[key] = val
        return out
    except Exception:
        return out


@dataclass(frozen=True)
class BotSpec:
    name: str
    token: str
    bot_type: str
    port: Optional[int]
    user_id: Optional[int]


def _is_python_bot_type(bot_type: str) -> bool:
    return bot_type in {
        "discord-py-basic",
        "discord-py-slash",
        "discord-py-moderation",
        "discord-py-economy",
    }


class BotManager:
    def __init__(self, socketio: SocketIO) -> None:
        self.socketio = socketio
        self._history_cpu: List[float] = []
        self._history_ram: List[float] = []
        self._history_ts: List[str] = []
        self._stop_evt = threading.Event()
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()
        self._night_thread = threading.Thread(target=self._quiet_hours_loop, daemon=True)
        self._night_thread.start()

    def shutdown(self) -> None:
        self._stop_evt.set()

    def _monitor_loop(self) -> None:
        while not self._stop_evt.is_set():
            cpu = psutil.cpu_percent(interval=0.2)
            ram = psutil.virtual_memory().used / (1024 * 1024)
            ts = datetime.now().strftime("%H:%M:%S")

            self._history_cpu.append(float(cpu))
            self._history_ram.append(float(ram))
            self._history_ts.append(ts)

            self._history_cpu = self._history_cpu[-60:]
            self._history_ram = self._history_ram[-60:]
            self._history_ts = self._history_ts[-60:]

            try:
                self.socketio.emit("stats_update", {"ts": _utc_now_iso()})
            except Exception:
                pass

            time.sleep(4.8)

    def _quiet_hours_loop(self) -> None:
        last_state: Optional[bool] = None
        while not self._stop_evt.is_set():
            try:
                enabled, in_quiet = self._quiet_hours_state()
                if not enabled:
                    last_state = None
                    time.sleep(10)
                    continue

                if last_state is None:
                    last_state = in_quiet
                elif in_quiet != last_state:
                    if in_quiet:
                        self.stop_all(for_schedule=True)
                        self.add_log(None, "info", "Quiet hours started: bots stopped")
                    else:
                        self.start_desired()
                        self.add_log(None, "info", "Quiet hours ended: desired bots started")
                    last_state = in_quiet
                time.sleep(20)
            except Exception:
                time.sleep(20)

    def _quiet_hours_state(self) -> Tuple[bool, bool]:
        with _connect() as conn:
            enabled = _get_setting(conn, "quiet_hours_enabled", "1") == "1"
            if not enabled:
                return False, False
            start_s = _get_setting(conn, "quiet_start", "22:00")
            end_s = _get_setting(conn, "quiet_end", "09:00")
            tz_name = _get_setting(conn, "quiet_tz", "Europe/Paris")

        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("UTC")

        now = datetime.now(tz)

        def parse_hhmm(v: str) -> Tuple[int, int]:
            parts = (v or "").split(":")
            hh = int(parts[0]) if parts and parts[0].isdigit() else 0
            mm = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            return max(0, min(hh, 23)), max(0, min(mm, 59))

        sh, sm = parse_hhmm(start_s)
        eh, em = parse_hhmm(end_s)

        start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
        end = now.replace(hour=eh, minute=em, second=0, microsecond=0)

        if start <= end:
            in_quiet = start <= now < end
        else:
            # spans midnight (e.g., 22:00 -> 09:00)
            in_quiet = now >= start or now < end

        return True, in_quiet

    def get_free_port(self) -> int:
        used = set()
        with _connect() as conn:
            for row in conn.execute("SELECT port FROM bots WHERE port IS NOT NULL"):
                used.add(int(row["port"]))

        for port in range(8081, 9000):
            if port in used:
                continue
            with socket_guard(port) as ok:
                if ok:
                    return port
        raise RuntimeError("No free port found")

    def create_bot(self, spec: BotSpec) -> int:
        if not spec.name.strip():
            raise ValueError("Nom vide")
        if not spec.token.strip():
            raise ValueError("Token vide")
        if not _is_python_bot_type(spec.bot_type):
            raise ValueError("Type de bot invalide (Python uniquement)")

        port = spec.port or self.get_free_port()
        _ensure_bot_dirs(port)
        bot_dir = _bot_root(port)
        bot_path = bot_dir / "main.py"

        bot_code = generate_python_bot_code(spec.bot_type)
        (bot_dir / "requirements.txt").write_text(
            "discord.py==2.4.0\npython-dotenv==1.0.1\n",
            encoding="utf-8",
        )
        os.chmod(bot_dir / "requirements.txt", 0o600)
        bot_path.write_text(bot_code, encoding="utf-8")
        os.chmod(bot_dir, 0o700)
        os.chmod(bot_path, 0o600)
        _write_env_file(
            bot_dir / ".env",
            {
                "DISCORD_TOKEN": spec.token,
                "BOT_NAME": spec.name,
                "BOT_TYPE": spec.bot_type,
                "BOT_PORT": str(port),
            },
        )
        try:
            import json

            meta = {
                "name": spec.name,
                "type": spec.bot_type,
                "port": port,
                "created_at": _utc_now_iso(),
            }
            (bot_dir / "bot.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
            os.chmod(bot_dir / "bot.json", 0o600)
        except Exception:
            pass

        with _connect() as conn:
            # Default limits come from settings (admin-configured)
            mem_mb = _safe_int(_get_setting(conn, "default_memory_mb", "256")) or 256
            cpu_pct = _safe_int(_get_setting(conn, "default_cpu_percent", "50")) or 50
            disk_mb = _safe_int(_get_setting(conn, "default_disk_mb", "1024")) or 1024
            cur = conn.execute(
                """
                INSERT INTO bots (name, token_enc, status, port, bot_type, user_id, memory_limit_mb, cpu_limit_percent, disk_limit_mb, created_at)
                VALUES (?, ?, 'stopped', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec.name,
                    _encrypt_token(spec.token),
                    port,
                    spec.bot_type,
                    spec.user_id,
                    mem_mb,
                    cpu_pct,
                    disk_mb,
                    _utc_now_iso(),
                ),
            )
            bot_id = int(cur.lastrowid)
            conn.commit()

        self.add_log(bot_id, "info", f"Bot created: {spec.name} (port {port})")
        with _connect() as conn:
            conn.execute("UPDATE bots SET desired_state='online' WHERE id=?", (bot_id,))
            conn.commit()
        self.start_bot(bot_id)
        return bot_id

    def start_bot(self, bot_id: int) -> None:
        bot = self._get_bot(bot_id)
        if not bot:
            raise ValueError("Bot introuvable")
        port = int(bot["port"])
        proc_name = f"bot_{port}"
        bot_dir = _bot_root(port)
        # Python-only
        is_python = True
        script_file = bot_dir / "main.py"
        script_path = str(script_file.resolve())
        mem_mb = int(bot["memory_limit_mb"] or 256)

        # Migration: if legacy JS bot exists, replace with Python template (user requested Python-only)
        try:
            if not script_file.exists():
                script_file.write_text(generate_python_bot_code(str(bot["bot_type"])), encoding="utf-8")
                (bot_dir / "requirements.txt").write_text(
                    "discord.py==2.4.0\npython-dotenv==1.0.1\n",
                    encoding="utf-8",
                )
                os.chmod(bot_dir / "requirements.txt", 0o600)
        except Exception:
            pass

        # Ensure .env exists
        try:
            env_path = bot_dir / ".env"
            if not env_path.exists():
                token = _decrypt_token(bot["token_enc"])
                _write_env_file(
                    env_path,
                    {
                        "DISCORD_TOKEN": token,
                        "BOT_NAME": bot["name"],
                        "BOT_TYPE": bot["bot_type"],
                        "BOT_PORT": str(port),
                        "PYTHONUNBUFFERED": "1",
                    },
                )
            else:
                env = _read_env_file(env_path)
                changed = False
                if "PYTHONUNBUFFERED" not in env:
                    env["PYTHONUNBUFFERED"] = "1"
                    changed = True
                if changed:
                    _write_env_file(env_path, env)
        except Exception:
            pass

        if _executor_mode() == "docker":
            if not _docker_is_available():
                raise RuntimeError("Docker non disponible (installez Docker ou passez BOT_EXECUTOR=pm2)")
            name = _docker_name(port)
            subprocess.run([_docker_bin(), "rm", "-f", name], check=False)
            cmd = [
                _docker_bin(),
                "run",
                "-d",
                "--name",
                name,
                "--restart",
                "unless-stopped",
                "-w",
                "/app",
                "--env-file",
                str((bot_dir / ".env").resolve()),
                "-v",
                f"{str(bot_dir.resolve())}:/app",
                "--memory",
                f"{mem_mb}m",
                _docker_image(),
                "bash",
                "-lc",
                "python -m venv .venv && . .venv/bin/activate && pip install -q -r requirements.txt && python main.py",
            ]
            subprocess.run(cmd, check=False)
        else:
            # Ensure venv exists and dependencies are installed
            venv_dir = bot_dir / ".venv"
            venv_py = venv_dir / ("Scripts" if os.name == "nt" else "bin") / "python"
            if not venv_py.exists():
                self.add_log(bot_id, "info", "Creating venv and installing dependencies...")
                subprocess.run(["python3", "-m", "venv", str(venv_dir)], check=False)
                pip = venv_dir / ("Scripts" if os.name == "nt" else "bin") / "pip"
                if pip.exists():
                    subprocess.run([str(pip), "install", "-q", "-r", str(bot_dir / "requirements.txt")], check=False)
            
            existing = _pm2_find(proc_name)
            if existing:
                subprocess.run(["pm2", "restart", proc_name], check=False)
            else:
                interp = "python3"
                if venv_py.exists():
                    interp = str(venv_py)
                subprocess.run(
                    [
                        "pm2",
                        "start",
                        script_path,
                        "--name",
                        proc_name,
                        "--cwd",
                        str(bot_dir),
                        "--interpreter",
                        interp,
                        "--max-memory-restart",
                        f"{mem_mb}M",
                    ],
                    check=False,
                )

        with _connect() as conn:
            conn.execute(
                "UPDATE bots SET status='online', last_start=? WHERE id=?",
                (_utc_now_iso(), bot_id),
            )
            conn.execute("UPDATE bots SET desired_state='online' WHERE id=?", (bot_id,))
            conn.commit()

        self.add_log(bot_id, "info", "Bot started")

    def stop_bot(self, bot_id: int, set_desired: bool = True) -> None:
        bot = self._get_bot(bot_id)
        if not bot:
            return
        port = int(bot["port"])
        proc_name = f"bot_{port}"
        if _executor_mode() == "docker":
            subprocess.run([_docker_bin(), "stop", _docker_name(port)], check=False)
            subprocess.run([_docker_bin(), "rm", "-f", _docker_name(port)], check=False)
        else:
            subprocess.run(["pm2", "stop", proc_name], check=False)
            subprocess.run(["pm2", "delete", proc_name], check=False)

        with _connect() as conn:
            conn.execute("UPDATE bots SET status='stopped' WHERE id=?", (bot_id,))
            if set_desired:
                conn.execute("UPDATE bots SET desired_state='stopped' WHERE id=?", (bot_id,))
            conn.commit()

        self.add_log(bot_id, "info", "Bot stopped")

    def restart_bot(self, bot_id: int) -> None:
        bot = self._get_bot(bot_id)
        if not bot:
            return
        port = int(bot["port"])
        proc_name = f"bot_{port}"
        if _executor_mode() == "docker":
            subprocess.run([_docker_bin(), "restart", _docker_name(port)], check=False)
        else:
            subprocess.run(["pm2", "restart", proc_name], check=False)
        with _connect() as conn:
            conn.execute("UPDATE bots SET status='online' WHERE id=?", (bot_id,))
            conn.execute("UPDATE bots SET desired_state='online' WHERE id=?", (bot_id,))
            conn.commit()
        self.add_log(bot_id, "info", "Bot restarted")

    def delete_bot(self, bot_id: int) -> None:
        bot = self._get_bot(bot_id)
        if not bot:
            return
        self.stop_bot(bot_id)

        port = int(bot["port"])
        try:
            bot_dir = _bot_root(port)
            for p in sorted(bot_dir.rglob("*"), reverse=True):
                if p.is_file() or p.is_symlink():
                    p.unlink(missing_ok=True)
                elif p.is_dir():
                    p.rmdir()
            bot_dir.rmdir()
        except Exception:
            pass

        try:
            legacy = (_panel_home() / "bots" / f"bot_{port}.js").resolve()
            legacy.unlink(missing_ok=True)
        except Exception:
            pass

        with _connect() as conn:
            conn.execute("DELETE FROM bots WHERE id=?", (bot_id,))
            conn.commit()

        self.add_log(bot_id, "info", "Bot deleted")

    def stop_all(self, for_schedule: bool = False) -> None:
        with _connect() as conn:
            rows = conn.execute("SELECT id FROM bots").fetchall()
        for r in rows:
            try:
                self.stop_bot(int(r["id"]), set_desired=not for_schedule)
                if for_schedule:
                    with _connect() as conn:
                        conn.execute("UPDATE bots SET status='sleep' WHERE id=?", (int(r["id"]),))
                        conn.commit()
            except Exception:
                continue

    def start_desired(self) -> None:
        with _connect() as conn:
            rows = conn.execute("SELECT id FROM bots WHERE desired_state='online'").fetchall()
        for r in rows:
            try:
                self.start_bot(int(r["id"]))
            except Exception:
                continue

    def bots_list(self, user_id: Optional[int] = None, is_admin: bool = False) -> List[Dict[str, Any]]:
        pm2 = _pm2_json()
        pm2_by_name = {p.get("name"): p for p in pm2 if p.get("name")}

        bots: List[Dict[str, Any]] = []
        with _connect() as conn:
            q = "SELECT id, name, status, port, bot_type, user_id, memory_limit_mb, cpu_limit_percent, disk_limit_mb, created_at, last_start FROM bots"
            params: Tuple[Any, ...] = ()
            if user_id and not is_admin:
                q += " WHERE user_id = ?"
                params = (int(user_id),)
            q += " ORDER BY id DESC"
            rows = conn.execute(q, params).fetchall()
            for r in rows:
                port = int(r["port"]) if r["port"] is not None else None
                bot_dir = _bot_root(port) if port else None
                disk_used_mb = None
                if bot_dir and bot_dir.exists():
                    disk_used_mb = round(_dir_size_bytes(bot_dir) / (1024 * 1024), 1)
                proc_name = f"bot_{port}" if port else None
                proc = pm2_by_name.get(proc_name) if proc_name else None
                cpu = None
                ram = None
                if proc and proc.get("monit"):
                    cpu = proc["monit"].get("cpu")
                    ram = proc["monit"].get("memory")
                    if isinstance(ram, (int, float)):
                        ram = round(float(ram) / (1024 * 1024), 1)

                bots.append(
                    {
                        "id": int(r["id"]),
                        "name": r["name"],
                        "status": (proc.get("pm2_env", {}).get("status") if proc else r["status"]),
                        "port": port,
                        "type": r["bot_type"],
                        "user_id": r["user_id"],
                        "limits": {
                            "memory_mb": int(r["memory_limit_mb"]),
                            "cpu_percent": int(r["cpu_limit_percent"]),
                            "disk_mb": int(r["disk_limit_mb"]),
                        },
                        "disk_used_mb": disk_used_mb,
                        "cpu": cpu,
                        "ram": ram,
                        "created_at": r["created_at"],
                        "last_start": r["last_start"],
                    }
                )
        return bots

    def stats(self, user_id: Optional[int] = None, is_admin: bool = False) -> Dict[str, Any]:
        bots = self.bots_list(user_id=user_id, is_admin=is_admin)
        active = sum(1 for b in bots if b.get("status") == "online")
        total = len(bots)
        cpu = psutil.cpu_percent(interval=0.05)
        ram = psutil.virtual_memory().used / (1024 * 1024)
        return {
            "active_bots": active,
            "total_bots": total,
            "cpu_usage": round(float(cpu), 1),
            "ram_usage": float(ram),
            "cpu_history": self._history_cpu,
            "ram_history": self._history_ram,
            "timestamps": self._history_ts,
        }

    def add_log(self, bot_id: Optional[int], level: str, message: str) -> None:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO logs (bot_id, level, message, timestamp) VALUES (?, ?, ?, ?)",
                (bot_id, level, message, _utc_now_iso()),
            )
            conn.commit()

    def logs(self, limit: int = 120) -> List[Dict[str, Any]]:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT bot_id, level, message, timestamp FROM logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        rows = list(reversed(rows))
        return [
            {
                "bot_id": r["bot_id"],
                "level": r["level"],
                "message": r["message"],
                "timestamp": r["timestamp"],
            }
            for r in rows
        ]

    def bot_dir(self, bot_id: int) -> Path:
        bot = self._get_bot(bot_id)
        if not bot:
            raise ValueError("Bot introuvable")
        port = int(bot["port"])
        _ensure_bot_dirs(port)
        return _bot_root(port)

    def _get_bot(self, bot_id: int) -> Optional[sqlite3.Row]:
        with _connect() as conn:
            return conn.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()


class socket_guard:
    def __init__(self, port: int) -> None:
        self.port = port
        self.ok = False

    def __enter__(self) -> bool:
        import socket

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", self.port))
            self.ok = True
        except Exception:
            self.ok = False
        finally:
            try:
                s.close()
            except Exception:
                pass
        return self.ok

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def generate_python_bot_code(bot_type: str) -> str:
    # Uses DISCORD_TOKEN from .env. Requirements are installed per-bot (optional).
    if bot_type == "discord-py-slash":
        return """\
import os

from dotenv import load_dotenv

import discord
from discord import app_commands

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")  # optional for fast sync
if not TOKEN:
    raise SystemExit("Missing DISCORD_TOKEN in .env")

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


@tree.command(name="ping", description="Ping")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong", ephemeral=True)


@client.event
async def on_ready():
    print(f"[OK] Bot connecte: {client.user}")
    try:
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            await tree.sync(guild=guild)
        else:
            await tree.sync()
        print("[OK] Slash commandes synchronisees")
    except Exception as e:
        print("[ERR] Sync failed:", e)


client.run(TOKEN)
"""

    if bot_type == "discord-py-moderation":
        return """\
import os

from dotenv import load_dotenv

import discord
from discord.ext import commands

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise SystemExit("Missing DISCORD_TOKEN in .env")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print(f"[OK] Bot connecte: {bot.user}")
    try:
        print(f"[OK] Guilds: {len(bot.guilds)}")
    except Exception:
        pass


def _has_perm(ctx: commands.Context, perm: str) -> bool:
    try:
        return bool(getattr(ctx.author.guild_permissions, perm))
    except Exception:
        return False


@bot.command()
async def ban(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason"):
    if not _has_perm(ctx, "ban_members"):
        return await ctx.reply("Permission manquante (BAN_MEMBERS).")
    await ctx.guild.ban(member, reason=reason)
    await ctx.reply(f"✅ {member} banni.")


@bot.command()
async def kick(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason"):
    if not _has_perm(ctx, "kick_members"):
        return await ctx.reply("Permission manquante (KICK_MEMBERS).")
    await ctx.guild.kick(member, reason=reason)
    await ctx.reply(f"✅ {member} kick.")


@bot.command()
async def clear(ctx: commands.Context, amount: int = 10):
    if not _has_perm(ctx, "manage_messages"):
        return await ctx.reply("Permission manquante (MANAGE_MESSAGES).")
    amount = max(1, min(int(amount), 100))
    deleted = await ctx.channel.purge(limit=amount + 1)
    await ctx.send(f"🧹 {len(deleted) - 1} messages supprimes.", delete_after=5)


@bot.command()
async def ping(ctx: commands.Context):
    await ctx.send("Pong")


bot.run(TOKEN)
"""

    if bot_type == "discord-py-economy":
        return """\
import json
import os
from pathlib import Path
import random

from dotenv import load_dotenv

import discord
from discord.ext import commands

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise SystemExit("Missing DISCORD_TOKEN in .env")

DATA = Path("data")
DATA.mkdir(exist_ok=True)
DB = DATA / "economy.json"


def _load() -> dict:
    try:
        if not DB.exists():
            return {}
        return json.loads(DB.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(d: dict) -> None:
    DB.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def _get_user(d: dict, uid: str) -> dict:
    if uid not in d:
        d[uid] = {"coins": 100}
    return d[uid]


intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print(f"[OK] Bot connecte: {bot.user}")


@bot.command()
async def balance(ctx: commands.Context):
    d = _load()
    u = _get_user(d, str(ctx.author.id))
    await ctx.reply(f"💰 {u['coins']} coins")


@bot.command()
async def work(ctx: commands.Context):
    d = _load()
    u = _get_user(d, str(ctx.author.id))
    earn = random.randint(20, 70)
    u["coins"] += earn
    _save(d)
    await ctx.reply(f"💼 +{earn} coins")


@bot.command()
async def ping(ctx: commands.Context):
    await ctx.send("Pong")


bot.run(TOKEN)
"""

    return """\
import os

from dotenv import load_dotenv

import discord
from discord.ext import commands

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise SystemExit("Missing DISCORD_TOKEN in .env")

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print(f"[OK] Bot connecte: {bot.user}")
    try:
        print(f"[OK] Guilds: {len(bot.guilds)}")
    except Exception:
        pass


@bot.command()
async def ping(ctx: commands.Context):
    await ctx.send("Pong")


bot.run(TOKEN)
"""


def create_app() -> Flask:
    load_dotenv()
    _init_db()

    app = Flask(
        __name__,
        template_folder=str((_panel_home() / "templates").resolve()),
        static_folder=str((_panel_home() / "static").resolve()),
    )
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-me")
    return app


def create_socketio(app: Flask) -> SocketIO:
    socketio = SocketIO(app, cors_allowed_origins="*")
    manager = BotManager(socketio)
    console_lock = threading.Lock()
    console_subs: Dict[int, set] = {}
    console_offsets: Dict[Tuple[int, str], int] = {}
    console_last_lines: Dict[int, List[str]] = {}

    def _console_room(bot_id: int) -> str:
        return f"console:{bot_id}"

    def _read_new(path: Path, offset: int) -> Tuple[int, List[str]]:
        try:
            if not path.exists():
                return 0, []
            size = path.stat().st_size
            if offset > size:
                offset = 0
            with path.open("rb") as f:
                f.seek(offset)
                data = f.read()
            new_off = offset + len(data)
            if not data:
                return new_off, []
            text = data.decode("utf-8", errors="replace")
            lines = text.splitlines()
            return new_off, lines
        except Exception:
            return offset, []

    def _diff_tail(prev: List[str], curr: List[str]) -> List[str]:
        if not prev:
            return curr
        if not curr:
            return []
        max_k = min(len(prev), len(curr))
        overlap = 0
        # Find largest overlap where prev[-k:] == curr[:k]
        for k in range(max_k, 0, -1):
            if prev[-k:] == curr[:k]:
                overlap = k
                break
        return curr[overlap:]

    def console_loop() -> None:
        while True:
            try:
                with console_lock:
                    active = [bid for bid, sids in console_subs.items() if sids]

                for bot_id in active:
                    bot = manager._get_bot(int(bot_id))
                    if not bot:
                        continue
                    port = int(bot["port"])
                    proc_name = f"bot_{port}"

                    if _executor_mode() == "docker":
                        name = _docker_name(port)
                        tail = _docker_logs(name, lines=200)
                        with console_lock:
                            prev = console_last_lines.get(int(bot_id), [])
                        new_lines = _diff_tail(prev, tail)
                        with console_lock:
                            console_last_lines[int(bot_id)] = tail
                        if new_lines:
                            socketio.emit(
                                "console_append",
                                {"bot_id": int(bot_id), "stream": "out", "lines": new_lines[-200:]},
                                room=_console_room(int(bot_id)),
                            )
                    else:
                        out_p, err_p = _pm2_log_paths(proc_name)

                        for stream, pth in (("out", out_p), ("err", err_p)):
                            key = (int(bot_id), stream)
                            with console_lock:
                                off = console_offsets.get(key, 0)
                            new_off, lines = _read_new(pth, off)
                            with console_lock:
                                console_offsets[key] = new_off
                            if lines:
                                socketio.emit(
                                    "console_append",
                                    {"bot_id": int(bot_id), "stream": stream, "lines": lines[-200:]},
                                    room=_console_room(int(bot_id)),
                                )
                time.sleep(1.0)
            except Exception:
                time.sleep(1.0)

    threading.Thread(target=console_loop, daemon=True).start()

    def is_logged_in() -> bool:
        return bool(session.get("user_id"))

    def require_login():
        if is_logged_in():
            return None
        return jsonify({"ok": False, "error": "auth_required"}), 401

    def require_admin():
        auth = require_login()
        if auth:
            return auth
        if (session.get("role") or "user") != "admin":
            return jsonify({"ok": False, "error": "forbidden"}), 403
        return None

    def is_admin() -> bool:
        return (session.get("role") or "user") == "admin"

    def client_quota() -> int:
        return _safe_int(os.getenv("CLIENT_BOT_QUOTA")) or 3

    def user_bot_count(user_id: int) -> int:
        with _connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM bots WHERE user_id=?", (int(user_id),)).fetchone()
            return int(row["c"] if row else 0)

    def get_bot_checked(bot_id: int):
        bot = manager._get_bot(bot_id)
        if not bot:
            return None, (jsonify({"ok": False, "error": "not_found"}), 404)
        uid = _safe_int(session.get("user_id"))
        admin = (session.get("role") or "user") == "admin"
        if admin:
            return bot, None
        if uid and bot["user_id"] == uid:
            return bot, None
        return None, (jsonify({"ok": False, "error": "forbidden"}), 403)

    @app.get("/")
    def index():
        if is_logged_in():
            if is_admin():
                return redirect(url_for("admin_panel"))
            return redirect(url_for("panel"))
        return redirect(url_for("login"))

    @app.get("/panel")
    def panel():
        if not is_logged_in():
            return redirect(url_for("login"))
        if is_admin():
            return redirect(url_for("admin_panel"))
        b = _branding()
        return render_template("index.html", username=session.get("username"), role=session.get("role") or "user", **b)

    @app.get("/admin")
    def admin_panel():
        if not is_logged_in():
            return redirect(url_for("login"))
        if not is_admin():
            return redirect(url_for("panel"))
        b = _branding()
        return render_template("index.html", username=session.get("username"), role="admin", **b)

    @app.get("/login")
    def login():
        if is_logged_in():
            return redirect(url_for("panel"))
        b = _branding()
        with _connect() as conn:
            allow_reg = _get_setting(conn, "allow_registration", "0") == "1"
        return render_template("login.html", allow_registration=allow_reg, **b)

    @app.post("/login")
    def login_post():
        username = str((request.form or {}).get("username", "")).strip()
        password = str((request.form or {}).get("password", "")).strip()
        if not username or not password:
            b = _branding()
            with _connect() as conn:
                allow_reg = _get_setting(conn, "allow_registration", "0") == "1"
            return render_template("login.html", error="Identifiants invalides", allow_registration=allow_reg, **b), 400

        from werkzeug.security import check_password_hash

        with _connect() as conn:
            row = conn.execute(
                "SELECT id, password, role FROM users WHERE username=?", (username,)
            ).fetchone()
        if not row or not check_password_hash(row["password"], password):
            b = _branding()
            with _connect() as conn:
                allow_reg = _get_setting(conn, "allow_registration", "0") == "1"
            return render_template("login.html", error="Identifiants invalides", allow_registration=allow_reg, **b), 401

        session["user_id"] = int(row["id"])
        session["username"] = username
        session["role"] = row["role"] or "user"
        return redirect(url_for("panel"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/register")
    def register():
        if is_logged_in():
            return redirect(url_for("panel"))
        with _connect() as conn:
            if _get_setting(conn, "allow_registration", "0") != "1":
                return redirect(url_for("login"))
        b = _branding()
        return render_template("register.html", **b)

    @app.post("/register")
    def register_post():
        if is_logged_in():
            return redirect(url_for("panel"))
        with _connect() as conn:
            if _get_setting(conn, "allow_registration", "0") != "1":
                return redirect(url_for("login"))

        username = str((request.form or {}).get("username", "")).strip()
        email = str((request.form or {}).get("email", "")).strip() or None
        password = str((request.form or {}).get("password", "")).strip()
        b = _branding()
        if not username or not password:
            return render_template("register.html", error="Champs invalides", **b), 400
        if len(username) < 3 or len(username) > 32:
            return render_template("register.html", error="Username (3-32)", **b), 400

        from werkzeug.security import generate_password_hash

        try:
            with _connect() as conn:
                cur = conn.execute(
                    "INSERT INTO users (username, password, role, created_at, email) VALUES (?, ?, 'user', ?, ?)",
                    (username, generate_password_hash(password), _utc_now_iso(), email),
                )
                user_id = int(cur.lastrowid)
                conn.commit()
            session["user_id"] = user_id
            session["username"] = username
            session["role"] = "user"
            manager.add_log(None, "info", f"User registered: {username}")
            return redirect(url_for("panel"))
        except sqlite3.IntegrityError:
            return render_template("register.html", error="Username déjà pris", **b), 409

    @app.get("/api/stats")
    def api_stats():
        auth = require_login()
        if auth:
            return auth
        uid = _safe_int(session.get("user_id"))
        return jsonify(manager.stats(user_id=uid, is_admin=is_admin()))

    @app.get("/api/bots")
    def api_bots():
        auth = require_login()
        if auth:
            return auth
        uid = _safe_int(session.get("user_id"))
        return jsonify(manager.bots_list(user_id=uid, is_admin=is_admin()))

    @app.post("/api/bots")
    def api_create_bot():
        auth = require_login()
        if auth:
            return auth
        uid = _safe_int(session.get("user_id"))
        if not uid:
            return jsonify({"ok": False, "error": "auth_required"}), 401
        if not is_admin():
            if user_bot_count(uid) >= client_quota():
                return jsonify({"ok": False, "error": "quota_exceeded", "quota": client_quota()}), 403
        data = request.get_json(force=True, silent=True) or {}
        bot_type = str(data.get("type", "discord-py-basic")).strip() or "discord-py-basic"
        if bot_type == "discord-py":
            bot_type = "discord-py-basic"
        spec = BotSpec(
            name=str(data.get("name", "")).strip(),
            token=str(data.get("token", "")).strip(),
            bot_type=bot_type,
            port=_safe_int(data.get("port")),
            user_id=uid,
        )
        bot_id = manager.create_bot(spec)
        return jsonify({"ok": True, "id": bot_id})

    @app.get("/api/bots/<int:bot_id>/limits")
    def api_get_limits(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        bot, err = get_bot_checked(bot_id)
        if err:
            return err
        return jsonify(
            {
                "ok": True,
                "memory_mb": int(bot["memory_limit_mb"]),
                "cpu_percent": int(bot["cpu_limit_percent"]),
                "disk_mb": int(bot["disk_limit_mb"]),
            }
        )

    @app.put("/api/bots/<int:bot_id>/limits")
    def api_put_limits(bot_id: int):
        auth = require_admin()
        if auth:
            return auth
        bot, err = get_bot_checked(bot_id)
        if err:
            return err
        data = request.get_json(force=True, silent=True) or {}
        mem = _safe_int(data.get("memory_mb"))
        cpu = _safe_int(data.get("cpu_percent"))
        disk = _safe_int(data.get("disk_mb"))
        if mem is None or cpu is None or disk is None:
            return jsonify({"ok": False, "error": "bad_request"}), 400
        mem = max(64, min(mem, 16384))
        cpu = max(5, min(cpu, 400))
        disk = max(128, min(disk, 1024 * 1024))

        with _connect() as conn:
            conn.execute(
                "UPDATE bots SET memory_limit_mb=?, cpu_limit_percent=?, disk_limit_mb=? WHERE id=?",
                (mem, cpu, disk, bot_id),
            )
            conn.commit()

        manager.add_log(bot_id, "info", f"Limits updated: mem={mem}MB cpu={cpu}% disk={disk}MB")
        # If running, apply memory restart policy by restart (PM2 doesn't reliably hot-update max-memory-restart).
        port = int(bot["port"])
        proc_name = f"bot_{port}"
        subprocess.run(["pm2", "restart", proc_name], check=False)
        return jsonify({"ok": True})

    @app.post("/api/bots/<int:bot_id>/<action>")
    def api_control_bot(bot_id: int, action: str):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        if action == "start":
            manager.start_bot(bot_id)
        elif action == "stop":
            manager.stop_bot(bot_id, set_desired=True)
        elif action == "restart":
            manager.restart_bot(bot_id)
        else:
            return jsonify({"ok": False, "error": "action invalide"}), 400
        return jsonify({"ok": True})

    @app.get("/api/bots/<int:bot_id>/console")
    def api_bot_console(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        lines = _safe_int(request.args.get("lines")) or 200
        bot, err = get_bot_checked(bot_id)
        if err:
            return err
        port = int(bot["port"])
        if _executor_mode() == "docker":
            name = _docker_name(port)
            merged = _docker_logs(name, lines=int(lines))
            return jsonify({"ok": True, "lines": merged[-int(lines) :]})
        proc_name = f"bot_{port}"
        out_p, err_p = _pm2_log_paths(proc_name)
        out_lines = _tail_lines(out_p, max(0, lines // 2))
        err_lines = _tail_lines(err_p, max(0, lines - len(out_lines)))
        merged = []
        for l in out_lines:
            merged.append(l)
        for l in err_lines:
            merged.append("[ERR] " + l)
        return jsonify({"ok": True, "lines": merged[-lines:]})

    @app.get("/api/bots/<int:bot_id>/pm2")
    def api_bot_pm2(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        bot, err = get_bot_checked(bot_id)
        if err:
            return err
        port = int(bot["port"])
        proc_name = f"bot_{port}"
        item = _pm2_describe(proc_name)
        return jsonify({"ok": True, "pm2": item})

    @app.post("/api/bots/<int:bot_id>/action")
    def api_bot_action(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        bot, err = get_bot_checked(bot_id)
        if err:
            return err

        data = request.get_json(force=True, silent=True) or {}
        action = str(data.get("action", "")).strip()
        port = int(bot["port"])
        proc_name = f"bot_{port}"
        bot_dir = manager.bot_dir(bot_id)
        room = _console_room(bot_id)

        # Allowlisted actions (Pterodactyl-like)
        if action == "flush_logs":
            if _executor_mode() == "docker":
                # Docker doesn't support "flush"; best effort: restart container to cut noise.
                subprocess.run([_docker_bin(), "restart", _docker_name(port)], check=False)
                manager.add_log(bot_id, "info", "Logs flush requested (docker restart)")
            else:
                subprocess.run(["pm2", "flush", proc_name], check=False)
                manager.add_log(bot_id, "info", "Logs flushed")
            socketio.emit(
                "console_append",
                {"bot_id": bot_id, "stream": "out", "lines": ["[panel] Logs flushed"]},
                room=room,
            )
            return jsonify({"ok": True})

        if action == "prepare_python_runtime":
            # Create venv and install requirements in bot folder (discord.py etc).
            try:
                req = bot_dir / "requirements.txt"
                if not req.exists():
                    req.write_text("discord.py==2.4.0\npython-dotenv==1.0.1\n", encoding="utf-8")
                socketio.emit(
                    "console_append",
                    {"bot_id": bot_id, "stream": "out", "lines": ["[panel] Preparing python venv + pip install"]},
                    room=room,
                )

                def run():
                    venv_dir = bot_dir / ".venv"
                    rc1 = _run_cmd_stream(socketio, bot_id, bot_dir, ["python3", "-m", "venv", str(venv_dir)], room)
                    py = venv_dir / "bin" / "python"
                    pip = venv_dir / "bin" / "pip"
                    if not py.exists():
                        py = venv_dir / "Scripts" / "python.exe"
                        pip = venv_dir / "Scripts" / "pip.exe"
                    rc2 = _run_cmd_stream(socketio, bot_id, bot_dir, [str(pip), "install", "-r", "requirements.txt"], room)
                    manager.add_log(bot_id, "info", f"Python runtime prepared (rc={rc1},{rc2})")

                threading.Thread(target=run, daemon=True).start()
                return jsonify({"ok": True})
            except Exception as e:
                return jsonify({"ok": False, "error": str(e)}), 500

        if action == "restart_pm2":
            if _executor_mode() == "docker":
                subprocess.run([_docker_bin(), "restart", _docker_name(port)], check=False)
                manager.add_log(bot_id, "info", "Docker restart requested")
            else:
                subprocess.run(["pm2", "restart", proc_name], check=False)
                manager.add_log(bot_id, "info", "PM2 restart requested")
            return jsonify({"ok": True})

        return jsonify({"ok": False, "error": "unknown_action"}), 400

    @app.get("/api/bots/<int:bot_id>/files")
    def api_list_files(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        rel = request.args.get("path", "")
        root = manager.bot_dir(bot_id)
        target = _resolve_under(root, rel)
        if not target.exists():
            return jsonify({"ok": False, "error": "not_found"}), 404
        if not target.is_dir():
            return jsonify({"ok": False, "error": "not_a_dir"}), 400

        items: List[Dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            try:
                st = child.stat()
                items.append(
                    {
                        "name": child.name,
                        "type": "dir" if child.is_dir() else "file",
                        "size": int(st.st_size),
                        "mtime": int(st.st_mtime),
                    }
                )
            except Exception:
                items.append({"name": child.name, "type": "dir" if child.is_dir() else "file"})

        return jsonify(
            {
                "ok": True,
                "path": _normalize_rel_path(rel),
                "items": items,
            }
        )

    @app.get("/api/bots/<int:bot_id>/env")
    def api_get_env(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        root = manager.bot_dir(bot_id)
        env = _read_env_file(root / ".env")
        # Never expose token in UI by default
        if "DISCORD_TOKEN" in env:
            env["DISCORD_TOKEN"] = "********"
        return jsonify({"ok": True, "env": env})

    @app.put("/api/bots/<int:bot_id>/env")
    def api_put_env(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        bot, err = get_bot_checked(bot_id)
        if err:
            return err
        data = request.get_json(force=True, silent=True) or {}
        env_in = data.get("env") or {}
        if not isinstance(env_in, dict):
            return jsonify({"ok": False, "error": "bad_request"}), 400

        root = manager.bot_dir(bot_id)
        current = _read_env_file(root / ".env")
        # Preserve existing token if masked
        if env_in.get("DISCORD_TOKEN") in ("********", "", None):
            env_in["DISCORD_TOKEN"] = current.get("DISCORD_TOKEN") or _decrypt_token(bot["token_enc"])
        _write_env_file(root / ".env", {k: str(v) for k, v in env_in.items()})
        manager.add_log(bot_id, "info", "Env updated")
        return jsonify({"ok": True})

    @app.get("/api/bots/<int:bot_id>/file")
    def api_get_file(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        rel = request.args.get("path", "")
        root = manager.bot_dir(bot_id)
        target = _resolve_under(root, rel)
        if not target.exists() or not target.is_file():
            return jsonify({"ok": False, "error": "not_found"}), 404
        if not _is_text_file(target):
            return jsonify({"ok": False, "error": "binary_file"}), 400
        content = target.read_text(encoding="utf-8", errors="replace")
        return jsonify({"ok": True, "path": _normalize_rel_path(rel), "content": content})

    @app.put("/api/bots/<int:bot_id>/file")
    def api_put_file(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        data = request.get_json(force=True, silent=True) or {}
        rel = str(data.get("path", ""))
        content = str(data.get("content", ""))
        root = manager.bot_dir(bot_id)
        target = _resolve_under(root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        manager.add_log(bot_id, "info", f"File saved: {rel}")
        return jsonify({"ok": True})

    @app.post("/api/bots/<int:bot_id>/mkdir")
    def api_mkdir(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        data = request.get_json(force=True, silent=True) or {}
        rel = str(data.get("path", ""))
        root = manager.bot_dir(bot_id)
        target = _resolve_under(root, rel)
        target.mkdir(parents=True, exist_ok=True)
        manager.add_log(bot_id, "info", f"Folder created: {rel}")
        return jsonify({"ok": True})

    @app.post("/api/bots/<int:bot_id>/touch")
    def api_touch(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        data = request.get_json(force=True, silent=True) or {}
        rel = str(data.get("path", ""))
        root = manager.bot_dir(bot_id)
        target = _resolve_under(root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text("", encoding="utf-8")
        manager.add_log(bot_id, "info", f"File created: {rel}")
        return jsonify({"ok": True})

    @app.delete("/api/bots/<int:bot_id>/path")
    def api_delete_path(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        rel = request.args.get("path", "")
        root = manager.bot_dir(bot_id)
        target = _resolve_under(root, rel)
        if not target.exists():
            return jsonify({"ok": True})
        if target.is_dir():
            for p in sorted(target.rglob("*"), reverse=True):
                if p.is_file() or p.is_symlink():
                    p.unlink(missing_ok=True)
                elif p.is_dir():
                    p.rmdir()
            target.rmdir()
        else:
            target.unlink(missing_ok=True)
        manager.add_log(bot_id, "info", f"Deleted: {rel}")
        return jsonify({"ok": True})

    @app.post("/api/bots/<int:bot_id>/rename")
    def api_rename_path(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        data = request.get_json(force=True, silent=True) or {}
        src_rel = str(data.get("from", ""))
        dst_rel = str(data.get("to", ""))
        if not src_rel or not dst_rel:
            return jsonify({"ok": False, "error": "bad_request"}), 400
        root = manager.bot_dir(bot_id)
        src = _resolve_under(root, src_rel)
        dst = _resolve_under(root, dst_rel)
        if not src.exists():
            return jsonify({"ok": False, "error": "not_found"}), 404
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        manager.add_log(bot_id, "info", f"Renamed: {src_rel} -> {dst_rel}")
        return jsonify({"ok": True})

    @app.get("/api/bots/<int:bot_id>/backup")
    def api_backup(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        bot, err = get_bot_checked(bot_id)
        if err:
            return err
        root = manager.bot_dir(bot_id)
        safe_name = "".join(ch for ch in (bot["name"] or "bot") if ch.isalnum() or ch in ("-", "_"))[:40]
        filename = f"{safe_name or 'bot'}-{bot['port']}.zip"

        tmp = Path(tempfile.mkdtemp(prefix="botbackup-"))
        zip_path = tmp / filename
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for p in root.rglob("*"):
                if p.is_dir():
                    continue
                rel = p.relative_to(root)
                # Don't include node_modules by default (too big)
                if rel.parts and rel.parts[0] == "node_modules":
                    continue
                z.write(p, arcname=str(rel))

        @after_this_request
        def cleanup(resp):
            def rm():
                try:
                    time.sleep(60)
                    for p in sorted(tmp.rglob("*"), reverse=True):
                        if p.is_file() or p.is_symlink():
                            p.unlink(missing_ok=True)
                        elif p.is_dir():
                            p.rmdir()
                    tmp.rmdir()
                except Exception:
                    pass

            threading.Thread(target=rm, daemon=True).start()
            return resp

        return send_file(str(zip_path), as_attachment=True, download_name=filename)

    @app.get("/api/bots/<int:bot_id>/download")
    def api_download(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        rel = request.args.get("path", "")
        root = manager.bot_dir(bot_id)
        target = _resolve_under(root, rel)
        if not target.exists() or not target.is_file():
            return jsonify({"ok": False, "error": "not_found"}), 404
        return send_file(str(target), as_attachment=True, download_name=target.name)

    @app.post("/api/bots/<int:bot_id>/upload")
    def api_upload(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        rel_dir = request.form.get("path", "")
        root = manager.bot_dir(bot_id)
        target_dir = _resolve_under(root, rel_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        if "file" not in request.files:
            return jsonify({"ok": False, "error": "missing_file"}), 400
        up = request.files["file"]
        filename = (up.filename or "").replace("\\", "/").split("/")[-1]
        if not filename:
            return jsonify({"ok": False, "error": "bad_filename"}), 400
        dest = _resolve_under(target_dir, filename)
        up.save(str(dest))
        manager.add_log(bot_id, "info", f"Uploaded: {filename}")
        return jsonify({"ok": True})

    @app.delete("/api/bots/<int:bot_id>")
    def api_delete_bot(bot_id: int):
        auth = require_login()
        if auth:
            return auth
        _, err = get_bot_checked(bot_id)
        if err:
            return err
        manager.delete_bot(bot_id)
        return jsonify({"ok": True})

    @app.get("/api/logs")
    def api_logs():
        auth = require_login()
        if auth:
            return auth
        return jsonify(manager.logs())

    @app.post("/api/settings")
    def api_settings():
        auth = require_admin()
        if auth:
            return auth
        data = request.get_json(force=True, silent=True) or {}
        allow = {
            "org_name",
            "org_tagline",
            "org_logo",
            "default_memory_mb",
            "default_cpu_percent",
            "default_disk_mb",
            "quiet_hours_enabled",
            "quiet_start",
            "quiet_end",
            "quiet_tz",
            "ai_provider",
            "mistral_api_key",
            "mistral_model",
            "allow_registration",
        }
        with _connect() as conn:
            for k, v in data.items():
                if str(k) not in allow:
                    continue
                if str(k) == "org_logo":
                    _set_setting(conn, "org_logo", str(v).strip())
                    continue
                if str(k) in ("default_memory_mb", "default_cpu_percent", "default_disk_mb"):
                    iv = _safe_int(v)
                    if iv is None:
                        continue
                    if str(k) == "default_memory_mb":
                        iv = max(64, min(iv, 16384))
                    elif str(k) == "default_cpu_percent":
                        iv = max(5, min(iv, 400))
                    elif str(k) == "default_disk_mb":
                        iv = max(128, min(iv, 1024 * 1024))
                    _set_setting(conn, str(k), str(iv))
                    continue
                if str(k) == "quiet_hours_enabled":
                    _set_setting(conn, "quiet_hours_enabled", "1" if str(v) in ("1", "true", "True", "on") else "0")
                    continue
                if str(k) in ("quiet_start", "quiet_end", "quiet_tz"):
                    _set_setting(conn, str(k), str(v))
                    continue
                if str(k) == "ai_provider":
                    prov = str(v).strip().lower()
                    if prov not in ("mistral",):
                        prov = "mistral"
                    _set_setting(conn, "ai_provider", prov)
                    continue
                if str(k) == "mistral_model":
                    _set_setting(conn, "mistral_model", str(v).strip())
                    continue
                if str(k) == "mistral_api_key":
                    api_key = str(v).strip()
                    if api_key:
                        _set_setting(conn, "mistral_api_key_enc", _encrypt_secret(api_key))
                    continue
                if str(k) == "allow_registration":
                    _set_setting(conn, "allow_registration", "1" if str(v) in ("1", "true", "True", "on") else "0")
                    continue
                _set_setting(conn, str(k), str(v))
            conn.commit()
        manager.add_log(None, "info", "Settings updated")
        b = _branding()
        return jsonify({"ok": True, "org_name": b["org_name"], "org_logo_url": b["org_logo_url"]})

    @app.get("/api/settings")
    def api_settings_get():
        auth = require_login()
        if auth:
            return auth
        with _connect() as conn:
            return jsonify(
                {
                    "ok": True,
                    "org_name": _get_setting(conn, "org_name", "Bot Panel"),
                    "org_tagline": _get_setting(conn, "org_tagline", ""),
                    "org_logo": _get_setting(conn, "org_logo", ""),
                    "default_memory_mb": _safe_int(_get_setting(conn, "default_memory_mb", "256")) or 256,
                    "default_cpu_percent": _safe_int(_get_setting(conn, "default_cpu_percent", "50")) or 50,
                    "default_disk_mb": _safe_int(_get_setting(conn, "default_disk_mb", "1024")) or 1024,
                    "client_bot_quota": _safe_int(os.getenv("CLIENT_BOT_QUOTA")) or 3,
                    "quiet_hours_enabled": _get_setting(conn, "quiet_hours_enabled", "1"),
                    "quiet_start": _get_setting(conn, "quiet_start", "22:00"),
                    "quiet_end": _get_setting(conn, "quiet_end", "09:00"),
                    "quiet_tz": _get_setting(conn, "quiet_tz", "Europe/Paris"),
                    "ai_provider": _get_setting(conn, "ai_provider", "mistral"),
                    "mistral_model": _get_setting(conn, "mistral_model", "mistral-small-latest"),
                    "mistral_configured": bool(_get_setting(conn, "mistral_api_key_enc", "")),
                    "allow_registration": _get_setting(conn, "allow_registration", "0"),
                    "is_admin": is_admin(),
                }
            )

    @app.post("/api/settings/logo")
    def api_settings_logo():
        auth = require_admin()
        if auth:
            return auth
        if "file" not in request.files:
            return jsonify({"ok": False, "error": "missing_file"}), 400
        f = request.files["file"]
        filename = secure_filename(f.filename or "")
        if not filename or not _allowed_logo_ext(filename):
            return jsonify({"ok": False, "error": "bad_file"}), 400

        ext = Path(filename).suffix.lower()
        out_name = f"logo{ext}"
        out_path = (_panel_home() / "static" / "branding" / out_name).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        f.save(str(out_path))
        try:
            os.chmod(out_path, 0o644)
        except Exception:
            pass

        with _connect() as conn:
            _set_setting(conn, "org_logo", out_name)
            conn.commit()
        manager.add_log(None, "info", "Org logo updated")
        b = _branding()
        return jsonify({"ok": True, "org_logo_url": b["org_logo_url"], "org_name": b["org_name"]})

    @app.get("/api/users")
    def api_users():
        auth = require_admin()
        if auth:
            return auth
        with _connect() as conn:
            rows = conn.execute(
                "SELECT id, username, role, created_at FROM users ORDER BY id ASC"
            ).fetchall()
        return jsonify(
            [
                {
                    "id": int(r["id"]),
                    "username": r["username"],
                    "role": r["role"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        )

    @app.post("/api/users")
    def api_users_create():
        auth = require_admin()
        if auth:
            return auth
        data = request.get_json(force=True, silent=True) or {}
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        role = str(data.get("role", "user")).strip() or "user"
        if role not in ("admin", "user"):
            role = "user"
        if not username or not password:
            return jsonify({"ok": False, "error": "bad_request"}), 400

        from werkzeug.security import generate_password_hash

        try:
            with _connect() as conn:
                conn.execute(
                    "INSERT INTO users (username, password, role, created_at) VALUES (?, ?, ?, ?)",
                    (username, generate_password_hash(password), role, _utc_now_iso()),
                )
                conn.commit()
            manager.add_log(None, "info", f"User created: {username} ({role})")
            return jsonify({"ok": True})
        except sqlite3.IntegrityError:
            return jsonify({"ok": False, "error": "username_taken"}), 409

    @app.post("/api/ai/test")
    def api_ai_test():
        auth = require_admin()
        if auth:
            return auth
        with _connect() as conn:
            key_enc = _get_setting(conn, "mistral_api_key_enc", "")
            model = _get_setting(conn, "mistral_model", "mistral-small-latest")
        if not key_enc:
            return jsonify({"ok": False, "error": "not_configured"}), 400
        try:
            mc = MistralClient(_decrypt_secret(key_enc))
            text = mc.chat(model=model, messages=[{"role": "user", "content": "Reply with: OK"}], max_tokens=5)
            return jsonify({"ok": True, "reply": text[:100]})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 400

    @app.post("/api/ai/generate_files")
    def api_ai_generate_files():
        auth = require_admin()
        if auth:
            return auth
        data = request.get_json(force=True, silent=True) or {}
        bot_id = _safe_int(data.get("bot_id"))
        instruction = str(data.get("instruction", "")).strip()
        if not bot_id or not instruction:
            return jsonify({"ok": False, "error": "bad_request"}), 400
        bot, err = get_bot_checked(int(bot_id))
        if err:
            return err

        with _connect() as conn:
            key_enc = _get_setting(conn, "mistral_api_key_enc", "")
            model = _get_setting(conn, "mistral_model", "mistral-small-latest")
        if not key_enc:
            return jsonify({"ok": False, "error": "ai_not_configured"}), 400

        bot_dir = manager.bot_dir(int(bot_id))
        # Provide directory context (but not secrets)
        existing = []
        try:
            for p in sorted(bot_dir.rglob("*")):
                if p.is_dir():
                    continue
                rel = str(p.relative_to(bot_dir))
                if rel.startswith("node_modules/"):
                    continue
                if rel == ".env":
                    continue
                if len(existing) >= 60:
                    break
                existing.append(rel)
        except Exception:
            pass

        sys_prompt = (
            "You are an assistant that generates files for a Discord bot project. "
            "Return ONLY valid JSON: an object mapping relative file paths to file contents. "
            "Do not include markdown fences. Do not include explanations."
        )
        user_prompt = (
            f"Bot directory files (partial): {existing}\n\n"
            f"Instruction: {instruction}\n\n"
            "Constraints:\n"
            "- Write files under 'ai_generated/' unless user explicitly asks to modify an existing file.\n"
            "- If you modify an existing file, include the full new content for that file.\n"
            "- Keep dependencies minimal.\n"
        )

        mc = MistralClient(_decrypt_secret(key_enc))
        try:
            content = mc.chat(
                model=model,
                messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
                max_tokens=2200,
                temperature=0.2,
            )
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 400

        import json

        def parse_json_maybe(s: str) -> Optional[dict]:
            try:
                v = json.loads(s)
                return v if isinstance(v, dict) else None
            except Exception:
                return None

        files = parse_json_maybe(content)
        if files is None:
            # Try to extract a JSON object from the response.
            try:
                start = content.find("{")
                end = content.rfind("}")
                if start != -1 and end != -1 and end > start:
                    files = parse_json_maybe(content[start : end + 1])
            except Exception:
                files = None

        if files is None:
            # Retry once: ask the model to return ONLY JSON.
            try:
                fixed = mc.chat(
                    model=model,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": "Rewrite the following into ONLY valid JSON object mapping paths->contents:\n\n"
                            + content,
                        },
                    ],
                    max_tokens=2200,
                    temperature=0.0,
                )
                files = parse_json_maybe(fixed) or parse_json_maybe(
                    fixed[fixed.find("{") : fixed.rfind("}") + 1] if "{" in fixed and "}" in fixed else fixed
                )
                content = fixed
            except Exception:
                files = None

        if files is None:
            out_path = bot_dir / "ai_generated" / "ai_output.txt"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(content, encoding="utf-8", errors="replace")
            return jsonify({"ok": False, "error": "bad_ai_output", "saved": "ai_generated/ai_output.txt"}), 400

        written = []
        max_files = 40
        max_bytes = 200_000
        for i, (rel_path, file_content) in enumerate(files.items()):
            if i >= max_files:
                break
            if not isinstance(rel_path, str):
                continue
            rel = _normalize_rel_path(rel_path)
            if not rel or rel.startswith("../") or rel.startswith("..\\"):
                continue
            if rel == ".env":
                continue
            target = _resolve_under(bot_dir, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            data = str(file_content)
            if len(data.encode("utf-8", errors="ignore")) > max_bytes:
                continue
            target.write_text(data, encoding="utf-8", errors="replace")
            written.append(rel)

        manager.add_log(int(bot_id), "info", f"AI wrote files: {', '.join(written[:10])}")
        return jsonify({"ok": True, "written": written[:200]})

    @socketio.on("request_update")
    def request_update():
        if not is_logged_in():
            return {"ok": False, "error": "auth_required"}
        return manager.stats()

    @socketio.on("console_subscribe")
    def console_subscribe(data):
        if not is_logged_in():
            return {"ok": False, "error": "auth_required"}
        bot_id = _safe_int((data or {}).get("bot_id"))
        if not bot_id:
            return {"ok": False, "error": "bad_bot_id"}
        _, err = get_bot_checked(int(bot_id))
        if err:
            return {"ok": False, "error": "forbidden"}
        room = _console_room(bot_id)
        join_room(room)
        with console_lock:
            console_subs.setdefault(bot_id, set()).add(request.sid)
            console_offsets[(bot_id, "out")] = 0
            console_offsets[(bot_id, "err")] = 0
            console_last_lines[bot_id] = []
        return {"ok": True}

    @socketio.on("console_unsubscribe")
    def console_unsubscribe(data):
        bot_id = _safe_int((data or {}).get("bot_id"))
        if not bot_id:
            return {"ok": False}
        room = _console_room(bot_id)
        leave_room(room)
        with console_lock:
            s = console_subs.get(bot_id)
            if s and request.sid in s:
                s.remove(request.sid)
        return {"ok": True}

    @socketio.on("disconnect")
    def on_disconnect():
        with console_lock:
            for s in console_subs.values():
                s.discard(request.sid)

    return socketio
