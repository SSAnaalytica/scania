import os
import re
import gc
import sys
import time
import json
import glob
import math
import uuid
import shutil
import random
import sqlite3
import logging
import asyncio
import hashlib
import tempfile
import threading
import subprocess
import configparser
import concurrent.futures
from contextlib import contextmanager
from datetime import datetime, timedelta
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from typing import Dict, Any, Optional
import winreg

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
import ctypes

# ==============================================================================
# RUTAS BASE Y CONFIGURACIÓN
# ==============================================================================
if getattr(sys, 'frozen', False):
    BASE_PATH = os.path.dirname(sys.executable)
else:
    BASE_PATH = os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE = os.path.join(BASE_PATH, 'config_ai_server.ini')
HISTORY_DB_FILE = os.path.join(BASE_PATH, 'ai_history.sqlite')
config = configparser.ConfigParser(interpolation=None, strict=False)
config_lock = threading.RLock()

DEFAULT_CONFIG = {
    'RECEIVER_PORT': '8080',
    'DASHBOARD_PORT': '5050',
    'INPUT_DIR': r'D:\server',
    'OUTPUT_DIR': r'D:\clasificados',
    'TIFF_DOWNLOAD_DIR': r'D:\tiff',
    'STABILITY_SECONDS': '30',
    'RCLONE_EXE': r'C:\rclone\rclone.exe',
    'RCLONE_REMOTE': 'bioscan:resultados_IA',
    'RCLONE_RESULTS_REMOTE': 'bioscan:resultados_IA',
    'RCLONE_SCANNER_REMOTE': 'bioscan:imagenes_escaner',
    'RCLONE_ANALYZED_REMOTE': 'bioscan:imagenes_analizadas',
    'AUTO_DOWNLOAD_TIFFS': 'true',
    'DOWNLOAD_INTERVAL_SECONDS': '45',
    'BRIDGE_DB_PATH': 'scans_db.sqlite',
    'VIPS_BIN': r'C:\vips\bin',
    'FRAME_WIDTH': '256',
    'FRAME_HEIGHT': '256',
    'TZC_FRAME_WIDTH': '7168',
    'TZC_FRAME_HEIGHT': '7168',
    'TZC_CELL_FRAME_SIZE': '256',
    'RETENTION_DAYS': '30',
    'MAX_RETRIES': '3',
    'AUTOSTART': 'false',
    'UPLOAD_LOCKED': 'false',
    'MAX_AI_UPLOADS': '0'
}

def load_config() -> configparser.ConfigParser:
    global config
    with config_lock:
        cfg = configparser.ConfigParser(interpolation=None, strict=False)
        if not os.path.exists(CONFIG_FILE):
            cfg['AI_SERVER'] = DEFAULT_CONFIG
            with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
                cfg.write(f)
        else:
            cfg.read(CONFIG_FILE, encoding='utf-8')
            if 'AI_SERVER' not in cfg:
                cfg['AI_SERVER'] = DEFAULT_CONFIG
            else:
                updated = False
                for k, v in DEFAULT_CONFIG.items():
                    if k not in cfg['AI_SERVER']:
                        cfg['AI_SERVER'][k] = v
                        updated = True
                if updated:
                    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
                        cfg.write(f)
        config = cfg
        return cfg

load_config()

def get_setting(key: str, fallback: Any = None) -> str:
    with config_lock:
        cfg = load_config()
        val = cfg['AI_SERVER'].get(key, DEFAULT_CONFIG.get(key, fallback))
        return str(val) if val is not None else ""

def save_setting(key: str, value: Any):
    global config
    with config_lock:
        cfg = load_config()
        cfg['AI_SERVER'][key] = str(value)
        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            cfg.write(f)
        config = cfg

def is_upload_locked() -> bool:
    return get_setting('UPLOAD_LOCKED', 'false').strip().lower() in ('true', '1', 'yes')

def get_max_ai_uploads() -> int:
    try:
        return max(0, int(get_setting('MAX_AI_UPLOADS', '0')))
    except Exception:
        return 0

def is_auto_download_enabled() -> bool:
    return get_setting('AUTO_DOWNLOAD_TIFFS', 'true').strip().lower() in ('true', '1', 'yes')

# ==============================================================================
# LOGGING Y WEBSOCKETS
# ==============================================================================
log_history = deque(maxlen=400)
connected_websockets = set()
ws_lock = threading.Lock()

class WebSocketLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            log_entry = {
                "type": "log",
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "level": record.levelname,
                "message": msg
            }
            log_history.append(log_entry)
            broadcast_ws(log_entry)
        except Exception:
            pass

logger = logging.getLogger("AIServerSync")
logger.setLevel(logging.INFO)
formatter = logging.Formatter("%(message)s")

ws_handler = WebSocketLogHandler()
ws_handler.setFormatter(formatter)
logger.addHandler(ws_handler)

console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%H:%M:%S"))
logger.addHandler(console_handler)

file_handler = logging.FileHandler(os.path.join(BASE_PATH, "ai_server_sync.log"), encoding="utf-8")
file_handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
logger.addHandler(file_handler)

# ==============================================================================
# CANDADO UNIFICADO FTP (EVITA COLISIONES ENTRE DESCARGA, MOVIMIENTO Y SUBIDA)
# ==============================================================================
ftp_thread_lock = threading.Lock()
FTP_LOCK_FILE = os.path.join(tempfile.gettempdir(), "analitik_bioscan_ftp.lock")
UPLOAD_PENDING_EVENT = threading.Event()

@contextmanager
def ftp_exclusive_lock(operation_name: str = "FTP", timeout: int = 600):
    """
    Serializa todas las operaciones rclone dentro de ai_server_sync.exe (hilos de
    descarga TIFF, movimiento a imagenes_analizadas, conteo remoto y subida de
    resultados IA) y también entre procesos mediante archivo de bloqueo.
    """
    start_wait = time.time()
    logged_wait = False
    with ftp_thread_lock:
        while True:
            try:
                fd = os.open(FTP_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(f"PID={os.getpid()} OP={operation_name} TIME={time.time()}\n")
                break
            except FileExistsError:
                try:
                    mtime = os.path.getmtime(FTP_LOCK_FILE)
                    if time.time() - mtime > 900:
                        logger.warning(f"[FTP-LOCK] Liberando bloqueo antiguo (>15 min) para {operation_name}.")
                        os.remove(FTP_LOCK_FILE)
                        continue
                except OSError:
                    pass

                if not logged_wait:
                    logger.info(f"[FTP-LOCK] ⏳ Esperando turno FTP para: {operation_name}...")
                    logged_wait = True

                if time.time() - start_wait > timeout:
                    logger.warning(f"[FTP-LOCK] Tiempo de espera agotado ({timeout}s), forzando turno para {operation_name}.")
                    try:
                        os.remove(FTP_LOCK_FILE)
                    except OSError:
                        pass
                    break
                time.sleep(1.5)
            except Exception:
                break

        try:
            yield
        finally:
            try:
                if os.path.exists(FTP_LOCK_FILE):
                    os.remove(FTP_LOCK_FILE)
            except OSError:
                pass

# ==============================================================================
# CARGA DINÁMICA DE LIBVIPS (PYVIPS)
# ==============================================================================
vips_bin_path = get_setting("VIPS_BIN", r"C:\vips\bin")
if os.path.exists(vips_bin_path):
    os.environ["PATH"] = vips_bin_path + os.pathsep + os.environ.get("PATH", "")
    if hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(vips_bin_path)
        except Exception:
            pass

PYVIPS_LOADED = False
VIPS_VERSION = "No disponible"
try:
    import pyvips
    PYVIPS_LOADED = True
    VIPS_VERSION = f"{pyvips.version(0)}.{pyvips.version(1)}.{pyvips.version(2)}"
    logger.info(f"[VIPS] Motor libvips v{VIPS_VERSION} cargado correctamente.")
except Exception as e:
    logger.error(f"[VIPS] No se pudo cargar pyvips (Verifica {vips_bin_path}): {e}")

# ==============================================================================
# BASE DE DATOS HISTÓRICA (SQLITE) + REGISTRO DE DESCARGAS TIFF
# ==============================================================================
db_lock = threading.Lock()

def init_history_db():
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sample_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sample_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    cell_count INTEGER DEFAULT 0,
                    tile_count INTEGER DEFAULT 0,
                    error_message TEXT,
                    is_duplicate INTEGER DEFAULT 0,
                    processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_sample_name ON sample_history(sample_name)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_status ON sample_history(status)")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS downloaded_tiffs (
                    filename TEXT PRIMARY KEY,
                    remote_folder TEXT,
                    local_path TEXT,
                    status TEXT,
                    downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"[DB] Error inicializando base de datos de historial: {e}")

init_history_db()

def is_sample_in_history(sample_name: str) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM sample_history WHERE sample_name = ? AND status = 'COMPLETED'",
                (sample_name,)
            )
            count = cursor.fetchone()[0]
            conn.close()
            return count > 0
        except Exception:
            return False

