import os
import time
import subprocess
import sys
import re  # <-- Añadido para limpiar el nombre

# --- CONFIGURACIÓN ---
CARPETA_MONITOREO = r"D:\server"      # Donde el server deja los datos (JSONs y MRXS)
CARPETA_SALIDA = r"D:\clasificados"    # Donde el worker deja los tiles webp

# Rclone
RCLONE_EXE = r"C:\rclone\rclone.exe"
RCLONE_REMOTE = "idrive:analitik/lab2/resultados" 

TIEMPO_ESTABILIDAD = 5 

# Evita reprocesar en el mismo ciclo
PROCESADOS_SESION = set()

def obtener_tiempo_modificacion_recursivo(ruta_carpeta):
    ultimo_cambio = 0
    for root, dirs, files in os.walk(ruta_carpeta):
        for f in files:
            ruta_f = os.path.join(root, f)
            try:
                mtime = os.path.getmtime(ruta_f)
                if mtime > ultimo_cambio:
                    ultimo_cambio = mtime
            except: pass
    return ultimo_cambio

def subir_a_s3(nombre_limpio):
    ruta_local = os.path.join(CARPETA_SALIDA, nombre_limpio)
    ruta_remota = f"{RCLONE_REMOTE}/{nombre_limpio}"
    
    print(f"  ☁️ Subiendo resultados a S3: {nombre_limpio}...")
    
    cmd = [
        RCLONE_EXE, "copy", ruta_local, ruta_remota,
        "--transfers=64", "--checkers=64", "--s3-upload-concurrency=64", "--no-traverse", "--stats=5s"
    ]
    
    try:
        subprocess.run(cmd, check=True)
        print(f"  ✅ [NUBE] Subida exitosa.")
        return True
    except subprocess.CalledProcessError:
        print(f"  ❌ Error subiendo a S3.")
        return False

def main_loop():
    for d in [CARPETA_MONITOREO, CARPETA_SALIDA]:
        if not os.path.exists(d): os.makedirs(d)

    print("--- VIGILANTE S3 (CLOUD-NATIVE) ACTIVO ---")
    print(f"Monitoreando: {CARPETA_MONITOREO}")
    
    while True:
        try:
            if os.path.exists(CARPETA_MONITOREO):
                muestras = [d for d in os.listdir(CARPETA_MONITOREO) if os.path.isdir(os.path.join(CARPETA_MONITOREO, d))]
                
                for nombre_muestra in muestras:
                    if nombre_muestra == "temp_processing": continue
                    if nombre_muestra in PROCESADOS_SESION: continue
                    
                    ruta_muestra = os.path.join(CARPETA_MONITOREO, nombre_muestra)
                    
                    # --- LIMPIEZA DEL NOMBRE DE LA CARPETA ---
                    # Borra .mrxs, .tif, .tiff o .svs (y sufijos como -1) si la carpeta los tiene
                    nombre_limpio = re.sub(r'\.(tiff?|mrxs|svs)(-\d+)?$', '', nombre_muestra, flags=re.IGNORECASE)
                    
                    # Verificar si ya fue totalmente subido a S3
                    flag_uploaded = os.path.join(CARPETA_SALIDA, nombre_limpio, ".uploaded")
                    if os.path.exists(flag_uploaded):
                        PROCESADOS_SESION.add(nombre_muestra)
                        continue

                    json_final_esperado = os.path.join(CARPETA_SALIDA, nombre_limpio, f"{nombre_limpio}_classified.json")

                    # Verificar Archivos mínimos en el server de Windows
                    tiene_analysis = os.path.exists(os.path.join(ruta_muestra, "resultados", "Analysis.json"))
                    tiene_imagenes = os.path.exists(os.path.join(ruta_muestra, "imagenes"))
                    
                    if not (tiene_analysis and tiene_imagenes): continue

                    # Chequeo de estabilidad 
                    ultimo_cambio = obtener_tiempo_modificacion_recursivo(ruta_muestra)
                    if (time.time() - ultimo_cambio) > TIEMPO_ESTABILIDAD:
                        
                        print(f"\n--- 🚀 Detectado nuevo análisis IA: {nombre_limpio} ---")
                        
                        try:
                            # 1. WORKER (Lee el original, corta los tiles WebP) solo si no existe el JSON clasificado
                            if not os.path.exists(json_final_esperado):
                                base_dir = os.path.dirname(os.path.abspath(__file__))
                                worker_exe = os.path.join(base_dir, "worker2.exe")
                                if not os.path.exists(worker_exe):
                                    worker_exe = os.path.join(base_dir, "dist", "worker2.exe")
                                
                                if os.path.exists(worker_exe):
                                    subprocess.run([worker_exe, nombre_muestra], check=True)
                                else:
                                    subprocess.run([sys.executable, os.path.join(base_dir, "worker2.py"), nombre_muestra], check=True)
                            else:
                                print(f"  ⚡ {nombre_limpio}_classified.json ya existe. Procediendo directo a subida S3.")
                            
                            # 2. SUBIR A S3 (Sube los tiles y el JSON limpios)
                            subida_ok = subir_a_s3(nombre_limpio)
                            
                            if subida_ok:
                                try:
                                    with open(flag_uploaded, 'w') as f:
                                        f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
                                except Exception: pass
                                PROCESADOS_SESION.add(nombre_muestra)
                                print(f"  🏁 Ciclo finalizado exitosamente para {nombre_limpio}.")
                            else:
                                print("  ⚠️ Fallo S3. Reintentando luego.")
                                os.utime(ruta_muestra, None)
                            
                        except subprocess.CalledProcessError:
                            print(f"  ❌ Error en Worker.")
                            os.utime(ruta_muestra, None)

        except Exception as e:
            print(f"Error ciclo: {e}")
        
        time.sleep(3)

if __name__ == "__main__":
    main_loop()