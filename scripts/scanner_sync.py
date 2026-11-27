import os
import sys


class NullWriter:
    def write(self, s):
        pass

    def flush(self):
        pass

    def isatty(self):
        return False


if sys.stdout is None:
    sys.stdout = NullWriter()
if sys.stderr is None:
    sys.stderr = NullWriter()

import io
import time
import shutil
import subprocess
import logging
import configparser
import threading
import webbrowser
import re
from collections import deque
from typing import Optional, List, Dict, Any

from fastapi import FastAPI, HTTPException, Body, Response, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn
from PIL import Image


def get_base_path() -> str:
    """Obtiene la ruta base donde se está ejecutando el script o el .exe"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def get_bundle_dir() -> str:
    """Obtiene la ruta de recursos internos empaquetados por PyInstaller"""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


base_path = get_base_path()
bundle_dir = get_bundle_dir()

log_history = deque(maxlen=300)


class WebLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            log_history.append(msg)
        except Exception:
            pass


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
web_handler = WebLogHandler()
web_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logging.getLogger().addHandler(web_handler)

config_file = os.path.join(base_path, "config.ini")
config = configparser.ConfigParser(interpolation=None, strict=False)
config_lock = threading.RLock()

IGNORED_FOLDERS = {"focusframe", "saveframes"}


def safe_rmtree(path: str):
    """Elimina directorio recursivamente asegurando permisos de escritura."""
    def on_err(func, p, exc_info):
        import stat
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    shutil.rmtree(path, onerror=on_err)


def load_or_create_config() -> configparser.ConfigParser:
    global config
    with config_lock:
        cfg = configparser.ConfigParser(interpolation=None, strict=False)
        if not os.path.exists(config_file):
            logging.info(f"Creando archivo de configuración inicial en: {config_file}")
            cfg["SCANNER"] = {
                "RCLONE_EXE": r"C:\rclone\rclone.exe",
                "RCLONE_REMOTE": "bioscan",
                "UPLOAD_PREFIX": "imagenes_escaner",
                "NO_AI_FOLDER": "imagenes_analizadas",
                "NO_AI_PREFIX": "CP-",
                "SOURCE_DIR": r"D:\picture",
                "UPLOAD_DIR": r"D:\upload",
                "ARCHIVE_DIR": r"D:\archive",
                "CHECK_INTERVAL": "30",
                "CLEANUP_DAYS": "30",
                "SERVER_HOST": "0.0.0.0",
                "SERVER_PORT": "5000",
                "AUTO_OPEN_BROWSER": "true",
                "TRANSFER_MODE": "move",
                "AI_RESULTS_PATH": "bioscan:imagenes_analizadas",
            }
            with open(config_file, "w", encoding="utf-8") as f:
                cfg.write(f)
        else:
            cfg.read(config_file, encoding="utf-8")
            if "SCANNER" not in cfg:
                cfg["SCANNER"] = {}
            # Asegurar que las nuevas llaves de filtro existan en configuraciones previas
            changed = False
            if "NO_AI_FOLDER" not in cfg["SCANNER"]:
                cfg["SCANNER"]["NO_AI_FOLDER"] = "imagenes_analizadas"
                changed = True
            if "NO_AI_PREFIX" not in cfg["SCANNER"]:
                cfg["SCANNER"]["NO_AI_PREFIX"] = "CP-"
                changed = True
            if changed:
                try:
                    with open(config_file, "w", encoding="utf-8") as f:
                        cfg.write(f)
                except Exception:
                    pass
        config = cfg
        return cfg


ai_results_cache: Dict[str, Any] = {
    "count": None,
    "last_checked": 0,
    "error": None,
    "is_checking": False,
}


def _bg_check_ai_results():
    if ai_results_cache.get("is_checking"):
        return
    ai_results_cache["is_checking"] = True
    try:
        settings = get_current_settings()
        raw_path = settings.get("ai_results_path", "").strip()
        if not raw_path:
            ai_results_cache["count"] = None
            ai_results_cache["error"] = "No configurado"
            ai_results_cache["last_checked"] = time.time()
            return

        # Verificar si es una ruta de rclone (contiene ':' y no es unidad de Windows como C:\)
        if ":" in raw_path and not re.match(r"^[a-zA-Z]:[\\/]", raw_path):
            parts = raw_path.split(":", 1)
            remote_name = parts[0].strip()
            clean_subpath = parts[1].strip().lstrip("/\\")
            ai_path = f"{remote_name}:{clean_subpath}"
            rclone_exe = settings.get("rclone_exe", r"C:\rclone\rclone.exe")
            if not os.path.exists(rclone_exe):
                ai_results_cache["error"] = f"Rclone no encontrado en {rclone_exe}"
                ai_results_cache["last_checked"] = time.time()
                return
            cmd = [
                rclone_exe,
                "lsf",
                ai_path,
                "--dirs-only",
                "--max-depth",
                "1",
                "--timeout",
                "10s",
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
            if proc.returncode == 0:
                folders = [
                    line.strip().rstrip("/")
                    for line in proc.stdout.splitlines()
                    if line.strip()
                ]
                ai_results_cache["count"] = len(folders)
                ai_results_cache["error"] = None
            else:
                err_msg = (proc.stderr or "").strip()[:100]
                ai_results_cache["error"] = f"Error rclone ({proc.returncode}): {err_msg}"
        else:
            if os.path.exists(raw_path):
                folders = [
                    d
                    for d in os.listdir(raw_path)
                    if os.path.isdir(os.path.join(raw_path, d))
                ]
                ai_results_cache["count"] = len(folders)
                ai_results_cache["error"] = None
            else:
                ai_results_cache["error"] = "Ruta no encontrada"
        ai_results_cache["last_checked"] = time.time()
    except Exception as e:
        ai_results_cache["error"] = str(e)
        ai_results_cache["last_checked"] = time.time()
    finally:
        ai_results_cache["is_checking"] = False


def fetch_ai_results_count(force: bool = False) -> Optional[int]:
    """Retorna el conteo en caché e inicia actualización en segundo plano sin congelar FastAPI."""
    now = time.time()
    if force or (now - ai_results_cache.get("last_checked", 0) > 30):
        if not ai_results_cache.get("is_checking"):
            threading.Thread(target=_bg_check_ai_results, daemon=True).start()
    return ai_results_cache.get("count")


def resolve_directory(configured_path: str, fallback_dirname: str) -> tuple[str, bool]:
    """
    Verifica si la unidad del directorio configurado existe.
    Si la unidad no existe (por ejemplo D:\\ en entorno de desarrollo),
    usa una carpeta local ./dev_storage/{fallback_dirname} para evitar errores.
    """
    drive, _ = os.path.splitdrive(configured_path)
    if drive and not os.path.exists(drive + "\\"):
        fallback_root = os.path.join(os.path.dirname(base_path), "dev_storage")
        target_dir = os.path.join(fallback_root, fallback_dirname)
        os.makedirs(target_dir, exist_ok=True)
        return target_dir, True
    try:
        os.makedirs(configured_path, exist_ok=True)
        return configured_path, False
    except Exception as e:
        logging.warning(f"No se pudo crear {configured_path}: {e}. Usando local.")
        fallback_root = os.path.join(os.path.dirname(base_path), "dev_storage")
        target_dir = os.path.join(fallback_root, fallback_dirname)
        os.makedirs(target_dir, exist_ok=True)
        return target_dir, True


def get_current_settings() -> Dict[str, Any]:
    cfg = load_or_create_config()
    raw_source = cfg.get("SCANNER", "SOURCE_DIR", raw=True, fallback=r"D:\picture")
    raw_upload = cfg.get("SCANNER", "UPLOAD_DIR", raw=True, fallback=r"D:\upload")
    raw_archive = cfg.get("SCANNER", "ARCHIVE_DIR", raw=True, fallback=r"D:\archive")

    source_dir, fb1 = resolve_directory(raw_source, "picture")
    upload_dir, fb2 = resolve_directory(raw_upload, "upload")
    archive_dir, fb3 = resolve_directory(raw_archive, "archive")

    if fb1:
        project_root = os.path.dirname(base_path)
        sample_dir = os.path.join(project_root, "Gabrieu_Peret_Fawsfino")
        dest_sample = os.path.join(source_dir, "Gabrieu_Peret_Fawsfino")
        if os.path.exists(sample_dir) and not os.path.exists(dest_sample):
            try:
                subprocess.run(
                    f'cmd /c mklink /J "{dest_sample}" "{sample_dir}"',
                    shell=True,
                    check=True,
                )
            except Exception:
                pass

    return {
        "rclone_exe": cfg.get("SCANNER", "RCLONE_EXE", raw=True, fallback=r"C:\rclone\rclone.exe"),
        "rclone_remote": cfg.get("SCANNER", "RCLONE_REMOTE", raw=True, fallback="bioscan"),
        "upload_prefix": cfg.get("SCANNER", "UPLOAD_PREFIX", raw=True, fallback="imagenes_escaner"),
        "no_ai_folder": cfg.get("SCANNER", "NO_AI_FOLDER", raw=True, fallback="imagenes_analizadas"),
        "no_ai_prefix": cfg.get("SCANNER", "NO_AI_PREFIX", raw=True, fallback="CP-"),
        "source_dir": source_dir,
        "upload_dir": upload_dir,
        "archive_dir": archive_dir,
        "raw_source_dir": raw_source,
        "raw_upload_dir": raw_upload,
        "raw_archive_dir": raw_archive,
        "is_fallback_mode": fb1 or fb2 or fb3,
        "check_interval": int(cfg.get("SCANNER", "CHECK_INTERVAL", raw=True, fallback="30")),
        "cleanup_days": int(cfg.get("SCANNER", "CLEANUP_DAYS", raw=True, fallback="30")),
        "server_host": cfg.get("SCANNER", "SERVER_HOST", raw=True, fallback="0.0.0.0"),
        "server_port": int(cfg.get("SCANNER", "SERVER_PORT", raw=True, fallback="5000")),
        "auto_open_browser": str(cfg.get("SCANNER", "AUTO_OPEN_BROWSER", raw=True, fallback="true")).lower() == "true",
        "transfer_mode": str(cfg.get("SCANNER", "TRANSFER_MODE", raw=True, fallback="move")).lower(),
        "ai_results_path": cfg.get("SCANNER", "AI_RESULTS_PATH", raw=True, fallback="bioscan:imagenes_analizadas"),
    }


def is_no_ai_scan(folder_name: str, no_ai_prefix: str = "CP-") -> bool:
    """
    Determina si la imagen NO lleva análisis de IA según su prefijo (por defecto inicia con CP- o CP).
    Soporta múltiples prefijos separados por coma (ej. 'CP-,SIN_IA-').
    """
    if not folder_name or not no_ai_prefix:
        return False
    name_upper = folder_name.strip().upper()
    raw_prefixes = [p.strip().upper() for p in no_ai_prefix.split(",") if p.strip()]
    for prefix in raw_prefixes:
        if name_upper.startswith(prefix):
            return True
        # Si el prefijo configurado es CP- (o CP), aceptar también variantes como CP_ o CP seguido de dígito
        if prefix in ("CP-", "CP") and re.match(r"^CP[-_\s\d]", name_upper):
            return True
    return False


def build_rclone_dest(rclone_remote: str, target_folder: str, folder_name: str = "") -> str:
    """
    Construye la ruta remota de rclone garantizando el formato 'remoto:carpeta/subcarpeta'.
    Soporta rclone_remote como 'bioscan', 'bioscan:' o 'bioscan:subruta'.
    """
    remote_clean = (rclone_remote or "bioscan").strip()
    folder_clean = (target_folder or "").strip().strip("/\\")

    if ":" in folder_clean:
        r_name, r_sub = folder_clean.split(":", 1)
        base = f"{r_name.strip()}:{r_sub.strip('/\\')}"
    elif ":" in remote_clean:
        r_name, r_sub = remote_clean.split(":", 1)
        r_sub = r_sub.strip("/\\")
        if r_sub and folder_clean:
            base = f"{r_name.strip()}:{r_sub}/{folder_clean}"
        elif r_sub:
            base = f"{r_name.strip()}:{r_sub}"
        else:
            base = f"{r_name.strip()}:{folder_clean}"
    else:
        base = f"{remote_clean}:{folder_clean}"

    if folder_name:
        fn_clean = folder_name.strip().strip("/\\")
        if base.endswith(":"):
            dest = f"{base}{fn_clean}"
        else:
            dest = f"{base}/{fn_clean}"
    else:
        dest = base

    if ":" in dest:
        r_name, r_path = dest.split(":", 1)
        clean_path = re.sub(r"/+", "/", r_path).lstrip("/")
        return f"{r_name}:{clean_path}"
    return dest


def get_scan_route_info(folder_name: str, settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Calcula la ruta destino en el remoto para una carpeta según el filtro de IA:
    - Si inicia con CP- (no_ai_prefix) -> va directo a <rclone_remote>:<no_ai_folder> (ej. bioscan:imagenes_analizadas)
    - Si NO inicia con CP- (ej. A-, D-, etc.) -> va a <rclone_remote>:<upload_prefix> (ej. bioscan:imagenes_escaner)
    """
    if settings is None:
        settings = get_current_settings()
    rclone_remote = settings.get("rclone_remote", "bioscan")
    ai_folder = settings.get("upload_prefix", "imagenes_escaner")
    no_ai_folder = settings.get("no_ai_folder", "imagenes_analizadas")
    no_ai_prefix = settings.get("no_ai_prefix", "CP-")

    no_ai = is_no_ai_scan(folder_name, no_ai_prefix)
    target_folder = no_ai_folder if no_ai else ai_folder
    base_remote_path = build_rclone_dest(rclone_remote, target_folder, "")
    dest_remote_path = build_rclone_dest(rclone_remote, target_folder, folder_name)

    return {
        "requires_ai": not no_ai,
        "route_type": "no_ai" if no_ai else "ai",
        "route_label": "Directo (Sin IA)" if no_ai else "Con Análisis IA",
        "target_folder": target_folder,
        "base_remote_path": base_remote_path,
        "dest_remote_path": dest_remote_path,
    }


