# -*- coding: utf-8 -*-
"""
Script Rápido de Descarga de TIFFs desde bioscan:imagenes_escaner y Movimiento en Nube
--------------------------------------------------------------------------------------
Flujo:
1. Se conecta al remoto origen (por defecto: bioscan:imagenes_escaner) para buscar
   imágenes nuevas pendientes de análisis IA.
2. Descarga únicamente el archivo .tiff/.tif/.svs a la carpeta local (D:\\tiff) de forma
   atómica (.part -> .tiff).
3. En cuanto finaliza la descarga del .tiff exitosamente, mueve la carpeta completa
   de esa muestra EN EL REMOTO desde bioscan:imagenes_escaner/<carpeta> hacia
   bioscan:imagenes_analizadas/<carpeta> (sin volver a subir archivos).
4. Incluye bloqueo inter-proceso (Mutex en archivo temporal) y limitación de conexiones
   FTP (--transfers 1 --checkers 1) para evitar choques con AI_server_sync.exe.
"""

import os
import sys
import re
import time
import socket
import tempfile
import subprocess
import configparser
import argparse
from contextlib import contextmanager

try:
    if sys.stdout and sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr and sys.stderr.encoding and sys.stderr.encoding.lower() != "utf-8":
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


FTP_LOCK_FILE = os.path.join(tempfile.gettempdir(), "analitik_bioscan_ftp.lock")