def record_sample_history(sample_name: str, status: str, cell_count: int = 0, tile_count: int = 0, error_message: str = None, is_duplicate: int = 0):
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO sample_history (sample_name, status, cell_count, tile_count, error_message, is_duplicate, processed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (sample_name, status, cell_count, tile_count, error_message, is_duplicate, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"[DB] Error guardando historial de {sample_name}: {e}")

def get_history_records(filter_error: bool = False, filter_duplicate: bool = False, limit: int = 300):
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            query = "SELECT * FROM sample_history WHERE 1=1"
            params = []
            if filter_error:
                query += " AND status = 'ERROR'"
            if filter_duplicate:
                query += " AND is_duplicate = 1"
            query += " ORDER BY id DESC LIMIT ?"
            params.append(limit)
            cursor.execute(query, params)
            rows = []
            for r in cursor.fetchall():
                d = dict(r)
                d["name"] = d.get("sample_name", "")
                d["date"] = d.get("processed_at", "")
                rows.append(d)
            conn.close()
            return rows
        except Exception as e:
            logger.error(f"[DB] Error consultando historial: {e}")
            return []

def get_history_processed_count() -> int:
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(DISTINCT sample_name) FROM sample_history WHERE status = 'COMPLETED'")
            count = cursor.fetchone()[0]
            conn.close()
            return count
        except Exception:
            return 0

def record_downloaded_tiff(filename: str, remote_folder: str, local_path: str, status: str):
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO downloaded_tiffs (filename, remote_folder, local_path, status, downloaded_at)
                VALUES (?, ?, ?, ?, ?)
            """, (filename, remote_folder, local_path, status, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"[DB] Error registrando descarga TIFF {filename}: {e}")

def get_downloaded_tiffs_list(limit: int = 50):
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM downloaded_tiffs ORDER BY downloaded_at DESC LIMIT ?", (limit,))
            rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return rows
        except Exception:
            return []

def get_bridge_downloaded_count() -> int:
    candidates = []
    with db_lock:
        try:
            conn = sqlite3.connect(HISTORY_DB_FILE)
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM downloaded_tiffs WHERE status IN ('MOVED_TO_ANALYZED', 'DOWNLOADED')")
            c = cursor.fetchone()[0]
            conn.close()
            if c > 0:
                candidates.append(c)
        except Exception:
            pass

    tiff_dir = get_setting("TIFF_DOWNLOAD_DIR", r"D:\tiff").strip()
    if os.path.exists(tiff_dir):
        try:
            tiff_files = [
                f for f in os.listdir(tiff_dir)
                if f.lower().endswith((".tiff", ".tif", ".svs")) and not f.lower().endswith(".part")
            ]
            if tiff_files:
                candidates.append(len(tiff_files))
        except Exception:
            pass

    raw_path = get_setting("BRIDGE_DB_PATH", "scans_db.sqlite").strip()
    search_paths = [
        raw_path,
        os.path.join(BASE_PATH, raw_path),
        os.path.join(os.path.dirname(BASE_PATH), raw_path),
        r"D:\scans_db.sqlite",
        r"D:\tiff\scans_db.sqlite",
        r"C:\Analitik\scans_db.sqlite"
    ]
    for db_p in search_paths:
        if db_p and os.path.exists(db_p) and os.path.isfile(db_p):
            try:
                conn = sqlite3.connect(db_p)
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM processed_files")
                count = cursor.fetchone()[0]
                conn.close()
                if count > 0:
                    candidates.append(count)
            except Exception:
                pass

    try:
        input_dir = get_setting("INPUT_DIR", r"D:\server")
        local_folders = 0
        if os.path.exists(input_dir):
            local_folders = len([
                d for d in os.listdir(input_dir)
                if os.path.isdir(os.path.join(input_dir, d)) and not d.startswith(("ai_part_", "temp_", ".tmp_"))
            ])
        hist_completed = get_history_processed_count()
        candidates.append(max(local_folders, hist_completed))
    except Exception:
        pass

    return max(candidates) if candidates else 0

# ==============================================================================
# CONTEO REMOTO DE RESULTADOS IA Y ESTADO DEL DESCARGADOR TIFF
# ==============================================================================
REMOTE_AI_RESULTS_COUNT = 0
LAST_REMOTE_POLL_TIME = 0

downloader_state = {
    "auto_enabled": True,
    "running": False,
    "status_text": "En espera de escaneo",
    "current_file": None,
    "last_check": "--:--:--",
    "scanner_remote": "bioscan:imagenes_escaner",
    "analyzed_remote": "bioscan:imagenes_analizadas",
    "tiff_dir": r"D:\tiff"
}

def resolve_rclone_executable() -> str:
    rclone_exe = get_setting("RCLONE_EXE", r"C:\rclone\rclone.exe")
    if os.path.exists(rclone_exe):
        return rclone_exe
    found = shutil.which("rclone")
    return found if found else rclone_exe

def fetch_remote_ai_results_count():
    global REMOTE_AI_RESULTS_COUNT, LAST_REMOTE_POLL_TIME
    rclone_exe = resolve_rclone_executable()
    remote_target = get_setting("RCLONE_RESULTS_REMOTE", "").strip()
    if not remote_target:
        remote_target = get_setting("RCLONE_REMOTE", "bioscan:resultados_IA").strip()
    if not remote_target:
        return REMOTE_AI_RESULTS_COUNT

    startupinfo = None
    creationflags = 0
    if os.name == 'nt':
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        creationflags = subprocess.CREATE_NO_WINDOW

    try:
        with ftp_exclusive_lock("Conteo remoto resultados_IA", timeout=60):
            cmd = [rclone_exe, "lsf", remote_target, "--dirs-only", "--contimeout", "10s", "--timeout", "20s", "--transfers", "1", "--checkers", "1"]
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                startupinfo=startupinfo,
                creationflags=creationflags,
                timeout=30
            )
            if res.returncode == 0:
                dirs = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                REMOTE_AI_RESULTS_COUNT = len(dirs)
                LAST_REMOTE_POLL_TIME = time.time()
            else:
                cmd_f = [rclone_exe, "lsf", remote_target, "--contimeout", "10s", "--timeout", "20s", "--transfers", "1", "--checkers", "1"]
                res_f = subprocess.run(
                    cmd_f,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    startupinfo=startupinfo,
                    creationflags=creationflags,
                    timeout=30
                )
                if res_f.returncode == 0:
                    items = [line.strip() for line in res_f.stdout.splitlines() if line.strip()]
                    REMOTE_AI_RESULTS_COUNT = len(items)
                    LAST_REMOTE_POLL_TIME = time.time()
    except Exception as e:
        logger.debug(f"[RCLONE-POLL] Aviso consultando {remote_target}: {e}")

    return REMOTE_AI_RESULTS_COUNT

def background_remote_results_poller():
    time.sleep(10)
    while True:
        try:
            if not UPLOAD_PENDING_EVENT.is_set():
                fetch_remote_ai_results_count()
                broadcast_queue_update()
        except Exception:
            pass
        time.sleep(60)

# ==============================================================================
# MÓDULO INTEGRADO DE DESCARGA TIFF Y MOVIMIENTO REMOTO (ANTES dw.py)
# ==============================================================================
download_run_lock = threading.Lock()

def update_downloader_state(**kwargs):
    downloader_state.update(kwargs)
    downloader_state["auto_enabled"] = is_auto_download_enabled()
    downloader_state["scanner_remote"] = get_setting("RCLONE_SCANNER_REMOTE", "bioscan:imagenes_escaner")
    downloader_state["analyzed_remote"] = get_setting("RCLONE_ANALYZED_REMOTE", "bioscan:imagenes_analizadas")
    downloader_state["tiff_dir"] = get_setting("TIFF_DOWNLOAD_DIR", r"D:\tiff")
    broadcast_queue_update()

def move_item_on_remote_locked(rclone_exe: str, scanner_remote: str, analyzed_remote: str, rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    startupinfo = None
    creationflags = 0
    if os.name == 'nt':
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        creationflags = subprocess.CREATE_NO_WINDOW

    if len(parts) > 1:
        top_folder = parts[0]
        src_remote = f"{scanner_remote.rstrip('/')}/{top_folder}"
        dst_remote = f"{analyzed_remote.rstrip('/')}/{top_folder}"
        cmd = [
            rclone_exe, "move",
            src_remote,
            dst_remote,
            "--delete-empty-src-dirs",
            "--transfers", "1",
            "--checkers", "1",
            "--contimeout", "15s",
            "--timeout", "60s",
            "--retries", "3",
            "--low-level-retries", "5"
        ]
        target_desc = f"carpeta '{top_folder}'"
    else:
        src_remote = f"{scanner_remote.rstrip('/')}/{rel_path}"
        dst_remote = f"{analyzed_remote.rstrip('/')}/{rel_path}"
        cmd = [
            rclone_exe, "moveto",
            src_remote,
            dst_remote,
            "--transfers", "1",
            "--checkers", "1",
            "--contimeout", "15s",
            "--timeout", "60s",
            "--retries", "3",
            "--low-level-retries", "5"
        ]
        target_desc = f"archivo '{rel_path}'"

    logger.info(f"[DESCARGADOR] 🔄 Moviendo en remoto {target_desc}: {src_remote} -> {dst_remote}")
    try:
        with ftp_exclusive_lock(f"Mover {target_desc} a imagenes_analizadas"):
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                startupinfo=startupinfo,
                creationflags=creationflags
            )
            if res.returncode == 0:
                if len(parts) > 1:
                    subprocess.run(
                        [rclone_exe, "rmdir", src_remote, "--contimeout", "10s", "--timeout", "20s"],
                        capture_output=True,
                        startupinfo=startupinfo,
                        creationflags=creationflags
                    )
                logger.info(f"[DESCARGADOR] ✅ Movido en remoto a imagenes_analizadas: {dst_remote}")
                return True
            else:
                logger.error(f"[DESCARGADOR] ❌ Error moviendo en remoto ({src_remote} -> {dst_remote}): {res.stderr.strip()}")
                return False
    except Exception as e:
        logger.error(f"[DESCARGADOR] Excepción moviendo en remoto {rel_path}: {e}")
        return False

def download_pending_tiffs_once(manual: bool = False):
    if not download_run_lock.acquire(blocking=False):
        if manual:
            logger.info("[DESCARGADOR] Ya hay un ciclo de descarga TIFF en ejecución.")
        return

    try:
        rclone_exe = resolve_rclone_executable()
        scanner_remote = get_setting("RCLONE_SCANNER_REMOTE", "bioscan:imagenes_escaner").strip()
        analyzed_remote = get_setting("RCLONE_ANALYZED_REMOTE", "bioscan:imagenes_analizadas").strip()
        tiff_dir = get_setting("TIFF_DOWNLOAD_DIR", r"D:\tiff").strip()

        safe_makedirs(tiff_dir)

        update_downloader_state(
            running=True,
            status_text=f"Buscando en {scanner_remote}...",
            current_file=None,
            last_check=datetime.now().strftime("%H:%M:%S")
        )

        startupinfo = None
        creationflags = 0
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            creationflags = subprocess.CREATE_NO_WINDOW

        remote_files = []
        with ftp_exclusive_lock(f"Listar {scanner_remote}", timeout=90):
            cmd_ls = [
                rclone_exe, "lsf", "-R", "--files-only",
                scanner_remote,
                "--transfers", "1",
                "--checkers", "1",
                "--contimeout", "15s",
                "--timeout", "30s"
            ]
            res_ls = subprocess.run(
                cmd_ls,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                startupinfo=startupinfo,
                creationflags=creationflags,
                timeout=60
            )
            if res_ls.returncode != 0:
                err_txt = res_ls.stderr.strip() or "Error de conexión FTP"
                logger.warning(f"[DESCARGADOR] No se pudo listar {scanner_remote}: {err_txt}")
                update_downloader_state(running=False, status_text=f"Aviso FTP: {err_txt[:45]}")
                return

            for line in res_ls.stdout.splitlines():
                rel_p = line.strip()
                if rel_p and rel_p.lower().endswith((".tiff", ".tif", ".svs", ".mrxs")):
                    remote_files.append(rel_p)

        if not remote_files:
            if manual:
                logger.info(f"[DESCARGADOR] Sin archivos .tiff nuevos en {scanner_remote}.")
            update_downloader_state(running=False, status_text=f"Sin pendientes en {scanner_remote}", current_file=None)
            return

        logger.info(f"[DESCARGADOR] 📥 Encontrados {len(remote_files)} archivo(s) .tiff en {scanner_remote}.")

        for idx, rel_path in enumerate(remote_files, start=1):
            if UPLOAD_PENDING_EVENT.is_set():
                logger.info("[DESCARGADOR] ⏸️ Cediendo prioridad en FTP a subida de resultados IA...")
                update_downloader_state(status_text="Cediendo turno FTP a subida IA...")
                while UPLOAD_PENDING_EVENT.is_set():
                    time.sleep(2)

            if not manual and not is_auto_download_enabled():
                logger.info("[DESCARGADOR] Descarga automática pausada por el usuario.")
                break

            filename = os.path.basename(rel_path)
            parts = rel_path.replace("\\", "/").split("/")
            top_folder = parts[0] if len(parts) > 1 else filename

            local_final_path = os.path.join(tiff_dir, filename)
            local_temp_path = local_final_path + ".part"

            update_downloader_state(
                running=True,
                status_text=f"Descargando ({idx}/{len(remote_files)}): {filename}",
                current_file=filename
            )

            already_downloaded = os.path.exists(local_final_path) and os.path.getsize(local_final_path) > 0

            if not already_downloaded:
                if os.path.exists(local_temp_path):
                    try:
                        os.remove(local_temp_path)
                    except OSError:
                        pass

                remote_file_full = f"{scanner_remote.rstrip('/')}/{rel_path}"
                logger.info(f"[DESCARGADOR] ⬇️ Iniciando descarga ({idx}/{len(remote_files)}): {remote_file_full} -> {local_final_path}")

                dl_ok = False
                with ftp_exclusive_lock(f"Descargar {filename}"):
                    cmd_dl = [
                        rclone_exe, "copyto",
                        remote_file_full,
                        local_temp_path,
                        "--transfers", "1",
                        "--checkers", "1",
                        "--contimeout", "20s",
                        "--timeout", "300s",
                        "--retries", "3",
                        "--low-level-retries", "10"
                    ]
                    res_dl = subprocess.run(
                        cmd_dl,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        startupinfo=startupinfo,
                        creationflags=creationflags
                    )
                    if res_dl.returncode == 0 and os.path.exists(local_temp_path):
                        os.replace(local_temp_path, local_final_path)
                        dl_ok = True
                    else:
                        logger.error(f"[DESCARGADOR] ❌ Falló descarga de {filename}: {res_dl.stderr.strip()}")
                        if os.path.exists(local_temp_path):
                            try:
                                os.remove(local_temp_path)
                            except OSError:
                                pass

                if not dl_ok:
                    continue

                logger.info(f"[DESCARGADOR] ✅ Descarga completada en {local_final_path}")
            else:
                logger.info(f"[DESCARGADOR] ℹ️ {filename} ya existe en {tiff_dir}.")

            # Eliminar original del remoto del escáner (move lógico hacia local)
            update_downloader_state(
                running=True,
                status_text=f"Eliminando original del escáner: {top_folder}",
                current_file=filename
            )
            deleted_remote = False
            remote_file_full = f"{scanner_remote.rstrip('/')}/{rel_path}"
            with ftp_exclusive_lock(f"Eliminar original remoto {filename}"):
                cmd_del = [
                    rclone_exe, "deletefile",
                    remote_file_full,
                    "--contimeout", "15s",
                    "--timeout", "30s"
                ]
                res_del = subprocess.run(
                    cmd_del,
                    capture_output=True,
                    startupinfo=startupinfo,
                    creationflags=creationflags
                )
                if res_del.returncode == 0:
                    deleted_remote = True
                    logger.info(f"[DESCARGADOR] 🗑️ Eliminado original de {scanner_remote}: {rel_path}")
                if len(parts) > 1:
                    src_folder_remote = f"{scanner_remote.rstrip('/')}/{top_folder}"
                    subprocess.run(
                        [rclone_exe, "rmdir", src_folder_remote, "--contimeout", "10s", "--timeout", "20s"],
                        capture_output=True,
                        startupinfo=startupinfo,
                        creationflags=creationflags
                    )

            status_db = "DOWNLOADED_AND_REMOVED" if deleted_remote else "DOWNLOADED_LOCAL"
            record_downloaded_tiff(filename, top_folder, local_final_path, status_db)
            broadcast_queue_update()

        update_downloader_state(
            running=False,
            status_text="Ciclo completado (En espera)",
            current_file=None,
            last_check=datetime.now().strftime("%H:%M:%S")
        )
    except Exception as e:
        logger.error(f"[DESCARGADOR] Error en ciclo de descarga TIFF: {e}")
        update_downloader_state(running=False, status_text=f"Error: {str(e)[:40]}", current_file=None)
    finally:
        download_run_lock.release()

def background_tiff_downloader_loop():
    logger.info(f"[DESCARGADOR] 🚀 Hilo de descarga TIFF iniciado ({get_setting('RCLONE_SCANNER_REMOTE', 'bioscan:imagenes_escaner')} -> {get_setting('TIFF_DOWNLOAD_DIR', r'D:\tiff')}).")
    time.sleep(2)
    while True:
        try:
            if is_auto_download_enabled() and not UPLOAD_PENDING_EVENT.is_set():
                download_pending_tiffs_once(manual=False)
            else:
                update_downloader_state(
                    running=False,
                    status_text="Descarga automática pausada" if not is_auto_download_enabled() else "Subida IA en curso..."
                )
        except Exception as e:
            logger.error(f"[DESCARGADOR] Excepción en bucle: {e}")

        try:
            interval = max(15, int(get_setting("DOWNLOAD_INTERVAL_SECONDS", "45")))
        except Exception:
            interval = 45
        time.sleep(interval)

# ==============================================================================
# ESTADO DE COLA DE MUESTRAS Y ESTADÍSTICAS DEL DASHBOARD
# ==============================================================================
samples_state: Dict[str, Dict[str, Any]] = {}
samples_lock = threading.Lock()
sample_assign_lock = threading.Lock()
CURRENT_RECEIVING_SAMPLE: str = "Muestra_Sin_ID"

def get_or_create_sample(name: str) -> Dict[str, Any]:
    with samples_lock:
        if name not in samples_state:
            samples_state[name] = {
                "name": name,
                "raw_folder": name,
                "status": "QUEUED",
                "progress_pct": 0,
                "progress_text": "En cola",
                "cell_count": 0,
                "tile_count": 0,
                "retries": 0,
                "error": None,
                "is_duplicate": False,
                "last_activity": time.time(),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed": "0s"
            }
        return samples_state[name]

def update_sample_state(name: str, **kwargs):
    get_or_create_sample(name)
    with samples_lock:
        if name in samples_state:
            samples_state[name].update(kwargs)
    broadcast_queue_update()

def compute_dashboard_stats() -> Dict[str, Any]:
    with samples_lock:
        items = list(samples_state.values())
    active_processing = sum(1 for x in items if x.get("status") in ("RECEIVING", "PROCESSING", "UPLOADING", "QUEUED"))
    session_errors = sum(1 for x in items if x.get("status") == "ERROR")
    session_completed = sum(1 for x in items if x.get("status") == "COMPLETED")

    history_completed = get_history_processed_count()
    total_processed_local = max(history_completed, session_completed)

    server_uploaded = REMOTE_AI_RESULTS_COUNT if REMOTE_AI_RESULTS_COUNT > 0 else total_processed_local
    downloaded_count = max(get_bridge_downloaded_count(), total_processed_local + active_processing)

    return {
        "downloaded": downloaded_count,
        "processing": active_processing,
        "pending": active_processing,
        "processed": total_processed_local,
        "processed_local": total_processed_local,
        "uploaded": server_uploaded,
        "server_uploaded": server_uploaded,
        "errors": session_errors,
        "upload_locked": is_upload_locked(),
        "max_ai_uploads": get_max_ai_uploads(),
        "lock": {
            "locked": is_upload_locked(),
            "max_uploads": get_max_ai_uploads(),
            "uploaded": total_processed_local
        },
        "downloader": dict(downloader_state)
    }

def broadcast_ws(payload: dict):
    with ws_lock:
        dead = set()
        for ws in connected_websockets:
            try:
                loop = getattr(app.state, "loop", None)
                if loop and loop.is_running():
                    asyncio.run_coroutine_threadsafe(ws.send_json(payload), loop)
            except Exception:
                dead.add(ws)
        for d in dead:
            connected_websockets.discard(d)

def broadcast_queue_update():
    with samples_lock:
        items = list(samples_state.values())
    order_weights = {"PROCESSING": 0, "RECEIVING": 1, "UPLOADING": 2, "QUEUED": 3, "ERROR": 4, "COMPLETED": 5}
    items.sort(key=lambda x: order_weights.get(x.get("status"), 99))
    stats = compute_dashboard_stats()
    broadcast_ws({
        "type": "queue_update",
        "items": items,
        "queue": items,
        "stats": stats
    })

# ==============================================================================
# UTILIDADES DE LIMPIEZA Y MEMORIA
# ==============================================================================
def trim_memory():
    try:
        gc.collect()
        if os.name == 'nt':
            ctypes.windll.kernel32.SetProcessWorkingSetSize(-1, -1, -1)
    except Exception:
        pass

def cleanup_old_samples():
    try:
        retention_days = int(get_setting("RETENTION_DAYS", 30))
        if retention_days <= 0:
            return
        cutoff = time.time() - (retention_days * 86400)
        output_dir = get_setting("OUTPUT_DIR", r"D:\clasificados")
        if os.path.exists(output_dir):
            for item in os.listdir(output_dir):
                p = os.path.join(output_dir, item)
                if os.path.isdir(p):
                    if os.path.getmtime(p) < cutoff and os.path.exists(os.path.join(p, ".uploaded")):
                        shutil.rmtree(p, ignore_errors=True)
                        logger.info(f"[LIMPIEZA] Carpeta clasificada antigua eliminada: {item}")
    except Exception as e:
        logger.warning(f"[LIMPIEZA] Aviso en limpieza de retención: {e}")

def cleanup_input_server_folder(force: bool = False):
    try:
        input_dir = get_setting("INPUT_DIR", r"D:\server")
        output_dir = get_setting("OUTPUT_DIR", r"D:\clasificados")
        if not os.path.exists(input_dir):
            return

        disk_high = False
        try:
            usage = shutil.disk_usage(input_dir)
            if (usage.used / usage.total) >= 0.90:
                disk_high = True
        except Exception:
            pass

        if not force and not disk_high:
            return

        for d in os.listdir(input_dir):
            if d.startswith(("ai_part_", "temp_", ".tmp_")):
                continue
            full_d = os.path.join(input_dir, d)
            if not os.path.isdir(full_d):
                continue
            nombre_limpio = re.sub(r'\.(tiff?|mrxs|svs)$', '', d, flags=re.IGNORECASE)
            uploaded_flag = os.path.join(output_dir, nombre_limpio, ".uploaded")
            if os.path.exists(uploaded_flag):
                try:
                    shutil.rmtree(full_d)
                    logger.info(f"[LIMPIEZA] 🧹 Carpeta temporal en D:\\server liberada: {d}")
                except Exception as ex:
                    logger.warning(f"[LIMPIEZA] No se pudo borrar {full_d}: {ex}")
    except Exception as e:
        logger.warning(f"[LIMPIEZA] Error verificando espacio de D:\\server: {e}")

# ==============================================================================
# SERVIDOR HTTP RECEPTOR DE IA (PUERTO 8080) - FIEL AL PROTOCOLO DEL CLIENTE IA
# ==============================================================================
class AIReceiverHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        return None

    def do_POST(self):
        global CURRENT_RECEIVING_SAMPLE
        try:
            req_path = self.path
            is_image_upload = 'uploadImage' in req_path
            content_length = int(self.headers.get('Content-Length', 0))
            logger.info(f"[RECEPTOR] 📥 Recibiendo {req_path} ({round(content_length / 1024 / 1024, 2)} MB)")

            post_data = self.rfile.read(content_length)

            # 1. Handshake de Autorización
            if b'"m":"Authorize"' in post_data or b'"m": "Authorize"' in post_data:
                logger.info("[RECEPTOR] 🔑 Autorización recibida de la IA.")
                self.respond_json({"Success": True, "Message": ""})
                return

            # 2. Separación de partes Multipart exactamente como envía el software de IA
            boundary = None
            try:
                boundary = post_data.split(b'\r\n')[0]
                parts = post_data.split(boundary)
            except Exception:
                parts = []

            input_dir = get_setting('INPUT_DIR', r'D:\server')
            safe_makedirs(input_dir)

            detected_id = None
            extracted_files = []

            temp_parent = input_dir if os.path.exists(input_dir) else None
            temp_req_dir = tempfile.mkdtemp(prefix='ai_part_', dir=temp_parent)

            try:
                for part in parts:
                    if b'filename=' not in part:
                        continue
                    filename_match = re.search(b'filename="?([^";\r\n]+)"?', part)
                    if not filename_match:
                        continue
                    filename = filename_match.group(1).decode('utf-8', errors='ignore')
                    header_end = part.find(b'\r\n\r\n')
                    if header_end == -1:
                        continue

                    file_content = part[header_end + 4:-2]
                    temp_path = os.path.join(temp_req_dir, filename)
                    with open(temp_path, 'wb') as f_temp:
                        f_temp.write(file_content)

                    if filename == 'Analysis.json':
                        try:
                            json_str = file_content.decode('utf-8-sig', errors='ignore')
                            data_json = json.loads(json_str)
                            analyses_node = data_json.get('Analyses', {})
                            if isinstance(analyses_node, list) and analyses_node:
                                common = analyses_node[0].get('CommonData', {})
                            elif isinstance(analyses_node, dict):
                                common = analyses_node.get('CommonData', {})
                            else:
                                common = {}
                            detected_id = common.get('extid') or common.get('uid')
                        except Exception as ex:
                            logger.warning(f"[RECEPTOR] Aviso al parsear Analysis.json: {ex}")

                    extracted_files.append((filename, temp_path))
                    del file_content

                del post_data
                del parts
                gc.collect()

                with sample_assign_lock:
                    if detected_id:
                        clean_id = re.sub(r'\.(tiff?|mrxs|svs)$', '', str(detected_id), flags=re.IGNORECASE)
                        clean_id = ''.join(c for c in clean_id if c.isalnum() or c in ' ._-').strip()
                        CURRENT_RECEIVING_SAMPLE = clean_id or 'Muestra_Sin_ID'
                        logger.info(f"[RECEPTOR] 🏷️ Muestra asignada: {CURRENT_RECEIVING_SAMPLE}")
                    sample_name = CURRENT_RECEIVING_SAMPLE

                is_dup = is_sample_in_history(sample_name)
                if is_dup:
                    logger.warning(f"[RECEPTOR] ⚠️ ¡ALERTA DUPLICADO! La muestra '{sample_name}' ya fue procesada/subida anteriormente.")
                    broadcast_ws({
                        "type": "duplicate_alert",
                        "sample_name": sample_name,
                        "message": f"Muestra duplicada recibida: {sample_name}"
                    })

                sample_entry = get_or_create_sample(sample_name)
                sample_entry['is_duplicate'] = is_dup
                update_sample_state(
                    sample_name,
                    status='RECEIVING',
                    progress_text='⚠️ Recibiendo (DUPLICADO)' if is_dup else 'Recibiendo archivos de IA...',
                    is_duplicate=is_dup,
                    last_activity=time.time()
                )

                root_sample_path = os.path.join(input_dir, sample_name)
                results_path = os.path.join(root_sample_path, 'resultados')
                images_path = os.path.join(root_sample_path, 'imagenes')
                for p in (root_sample_path, results_path, images_path):
                    safe_makedirs(p)

                for filename, src_path in extracted_files:
                    ext = os.path.splitext(filename)[1].lower()
                    if ext in ('.json', '.xml') or (ext == '.dat' and not filename.lower().startswith('data')):
                        dst = os.path.join(results_path, filename)
                        if os.path.exists(dst):
                            try:
                                os.remove(dst)
                            except Exception:
                                pass
                        shutil.move(src_path, dst)
                        logger.info(f"[RECEPTOR] Guardado {filename} en resultados/")
                    else:
                        dst = os.path.join(images_path, filename)
                        with open(src_path, 'rb') as f_src, open(dst, 'ab') as f_dst:
                            shutil.copyfileobj(f_src, f_dst, length=1048576)
                        logger.info(f"[RECEPTOR] Fragmento añadido a imagenes/{filename}")

            finally:
                if os.path.exists(temp_req_dir):
                    try:
                        shutil.rmtree(temp_req_dir)
                    except Exception:
                        pass
                trim_memory()

            numeric_id = random.randint(10000, 99999)
            resp = {"Success": True, "Message": None}
            if is_image_upload:
                resp["ImageUploaded"] = True
            else:
                resp["SampleId"] = numeric_id

            self.respond_json(resp)
        except Exception as e:
            logger.error(f"[RECEPTOR] ❌ Error en petición POST: {e}")
            self.send_error(500, str(e))

    def respond_json(self, data: dict):
        response_bytes = json.dumps(data).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(response_bytes)))
        self.end_headers()
        self.wfile.write(response_bytes)

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    allow_reuse_address = True
    daemon_threads = True

# ==============================================================================
# MOTOR DE PROCESAMIENTO CON LIBVIPS (FIEL AL FORMATO DE Analysis.json / Cells.json)
# ==============================================================================
def calcular_centro_desde_shape(shape_string: str) -> tuple:
    try:
        partes = [float(p) for p in re.split(r'[,;\s]+', str(shape_string).strip()) if p]
        if len(partes) < 2:
            return (None, None)
        # Formato nativo WestMedica / Vision: 16 valores (o >= 6 con cabecera)
        # partes[0]: cx, partes[1]: cy, partes[2]: left, partes[3]: top, partes[4]: w, partes[5]: h
        if len(partes) >= 6:
            return (int(round(partes[0])), int(round(partes[1])))
        if len(partes) % 2 != 0:
            partes = partes[1:]
        coords_x = partes[0::2]
        coords_y = partes[1::2]
        if not coords_x or not coords_y:
            return (None, None)
        cx = sum(coords_x) / len(coords_x)
        cy = sum(coords_y) / len(coords_y)
        return (int(round(cx)), int(round(cy)))
    except Exception:
        return (None, None)

def generar_cruceta_9_campos(img_w: int, img_h: int, shapes: dict, half_w: int, half_h: int) -> list:
    cx, cy = img_w // 2, img_h // 2
    radio = int(min(img_w, img_h) * 0.4)

    if shapes:
        xs, ys = [], []
        for k, v in shapes.items():
            if k == '_' or not isinstance(v, dict):
                continue
            if 'Shape' not in v:
                continue
            sh_x, sh_y = calcular_centro_desde_shape(v['Shape'])
            if sh_x is not None and sh_y is not None:
                xs.append(sh_x)
                ys.append(sh_y)
        if len(xs) >= 4:
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
            span_x = max_x - min_x
            span_y = max_y - min_y
            if span_x > 2000 and span_y > 2000:
                cx = int((min_x + max_x) / 2)
                cy = int((min_y + max_y) / 2)
                radio = int(min(span_x, span_y) * 0.46)

    cx = max(half_w, min(img_w - half_w, cx))
    cy = max(half_h, min(img_h - half_h, cy))
    radio = max(radio, 3000)

    dist_interior = int(radio * 0.35)
    dist_periferia = int(radio * 0.7)

    cruceta = [
        {'Nombre': 'Centro', 'x': cx, 'y': cy},
        {'Nombre': 'Norte_1', 'x': cx, 'y': max(half_h, cy - dist_interior)},
        {'Nombre': 'Norte_2', 'x': cx, 'y': max(half_h, cy - dist_periferia)},
        {'Nombre': 'Sur_1', 'x': cx, 'y': min(img_h - half_h, cy + dist_interior)},
        {'Nombre': 'Sur_2', 'x': cx, 'y': min(img_h - half_h, cy + dist_periferia)},
        {'Nombre': 'Oeste_1', 'x': max(half_w, cx - dist_interior), 'y': cy},
        {'Nombre': 'Oeste_2', 'x': max(half_w, cx - dist_periferia), 'y': cy},
        {'Nombre': 'Este_1', 'x': min(img_w - half_w, cx + dist_interior), 'y': cy},
        {'Nombre': 'Este_2', 'x': min(img_w - half_w, cx + dist_periferia), 'y': cy},
    ]
    return cruceta

def procesar_muestra_vips(nombre_muestra: str) -> bool:
    if not PYVIPS_LOADED:
        logger.error('[VIPS] Error: PyVIPS no está disponible en el sistema.')
        update_sample_state(nombre_muestra, status='ERROR', error='PyVIPS no disponible')
        return False

    start_time = time.time()
    nombre_limpio = re.sub(r'\.(tiff?|mrxs|svs)$', '', nombre_muestra, flags=re.IGNORECASE)
    logger.info(f'[VIPS] ⚡ Procesando WSI para: {nombre_limpio}')
    update_sample_state(nombre_muestra, status='PROCESSING', progress_pct=5, progress_text='Cargando WSI...')

    input_dir = get_setting('INPUT_DIR', r'D:\server')
    output_dir = get_setting('OUTPUT_DIR', r'D:\clasificados')

    ruta_base = os.path.join(input_dir, nombre_muestra)
    ruta_json_analysis = os.path.join(ruta_base, 'resultados', 'Analysis.json')
    ruta_json_cells = os.path.join(ruta_base, 'resultados', 'Cells.json')
    ruta_imagenes = os.path.join(ruta_base, 'imagenes')

    if not os.path.exists(ruta_json_analysis) or not os.path.exists(ruta_json_cells):
        logger.warning(f'[VIPS] Faltan Analysis.json o Cells.json en {nombre_muestra}')
        update_sample_state(nombre_muestra, status='ERROR', error='Faltan JSONs de análisis')
        return False

    archivo_wsi = None
    if os.path.exists(ruta_imagenes):
        for f in os.listdir(ruta_imagenes):
            if f.lower().endswith(('.tiff', '.tif', '.svs', '.mrxs')):
                archivo_wsi = os.path.join(ruta_imagenes, f)
                break

    if not archivo_wsi:
        logger.warning(f'[VIPS] No se encontró imagen WSI (.tiff/.mrxs/.svs) en {ruta_imagenes}')
        update_sample_state(nombre_muestra, status='ERROR', error='Falta archivo de imagen WSI')
        return False

    dir_destino_base = os.path.join(output_dir, nombre_limpio)
    dir_destino_frames = os.path.join(dir_destino_base, 'frames')

    try:
        with open(ruta_json_analysis, 'r', encoding='utf-8-sig') as f:
            data_analysis = json.load(f)
        with open(ruta_json_cells, 'r', encoding='utf-8-sig') as f:
            data_cells = json.load(f)

        # Extraer extid del Analysis.json (ej. "demo.tiff" -> "demo")
        raw_extid = (
            data_analysis.get('Analyses', {}).get('CommonData', {}).get('extid')
            or data_analysis.get('CommonData', {}).get('extid')
            or data_analysis.get('extid')
            or nombre_limpio
        )
        nombre_caso = re.sub(r'\.(tiff?|mrxs|svs)$', '', str(raw_extid).strip(), flags=re.IGNORECASE)
        if not nombre_caso:
            nombre_caso = nombre_limpio

        logger.info(f'[VIPS] 🏷️ Caso identificado por extid: {nombre_caso} (origen: {nombre_muestra})')

        # Directorio de salida usando el nombre real del caso (extid)
        dir_destino_base = os.path.join(output_dir, nombre_caso)
        dir_destino_frames = os.path.join(dir_destino_base, 'frames')
        safe_makedirs(dir_destino_frames)

        image = pyvips.Image.new_from_file(archivo_wsi, access='random')
        img_w, img_h = image.width, image.height

        frame_w = int(get_setting('FRAME_WIDTH', 256))
        frame_h = int(get_setting('FRAME_HEIGHT', 256))
        half_w = frame_w // 2
        half_h = frame_h // 2

        tzc_w = int(get_setting('TZC_FRAME_WIDTH', 7168))
        tzc_h = int(get_setting('TZC_FRAME_HEIGHT', 7168))
        tzc_hw = tzc_w // 2
        tzc_hh = tzc_h // 2

        clasificaciones = data_analysis.get('Analyses', {}).get('Cells', {}).get('Common', {}).get('Attributes', {})
        shapes = data_cells.get('Cells', {}).get('BFBM.Elements', {})
        valores_analisis = data_analysis.get('Analyses', {}).get('AnalysesValues', {})

        resultados_finales = {}
        tareas_recorte = []

        codigos_anormales = [
            'Pap.Squamous.ASCUS', 'Pap.Squamous.ASCH', 'Pap.Squamous.LSIL',
            'Pap.Squamous.HSIL', 'Pap.Squamous.SCC', 'BFBM.Cells.Artefacts'
        ]
        ids_anormales = set()
        for k in codigos_anormales:
            ids_anormales.update(clasificaciones.get(k, []))

        total_celulas = 0
        tzc_cell_size = int(get_setting('TZC_CELL_FRAME_SIZE', 256))

        for nombre_largo, ids_objetos in clasificaciones.items():
            if not ids_objetos:
                continue
            nombre_corto = nombre_largo.split('.')[-1]
            if nombre_corto not in resultados_finales:
                resultados_finales[nombre_corto] = []

            is_tzc = (nombre_corto == 'TZC')
            cw = tzc_cell_size if is_tzc else frame_w
            ch = tzc_cell_size if is_tzc else frame_h
            hw = cw // 2
            hh = ch // 2

            for obj_id in ids_objetos:
                shape_info = shapes.get(str(obj_id))
                if not shape_info or 'Shape' not in shape_info:
                    continue
                cx, cy = calcular_centro_desde_shape(shape_info['Shape'])
                if cx is None or cy is None:
                    continue
                tile_id = str(uuid.uuid4())
                left = 0 if img_w <= cw else max(0, min(cx - hw, img_w - cw))
                crop_w = img_w if img_w <= cw else cw
                top = 0 if img_h <= ch else max(0, min(cy - hh, img_h - ch))
                crop_h = img_h if img_h <= ch else ch

                tareas_recorte.append((left, top, crop_w, crop_h, tile_id))
                hallazgo = {
                    'x': cx,
                    'y': cy,
                    'TileID': tile_id,
                    'S3Key': f'{nombre_caso}/frames/{tile_id}.webp'
                }
                if is_tzc and cw != 256:
                    hallazgo['Width'] = cw
                    hallazgo['Height'] = ch
                resultados_finales[nombre_corto].append(hallazgo)
                total_celulas += 1

        if 'TZC' not in resultados_finales:
            resultados_finales['TZC'] = []

        cruceta_9 = generar_cruceta_9_campos(img_w, img_h, shapes, half_w=tzc_hw, half_h=tzc_hh)
        for campo in cruceta_9:
            cx, cy = campo['x'], campo['y']
            tile_id = str(uuid.uuid4())
            left = 0 if img_w <= tzc_w else max(0, min(cx - tzc_hw, img_w - tzc_w))
            crop_w = img_w if img_w <= tzc_w else tzc_w
            top = 0 if img_h <= tzc_h else max(0, min(cy - tzc_hh, img_h - tzc_h))
            crop_h = img_h if img_h <= tzc_h else tzc_h

            tareas_recorte.append((left, top, crop_w, crop_h, tile_id))
            resultados_finales['TZC'].append({
                'x': cx,
                'y': cy,
                'TileID': tile_id,
                'S3Key': f'{nombre_caso}/frames/{tile_id}.webp',
                'Campo': campo['Nombre'],
                'Width': tzc_w,
                'Height': tzc_h
            })
            total_celulas += 1

        zonas_tzc_coords = (
            data_analysis.get('ZonasTransformacion')
            or data_analysis.get('TransformationZones')
            or data_analysis.get('Analyses', {}).get('ZonasTransformacion')
            or data_analysis.get('Analyses', {}).get('TransformationZones')
            or []
        )
        if zonas_tzc_coords:
            for item in zonas_tzc_coords:
                cx, cy = None, None
                nombre_campo = 'Zona_Adicional'
                if isinstance(item, dict):
                    cx, cy = item.get('x'), item.get('y')
                    nombre_campo = item.get('Nombre', item.get('name', 'Zona_Personalizada'))
                    if (cx is None or cy is None) and 'Shape' in item:
                        cx, cy = calcular_centro_desde_shape(item['Shape'])
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    cx, cy = int(item[0]), int(item[1])
                elif isinstance(item, str):
                    cx, cy = calcular_centro_desde_shape(item)

                if cx is None or cy is None:
                    continue
                tile_id = str(uuid.uuid4())
                left = 0 if img_w <= tzc_w else max(0, min(cx - tzc_hw, img_w - tzc_w))
                crop_w = img_w if img_w <= tzc_w else tzc_w
                top = 0 if img_h <= tzc_h else max(0, min(cy - tzc_hh, img_h - tzc_h))
                crop_h = img_h if img_h <= tzc_h else tzc_h

                tareas_recorte.append((left, top, crop_w, crop_h, tile_id))
                resultados_finales['TZC'].append({
                    'x': cx,
                    'y': cy,
                    'TileID': tile_id,
                    'S3Key': f'{nombre_caso}/frames/{tile_id}.webp',
                    'Campo': nombre_campo,
                    'Width': tzc_w,
                    'Height': tzc_h
                })
                total_celulas += 1

        if 'NILM' not in resultados_finales:
            resultados_finales['NILM'] = []

        celulas_normales_actuales = len(resultados_finales['NILM'])
        faltantes_normales = max(0, 10 - celulas_normales_actuales)
        if faltantes_normales > 0:
            candidatos_ids = []
            for obj_id in clasificaciones.get('Pap.NILM', []):
                if str(obj_id) in shapes and obj_id not in candidatos_ids:
                    candidatos_ids.append(obj_id)

            if len(candidatos_ids) < faltantes_normales:
                for k_id in shapes.keys():
                    if k_id == '_':
                        continue
                    try:
                        num_id = int(k_id)
                    except ValueError:
                        num_id = k_id
                    if num_id not in ids_anormales and num_id not in candidatos_ids:
                        candidatos_ids.append(num_id)

            if len(candidatos_ids) < faltantes_normales:
                for k_id in shapes.keys():
                    if k_id == '_':
                        continue
                    if k_id not in candidatos_ids:
                        candidatos_ids.append(k_id)

            seleccionados = candidatos_ids[:faltantes_normales]
            for obj_id in seleccionados:
                shape_info = shapes.get(str(obj_id))
                if not shape_info or 'Shape' not in shape_info:
                    continue
                cx, cy = calcular_centro_desde_shape(shape_info['Shape'])
                if cx is None or cy is None:
                    continue
                tile_id = str(uuid.uuid4())
                left = 0 if img_w <= frame_w else max(0, min(cx - half_w, img_w - frame_w))
                crop_w = img_w if img_w <= frame_w else frame_w
                top = 0 if img_h <= frame_h else max(0, min(cy - half_h, img_h - frame_h))
                crop_h = img_h if img_h <= frame_h else frame_h

                tareas_recorte.append((left, top, crop_w, crop_h, tile_id))
                resultados_finales['NILM'].append({
                    'x': cx,
                    'y': cy,
                    'TileID': tile_id,
                    'S3Key': f'{nombre_caso}/frames/{tile_id}.webp'
                })
                total_celulas += 1

        total_frames = len(tareas_recorte)
        logger.info(f'[VIPS] 🔥 Recortando {total_frames} frames WebP...')
        update_sample_state(nombre_muestra, cell_count=total_celulas, tile_count=total_frames)

        cortados_ok = 0

        def cortar_un_frame(item):
            left, top, cw, ch, tile_id = item
            try:
                tile = image.crop(left, top, cw, ch)
                path_tile = os.path.join(dir_destino_frames, f'{tile_id}.webp')
                tile.write_to_file(path_tile, Q=80, strip=True)
                return True
            except Exception as e_crop:
                logger.warning(f'[VIPS] Error cortando tile {tile_id}: {e_crop}')
                return False

        max_workers = min(16, max(4, (os.cpu_count() or 4) * 2))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(cortar_un_frame, t) for t in tareas_recorte]
            for idx, fut in enumerate(concurrent.futures.as_completed(futures), start=1):
                if fut.result():
                    cortados_ok += 1
                if idx % 20 == 0 or idx == total_frames:
                    pct = int((idx / total_frames) * 75) + 10
                    update_sample_state(
                        nombre_muestra,
                        progress_pct=pct,
                        progress_text=f'Cortando frame {idx}/{total_frames} ({pct}%)'
                    )

        json_final = {
            'MuestraID': nombre_caso,
            'Procesado': True,
            'Fecha': time.strftime('%Y-%m-%d %H:%M:%S'),
            'ValoresAnalisis': valores_analisis,
            'Clasificaciones': resultados_finales
        }

        nombre_archivo_json = f'{nombre_caso}_classified.json'
        path_salida_json = os.path.join(dir_destino_base, nombre_archivo_json)
        with open(path_salida_json, 'w', encoding='utf-8') as f_json:
            json.dump(json_final, f_json, indent=4)

        elapsed = round(time.time() - start_time, 1)
        logger.info(f'[VIPS] ✅ Clasificación finalizada: {nombre_archivo_json} ({cortados_ok}/{total_frames} tiles en {elapsed}s)')

        del image
        gc.collect()

        # Renombrar y copiar imagen WSI resultante de la IA con el extid
        path_tiff_renombrado = os.path.join(dir_destino_base, f'{nombre_caso}.tiff')
        if archivo_wsi and os.path.exists(archivo_wsi):
            if not os.path.exists(path_tiff_renombrado) or os.path.getsize(path_tiff_renombrado) == 0:
                logger.info(f'[VIPS] 📦 Guardando imagen TIFF renombrada: {nombre_caso}.tiff...')
                try:
                    shutil.copy2(archivo_wsi, path_tiff_renombrado)
                except Exception as ex_cp:
                    logger.warning(f'[VIPS] No se pudo copiar TIFF a salida: {ex_cp}')

        # Copiar fotos accesorias si existen (label.jpg, macro.jpg, preview.jpg)
        for ruta_buscar in (ruta_imagenes, ruta_base):
            if os.path.exists(ruta_buscar):
                for extra_name in ('label.jpg', 'macro.jpg', 'preview.jpg'):
                    p_extra = os.path.join(ruta_buscar, extra_name)
                    p_dest = os.path.join(dir_destino_base, extra_name)
                    if os.path.exists(p_extra) and not os.path.exists(p_dest):
                        try:
                            shutil.copy2(p_extra, p_dest)
                        except Exception:
                            pass

        update_sample_state(
            nombre_muestra,
            status='QUEUED',
            progress_pct=85,
            progress_text='Listo para subir a S3',
            elapsed=f'{elapsed}s'
        )

        return True
    except Exception as e:
        logger.error(f'[VIPS] ❌ Error fatal procesando muestra {nombre_muestra}: {e}')
        update_sample_state(nombre_muestra, status='ERROR', error=str(e))
        return False

# ==============================================================================
# SUBIDA DE RESULTADOS IA AL SERVIDOR REMOTO (BAJO CANDADO FTP UNIFICADO)
# ==============================================================================
def subir_muestra_s3(nombre_limpio: str) -> bool:
    output_dir = get_setting('OUTPUT_DIR', r'D:\clasificados')
    rclone_exe = resolve_rclone_executable()
    rclone_results_remote = get_setting('RCLONE_RESULTS_REMOTE', '').strip()
    if not rclone_results_remote:
        rclone_results_remote = get_setting('RCLONE_REMOTE', 'bioscan:resultados_IA').strip()
    rclone_analyzed_remote = get_setting('RCLONE_ANALYZED_REMOTE', 'bioscan:imagenes_analizadas').strip()

    ruta_local = os.path.join(output_dir, nombre_limpio)
    if not os.path.exists(ruta_local):
        logger.error(f'[S3] No existe la ruta local {ruta_local} para subir.')
        return False

    if not os.path.exists(rclone_exe) and not shutil.which('rclone'):
        logger.error(f'[S3] Rclone no encontrado en {rclone_exe}')
        return False

    is_ftp_remote = ('bioscan' in rclone_results_remote.lower() or 'bioscan' in rclone_analyzed_remote.lower())
    transfers_arg = '--transfers=1' if is_ftp_remote else '--transfers=4'
    checkers_arg = '--checkers=1' if is_ftp_remote else '--checkers=4'

    startupinfo = None
    creationflags = 0
    if os.name == 'nt':
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        creationflags = subprocess.CREATE_NO_WINDOW

    UPLOAD_PENDING_EVENT.set()
    try:
        # PARTE 1: Subir resultados IA (/frames, classified.json, etc.) a resultados_IA
        dst_results = f"{rclone_results_remote.rstrip('/')}/{nombre_limpio}"
        logger.info(f'[S3] ☁️ Subiendo resultados IA a {dst_results}...')
        update_sample_state(nombre_limpio, status='UPLOADING', progress_pct=90, progress_text='Subiendo resultados IA...')

        cmd_res = [
            rclone_exe, 'copy',
            ruta_local, dst_results,
            '--exclude', '*.tiff',
            '--exclude', '*.tif',
            transfers_arg,
            checkers_arg,
            '--no-traverse',
            '--stats=5s',
            '--no-check-certificate'
        ]

        with ftp_exclusive_lock(f"Subir resultados IA {nombre_limpio}"):
            res_proc = subprocess.run(
                cmd_res,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                startupinfo=startupinfo,
                creationflags=creationflags
            )
            if res_proc.returncode != 0:
                logger.error(f'[S3] Error subiendo resultados IA: {res_proc.stderr}')
                update_sample_state(nombre_limpio, status='ERROR', error=f'Fallo subida resultados ({res_proc.returncode})')
                return False

        # PARTE 2: Subir imagen TIFF analizada a imagenes_analizadas
        path_tiff = os.path.join(ruta_local, f'{nombre_limpio}.tiff')
        if os.path.exists(path_tiff):
            dst_analyzed = f"{rclone_analyzed_remote.rstrip('/')}/{nombre_limpio}/{nombre_limpio}.tiff"
            logger.info(f'[S3] 🖼️ Subiendo imagen WSI analizada a {dst_analyzed}...')
            update_sample_state(nombre_limpio, progress_text='Subiendo imagen WSI analizada...')

            cmd_img = [
                rclone_exe, 'copyto',
                path_tiff, dst_analyzed,
                transfers_arg,
                checkers_arg,
                '--stats=5s',
                '--no-check-certificate'
            ]
            with ftp_exclusive_lock(f"Subir imagen WSI {nombre_limpio}"):
                res_img = subprocess.run(
                    cmd_img,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    startupinfo=startupinfo,
                    creationflags=creationflags
                )
                if res_img.returncode != 0:
                    logger.error(f'[S3] Error subiendo imagen analizada: {res_img.stderr}')
                    update_sample_state(nombre_limpio, status='ERROR', error=f'Fallo subida WSI ({res_img.returncode})')
                    return False

            # Subir también fotos accesorias si existen (label.jpg, macro.jpg)
            for extra_img in ('label.jpg', 'macro.jpg'):
                p_extra = os.path.join(ruta_local, extra_img)
                if os.path.exists(p_extra):
                    dst_extra = f"{rclone_analyzed_remote.rstrip('/')}/{nombre_limpio}/{extra_img}"
                    subprocess.run(
                        [rclone_exe, 'copyto', p_extra, dst_extra, '--no-check-certificate'],
                        capture_output=True,
                        startupinfo=startupinfo,
                        creationflags=creationflags
                    )

        flag_file = os.path.join(ruta_local, '.uploaded')
        try:
            with open(flag_file, 'w') as f:
                f.write(time.strftime('%Y-%m-%d %H:%M:%S'))
        except Exception:
            pass

        logger.info(f'[S3] ✅ Subida completa de resultados e imagen para {nombre_limpio}.')
        update_sample_state(nombre_limpio, status='COMPLETED', progress_pct=100, progress_text='Completado en S3')
        return True
    except Exception as e:
        logger.error(f'[S3] Error en proceso de subida: {e}')
        update_sample_state(nombre_limpio, status='ERROR', error=f'Excepción subida: {e}')
        return False
    finally:
        UPLOAD_PENDING_EVENT.clear()
        trim_memory()

# ==============================================================================
# ORQUESTADOR PRINCIPAL (MONITOREO DE D:\server -> VIPS -> SUBIDA REMOTA)
# ==============================================================================
def worker_pipeline_loop():
    logger.info('--- ORQUESTADOR IA EN SEGUNDO PLANO ACTIVO ---')
    while True:
        try:
            stability_sec = int(get_setting('STABILITY_SECONDS', 30))
            max_retries = int(get_setting('MAX_RETRIES', 3))

            cleanup_input_server_folder(force=False)

            input_dir = get_setting('INPUT_DIR', r'D:\server')
            output_dir = get_setting('OUTPUT_DIR', r'D:\clasificados')

            if os.path.exists(input_dir):
                carpetas = [
                    d for d in os.listdir(input_dir)
                    if os.path.isdir(os.path.join(input_dir, d))
                ]
                for nombre in carpetas:
                    if nombre.startswith(('ai_part_', 'temp_', '.tmp_')):
                        continue

                    ruta_muestra = os.path.join(input_dir, nombre)
                    tiene_analysis = os.path.exists(os.path.join(ruta_muestra, 'resultados', 'Analysis.json'))
                    tiene_imagenes = os.path.exists(os.path.join(ruta_muestra, 'imagenes'))
                    if not tiene_analysis or not tiene_imagenes:
                        continue

                    # Obtener nombre_caso desde extid en Analysis.json si está disponible
                    nombre_limpio = re.sub(r'\.(tiff?|mrxs|svs)$', '', nombre, flags=re.IGNORECASE)
                    nombre_caso = nombre_limpio
                    try:
                        with open(os.path.join(ruta_muestra, 'resultados', 'Analysis.json'), 'r', encoding='utf-8-sig') as f_chk:
                            chk_data = json.load(f_chk)
                            raw_extid = (
                                chk_data.get('Analyses', {}).get('CommonData', {}).get('extid')
                                or chk_data.get('CommonData', {}).get('extid')
                                or chk_data.get('extid')
                            )
                            if raw_extid:
                                c_name = re.sub(r'\.(tiff?|mrxs|svs)$', '', str(raw_extid).strip(), flags=re.IGNORECASE)
                                if c_name:
                                    nombre_caso = c_name
                    except Exception:
                        pass

                    ruta_salida = os.path.join(output_dir, nombre_caso)
                    flag_uploaded = os.path.join(ruta_salida, '.uploaded')
                    json_clasificado = os.path.join(ruta_salida, f'{nombre_caso}_classified.json')

                    is_dup = is_sample_in_history(nombre_caso)
                    sample_info = get_or_create_sample(nombre_caso)
                    if is_dup:
                        sample_info['is_duplicate'] = True

                    if os.path.exists(flag_uploaded) or (is_dup and not os.path.exists(json_clasificado)):
                        update_sample_state(
                            nombre_caso,
                            status='COMPLETED',
                            progress_pct=100,
                            progress_text='En S3 / Histórico',
                            is_duplicate=is_dup
                        )
                        continue

                    ultimo_cambio = 0
                    for root, _, files in os.walk(ruta_muestra):
                        for f in files:
                            try:
                                mt = os.path.getmtime(os.path.join(root, f))
                                if mt > ultimo_cambio:
                                    ultimo_cambio = mt
                            except Exception:
                                pass

                    if time.time() - ultimo_cambio < stability_sec:
                        update_sample_state(
                            nombre_limpio,
                            status='RECEIVING',
                            progress_text=f'Esperando estabilización ({int(time.time() - ultimo_cambio)}/{stability_sec}s)'
                        )
                        continue

                    if sample_info.get('retries', 0) >= max_retries and sample_info.get('status') == 'ERROR':
                        continue

                    if not os.path.exists(json_clasificado):
                        ok_vips = procesar_muestra_vips(nombre)
                        if not ok_vips:
                            retries = sample_info.get('retries', 0) + 1
                            err_msg = sample_info.get('error', 'Error procesando con VIPS')
                            update_sample_state(nombre_limpio, status='ERROR', error=err_msg, retries=retries)
                            record_sample_history(
                                nombre_limpio,
                                status='ERROR',
                                error_message=err_msg,
                                is_duplicate=1 if is_dup else 0
                            )
                            time.sleep(3)
                            continue

                    if is_upload_locked():
                        update_sample_state(
                            nombre_caso,
                            status='QUEUED',
                            progress_text='🔒 Candado IA Activo (Subidas pausadas)'
                        )
                        logger.warning(f"[CANDADO] 🔒 Candado de subida IA activo. Muestra '{nombre_caso}' pausada.")
                        time.sleep(5)
                        continue

                    max_uploads = get_max_ai_uploads()
                    if max_uploads > 0:
                        total_uploaded = get_history_processed_count()
                        if total_uploaded >= max_uploads:
                            update_sample_state(
                                nombre_caso,
                                status='QUEUED',
                                progress_text=f'🔒 Límite de subidas IA alcanzado ({total_uploaded}/{max_uploads})'
                            )
                            logger.warning(f"[CANDADO] 🔒 Límite de subidas IA alcanzado ({total_uploaded}/{max_uploads}). Subida pausada para '{nombre_caso}'.")
                            time.sleep(5)
                            continue

                    subida_ok = subir_muestra_s3(nombre_caso)
                    if subida_ok:
                        record_sample_history(
                            nombre_caso,
                            status='COMPLETED',
                            cell_count=sample_info.get('cell_count', 0),
                            tile_count=sample_info.get('tile_count', 0),
                            is_duplicate=1 if is_dup else 0
                        )
                        threading.Thread(target=fetch_remote_ai_results_count, daemon=True).start()
                    else:
                        retries = sample_info.get('retries', 0) + 1
                        err_msg = sample_info.get('error', 'Fallo al subir a S3')
                        update_sample_state(nombre_caso, status='ERROR', error=err_msg, retries=retries)
                        record_sample_history(
                            nombre_caso,
                            status='ERROR',
                            error_message=err_msg,
                            is_duplicate=1 if is_dup else 0
                        )

        except Exception as ex:
            logger.error(f'[ORQUESTADOR] Error en ciclo: {ex}')

        trim_memory()
        time.sleep(5)

# ==============================================================================
# API WEB Y DASHBOARD (FASTAPI)
# ==============================================================================
app = FastAPI(title="Analitik AI Server Orchestrator")

class ConfigPayload(BaseModel):
    receiver_port: int
    dashboard_port: int
    input_dir: str
    output_dir: str
    tiff_download_dir: Optional[str] = r"D:\tiff"
    stability_seconds: int
    rclone_exe: str
    rclone_remote: str
    rclone_results_remote: Optional[str] = "bioscan:resultados_IA"
    rclone_scanner_remote: Optional[str] = "bioscan:imagenes_escaner"
    rclone_analyzed_remote: Optional[str] = "bioscan:imagenes_analizadas"
    auto_download_tiffs: Optional[bool] = True
    download_interval_seconds: Optional[int] = 45
    bridge_db_path: Optional[str] = "scans_db.sqlite"
    vips_bin: str
    retention_days: int
    autostart: bool
    upload_locked: Optional[bool] = False
    max_ai_uploads: Optional[int] = 0
    tzc_frame_width: Optional[int] = 7168
    tzc_frame_height: Optional[int] = 7168
    tzc_cell_frame_size: Optional[int] = 256
    frame_width: Optional[int] = 256
    frame_height: Optional[int] = 256

class LockPayload(BaseModel):
    locked: bool
    max_uploads: Optional[int] = None

class AutoStartPayload(BaseModel):
    enabled: bool

class AutoDownloadPayload(BaseModel):
    enabled: bool

@app.on_event("startup")
async def startup_event():
    app.state.loop = asyncio.get_event_loop()

@app.get("/")
async def serve_dashboard():
    dashboard_path = os.path.join(BASE_PATH, "web_ai", "index.html")
    if not os.path.exists(dashboard_path) and getattr(sys, "frozen", False):
        base_dir = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
        alt_path = os.path.join(base_dir, "web_ai", "index.html")
        if os.path.exists(alt_path):
            dashboard_path = alt_path
    if os.path.exists(dashboard_path):
        with open(dashboard_path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return HTMLResponse("<h2>Error: No se encontró web_ai/index.html</h2>", status_code=404)

@app.get("/api/queue")
async def get_queue():
    with samples_lock:
        items = list(samples_state.values())
    order_weights = {"PROCESSING": 0, "RECEIVING": 1, "UPLOADING": 2, "QUEUED": 3, "ERROR": 4, "COMPLETED": 5}
    items.sort(key=lambda x: order_weights.get(x.get("status"), 99))
    stats = compute_dashboard_stats()
    return {"items": items, "stats": stats}

@app.get("/api/history")
async def get_history(filter_error: bool = False, filter_duplicate: bool = False):
    records = get_history_records(filter_error=filter_error, filter_duplicate=filter_duplicate)
    return {"items": records}

@app.get("/api/downloads")
async def get_downloads():
    return {
        "downloader": dict(downloader_state),
        "items": get_downloaded_tiffs_list(limit=50)
    }

@app.post("/api/download/trigger")
async def trigger_tiff_download():
    logger.info("[DESCARGADOR] 🔎 Búsqueda y descarga manual de TIFFs solicitada desde el panel.")
    threading.Thread(target=download_pending_tiffs_once, kwargs={"manual": True}, daemon=True).start()
    return {"success": True, "message": "Búsqueda y descarga de archivos TIFF iniciada."}

@app.post("/api/download/toggle")
async def toggle_tiff_download(payload: AutoDownloadPayload):
    save_setting("AUTO_DOWNLOAD_TIFFS", "true" if payload.enabled else "false")
    estado = "HABILITADA" if payload.enabled else "PAUSADA"
    logger.info(f"[DESCARGADOR] Descarga automática de TIFFs {estado}.")
    update_downloader_state(
        auto_enabled=payload.enabled,
        status_text="En espera de escaneo" if payload.enabled else "Descarga automática pausada"
    )
    if payload.enabled:
        threading.Thread(target=download_pending_tiffs_once, kwargs={"manual": False}, daemon=True).start()
    return {"success": True, "enabled": payload.enabled}

@app.get("/api/lock")
async def get_lock_endpoint():
    return {
        "locked": is_upload_locked(),
        "max_uploads": get_max_ai_uploads(),
        "uploaded_count": get_history_processed_count(),
        "server_uploaded_count": REMOTE_AI_RESULTS_COUNT
    }

@app.post("/api/lock")
async def set_lock_endpoint(payload: LockPayload):
    save_setting("UPLOAD_LOCKED", "true" if payload.locked else "false")
    if payload.max_uploads is not None:
        save_setting("MAX_AI_UPLOADS", max(0, payload.max_uploads))
    logger.info(f"[CANDADO] 🔒 Estado actualizado: Bloqueado={payload.locked}, Límite={payload.max_uploads}")
    broadcast_queue_update()
    return {
        "success": True,
        "locked": is_upload_locked(),
        "max_uploads": get_max_ai_uploads(),
        "message": "Candado de subida IA actualizado exitosamente."
    }

@app.get("/api/config")
async def get_config():
    autostart_active = check_autostart_status()
    rclone_exe = get_setting("RCLONE_EXE", r"C:\rclone\rclone.exe")
    rclone_ok = os.path.exists(rclone_exe) or bool(shutil.which("rclone"))

    return {
        "receiver_port": int(get_setting("RECEIVER_PORT", 8080)),
        "dashboard_port": int(get_setting("DASHBOARD_PORT", 5050)),
        "input_dir": get_setting("INPUT_DIR", r"D:\server"),
        "output_dir": get_setting("OUTPUT_DIR", r"D:\clasificados"),
        "tiff_download_dir": get_setting("TIFF_DOWNLOAD_DIR", r"D:\tiff"),
        "stability_seconds": int(get_setting("STABILITY_SECONDS", 30)),
        "rclone_exe": rclone_exe,
        "rclone_remote": get_setting("RCLONE_REMOTE", "idrive:analitik/lab2/resultados"),
        "rclone_results_remote": get_setting("RCLONE_RESULTS_REMOTE", "bioscan:resultados_IA"),
        "rclone_scanner_remote": get_setting("RCLONE_SCANNER_REMOTE", "bioscan:imagenes_escaner"),
        "rclone_analyzed_remote": get_setting("RCLONE_ANALYZED_REMOTE", "bioscan:imagenes_analizadas"),
        "auto_download_tiffs": is_auto_download_enabled(),
        "download_interval_seconds": int(get_setting("DOWNLOAD_INTERVAL_SECONDS", 45)),
        "bridge_db_path": get_setting("BRIDGE_DB_PATH", "scans_db.sqlite"),
        "vips_bin": get_setting("VIPS_BIN", r"C:\vips\bin"),
        "retention_days": int(get_setting("RETENTION_DAYS", 30)),
        "autostart": autostart_active,
        "upload_locked": is_upload_locked(),
        "max_ai_uploads": get_max_ai_uploads(),
        "tzc_frame_width": int(get_setting("TZC_FRAME_WIDTH", 7168)),
        "tzc_frame_height": int(get_setting("TZC_FRAME_HEIGHT", 7168)),
        "tzc_cell_frame_size": int(get_setting("TZC_CELL_FRAME_SIZE", 256)),
        "frame_width": int(get_setting("FRAME_WIDTH", 256)),
        "frame_height": int(get_setting("FRAME_HEIGHT", 256)),
        "vips_ok": PYVIPS_LOADED,
        "vips_version": VIPS_VERSION,
        "rclone_ok": rclone_ok
    }

@app.post("/api/config")
async def update_config(payload: ConfigPayload):
    save_setting("RECEIVER_PORT", payload.receiver_port)
    save_setting("DASHBOARD_PORT", payload.dashboard_port)
    save_setting("INPUT_DIR", payload.input_dir)
    save_setting("OUTPUT_DIR", payload.output_dir)
    if payload.tiff_download_dir:
        save_setting("TIFF_DOWNLOAD_DIR", payload.tiff_download_dir)
    save_setting("STABILITY_SECONDS", payload.stability_seconds)
    save_setting("RCLONE_EXE", payload.rclone_exe)
    save_setting("RCLONE_REMOTE", payload.rclone_remote)
    if payload.rclone_results_remote:
        save_setting("RCLONE_RESULTS_REMOTE", payload.rclone_results_remote)
    if payload.rclone_scanner_remote:
        save_setting("RCLONE_SCANNER_REMOTE", payload.rclone_scanner_remote)
    if payload.rclone_analyzed_remote:
        save_setting("RCLONE_ANALYZED_REMOTE", payload.rclone_analyzed_remote)
    if payload.auto_download_tiffs is not None:
        save_setting("AUTO_DOWNLOAD_TIFFS", "true" if payload.auto_download_tiffs else "false")
    if payload.download_interval_seconds is not None:
        save_setting("DOWNLOAD_INTERVAL_SECONDS", max(15, payload.download_interval_seconds))
    if payload.bridge_db_path:
        save_setting("BRIDGE_DB_PATH", payload.bridge_db_path)
    save_setting("VIPS_BIN", payload.vips_bin)
    save_setting("RETENTION_DAYS", payload.retention_days)
    if payload.upload_locked is not None:
        save_setting("UPLOAD_LOCKED", "true" if payload.upload_locked else "false")
    if payload.max_ai_uploads is not None:
        save_setting("MAX_AI_UPLOADS", payload.max_ai_uploads)
    if payload.tzc_frame_width is not None:
        save_setting("TZC_FRAME_WIDTH", payload.tzc_frame_width)
    if payload.tzc_frame_height is not None:
        save_setting("TZC_FRAME_HEIGHT", payload.tzc_frame_height)
    if payload.tzc_cell_frame_size is not None:
        save_setting("TZC_CELL_FRAME_SIZE", payload.tzc_cell_frame_size)
    if payload.frame_width is not None:
        save_setting("FRAME_WIDTH", payload.frame_width)
    if payload.frame_height is not None:
        save_setting("FRAME_HEIGHT", payload.frame_height)

    set_autostart(payload.autostart)
    update_downloader_state()
    return {"success": True, "message": "Configuración guardada exitosamente."}

@app.post("/api/scan")
async def trigger_scan():
    logger.info("[ORQUESTADOR] 🔎 Escaneo manual de carpetas, descargas TIFF y servidor solicitado.")
    threading.Thread(target=download_pending_tiffs_once, kwargs={"manual": True}, daemon=True).start()
    threading.Thread(target=fetch_remote_ai_results_count, daemon=True).start()
    cleanup_input_server_folder(force=True)
    broadcast_queue_update()
    return {"success": True, "message": "Escaneo de descargas TIFF, carpetas locales y servidor iniciado."}

@app.post("/api/retry/{sample_name}")
async def retry_sample(sample_name: str):
    with samples_lock:
        if sample_name in samples_state:
            samples_state[sample_name]["retries"] = 0
            samples_state[sample_name]["status"] = "QUEUED"
            samples_state[sample_name]["error"] = None
            samples_state[sample_name]["progress_pct"] = 0
            broadcast_queue_update()
    logger.info(f"[ORQUESTADOR] 🔄 Muestra {sample_name} re-encolada para procesamiento.")
    return {"success": True, "message": f"Muestra {sample_name} re-encolada."}

@app.post("/api/open-folder/{sample_name}")
@app.post("/api/open_folder/{sample_name}")
async def open_folder(sample_name: str):
    output_dir = get_setting("OUTPUT_DIR", r"D:\clasificados")
    folder_path = os.path.join(output_dir, sample_name)
    if not os.path.exists(folder_path):
        input_dir = get_setting("INPUT_DIR", r"D:\server")
        folder_path = os.path.join(input_dir, sample_name)
    if os.path.exists(folder_path):
        subprocess.Popen(f'explorer "{folder_path}"')
        return {"success": True}
    return {"success": False, "message": "Carpeta no encontrada"}

@app.post("/api/autostart")
async def set_autostart_endpoint(payload: AutoStartPayload):
    ok = set_autostart(payload.enabled)
    return {"success": ok, "message": "Autoarranque actualizado"}

@app.websocket("/ws/logs")
async def websocket_logs(websocket: WebSocket):
    await websocket.accept()
    with ws_lock:
        connected_websockets.add(websocket)
    for log_item in list(log_history):
        await websocket.send_json(log_item)

    status = {
        "http_port": get_setting("RECEIVER_PORT", 8080),
        "vips_ok": PYVIPS_LOADED,
        "vips_version": VIPS_VERSION,
        "rclone_ok": os.path.exists(get_setting("RCLONE_EXE", r"C:\rclone\rclone.exe")) or bool(shutil.which("rclone")),
        "autostart": check_autostart_status()
    }
    await websocket.send_json({"type": "status_update", "status": status})

    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        with ws_lock:
            connected_websockets.discard(websocket)

# ==============================================================================
# AUTOARRANQUE EN REGISTRO DE WINDOWS Y ARRANQUE DE SERVICIOS
# ==============================================================================
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "AnalitikAIServerSync"

def check_autostart_status() -> bool:
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ)
        winreg.QueryValueEx(key, APP_NAME)
        winreg.CloseKey(key)
        return True
    except Exception:
        return False

def set_autostart(enabled: bool) -> bool:
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_ALL_ACCESS)
        if enabled:
            exe_path = sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(__file__)
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{exe_path}"')
            logger.info(f"[SISTEMA] Autoarranque habilitado en registro: {exe_path}")
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except Exception:
                pass
            logger.info("[SISTEMA] Autoarranque deshabilitado.")
        winreg.CloseKey(key)
        return True
    except Exception as e:
        logger.error(f"[SISTEMA] Error modificando autoarranque: {e}")
        return False

def safe_makedirs(path: str) -> bool:
    try:
        if path:
            os.makedirs(path, exist_ok=True)
            return True
    except Exception as e:
        logger.warning(f"[SISTEMA] Aviso: No se pudo crear {path} (¿Unidad inaccesible?): {e}")
    return False

def run_http_server():
    port = int(get_setting("RECEIVER_PORT", 8080))
    input_dir = get_setting("INPUT_DIR", r"D:\server")
    safe_makedirs(input_dir)
    try:
        server = ThreadedHTTPServer(("", port), AIReceiverHandler)
        logger.info(f"--- RECEPTOR IA V15 EN PUERTO {port} (DIR: {input_dir}) ---")
        server.serve_forever()
    except Exception as e:
        logger.error(f"[RECEPTOR] Error al iniciar servidor HTTP en puerto {port}: {e}")

def run_uvicorn():
    import uvicorn
    import webbrowser
    dashboard_port = int(get_setting("DASHBOARD_PORT", 5050))
    url = f"http://localhost:{dashboard_port}"
    logger.info(f"--- DASHBOARD WEB DISPONIBLE EN: {url} ---")

    def launch_browser():
        time.sleep(1.2)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=launch_browser, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=dashboard_port, log_config=None, access_log=False)

if __name__ == "__main__":
    safe_makedirs(get_setting("INPUT_DIR", r"D:\server"))
    safe_makedirs(get_setting("OUTPUT_DIR", r"D:\clasificados"))
    safe_makedirs(get_setting("TIFF_DOWNLOAD_DIR", r"D:\tiff"))

    update_downloader_state()

    threading.Thread(target=run_http_server, daemon=True).start()
    threading.Thread(target=worker_pipeline_loop, daemon=True).start()
    threading.Thread(target=background_tiff_downloader_loop, daemon=True).start()
    threading.Thread(target=background_remote_results_poller, daemon=True).start()

    run_uvicorn()