def get_dir_size(path: str) -> int:
    """Calcula el tamaño total recursivo de un directorio."""
    total_size = 0
    if not os.path.exists(path):
        return 0
    for dirpath, _, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                try:
                    total_size += os.path.getsize(fp)
                except OSError:
                    pass
    return total_size


def format_bytes(size_bytes: int) -> str:
    """Formatea bytes a formato legible (KB, MB, GB)."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1048576:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1073741824:
        return f"{size_bytes / 1048576:.1f} MB"
    else:
        return f"{size_bytes / 1073741824:.2f} GB"


def parse_slide_info(folder_path: str) -> Dict[str, str]:
    """Lee y parsea slideInfo.txt si existe dentro del escaneo."""
    info_path = os.path.join(folder_path, "slideInfo.txt")
    data: Dict[str, str] = {}
    if os.path.exists(info_path):
        try:
            with open(info_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if "=" in line:
                        k, v = line.split("=", 1)
                        data[k.strip()] = v.strip()
        except Exception:
            pass
    return data


upload_status: Dict[str, Any] = {
    "is_running": False,
    "current_item": None,
    "last_upload_time": None,
    "total_uploaded": 0,
}


def cleanup_old_scans():
    """Elimina las carpetas de escaneos archivados con más de 30 días."""
    settings = get_current_settings()
    archive_dir = settings["archive_dir"]
    cleanup_days = settings["cleanup_days"]
    if not os.path.exists(archive_dir):
        return 0

    cutoff_time = time.time() - (cleanup_days * 86400)
    cleaned_count = 0
    try:
        for item_name in os.listdir(archive_dir):
            if item_name.lower() in IGNORED_FOLDERS:
                continue
            item_path = os.path.join(archive_dir, item_name)
            if os.path.isdir(item_path):
                mtime = os.path.getmtime(item_path)
                if mtime < cutoff_time:
                    try:
                        logging.info(
                            f"Limpieza: Eliminando escaneo antiguo (> {cleanup_days} días): {item_name}"
                        )
                        safe_rmtree(item_path)
                        cleaned_count += 1
                    except Exception as e:
                        logging.error(f"Error al limpiar {item_name}: {e}")
    except Exception as e:
        logging.error(f"Error recorriendo {archive_dir} para limpieza: {e}")
    return cleaned_count


def upload_folder_rclone(folder_name: str) -> bool:
    """Ejecuta rclone copy para subir una carpeta desde UPLOAD_DIR al remoto según el filtro de IA."""
    settings = get_current_settings()
    rclone_exe = settings["rclone_exe"]
    upload_dir = settings["upload_dir"]
    archive_dir = settings["archive_dir"]

    folder_path = os.path.join(upload_dir, folder_name)
    if not os.path.exists(folder_path):
        logging.error(f"Carpeta no encontrada en cola de subida: {folder_path}")
        return False

    route_info = get_scan_route_info(folder_name, settings)
    dest_remote_path = route_info["dest_remote_path"]
    route_label = route_info["route_label"]

    logging.info(
        f"Iniciando subida [{route_label}] de '{folder_name}' hacia '{dest_remote_path}'..."
    )
    upload_status["current_item"] = folder_name

    rclone_cmd = [
        rclone_exe,
        "copy",
        folder_path,
        dest_remote_path,
        "--stats",
        "2s",
        "--transfers",
        "2",
        "--checkers",
        "2",
        "--retries",
        "3",
        "--timeout",
        "60s",
        "--no-check-certificate",
    ]

    try:
        proc = subprocess.Popen(
            rclone_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.stdout:
            for line in proc.stdout:
                line_clean = line.strip()
                if line_clean:
                    logging.info(f"[Rclone] {line_clean}")
        proc.wait()

        if proc.returncode != 0:
            logging.error(
                f"Rclone finalizó con código de error {proc.returncode} al subir {folder_name}"
            )
            upload_status["current_item"] = None
            return False

        logging.info(
            f"Subida exitosa de '{folder_name}' a '{dest_remote_path}' ({route_label}). Moviendo a archivo histórico ({archive_dir})..."
        )
        dest_archive_path = os.path.join(archive_dir, folder_name)
        if os.path.exists(dest_archive_path):
            safe_rmtree(dest_archive_path)
        shutil.move(folder_path, dest_archive_path)
        logging.info(f"Movido exitosamente a archivo: {dest_archive_path}")

        upload_status["total_uploaded"] += 1
        upload_status["last_upload_time"] = time.time()
        upload_status["current_item"] = None
        return True
    except FileNotFoundError:
        logging.error(f"No se encontró el ejecutable de Rclone en: {rclone_exe}")
        upload_status["current_item"] = None
        return False
    except Exception as e:
        logging.error(f"Error inesperado al subir {folder_name}: {e}")
        upload_status["current_item"] = None
        return False


def background_upload_worker():
    """Hilo de fondo que procesa carpetas en UPLOAD_DIR y ejecuta la limpieza."""
    logging.info("Worker de subida en segundo plano iniciado.")
    upload_status["is_running"] = True
    while True:
        try:
            settings = get_current_settings()
            upload_dir = settings["upload_dir"]
            check_interval = settings["check_interval"]

            if os.path.exists(upload_dir):
                pending_uploads = [
                    d
                    for d in os.listdir(upload_dir)
                    if os.path.isdir(os.path.join(upload_dir, d))
                    and d.lower() not in IGNORED_FOLDERS
                ]
                for item_name in pending_uploads:
                    upload_folder_rclone(item_name)

            cleanup_old_scans()
        except Exception as e:
            logging.error(f"Error en el ciclo del worker de subida: {e}")

        settings = get_current_settings()
        time.sleep(settings.get("check_interval", 30))


app = FastAPI(title="Analitik Scanner Station API", version="2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", response_class=HTMLResponse)
def serve_index():
    """Sirve la interfaz web HTML."""
    candidates = [
        os.path.join(bundle_dir, "web", "index.html"),
        os.path.join(base_path, "web", "index.html"),
        os.path.join(base_path, "scripts", "web", "index.html"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html"),
    ]
    for web_file in candidates:
        if os.path.exists(web_file):
            with open(web_file, "r", encoding="utf-8") as f:
                return f.read()
    return HTMLResponse(
        "<h2>Error: No se encontró web/index.html</h2>", status_code=500
    )


@app.get("/favicon.ico")
def get_favicon():
    """Retorna favicon SVG para evitar errores 404 en el navegador."""
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
        <rect width="32" height="32" rx="6" fill="#0ea5e9"/>
        <path d="M16 6v14m-5-9h10m-8 13h12" stroke="#ffffff" stroke-width="2.5" stroke-linecap="round"/>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")


def check_scan_stability(
    folder_path: str, min_inactivity_seconds: int = 15
) -> tuple[bool, Optional[str]]:
    """
    Verifica si una carpeta en D:\\picture está siendo activamente escrita por el escáner
    o si sus archivos están bloqueados por el software del escáner.
    Retorna (is_writing: bool, reason: str).
    Si is_writing es True, la carpeta NO DEBE ser movida, renombrada ni secuestrada.
    """
    now = time.time()
    try:
        filenames = os.listdir(folder_path)
    except Exception as e:
        return True, f"Carpeta bloqueada por proceso externo ({e})"

    if not filenames:
        return True, "Carpeta vacía (creada recientemente por el escáner)"

    latest_mtime = 0.0
    tiff_found = False
    tiff_size = 0

    for fname in filenames:
        fpath = os.path.join(folder_path, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            stat = os.stat(fpath)
            if stat.st_mtime > latest_mtime:
                latest_mtime = stat.st_mtime
            if fname.lower().endswith((".tiff", ".tif")):
                tiff_found = True
                tiff_size = stat.st_size
        except OSError as e:
            return True, f"Archivo bloqueado por el escáner ({fname}: {e})"

    time_diff = now - latest_mtime
    if time_diff < min_inactivity_seconds:
        secs_left = int(min_inactivity_seconds - time_diff)
        return (
            True,
            f"Captura en curso (escrito hace {int(time_diff)}s, esperando {secs_left}s)",
        )

    if not tiff_found:
        return True, "Esperando generación del archivo TIFF"

    if tiff_size < 1048576:
        return True, f"Archivo TIFF incompleto ({format_bytes(tiff_size)})"

    for fname in filenames:
        if fname.lower().endswith((".tiff", ".tif")):
            fpath = os.path.join(folder_path, fname)
            try:
                with open(fpath, "r+b"):
                    pass
            except PermissionError:
                return True, f"Archivo en uso por el escáner ({fname})"
            except OSError:
                return True, f"Archivo bloqueado por el escáner ({fname})"

    return False, "Escaneo completo y estable"


@app.get("/api/status")
def get_status():
    """Devuelve el estado del sistema, directorios y contadores."""
    settings = get_current_settings()
    source_dir = settings["source_dir"]
    upload_dir = settings["upload_dir"]
    archive_dir = settings["archive_dir"]

    pending_folders = (
        [
            d
            for d in os.listdir(source_dir)
            if os.path.isdir(os.path.join(source_dir, d))
            and d.lower() not in IGNORED_FOLDERS
        ]
        if os.path.exists(source_dir)
        else []
    )
    pending_count = len(pending_folders)

    upload_count = (
        len(
            [
                d
                for d in os.listdir(upload_dir)
                if os.path.isdir(os.path.join(upload_dir, d))
                and d.lower() not in IGNORED_FOLDERS
            ]
        )
        if os.path.exists(upload_dir)
        else 0
    )

    archive_count = (
        len(
            [
                d
                for d in os.listdir(archive_dir)
                if os.path.isdir(os.path.join(archive_dir, d))
                and d.lower() not in IGNORED_FOLDERS
            ]
        )
        if os.path.exists(archive_dir)
        else 0
    )

    capturing_count = 0
    for pf in pending_folders:
        try:
            is_w, _ = check_scan_stability(os.path.join(source_dir, pf))
            if is_w:
                capturing_count += 1
        except Exception:
            pass

    ai_count = fetch_ai_results_count()

    rclone_remote = settings["rclone_remote"]
    ai_folder = settings["upload_prefix"]
    no_ai_folder = settings["no_ai_folder"]
    no_ai_prefix = settings["no_ai_prefix"]

    return {
        "status": "online",
        "source_dir": source_dir,
        "upload_dir": upload_dir,
        "archive_dir": archive_dir,
        "rclone_remote": rclone_remote,
        "upload_prefix": ai_folder,
        "no_ai_folder": no_ai_folder,
        "no_ai_prefix": no_ai_prefix,
        "ai_dest_preview": build_rclone_dest(rclone_remote, ai_folder, ""),
        "no_ai_dest_preview": build_rclone_dest(rclone_remote, no_ai_folder, ""),
        "rclone_exe": settings["rclone_exe"],
        "rclone_exists": os.path.exists(settings["rclone_exe"]),
        "raw_source_dir": settings["raw_source_dir"],
        "raw_upload_dir": settings["raw_upload_dir"],
        "raw_archive_dir": settings["raw_archive_dir"],
        "is_fallback_mode": settings["is_fallback_mode"],
        "pending_count": pending_count,
        "upload_count": upload_count,
        "archive_count": archive_count,
        "total_in_list": pending_count + upload_count,
        "total_uploaded": max(archive_count, upload_status["total_uploaded"]),
        "capturing_count": capturing_count,
        "ready_count": max(0, pending_count - capturing_count),
        "cleanup_days": settings["cleanup_days"],
        "worker_active": upload_status["is_running"],
        "currently_uploading": upload_status["current_item"],
        "transfer_mode": settings["transfer_mode"],
        "ai_results_path": settings["ai_results_path"],
        "ai_results_count": ai_count,
        "ai_results_error": ai_results_cache.get("error"),
    }


@app.get("/api/scans/pending")
def get_pending_scans():
    """Lista las muestras depositadas por el escáner en SOURCE_DIR (D:\\picture)."""
    settings = get_current_settings()
    source_dir = settings["source_dir"]
    results = []
    if not os.path.exists(source_dir):
        return {"source_dir": source_dir, "scans": [], "writing_count": 0, "ready_count": 0}

    now = time.time()
    try:
        entries = sorted(
            os.listdir(source_dir),
            key=lambda x: os.path.getmtime(os.path.join(source_dir, x))
            if os.path.exists(os.path.join(source_dir, x))
            else 0,
            reverse=True,
        )
    except Exception as e:
        logging.error(f"Error listando {source_dir}: {e}")
        entries = []

    for item_name in entries:
        if item_name.lower() in IGNORED_FOLDERS:
            continue
        item_path = os.path.join(source_dir, item_name)
        if not os.path.isdir(item_path):
            continue

        is_writing, lock_reason = check_scan_stability(item_path)
        tiff_name = None
        tiff_size_bytes = 0
        has_label = False
        has_micro = False

        try:
            folder_files = os.listdir(item_path)
        except Exception:
            folder_files = []

        for f in folder_files:
            lower = f.lower()
            fp = os.path.join(item_path, f)
            if lower.endswith((".tiff", ".tif")):
                tiff_name = f
                try:
                    tiff_size_bytes = os.path.getsize(fp)
                except OSError:
                    tiff_size_bytes = 0
            elif "label" in lower and lower.endswith((".bmp", ".png", ".jpg", ".jpeg")):
                has_label = True
            elif "micro" in lower and lower.endswith((".bmp", ".png", ".jpg", ".jpeg")):
                has_micro = True

        slide_info = parse_slide_info(item_path)
        try:
            stat_info = os.stat(item_path)
            mtime = stat_info.st_mtime
            ctime = getattr(stat_info, "st_ctime", mtime)
        except OSError:
            mtime = now
            ctime = now

        mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
        folder_age = max(0, int(now - min(mtime, ctime)))
        is_stuck = (tiff_name is None or tiff_size_bytes < 1048576) and folder_age >= 300
        can_delete = is_stuck or len(folder_files) == 0
        seconds_until_delete = (
            max(0, 300 - folder_age)
            if (tiff_name is None or tiff_size_bytes < 1048576)
            else 0
        )

        route_info = get_scan_route_info(item_name, settings)

        results.append(
            {
                "name": item_name,
                "tiff_name": tiff_name,
                "tiff_size_bytes": tiff_size_bytes,
                "tiff_size_formatted": format_bytes(tiff_size_bytes),
                "has_label": has_label,
                "has_micro": has_micro,
                "slide_info": slide_info,
                "mtime": mtime,
                "mtime_formatted": mtime_str,
                "folder_age": folder_age,
                "is_stuck": is_stuck,
                "can_delete": can_delete,
                "seconds_until_delete": seconds_until_delete,
                "is_writing": is_writing,
                "lock_reason": lock_reason,
                **route_info,
            }
        )

    writing_count = sum(1 for s in results if s["is_writing"])
    return {
        "source_dir": source_dir,
        "scans": results,
        "writing_count": writing_count,
        "ready_count": len(results) - writing_count,
    }


class DeleteScanPayload(BaseModel):
    folder_name: str


@app.post("/api/scans/delete")
def delete_scan_folder(payload: DeleteScanPayload):
    """
    Elimina una carpeta de escaneo atascada o vacía en SOURCE_DIR (D:\\picture).
    Habilitado para carpetas sin imagen generada tras 5 minutos o vacías.
    """
    settings = get_current_settings()
    source_dir = settings["source_dir"]
    folder_name = payload.folder_name.strip()

    if not folder_name:
        raise HTTPException(status_code=400, detail="Nombre de carpeta no especificado.")
    if folder_name.lower() in IGNORED_FOLDERS:
        raise HTTPException(
            status_code=400, detail="No se permite eliminar esta carpeta del sistema."
        )

    folder_path = os.path.join(source_dir, folder_name)
    if not os.path.exists(folder_path):
        raise HTTPException(
            status_code=404, detail=f"No se encontró la carpeta: {folder_name}"
        )

    try:
        logging.info(
            f"Eliminando carpeta de escaneo por solicitud del usuario: {folder_path}"
        )
        safe_rmtree(folder_path)
        return {
            "success": True,
            "message": f"Registro y carpeta '{folder_name}' eliminados correctamente.",
        }
    except Exception as e:
        logging.error(f"Error al eliminar carpeta {folder_name}: {e}")
        raise HTTPException(
            status_code=500, detail=f"No se pudo eliminar la carpeta: {e}"
        )


@app.get("/api/image/{folder_name}/{img_type}")
def get_slide_image(folder_name: str, img_type: str):
    """
    Entrega la imagen solicitada (label o micro) convertida a PNG para
    máxima compatibilidad y velocidad en navegadores web.
    """
    settings = get_current_settings()
    target_folder = None
    for d in [settings["source_dir"], settings["upload_dir"], settings["archive_dir"]]:
        candidate = os.path.join(d, folder_name)
        if os.path.exists(candidate):
            target_folder = candidate
            break

    if not target_folder:
        raise HTTPException(status_code=404, detail="Carpeta no encontrada")

    img_path = None
    if img_type == "label":
        candidate = os.path.join(target_folder, "label.bmp")
        if os.path.exists(candidate):
            img_path = candidate
    elif img_type == "micro":
        for f in os.listdir(target_folder):
            lower = f.lower()
            if "micro" in lower and lower.endswith((".bmp", ".png", ".jpg", ".jpeg")):
                img_path = os.path.join(target_folder, f)
                break

    if not img_path or not os.path.exists(img_path):
        raise HTTPException(status_code=404, detail="Imagen no encontrada")

    try:
        with Image.open(img_path) as im:
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            buf.seek(0)
            return Response(content=buf.getvalue(), media_type="image/png")
    except (PermissionError, OSError):
        raise HTTPException(
            status_code=503, detail="Imagen en captura por el escáner"
        )
    except Exception as e:
        logging.error(f"Error procesando imagen {img_path}: {e}")
        raise HTTPException(status_code=500, detail="Error leyendo imagen")


class ConfirmScanPayload(BaseModel):
    current_name: str
    new_name: str
    rename_tiff: bool = True
    update_metadata: bool = True


@app.post("/api/scans/confirm")
def confirm_and_rename_scan(payload: ConfirmScanPayload):
    """
    Valida y renombra la muestra:
    1. Renombra el archivo .tiff interno si se solicita.
    2. Actualiza Filename en slideInfo.txt.
    3. Mueve la carpeta completa renombrada a D:\\upload.
    """
    settings = get_current_settings()
    source_dir = settings["source_dir"]
    upload_dir = settings["upload_dir"]

    current_name = payload.current_name.strip()
    new_name = payload.new_name.strip().replace(" ", "_")

    if not new_name:
        raise HTTPException(
            status_code=400, detail="El nuevo nombre no puede estar vacío"
        )
    if re.search(r'[\\/:*?"<>|]', new_name):
        raise HTTPException(
            status_code=400,
            detail='El nombre contiene caracteres prohibidos en Windows (\\ / : * ? " < > |)',
        )

    src_folder = os.path.join(source_dir, current_name)
    if not os.path.exists(src_folder):
        raise HTTPException(
            status_code=404, detail=f"No se encontró la carpeta original: {current_name}"
        )

    is_writing, lock_reason = check_scan_stability(src_folder)
    if is_writing:
        logging.warning(f"Rechazando confirmación de '{current_name}': {lock_reason}")
        raise HTTPException(
            status_code=409,
            detail=f"La laminilla aún está siendo capturada por el escáner ({lock_reason}). Espere a que finalice la captura antes de procesarla.",
        )

    dest_folder = os.path.join(upload_dir, new_name)
    if os.path.exists(dest_folder):
        raise HTTPException(
            status_code=400,
            detail=f"Ya existe una carpeta con el nombre '{new_name}' en la cola de subida.",
        )

    transfer_mode = settings.get("transfer_mode", "move")
    route_info = get_scan_route_info(new_name, settings)

    try:
        logging.info(
            f"Confirmando muestra: '{current_name}' -> '{new_name}' (Modo: {transfer_mode}, Destino: {route_info['dest_remote_path']} [{route_info['route_label']}])..."
        )
        if transfer_mode == "copy":
            logging.info(f"Modo Copiar: Clonando '{current_name}'...")
            shutil.copytree(src_folder, dest_folder)
            if payload.rename_tiff:
                for f in os.listdir(dest_folder):
                    if f.lower().endswith((".tiff", ".tif")):
                        old_tiff = os.path.join(dest_folder, f)
                        _, ext = os.path.splitext(f)
                        new_tiff = os.path.join(dest_folder, f"{new_name}{ext}")
                        if old_tiff != new_tiff:
                            if os.path.exists(new_tiff):
                                os.remove(new_tiff)
                            os.rename(old_tiff, new_tiff)
                            logging.info(
                                f"Archivo TIFF interno renombrado en cola: {f} -> {new_name}{ext}"
                            )
                        break

            if payload.update_metadata:
                info_file = os.path.join(dest_folder, "slideInfo.txt")
                if os.path.exists(info_file):
                    try:
                        with open(info_file, "r", encoding="utf-8", errors="ignore") as f:
                            lines = f.readlines()
                        updated_lines = []
                        for l in lines:
                            if l.strip().startswith("Filename="):
                                updated_lines.append(f"Filename={new_name}\n")
                            else:
                                updated_lines.append(l)
                        with open(info_file, "w", encoding="utf-8") as f:
                            f.writelines(updated_lines)
                        logging.info(
                            f"Metadatos actualizados en slideInfo.txt: Filename={new_name}"
                        )
                    except Exception as e:
                        logging.warning(f"No se pudo actualizar slideInfo.txt: {e}")

            logging.info(
                f"Muestra '{new_name}' copiada exitosamente a cola de subida: {dest_folder}"
            )
            action_msg = f"copiada a D:\\upload → {route_info['base_remote_path']} ({route_info['route_label']})"
        else:
            if payload.rename_tiff:
                for f in os.listdir(src_folder):
                    if f.lower().endswith((".tiff", ".tif")):
                        old_tiff = os.path.join(src_folder, f)
                        _, ext = os.path.splitext(f)
                        new_tiff = os.path.join(src_folder, f"{new_name}{ext}")
                        if old_tiff != new_tiff:
                            if os.path.exists(new_tiff):
                                os.remove(new_tiff)
                            os.rename(old_tiff, new_tiff)
                            logging.info(
                                f"Archivo TIFF interno renombrado: {f} -> {new_name}{ext}"
                            )
                        break

            if payload.update_metadata:
                info_file = os.path.join(src_folder, "slideInfo.txt")
                if os.path.exists(info_file):
                    try:
                        with open(info_file, "r", encoding="utf-8", errors="ignore") as f:
                            lines = f.readlines()
                        updated_lines = []
                        for l in lines:
                            if l.strip().startswith("Filename="):
                                updated_lines.append(f"Filename={new_name}\n")
                            else:
                                updated_lines.append(l)
                        with open(info_file, "w", encoding="utf-8") as f:
                            f.writelines(updated_lines)
                        logging.info(
                            f"Metadatos actualizados en slideInfo.txt: Filename={new_name}"
                        )
                    except Exception as e:
                        logging.warning(f"No se pudo actualizar slideInfo.txt: {e}")

            shutil.move(src_folder, dest_folder)
            logging.info(
                f"Muestra '{new_name}' movida exitosamente a cola de subida: {dest_folder}"
            )
            action_msg = f"validada y encolada hacia {route_info['base_remote_path']} ({route_info['route_label']})"

        return {
            "success": True,
            "message": f"Muestra '{new_name}' {action_msg} exitosamente",
            "new_name": new_name,
            "upload_path": dest_folder,
            **route_info,
        }
    except Exception as e:
        logging.error(f"Error al transferir/renombrar {current_name}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class AutoReviewPayload(BaseModel):
    password: str
    rename_tiff: bool = True
    update_metadata: bool = True


@app.post("/api/scans/auto-review")
def auto_review_all_scans(payload: AutoReviewPayload):
    """
    Revisión Automática:
    Pasa todas las muestras pendientes en SOURCE_DIR (D:\\picture) directamente
    a UPLOAD_DIR (D:\\upload) según el modo de transferencia (Copiar o Mover).
    Requiere contraseña de administrador 'adminspin#123'.
    """
    if payload.password.strip() != "adminspin#123":
        raise HTTPException(
            status_code=403, detail="Contraseña de administrador incorrecta."
        )

    settings = get_current_settings()
    source_dir = settings["source_dir"]
    upload_dir = settings["upload_dir"]
    transfer_mode = settings.get("transfer_mode", "move")

    moved = []
    errors = []

    if not os.path.exists(source_dir):
        return {
            "success": True,
            "count": 0,
            "moved": [],
            "errors": [],
            "message": "No hay directorio de origen.",
        }

    os.makedirs(upload_dir, exist_ok=True)
    entries = [
        d
        for d in os.listdir(source_dir)
        if os.path.isdir(os.path.join(source_dir, d))
        and d.lower() not in IGNORED_FOLDERS
    ]

    for folder_name in entries:
        src_folder = os.path.join(source_dir, folder_name)
        new_name = folder_name.strip().replace(" ", "_")
        dest_folder = os.path.join(upload_dir, new_name)

        is_writing, lock_reason = check_scan_stability(src_folder)
        if is_writing:
            logging.info(
                f"Revisión Automática: Omitiendo '{folder_name}' porque el escáner sigue capturando ({lock_reason})."
            )
            errors.append(f"{folder_name} (En captura: {lock_reason})")
            continue

        if os.path.exists(dest_folder):
            logging.warning(
                f"Omitiendo {folder_name}: ya existe '{new_name}' en D:\\upload."
            )
            errors.append(f"{folder_name} (ya existe en destino)")
            continue

        try:
            if transfer_mode == "copy":
                shutil.copytree(src_folder, dest_folder)
                if payload.rename_tiff:
                    for f in os.listdir(dest_folder):
                        if f.lower().endswith((".tiff", ".tif")):
                            old_tiff = os.path.join(dest_folder, f)
                            _, ext = os.path.splitext(f)
                            new_tiff = os.path.join(dest_folder, f"{new_name}{ext}")
                            if old_tiff != new_tiff:
                                if os.path.exists(new_tiff):
                                    os.remove(new_tiff)
                                os.rename(old_tiff, new_tiff)
                            break
                if payload.update_metadata:
                    info_file = os.path.join(dest_folder, "slideInfo.txt")
                    if os.path.exists(info_file):
                        with open(info_file, "r", encoding="utf-8", errors="ignore") as f:
                            lines = f.readlines()
                        updated_lines = [
                            f"Filename={new_name}\n"
                            if l.strip().startswith("Filename=")
                            else l
                            for l in lines
                        ]
                        with open(info_file, "w", encoding="utf-8") as f:
                            f.writelines(updated_lines)
                logging.info(
                    f"Revisión Automática (Copia): '{folder_name}' copiada a D:\\upload como '{new_name}'."
                )
            else:
                if payload.rename_tiff:
                    for f in os.listdir(src_folder):
                        if f.lower().endswith((".tiff", ".tif")):
                            old_tiff = os.path.join(src_folder, f)
                            _, ext = os.path.splitext(f)
                            new_tiff = os.path.join(src_folder, f"{new_name}{ext}")
                            if old_tiff != new_tiff:
                                if os.path.exists(new_tiff):
                                    os.remove(new_tiff)
                                os.rename(old_tiff, new_tiff)
                            break
                if payload.update_metadata:
                    info_file = os.path.join(src_folder, "slideInfo.txt")
                    if os.path.exists(info_file):
                        try:
                            with open(info_file, "r", encoding="utf-8", errors="ignore") as f:
                                lines = f.readlines()
                            updated_lines = [
                                f"Filename={new_name}\n"
                                if l.strip().startswith("Filename=")
                                else l
                                for l in lines
                            ]
                            with open(info_file, "w", encoding="utf-8") as f:
                                f.writelines(updated_lines)
                        except Exception as e:
                            logging.warning(
                                f"No se pudo actualizar slideInfo.txt en {folder_name}: {e}"
                            )
                shutil.move(src_folder, dest_folder)
                logging.info(
                    f"Revisión Automática: '{folder_name}' -> '{new_name}' movida a D:\\upload."
                )
            moved.append(new_name)
        except Exception as e:
            logging.error(f"Error en revisión automática de {folder_name}: {e}")
            errors.append(f"{folder_name}: {str(e)}")

    return {
        "success": True,
        "count": len(moved),
        "moved": moved,
        "errors": errors,
        "message": f"Revisión automática ({transfer_mode}): {len(moved)} muestra(s) enviadas a D:\\upload.",
    }


@app.get("/api/scans/upload-queue")
def get_upload_queue():
    """Lista las carpetas que esperan en D:\\upload para ser transferidas."""
    settings = get_current_settings()
    upload_dir = settings["upload_dir"]
    results = []
    if not os.path.exists(upload_dir):
        return {"upload_dir": upload_dir, "queue": []}

    try:
        entries = sorted(
            os.listdir(upload_dir),
            key=lambda x: os.path.getmtime(os.path.join(upload_dir, x))
            if os.path.exists(os.path.join(upload_dir, x))
            else 0,
        )
    except Exception as e:
        logging.error(f"Error listando {upload_dir}: {e}")
        entries = []

    for item_name in entries:
        if item_name.lower() in IGNORED_FOLDERS:
            continue
        item_path = os.path.join(upload_dir, item_name)
        if not os.path.isdir(item_path):
            continue

        tiff_name = None
        for f in os.listdir(item_path):
            if f.lower().endswith((".tiff", ".tif")):
                tiff_name = f
                break

        size_bytes = get_dir_size(item_path)
        status = (
            "uploading"
            if upload_status["current_item"] == item_name
            else "queued"
        )
        route_info = get_scan_route_info(item_name, settings)

        results.append(
            {
                "name": item_name,
                "tiff_name": tiff_name,
                "size_bytes": size_bytes,
                "size_formatted": format_bytes(size_bytes),
                "status": status,
                **route_info,
            }
        )

    return {"upload_dir": upload_dir, "queue": results}


@app.get("/api/scans/archive")
def get_archived_scans():
    """Lista las carpetas archivadas en D:\\archive y calcula días restantes de retención."""
    settings = get_current_settings()
    archive_dir = settings["archive_dir"]
    cleanup_days = settings["cleanup_days"]
    results = []
    if not os.path.exists(archive_dir):
        return {
            "archive_dir": archive_dir,
            "cleanup_days": cleanup_days,
            "archive": [],
        }

    now = time.time()
    try:
        entries = sorted(
            os.listdir(archive_dir),
            key=lambda x: os.path.getmtime(os.path.join(archive_dir, x))
            if os.path.exists(os.path.join(archive_dir, x))
            else 0,
            reverse=True,
        )
    except Exception as e:
        logging.error(f"Error listando {archive_dir}: {e}")
        entries = []

    for item_name in entries:
        if item_name.lower() in IGNORED_FOLDERS:
            continue
        item_path = os.path.join(archive_dir, item_name)
        if not os.path.isdir(item_path):
            continue

        mtime = os.path.getmtime(item_path)
        days_old = int((now - mtime) / 86400)
        days_remaining = max(0, cleanup_days - days_old)
        size_bytes = get_dir_size(item_path)
        route_info = get_scan_route_info(item_name, settings)

        results.append(
            {
                "name": item_name,
                "mtime": mtime,
                "mtime_formatted": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(mtime)
                ),
                "size_bytes": size_bytes,
                "size_formatted": format_bytes(size_bytes),
                "days_old": days_old,
                "days_remaining": days_remaining,
                **route_info,
            }
        )

    return {
        "archive_dir": archive_dir,
        "cleanup_days": cleanup_days,
        "archive": results,
    }


def get_remote_server_folders() -> tuple[List[str], Optional[str]]:
    """
    Consulta al servidor remoto mediante rclone lsf para listar carpetas existentes
    tanto en la carpeta CON IA (upload_prefix) como en la carpeta SIN IA (no_ai_folder).
    """
    settings = get_current_settings()
    rclone_exe = settings["rclone_exe"]
    rclone_remote = settings["rclone_remote"]
    upload_prefix = settings["upload_prefix"]
    no_ai_folder = settings.get("no_ai_folder", "imagenes_analizadas")

    if not os.path.exists(rclone_exe):
        return [], f"Ejecutable Rclone no encontrado en {rclone_exe}"

    remote_paths = []
    p1 = build_rclone_dest(rclone_remote, upload_prefix, "")
    p2 = build_rclone_dest(rclone_remote, no_ai_folder, "")
    for p in (p1, p2):
        if p and p not in remote_paths:
            remote_paths.append(p)

    all_folders = set()
    errors = []

    for dest_remote_path in remote_paths:
        cmd = [
            rclone_exe,
            "lsf",
            dest_remote_path,
            "--dirs-only",
            "--max-depth",
            "1",
            "--timeout",
            "30s",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if os.name == "nt"
                else 0,
            )
            if proc.returncode != 0:
                err = (proc.stderr or "").strip() or f"Código de salida {proc.returncode}"
                errors.append(f"{dest_remote_path}: {err}")
                continue
            for line in proc.stdout.splitlines():
                clean_line = line.strip().rstrip("/")
                if clean_line:
                    all_folders.add(clean_line)
        except Exception as e:
            errors.append(f"{dest_remote_path}: {str(e)}")

    if not all_folders and errors:
        return [], f"Rclone error: {'; '.join(errors)}"
    return sorted(all_folders), None


@app.get("/api/scans/duplicates")
def scan_for_duplicates():
    """
    Escanea las muestras locales en SOURCE_DIR (D:\\picture) y las compara
    con las carpetas que ya existen en el servidor remoto.
    """
    settings = get_current_settings()
    source_dir = settings["source_dir"]
    server_folders, error = get_remote_server_folders()
    if error:
        raise HTTPException(status_code=502, detail=error)

    server_set = set(server_folders)
    server_set_lower = {f.lower(): f for f in server_folders}

    duplicates = []
    if os.path.exists(source_dir):
        for item in sorted(os.listdir(source_dir)):
            if item.lower() in IGNORED_FOLDERS:
                continue
            item_path = os.path.join(source_dir, item)
            if not os.path.isdir(item_path):
                continue

            match_name = None
            norm_name = item.strip().replace(" ", "_")
            if item in server_set:
                match_name = item
            elif norm_name in server_set:
                match_name = norm_name
            elif item.lower() in server_set_lower:
                match_name = server_set_lower[item.lower()]
            elif norm_name.lower() in server_set_lower:
                match_name = server_set_lower[norm_name.lower()]

            if match_name:
                size_bytes = get_dir_size(item_path)
                mtime = os.path.getmtime(item_path)
                duplicates.append(
                    {
                        "name": item,
                        "matched_server_name": match_name,
                        "path": item_path,
                        "size_bytes": size_bytes,
                        "size_formatted": format_bytes(size_bytes),
                        "mtime_formatted": time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime(mtime)
                        ),
                    }
                )

    total_size = sum(d["size_bytes"] for d in duplicates)
    return {
        "success": True,
        "server_folders_count": len(server_folders),
        "duplicates_count": len(duplicates),
        "duplicates": duplicates,
        "total_size_bytes": total_size,
        "total_size_formatted": format_bytes(total_size),
    }


class DeleteDuplicatesPayload(BaseModel):
    names: List[str]


@app.post("/api/scans/duplicates/delete")
def delete_duplicates(payload: DeleteDuplicatesPayload):
    """
    Elimina de la carpeta local SOURCE_DIR las muestras seleccionadas
    que ya fueron respaldadas en el servidor.
    """
    settings = get_current_settings()
    source_dir = settings["source_dir"]
    deleted = []
    errors = []

    for name in payload.names:
        clean_name = name.strip()
        if not clean_name or clean_name.lower() in IGNORED_FOLDERS:
            continue
        folder_path = os.path.join(source_dir, clean_name)
        if os.path.exists(folder_path):
            try:
                safe_rmtree(folder_path)
                deleted.append(clean_name)
                logging.info(
                    f"Muestra duplicada eliminada de local: {folder_path}"
                )
            except Exception as e:
                logging.error(
                    f"Error al eliminar muestra duplicada {clean_name}: {e}"
                )
                errors.append(f"{clean_name}: {str(e)}")

    return {
        "success": True,
        "deleted_count": len(deleted),
        "deleted": deleted,
        "errors": errors,
        "message": f"Se eliminaron {len(deleted)} carpeta(s) de la ruta local ({source_dir}).",
    }


@app.post("/api/upload/trigger")
def trigger_upload(payload: Optional[Dict[str, str]] = Body(default=None)):
    """Fuerza la subida inmediata de la cola."""
    threading.Thread(
        target=lambda: [
            upload_folder_rclone(f)
            for f in os.listdir(get_current_settings()["upload_dir"])
            if os.path.isdir(
                os.path.join(get_current_settings()["upload_dir"], f)
            )
            and f.lower() not in IGNORED_FOLDERS
        ],
        daemon=True,
    ).start()
    return {"message": "Subida manual iniciada en segundo plano"}


@app.post("/api/archive/cleanup")
def trigger_cleanup():
    """Fuerza la purga de escaneos archivados con más de 30 días."""
    cleaned = cleanup_old_scans()
    return {
        "message": f"Limpieza completada. Escaneos eliminados: {cleaned}"
    }


@app.get("/api/logs")
def get_logs():
    """Devuelve los registros recientes de eventos y Rclone."""
    return {"logs": list(log_history)}


class ConfigUpdatePayload(BaseModel):
    source_dir: str
    upload_dir: str
    archive_dir: str
    rclone_exe: str
    rclone_remote: str
    upload_prefix: str
    no_ai_folder: Optional[str] = "imagenes_analizadas"
    no_ai_prefix: Optional[str] = "CP-"
    cleanup_days: int
    transfer_mode: Optional[str] = "move"
    ai_results_path: Optional[str] = ""


@app.post("/api/config")
def update_config(payload: ConfigUpdatePayload):
    """Guarda nuevas opciones de configuración en config.ini."""
    try:
        with config_lock:
            cfg = load_or_create_config()
            if "SCANNER" not in cfg:
                cfg["SCANNER"] = {}
            cfg["SCANNER"]["SOURCE_DIR"] = payload.source_dir.strip()
            cfg["SCANNER"]["UPLOAD_DIR"] = payload.upload_dir.strip()
            cfg["SCANNER"]["ARCHIVE_DIR"] = payload.archive_dir.strip()
            cfg["SCANNER"]["RCLONE_EXE"] = payload.rclone_exe.strip()
            cfg["SCANNER"]["RCLONE_REMOTE"] = payload.rclone_remote.strip()
            cfg["SCANNER"]["UPLOAD_PREFIX"] = payload.upload_prefix.strip()
            cfg["SCANNER"]["NO_AI_FOLDER"] = (
                payload.no_ai_folder or "imagenes_analizadas"
            ).strip()
            cfg["SCANNER"]["NO_AI_PREFIX"] = (
                payload.no_ai_prefix or "CP-"
            ).strip()
            cfg["SCANNER"]["CLEANUP_DAYS"] = str(payload.cleanup_days)
            cfg["SCANNER"]["TRANSFER_MODE"] = (
                payload.transfer_mode or "move"
            ).lower()

            raw_ai_path = (payload.ai_results_path or "").strip()
            if ":" in raw_ai_path and not re.match(r"^[a-zA-Z]:[\\/]", raw_ai_path):
                parts = raw_ai_path.split(":", 1)
                clean_ai_path = (
                    f"{parts[0].strip()}:{parts[1].strip().lstrip('/\\')}"
                )
            else:
                clean_ai_path = raw_ai_path
            cfg["SCANNER"]["AI_RESULTS_PATH"] = clean_ai_path

            with open(config_file, "w", encoding="utf-8") as f:
                cfg.write(f)
            global config
            config = cfg

        ai_results_cache["last_checked"] = 0
        ai_results_cache["count"] = None
        fetch_ai_results_count(force=True)

        logging.info("Configuración actualizada en config.ini por el usuario.")
        return {
            "success": True,
            "message": "Configuración guardada correctamente",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def get_startup_command() -> str:
    """Retorna la ruta y comando exacto para ejecutar el servicio en segundo plano sin consola."""
    if getattr(sys, "frozen", False):
        exe_path = os.path.abspath(sys.executable)
        return f'"{exe_path}"'
    script_path = os.path.abspath(__file__)
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.path.exists(pythonw):
        return f'"{pythonw}" "{script_path}"'
    return f'"{sys.executable}" "{script_path}"'


def is_autostart_enabled() -> bool:
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        )
        val, _ = winreg.QueryValueEx(key, "AnalitikScannerManager")
        winreg.CloseKey(key)
        if val:
            return True
    except Exception:
        pass

    startup_dir = os.path.expandvars(
        r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
    )
    vbs_file = os.path.join(startup_dir, "AnalitikScannerStation.vbs")
    bat_file = os.path.join(startup_dir, "AnalitikScannerStation.bat")
    return os.path.exists(vbs_file) or os.path.exists(bat_file)


def add_to_startup():
    """
    Agrega el servicio al inicio automático de Windows:
    1. Registro HKCU\\Run
    2. Carpeta Inicio de Windows (%APPDATA%\\...\\Startup) mediante script VBScript 100% invisible
    3. Tarea programada en Programador de Tareas (schtasks) con privilegio elevado
    Garantiza que el servicio esté siempre en línea desde que se enciende la computadora.
    """
    cmd_str = get_startup_command()
    app_name = "AnalitikScannerManager"
    installed_methods = []

    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_ALL_ACCESS
        )
        winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd_str)
        winreg.CloseKey(key)
        installed_methods.append("Registro HKCU\\Run")
        logging.info(f"Registrado en inicio (Registro HKCU\\Run): {cmd_str}")
    except Exception as e:
        logging.warning(f"No se pudo registrar en HKCU Run: {e}")

    try:
        startup_dir = os.path.expandvars(
            r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
        )
        if os.path.exists(startup_dir):
            vbs_file = os.path.join(startup_dir, "AnalitikScannerStation.vbs")
            vbs_content = (
                'Set WshShell = CreateObject("WScript.Shell")\r\n'
                f'WshShell.Run "{cmd_str.replace(chr(34), chr(34) + chr(34))}", 0, False\r\n'
            )
            with open(vbs_file, "w", encoding="utf-8") as f:
                f.write(vbs_content)
            installed_methods.append("Carpeta Startup (VBS Silencioso)")
            logging.info(f"Registrado lanzador silencioso en Startup: {vbs_file}")
    except Exception as e:
        logging.warning(f"No se pudo crear lanzador en Startup folder: {e}")

    try:
        subprocess.run(
            f'schtasks /Create /TN "AnalitikScannerStation" /TR "{cmd_str}" /SC ONLOGON /RL HIGHEST /F',
            shell=True,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 134217728),
        )
        installed_methods.append("Programador de Tareas (schtasks)")
    except Exception:
        pass

    return installed_methods


@app.get("/api/system/autostart")
def get_autostart_status():
    """Devuelve si el inicio automático está activo."""
    return {"enabled": is_autostart_enabled()}


@app.post("/api/system/autostart")
def setup_autostart():
    """Instala o refuerza el inicio automático de Windows."""
    methods = add_to_startup()
    return {
        "success": True,
        "methods": methods,
        "enabled": is_autostart_enabled(),
    }


if __name__ == "__main__":
    add_to_startup()
    settings = get_current_settings()
    logging.info("============================================================")
    logging.info(" INICIANDO ANALITIK SCANNER STATION (MODO CARGA & VALIDACIÓN)")
    logging.info(f" Directorio Entrada (Scanner):  {settings['source_dir']}")
    logging.info(f" Directorio Cola de Subida:    {settings['upload_dir']}")
    logging.info(f" Directorio Archivo (30 días): {settings['archive_dir']}")
    logging.info(
        f" Ruta Destino CON IA:           {build_rclone_dest(settings['rclone_remote'], settings['upload_prefix'], '')}"
    )
    logging.info(
        f" Ruta Destino SIN IA ({settings['no_ai_prefix']}):     {build_rclone_dest(settings['rclone_remote'], settings['no_ai_folder'], '')}"
    )
    logging.info(
        f" Interfaz Web disponible en:   http://localhost:{settings['server_port']}"
    )
    logging.info("============================================================")

    worker_thread = threading.Thread(target=background_upload_worker, daemon=True)
    worker_thread.start()

    port = settings["server_port"]
    if settings["auto_open_browser"]:
        threading.Timer(
            1.2, lambda: webbrowser.open(f"http://localhost:{port}")
        ).start()

    uvicorn.run(
        app,
        host=settings["server_host"],
        port=port,
        log_config=None,
        access_log=False,
    )