@contextmanager
def acquire_ftp_lock(operation_name="rclone_ftp", timeout=300):
    """
    Semáforo inter-proceso (compatible con AI_server_sync) para evitar que dos procesos
    lancen peticiones concurrentes contra el servidor FTP y saturen el límite de sesiones.
    """
    start = time.time()
    lock_fd = None
    acquired = False
    waiting_printed = False

    while True:
        try:
            lock_fd = open(FTP_LOCK_FILE, "a+b")
            if os.name == "nt":
                import msvcrt

                lock_fd.seek(0)
                msvcrt.locking(lock_fd.fileno(), msvcrt.LK_NBLCK, 1)
            acquired = True
            break
        except (IOError, OSError):
            if lock_fd:
                try:
                    lock_fd.close()
                except Exception:
                    pass
                lock_fd = None
            if not waiting_printed:
                print(
                    f"   [⏳ FTP Lock] Esperando turno de conexión FTP (en uso por otro proceso)...",
                    flush=True,
                )
                waiting_printed = True
            if time.time() - start > timeout:
                print(
                    f"   [!] Tiempo de espera de lock FTP agotado ({timeout}s), continuando..."
                )
                break
            time.sleep(1.5)

    try:
        yield
    finally:
        if acquired and lock_fd:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock_fd.seek(0)
                    msvcrt.locking(lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        if lock_fd:
            try:
                lock_fd.close()
            except Exception:
                pass


def get_base_path():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def build_remote_path(remote_base: str, folder: str = "", subpath: str = "") -> str:
    """
    Construye una ruta rclone limpia del tipo 'bioscan:imagenes_escaner/Muestra_01'.
    Soporta remote_base como 'bioscan', 'bioscan:' o 'bioscan:subruta'.
    """
    rem = (remote_base or "bioscan").strip()
    fld = (folder or "").strip().strip("/\\")
    sub = (subpath or "").strip().strip("/\\")

    if ":" in fld:
        r_name, r_sub = fld.split(":", 1)
        base = f"{r_name.strip()}:{r_sub.strip('/\\')}"
    elif ":" in rem:
        r_name, r_sub = rem.split(":", 1)
        r_sub = r_sub.strip("/\\")
        if r_sub and fld:
            if r_sub.lower() == fld.lower() or r_sub.lower().endswith("/" + fld.lower()):
                base = f"{r_name.strip()}:{r_sub}"
            else:
                base = f"{r_name.strip()}:{r_sub}/{fld}"
        elif r_sub:
            base = f"{r_name.strip()}:{r_sub}"
        else:
            base = f"{r_name.strip()}:{fld}"
    else:
        base = f"{rem}:{fld}"

    if sub:
        if base.endswith(":"):
            full = f"{base}{sub}"
        else:
            full = f"{base}/{sub}"
    else:
        full = base

    if ":" in full:
        rn, rp = full.split(":", 1)
        clean_rp = re.sub(r"/+", "/", rp).lstrip("/")
        return f"{rn}:{clean_rp}"
    return full


def load_settings():
    base_path = get_base_path()
    candidates = [
        os.path.join(base_path, "config_bridge.ini"),
        os.path.join(base_path, "..", "config_bridge.ini"),
        os.path.join(base_path, "..", "dist", "config_bridge.ini"),
        os.path.join(base_path, "dist", "config_bridge.ini"),
        r"C:\Users\Vision-PC\MSS\scripts\config_bridge.ini",
        r"C:\Users\Rick\visor3\keep\dist\config_bridge.ini",
        r"C:\Users\Rick\visor3\dist\config_bridge.ini",
        r"C:\Users\Rick\visor3\scripts\config_bridge.ini",
    ]
    cfg = configparser.ConfigParser()
    loaded_from = None
    for p in candidates:
        if os.path.exists(p):
            try:
                cfg.read(p, encoding="utf-8")
                loaded_from = p
                break
            except Exception:
                pass

    bridge_sec = cfg["BRIDGE"] if "BRIDGE" in cfg else {}

    rclone_exe = bridge_sec.get("RCLONE_EXE", r"C:\rclone\rclone.exe")
    rclone_remote = bridge_sec.get("RCLONE_REMOTE", "bioscan")
    source_folder = bridge_sec.get("DOWNLOAD_PREFIX", "imagenes_escaner")
    analyzed_folder = bridge_sec.get("ANALYZED_FOLDER", "imagenes_analizadas")
    svs_dir = bridge_sec.get("SVS_DIR", r"D:\tiff")
    resultados_dir = bridge_sec.get("RESULTADOS_DIR", r"D:\clasificados")
    carga_dir = bridge_sec.get("CARGA_DIR", r"D:\carga")
    raw_excludes = bridge_sec.get(
        "EXCLUDE_DIRS",
        "Mosaicos,mosaicos,resultados_IA,resultados,focusFrame,saveFrames,classified,Classified,imagenes_analizadas",
    )
    exclude_dirs = [d.strip() for d in raw_excludes.split(",") if d.strip()]

    return {
        "rclone_exe": rclone_exe,
        "rclone_remote": rclone_remote,
        "source_folder": source_folder,
        "analyzed_folder": analyzed_folder,
        "svs_dir": svs_dir,
        "resultados_dir": resultados_dir,
        "carga_dir": carga_dir,
        "exclude_dirs": exclude_dirs,
        "config_source": loaded_from,
    }


def format_size(size_bytes):
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def check_has_results(filename, resultados_dir, carga_dir):
    clean_id = re.sub(r"\.(tiff?|svs|mrxs)$", "", filename, flags=re.IGNORECASE)

    if os.path.exists(resultados_dir):
        if os.path.exists(os.path.join(resultados_dir, clean_id)):
            return True, os.path.join(resultados_dir, clean_id)
        if os.path.exists(os.path.join(resultados_dir, filename)):
            return True, os.path.join(resultados_dir, filename)
        if os.path.exists(os.path.join(resultados_dir, f"{clean_id}_classified.json")):
            return True, os.path.join(resultados_dir, f"{clean_id}_classified.json")

    if os.path.exists(carga_dir):
        if os.path.exists(os.path.join(carga_dir, clean_id)):
            return True, os.path.join(carga_dir, clean_id)
        if os.path.exists(os.path.join(carga_dir, filename)):
            return True, os.path.join(carga_dir, filename)
        if os.path.exists(os.path.join(carga_dir, f"{clean_id}_classified.json")):
            return True, os.path.join(carga_dir, f"{clean_id}_classified.json")

    return False, None


def precheck_remote_connection(remote_target, timeout=3.5):
    remote_name = (
        remote_target.split(":")[0] if ":" in remote_target else remote_target
    )
    if remote_name.lower() == "bioscan":
        host, port = "100.82.112.28", 21
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((host, port))
            sock.close()
            return True, f"Conectado a {host}:{port}"
        except socket.timeout:
            return False, f"Tiempo de espera agotado al conectar a {host}:{port}."
        except Exception as e:
            return False, f"No se pudo conectar a {host}:{port}: {e}"
    return True, "OK"


def move_item_on_remote(
    rclone_exe: str,
    source_remote_base: str,
    dest_remote_base: str,
    folder_name: str,
    rel_path: str,
    dry_run: bool = False,
) -> bool:
    """
    Mueve la carpeta completa (o el archivo suelto si estaba en la raíz de imagenes_escaner)
    EN EL SERVIDOR REMOTO desde bioscan:imagenes_escaner/<carpeta> hacia bioscan:imagenes_analizadas/<carpeta>.
    """
    if folder_name:
        src_remote = build_remote_path(source_remote_base, "", folder_name)
        dst_remote = build_remote_path(dest_remote_base, "", folder_name)
        rclone_subcmd = "move"
        extra_flags = ["--delete-empty-src-dirs"]
    else:
        src_remote = build_remote_path(source_remote_base, "", rel_path)
        dst_remote = build_remote_path(dest_remote_base, "", os.path.basename(rel_path))
        rclone_subcmd = "moveto"
        extra_flags = []

    if dry_run:
        print(
            f'   [SIMULACIÓN REMOTA] rclone {rclone_subcmd} "{src_remote}" "{dst_remote}" {" ".join(extra_flags)}'
        )
        return True

    move_cmd = (
        [rclone_exe, rclone_subcmd, src_remote, dst_remote]
        + extra_flags
        + [
            "--transfers",
            "1",
            "--checkers",
            "1",
            "--retries",
            "3",
            "--contimeout",
            "15s",
            "--timeout",
            "120s",
        ]
    )

    print(f"   [☁️ Moviendo en remoto] {src_remote} -> {dst_remote} ...", flush=True)
    with acquire_ftp_lock("move_remote"):
        res_m = subprocess.run(
            move_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    if res_m.returncode == 0:
        print(f"   [OK Remoto] Movido exitosamente a: {dst_remote}")
        return True
    else:
        err_msg = (res_m.stderr or "").strip() or (res_m.stdout or "").strip()
        print(f"   [X Error al mover en remoto] {err_msg}")
        return False


def run_download(
    remote_arg=None,
    dest_folder=None,
    download_all=False,
    dry_run=False,
    limit=None,
    move_after_download=True,
):
    settings = load_settings()

    rclone_exe = settings["rclone_exe"]
    rclone_remote = settings["rclone_remote"]
    source_folder = settings["source_folder"] or "imagenes_escaner"
    analyzed_folder = dest_folder or settings["analyzed_folder"] or "imagenes_analizadas"
    svs_dir = settings["svs_dir"]
    resultados_dir = settings["resultados_dir"]
    carga_dir = settings["carga_dir"]
    exclude_dirs = settings["exclude_dirs"]

    if remote_arg:
        remote_target = build_remote_path(remote_arg)
        r_base = remote_arg.split(":")[0] if ":" in remote_arg else rclone_remote
    else:
        remote_target = build_remote_path(rclone_remote, source_folder)
        r_base = rclone_remote

    dest_remote_base = build_remote_path(r_base, analyzed_folder)

    print("=" * 74)
    print("   DESCARGA DE TIFFs Y MOVIMIENTO AUTOMÁTICO EN REMOTO (FTP)")
    print("=" * 74)
    print(f" * Rclone EXE:          {rclone_exe}")
    print(f" * Origen Remoto (IA):  {remote_target}")
    print(f" * Destino Post-Desc.:  {dest_remote_base} (en el remoto)")
    print(f" * Carpeta Local TIFF:  {svs_dir}")
    print(f" * Carpeta Resultados:  {resultados_dir}")
    print(
        f" * Mover al finalizar:  {'SÍ (automático en remoto)' if move_after_download else 'NO'}"
    )
    print(
        f" * Modo 'Todo':         {'SÍ (descargar todo)' if download_all else 'NO (solo pendientes)'}"
    )
    print(
        f" * Modo Simulación:     {'[!] SÍ (DRY-RUN)' if dry_run else 'NO (OPERACIÓN REAL ACTIVA)'}"
    )
    if limit:
        print(f" * Límite archivos:     {limit}")
    print("=" * 74)

    if dry_run:
        print("\n[ATENCIÓN] MODO SIMULACIÓN ACTIVO (--dry-run).")
        print("           No se descargarán ni moverán archivos reales.\n")

    if not os.path.exists(svs_dir):
        os.makedirs(svs_dir, exist_ok=True)

    print("[*] Verificando conectividad con el servidor FTP...", end=" ", flush=True)
    conn_ok, conn_msg = precheck_remote_connection(remote_target, timeout=3.5)
    if not conn_ok:
        print(f"\n[!] ERROR DE CONEXIÓN: {conn_msg}")
        print(
            "    Verifica que el servidor remoto esté encendido y que el servicio FTP esté activo."
        )
        return
    print(f"OK ({conn_msg})")

    filter_args = [
        "--max-depth",
        "2",
        "--filter",
        "- /imagenes_analizadas/**",
        "--filter",
        "- /Mosaicos/**",
        "--filter",
        "- /mosaicos/**",
        "--filter",
        "- /resultados_IA/**",
        "--filter",
        "- /resultados/**",
        "--filter",
        "- /*_files/**",
        "--filter",
        "- /**/*_files/**",
        "--filter",
        "- *.dzi",
        "--filter",
        "- *.part",
        "--filter",
        "- *.tmp",
    ]
    for d in exclude_dirs:
        if d.lower() != source_folder.lower():
            filter_args.extend(["--filter", f"- /{d}/**", "--filter", f"- **/{d}/**"])

    list_cmd = (
        [rclone_exe, "lsl", remote_target]
        + filter_args
        + [
            "--include",
            "*.tiff",
            "--include",
            "*.tif",
            "--include",
            "*.TIFF",
            "--include",
            "*.TIF",
            "--include",
            "*.svs",
            "--include",
            "*.SVS",
            "--transfers",
            "1",
            "--checkers",
            "1",
            "--contimeout",
            "15s",
            "--timeout",
            "45s",
        ]
    )

    print(f"[*] Consultando imágenes nuevas en {remote_target}...", flush=True)
    try:
        with acquire_ftp_lock("list_remote"):
            res = subprocess.run(
                list_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=90,
            )
    except subprocess.CalledProcessError as e:
        print(f"\n[X] Error al ejecutar rclone lsl en {remote_target}: {e.stderr}")
        return
    except subprocess.TimeoutExpired:
        print(f"\n[X] Tiempo de espera agotado al consultar {remote_target}.")
        return
    except Exception as e:
        print(f"\n[X] Error inesperado: {e}")
        return

    lines = [l.strip() for l in res.stdout.splitlines() if l.strip()]
    if not lines:
        print(f"[-] No hay imágenes nuevas pendientes en {remote_target}.")
        return

    print(f"[+] Se encontraron {len(lines)} archivo(s) .tiff en {remote_target}.\n")

    items = []
    seen_names = set()

    for line in lines:
        parts = line.split(maxsplit=3)
        if len(parts) < 4:
            continue
        try:
            fsize = int(parts[0])
        except ValueError:
            fsize = 0
        date_str = f"{parts[1]} {parts[2]}"
        rel_path = parts[3].replace("\\", "/").strip().lstrip("/")
        fname = os.path.basename(rel_path)

        if not fname or fname in seen_names:
            continue
        seen_names.add(fname)

        folder_rel = os.path.dirname(rel_path)
        folder_name = (
            folder_rel.split("/")[0] if folder_rel and folder_rel != "." else None
        )

        has_res, res_location = check_has_results(fname, resultados_dir, carga_dir)
        local_target = os.path.join(svs_dir, fname)
        already_in_svs = (
            os.path.exists(local_target) and os.path.getsize(local_target) > 0
        )

        items.append(
            {
                "remote_rel": rel_path,
                "folder_name": folder_name,
                "filename": fname,
                "size": fsize,
                "date": date_str,
                "has_result": has_res,
                "result_path": res_location,
                "in_svs": already_in_svs,
                "local_target": local_target,
            }
        )

    pending_download = []
    already_processed_or_downloaded = []

    for it in items:
        if (it["has_result"] or it["in_svs"]) and not download_all:
            already_processed_or_downloaded.append(it)
        else:
            pending_download.append(it)

    print("-" * 74)
    print(" RESUMEN DE COLA EN REMOTO:")
    print(
        f"  * Ya descargadas localmente / con resultado: {len(already_processed_or_downloaded)}"
    )
    print(f"  * Nuevas por descargar ahora:                {len(pending_download)}")
    print("-" * 74)

    # Si hay muestras en imagenes_escaner que ya fueron descargadas antes pero no se habían movido en el remoto, moverlas
    moved_existing_count = 0
    if already_processed_or_downloaded and move_after_download:
        print(
            f"\n[*] Detectadas {len(already_processed_or_downloaded)} muestra(s) en {remote_target} que ya existen en local. Moviéndolas a {dest_remote_base}..."
        )
        for it in already_processed_or_downloaded:
            ok_mv = move_item_on_remote(
                rclone_exe=rclone_exe,
                source_remote_base=remote_target,
                dest_remote_base=dest_remote_base,
                folder_name=it["folder_name"],
                rel_path=it["remote_rel"],
                dry_run=dry_run,
            )
            if ok_mv:
                moved_existing_count += 1

    if not pending_download:
        print(
            f"\n[OK] No hay archivos nuevos pendientes por descargar de {remote_target}."
        )
        return

    if limit and limit > 0:
        pending_download = pending_download[:limit]
        print(f"\n[*] Limitando descarga a los primeros {limit} archivo(s).")

    if dry_run:
        print(
            f"\n>>> [DRY-RUN] SIMULANDO DESCARGA Y MOVIMIENTO DE {len(pending_download)} ARCHIVO(S):"
        )
    else:
        print(
            f"\n>>> INICIANDO DESCARGA Y MOVIMIENTO EN REMOTO DE {len(pending_download)} ARCHIVO(S):"
        )

    success_count = 0
    moved_count = 0
    fail_count = 0
    dry_count = 0

    for idx, item in enumerate(pending_download, start=1):
        fname = item["filename"]
        rel_path = item["remote_rel"]
        folder_name = item["folder_name"]
        fsize_str = format_size(item["size"])
        src = build_remote_path(remote_target, "", rel_path)

        dest = item["local_target"]
        dest_part = dest + ".part"

        print(f"\n[{idx}/{len(pending_download)}] {fname} ({fsize_str})")

        if dry_run:
            print(f'   [SIMULACIÓN DESCARGA] rclone copyto "{src}" "{dest}"')
            if move_after_download:
                move_item_on_remote(
                    rclone_exe=rclone_exe,
                    source_remote_base=remote_target,
                    dest_remote_base=dest_remote_base,
                    folder_name=folder_name,
                    rel_path=rel_path,
                    dry_run=True,
                )
            dry_count += 1
            continue

        if os.path.exists(dest_part):
            try:
                os.remove(dest_part)
            except Exception:
                pass

        dl_cmd = [
            rclone_exe,
            "copyto",
            src,
            dest_part,
            "-P",
            "--transfers",
            "1",
            "--checkers",
            "1",
            "--stats",
            "1s",
            "--stats-one-line",
            "--retries",
            "3",
            "--contimeout",
            "15s",
            "--timeout",
            "180s",
        ]

        try:
            with acquire_ftp_lock("download_tiff"):
                proc = subprocess.Popen(
                    dl_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )

                last_line = ""
                for line in proc.stdout:
                    line_str = line.strip()
                    if line_str:
                        sys.stdout.write(f"\r   -> {line_str[:75]:<75}")
                        sys.stdout.flush()
                        last_line = line_str

                proc.wait()

            sys.stdout.write("\r" + " " * 80 + "\r")
            sys.stdout.flush()

            if (
                proc.returncode == 0
                and os.path.exists(dest_part)
                and os.path.getsize(dest_part) > 0
            ):
                if os.path.exists(dest):
                    try:
                        os.remove(dest)
                    except Exception:
                        pass
                os.replace(dest_part, dest)
                print(f"   [OK Local] Descargado en: {dest}")
                success_count += 1

                # Mover inmediatamente la carpeta en el servidor remoto a bioscan:imagenes_analizadas
                if move_after_download:
                    if move_item_on_remote(
                        rclone_exe=rclone_exe,
                        source_remote_base=remote_target,
                        dest_remote_base=dest_remote_base,
                        folder_name=folder_name,
                        rel_path=rel_path,
                        dry_run=False,
                    ):
                        moved_count += 1
            else:
                print(f"   [X] Falló la descarga de {fname}")
                if last_line:
                    print(f"       Último mensaje: {last_line}")
                if os.path.exists(dest_part):
                    try:
                        os.remove(dest_part)
                    except Exception:
                        pass
                fail_count += 1

        except KeyboardInterrupt:
            print("\n\n[!] Descarga cancelada por el usuario.")
            if os.path.exists(dest_part):
                try:
                    os.remove(dest_part)
                except Exception:
                    pass
            break
        except Exception as ex_dl:
            print(f"   [X] Error durante la descarga: {ex_dl}")
            if os.path.exists(dest_part):
                try:
                    os.remove(dest_part)
                except Exception:
                    pass
            fail_count += 1

    print("\n" + "=" * 74)
    print(" FIN DE LA OPERACIÓN")
    if dry_run:
        print(f"  * Simulados (Dry-Run): {dry_count}")
    else:
        print(f"  * TIFFs descargados en {svs_dir}:          {success_count}")
        print(
            f"  * Carpetas movidas a {dest_remote_base}:   {moved_count + moved_existing_count}"
        )
        print(f"  * Fallidos / Cancelados:                   {fail_count}")
    print("=" * 74)


def run_move_analyzed(
    remote_arg=None,
    dest_folder="imagenes_analizadas",
    dry_run=False,
    limit=None,
    only_results=False,
    only_downloaded=False,
):
    """Modo manual (--move) para mover carpetas ya descargadas/analizadas desde imagenes_escaner a imagenes_analizadas."""
    settings = load_settings()
    rclone_exe = settings["rclone_exe"]
    rclone_remote = settings["rclone_remote"]
    source_folder = settings["source_folder"] or "imagenes_escaner"
    svs_dir = settings["svs_dir"]
    resultados_dir = settings["resultados_dir"]
    carga_dir = settings["carga_dir"]

    remote_target = (
        build_remote_path(remote_arg)
        if remote_arg
        else build_remote_path(rclone_remote, source_folder)
    )
    r_base = remote_target.split(":")[0] if ":" in remote_target else rclone_remote
    dest_base = build_remote_path(r_base, dest_folder)

    print("=" * 74)
    print("   MOVER CARPETAS EN EL SERVIDOR FTP (RCLONE SERVER-SIDE MOVE)")
    print("=" * 74)
    print(f" * Origen Remoto:    {remote_target}")
    print(f" * Destino Remoto:   {dest_base}")
    print("=" * 74)

    conn_ok, conn_msg = precheck_remote_connection(remote_target, timeout=3.5)
    if not conn_ok:
        print(f"\n[!] ERROR DE CONEXIÓN: {conn_msg}")
        return

    list_cmd = [
        rclone_exe,
        "lsl",
        remote_target,
        "--max-depth",
        "2",
        "--include",
        "*.tiff",
        "--include",
        "*.tif",
        "--include",
        "*.TIFF",
        "--include",
        "*.TIF",
        "--include",
        "*.svs",
        "--include",
        "*.SVS",
        "--transfers",
        "1",
        "--checkers",
        "1",
        "--contimeout",
        "15s",
        "--timeout",
        "45s",
    ]

    with acquire_ftp_lock("list_move"):
        res = subprocess.run(
            list_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    if res.returncode != 0:
        print(f"[X] Error listando {remote_target}: {res.stderr}")
        return

    lines = [l.strip() for l in res.stdout.splitlines() if l.strip()]
    if not lines:
        print(f"[-] No hay carpetas con archivos .tiff en {remote_target}.")
        return

    moved = 0
    seen_folders = set()
    for line in lines:
        parts = line.split(maxsplit=3)
        if len(parts) < 4:
            continue
        rel_path = parts[3].replace("\\", "/").strip().lstrip("/")
        fname = os.path.basename(rel_path)
        folder_rel = os.path.dirname(rel_path)
        folder_name = (
            folder_rel.split("/")[0] if folder_rel and folder_rel != "." else None
        )
        key = folder_name or rel_path
        if key in seen_folders:
            continue

        has_res, _ = check_has_results(fname, resultados_dir, carga_dir)
        local_target = os.path.join(svs_dir, fname)
        already_in_svs = (
            os.path.exists(local_target) and os.path.getsize(local_target) > 0
        )

        if only_results and not has_res:
            continue
        if only_downloaded and not already_in_svs:
            continue
        if not only_results and not only_downloaded and not (has_res or already_in_svs):
            continue

        seen_folders.add(key)
        if move_item_on_remote(
            rclone_exe=rclone_exe,
            source_remote_base=remote_target,
            dest_remote_base=dest_base,
            folder_name=folder_name,
            rel_path=rel_path,
            dry_run=dry_run,
        ):
            moved += 1
        if limit and moved >= limit:
            break

    print(f"\n[OK] Total movidas a {dest_base}: {moved}")


def main():
    parser = argparse.ArgumentParser(
        description="Descarga de imágenes TIFF desde bioscan:imagenes_escaner y movimiento inmediato a bioscan:imagenes_analizadas"
    )
    parser.add_argument(
        "remote",
        nargs="?",
        default=None,
        help="Remoto rclone origen (por defecto: bioscan:imagenes_escaner)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Descarga todas las imágenes incluso si ya existen localmente",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula las descargas y movimientos sin modificar nada",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limita la cantidad de archivos a procesar",
    )
    parser.add_argument(
        "--no-move",
        action="store_true",
        help="Descarga los .tiff pero NO mueve la carpeta en el remoto a imagenes_analizadas",
    )
    parser.add_argument(
        "--move",
        "--mover",
        dest="move_mode",
        action="store_true",
        help="Solo mueve en el servidor FTP las carpetas ya descargadas/analizadas a imagenes_analizadas",
    )
    parser.add_argument(
        "--dest-folder",
        default=None,
        help="Carpeta destino en el remoto tras descargar (por defecto: imagenes_analizadas)",
    )
    parser.add_argument(
        "--only-results",
        action="store_true",
        help="En modo --move, solo mueve muestras con resultados listos",
    )
    parser.add_argument(
        "--only-downloaded",
        action="store_true",
        help="En modo --move, solo mueve muestras ya descargadas en D:\\tiff",
    )

    args = parser.parse_args()

    if args.move_mode:
        run_move_analyzed(
            remote_arg=args.remote,
            dest_folder=args.dest_folder or "imagenes_analizadas",
            dry_run=args.dry_run,
            limit=args.limit,
            only_results=args.only_results,
            only_downloaded=args.only_downloaded,
        )
    else:
        run_download(
            remote_arg=args.remote,
            dest_folder=args.dest_folder,
            download_all=args.all,
            dry_run=args.dry_run,
            limit=args.limit,
            move_after_download=not args.no_move,
        )


if __name__ == "__main__":
    main()
