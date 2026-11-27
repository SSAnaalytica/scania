import os
import json
import uuid
import sys
import time
import concurrent.futures
import re

# --- CONFIGURACIÓN ---
CARPETA_ENTRADA = r"D:\server"
CARPETA_SALIDA = r"D:\clasificados"

# --- INYECCIÓN MOTOR VIPS ---
VIPS_BIN = r"C:\vips\bin" 

if os.path.exists(VIPS_BIN):
    os.environ['PATH'] = VIPS_BIN + os.pathsep + os.environ['PATH']
    if hasattr(os, 'add_dll_directory'):
        try: os.add_dll_directory(VIPS_BIN)
        except: pass
else:
    print(f"⚠️ [WORKER] No se encontró C:\\vips\\bin. Puede fallar el WebP.")

FRAME_WIDTH = 256
FRAME_HEIGHT = 256
HALF_W = FRAME_WIDTH // 2
HALF_H = FRAME_HEIGHT // 2

# Dimensiones ampliadas para la Zona de Transformación (Cruceta 1024x1024)
TZC_WIDTH = 1024
TZC_HEIGHT = 1024
TZC_HALF_W = TZC_WIDTH // 2
TZC_HALF_H = TZC_HEIGHT // 2

MAX_WORKERS = 16 

try:
    import pyvips
    pyvips.cache_set_max(0) 
    pyvips.cache_set_max_mem(0)
except ImportError:
    print("❌ Error: pyvips no instalado.")
    sys.exit(1)

def calcular_centro_desde_shape(shape_string):
    try:
        partes = [float(p) for p in re.split(r'[,;\s]+', str(shape_string).strip()) if p]
        if len(partes) < 2:
            return None, None
        if len(partes) % 2 != 0:
            partes = partes[1:]
        coords_x = partes[0::2]
        coords_y = partes[1::2]
        if not coords_x or not coords_y:
            return None, None
        cx = sum(coords_x) / len(coords_x)
        cy = sum(coords_y) / len(coords_y)
        return int(round(cx)), int(round(cy))
    except Exception:
        return None, None

def generar_cruceta_9_campos(img_w, img_h, shapes=None):
    """
    Genera 9 campos de 1024x1024 en cruceta extendida sobre el círculo de la muestra (>= 15mm x 15mm):
    - Centro
    - Norte 1 (interior) y Norte 2 (periferia)
    - Sur 1 (interior) y Sur 2 (periferia)
    - Oeste 1 (interior) y Oeste 2 (periferia)
    - Este 1 (interior) y Este 2 (periferia)
    """
    cx, cy = img_w // 2, img_h // 2
    radio = int(min(img_w, img_h) * 0.40)
    
    if shapes:
        xs, ys = [], []
        for k, v in shapes.items():
            if k == "_" or not isinstance(v, dict): continue
            if "Shape" in v:
                sh_x, sh_y = calcular_centro_desde_shape(v["Shape"])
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

    radio = max(radio, 3000)
    dist_interior = int(radio * 0.35)   # Nivel 1 (~35% del radio)
    dist_periferia = int(radio * 0.70)  # Nivel 2 (~70% del radio)

    cruceta = [
        {"Nombre": "Centro", "x": cx, "y": cy},
        {"Nombre": "Norte_1", "x": cx, "y": max(512, cy - dist_interior)},
        {"Nombre": "Norte_2", "x": cx, "y": max(512, cy - dist_periferia)},
        {"Nombre": "Sur_1", "x": cx, "y": min(img_h - 512, cy + dist_interior)},
        {"Nombre": "Sur_2", "x": cx, "y": min(img_h - 512, cy + dist_periferia)},
        {"Nombre": "Oeste_1", "x": max(512, cx - dist_interior), "y": cy},
        {"Nombre": "Oeste_2", "x": max(512, cx - dist_periferia), "y": cy},
        {"Nombre": "Este_1", "x": min(img_w - 512, cx + dist_interior), "y": cy},
        {"Nombre": "Este_2", "x": min(img_w - 512, cx + dist_periferia), "y": cy},
    ]
    return cruceta

def tarea_cortar_tile(args):
    if len(args) == 7:
        image, left, top, crop_w, crop_h, dir_destino, tile_id = args
    else:
        image, left, top, dir_destino, tile_id = args
        crop_w, crop_h = FRAME_WIDTH, FRAME_HEIGHT
    try:
        tile = image.crop(left, top, crop_w, crop_h)
        filename = f"{tile_id}.webp"
        path_tile = os.path.join(dir_destino, filename)
        tile.write_to_file(path_tile, Q=80, strip=True)
        return True
    except Exception as e:
        return False

def procesar_muestra(id_carpeta_entrada):
    start_time = time.time()
    nombre_limpio = re.sub(r'\.(tiff?|mrxs|svs)(-\d+)?$', '', id_carpeta_entrada, flags=re.IGNORECASE)
    
    print(f"  ⚡ [WORKER] Procesando: {id_carpeta_entrada} (Nombre limpio: {nombre_limpio})")

    ruta_base = os.path.join(CARPETA_ENTRADA, id_carpeta_entrada)
    ruta_json_analysis = os.path.join(ruta_base, "resultados", "Analysis.json")
    ruta_json_cells = os.path.join(ruta_base, "resultados", "Cells.json")
    ruta_imagenes = os.path.join(ruta_base, "imagenes")

    if not (os.path.exists(ruta_json_analysis) and os.path.exists(ruta_json_cells)):
        print("  ⚠️ Faltan JSONs. Abortando.")
        sys.exit(1)

    archivo_tiff = None
    if os.path.exists(ruta_imagenes):
        for f in os.listdir(ruta_imagenes):
            # ✅ CAMBIO: Se añadió .mrxs a las extensiones soportadas
            if f.lower().endswith(('.tiff', '.tif', '.svs', '.mrxs')):
                archivo_tiff = os.path.join(ruta_imagenes, f)
                break
    
    if not archivo_tiff:
        print("  ⚠️ Falta Archivo de Imagen (.mrxs/.tif). Abortando.")
        sys.exit(1)

    dir_destino_base = os.path.join(CARPETA_SALIDA, nombre_limpio)
    dir_destino_frames = os.path.join(dir_destino_base, "frames")
    
    if not os.path.exists(dir_destino_frames): os.makedirs(dir_destino_frames)

    try:
        with open(ruta_json_analysis, 'r', encoding='utf-8-sig') as f:
            data_analysis = json.load(f)
        with open(ruta_json_cells, 'r', encoding='utf-8-sig') as f:
            data_cells = json.load(f)

        image = pyvips.Image.new_from_file(archivo_tiff, access="random")
        img_w, img_h = image.width, image.height

        clasificaciones = data_analysis.get("Analyses",{}).get("Cells",{}).get("Common",{}).get("Attributes",{})
        shapes = data_cells.get("Cells", {}).get("BFBM.Elements", {})
        valores_analisis = data_analysis.get("Analyses", {}).get("AnalysesValues", {})

        resultados_finales = {}
        tareas_pendientes = []
        
        # Identificar IDs anormales para no mezclarlos al muestrear células normales
        codigos_anormales = [
            'Pap.Squamous.ASCUS', 'Pap.Squamous.ASCH', 'Pap.Squamous.LSIL', 
            'Pap.Squamous.HSIL', 'Pap.Squamous.SCC', 'BFBM.Cells.Artefacts'
        ]
        ids_anormales = set()
        for k in codigos_anormales:
            ids_anormales.update(clasificaciones.get(k, []))

        # 1. Clasificaciones estándar del análisis IA
        for nombre_largo, ids_objetos in clasificaciones.items():
            if not ids_objetos: continue
            
            nombre_corto = nombre_largo.split('.')[-1]
            if nombre_corto not in resultados_finales:
                resultados_finales[nombre_corto] = []

            is_tzc = (nombre_corto == "TZC")
            cw = TZC_WIDTH if is_tzc else FRAME_WIDTH
            ch = TZC_HEIGHT if is_tzc else FRAME_HEIGHT
            hw = TZC_HALF_W if is_tzc else HALF_W
            hh = TZC_HALF_H if is_tzc else HALF_H

            for obj_id in ids_objetos:
                shape_info = shapes.get(str(obj_id))
                if shape_info and "Shape" in shape_info:
                    cx, cy = calcular_centro_desde_shape(shape_info["Shape"])
                    
                    if cx is not None:
                        tile_id = str(uuid.uuid4())
                        left = max(0, min(cx - hw, img_w - cw))
                        top = max(0, min(cy - hh, img_h - ch))

                        tareas_pendientes.append((image, left, top, cw, ch, dir_destino_frames, tile_id))
                        
                        hallazgo = {
                            "x": cx, "y": cy,
                            "TileID": tile_id,
                            "S3Key": f"{nombre_limpio}/frames/{tile_id}.webp"
                        }
                        if is_tzc:
                            hallazgo["Width"] = TZC_WIDTH
                            hallazgo["Height"] = TZC_HEIGHT
                        resultados_finales[nombre_corto].append(hallazgo)

        # 2. Generar Cruceta extendida de 9 campos (1024x1024) para Zona de Transformación
        if "TZC" not in resultados_finales:
            resultados_finales["TZC"] = []

        cruceta_9 = generar_cruceta_9_campos(img_w, img_h, shapes)
        for campo in cruceta_9:
            cx, cy = campo["x"], campo["y"]
            tile_id = str(uuid.uuid4())
            left = max(0, min(cx - TZC_HALF_W, img_w - TZC_WIDTH))
            top = max(0, min(cy - TZC_HALF_H, img_h - TZC_HEIGHT))

            tareas_pendientes.append((image, left, top, TZC_WIDTH, TZC_HEIGHT, dir_destino_frames, tile_id))
            resultados_finales["TZC"].append({
                "x": cx, "y": cy,
                "TileID": tile_id,
                "S3Key": f"{nombre_limpio}/frames/{tile_id}.webp",
                "Campo": campo["Nombre"],
                "Width": TZC_WIDTH,
                "Height": TZC_HEIGHT
            })

        # 3. Zonas de Transformación adicionales por coordenadas directas en el JSON (si existen)
        zonas_tzc_coords = (
            data_analysis.get("ZonasTransformacion") or 
            data_analysis.get("TransformationZones") or
            data_analysis.get("Analyses", {}).get("ZonasTransformacion") or
            data_analysis.get("Analyses", {}).get("TransformationZones") or
            []
        )
        if zonas_tzc_coords:
            for item in zonas_tzc_coords:
                cx, cy = None, None
                nombre_campo = "Zona_Adicional"
                if isinstance(item, dict):
                    cx, cy = item.get("x"), item.get("y")
                    nombre_campo = item.get("Nombre", item.get("name", "Zona_Personalizada"))
                    if (cx is None or cy is None) and "Shape" in item:
                        cx, cy = calcular_centro_desde_shape(item["Shape"])
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    cx, cy = int(item[0]), int(item[1])
                elif isinstance(item, str):
                    cx, cy = calcular_centro_desde_shape(item)
                
                if cx is not None and cy is not None:
                    tile_id = str(uuid.uuid4())
                    left = max(0, min(cx - TZC_HALF_W, img_w - TZC_WIDTH))
                    top = max(0, min(cy - TZC_HALF_H, img_h - TZC_HEIGHT))
                    tareas_pendientes.append((image, left, top, TZC_WIDTH, TZC_HEIGHT, dir_destino_frames, tile_id))
                    resultados_finales["TZC"].append({
                        "x": cx, "y": cy,
                        "TileID": tile_id,
                        "S3Key": f"{nombre_limpio}/frames/{tile_id}.webp",
                        "Campo": nombre_campo,
                        "Width": TZC_WIDTH,
                        "Height": TZC_HEIGHT
                    })

        # 4. Extraer hasta 10 células normales (NILM) a 256x256
        if "NILM" not in resultados_finales:
            resultados_finales["NILM"] = []
        
        celulas_normales_actuales = len(resultados_finales["NILM"])
        faltantes_normales = max(0, 10 - celulas_normales_actuales)

        if faltantes_normales > 0:
            candidatos_ids = []
            # Prioridad 1: IDs de Pap.NILM en attributes
            for obj_id in clasificaciones.get("Pap.NILM", []):
                if str(obj_id) in shapes and obj_id not in candidatos_ids:
                    candidatos_ids.append(obj_id)

            # Prioridad 2: Elementos en shapes que no sean lesiones ni artefactos
            if len(candidatos_ids) < faltantes_normales:
                for k_id in shapes.keys():
                    if k_id == "_": continue
                    try: num_id = int(k_id)
                    except ValueError: num_id = k_id
                    if num_id not in ids_anormales and num_id not in candidatos_ids:
                        candidatos_ids.append(num_id)

            # Prioridad 3: Resto de shapes si aún faltan
            if len(candidatos_ids) < faltantes_normales:
                for k_id in shapes.keys():
                    if k_id == "_": continue
                    if k_id not in candidatos_ids:
                        candidatos_ids.append(k_id)

            seleccionados = candidatos_ids[:faltantes_normales]
            for obj_id in seleccionados:
                shape_info = shapes.get(str(obj_id))
                if shape_info and "Shape" in shape_info:
                    cx, cy = calcular_centro_desde_shape(shape_info["Shape"])
                    if cx is not None and cy is not None:
                        tile_id = str(uuid.uuid4())
                        left = max(0, min(cx - HALF_W, img_w - FRAME_WIDTH))
                        top = max(0, min(cy - HALF_H, img_h - FRAME_HEIGHT))

                        tareas_pendientes.append((image, left, top, FRAME_WIDTH, FRAME_HEIGHT, dir_destino_frames, tile_id))
                        resultados_finales["NILM"].append({
                            "x": cx, "y": cy,
                            "TileID": tile_id,
                            "S3Key": f"{nombre_limpio}/frames/{tile_id}.webp"
                        })

        total_tiles = len(tareas_pendientes)
        print(f"  🔥 Cortando {total_tiles} frames con {MAX_WORKERS} hilos...")
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            list(executor.map(tarea_cortar_tile, tareas_pendientes))

        json_final = {
            "MuestraID": nombre_limpio, 
            "Procesado": True,
            "Fecha": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ValoresAnalisis": valores_analisis,
            "Clasificaciones": resultados_finales
        }
        
        # ✅ CAMBIO: Corrección a _classified.json para que el vigilante lo reconozca
        nombre_archivo_json = f"{nombre_limpio}_classified.json"
        path_salida_json = os.path.join(dir_destino_base, nombre_archivo_json)
        
        with open(path_salida_json, 'w', encoding='utf-8') as f:
            json.dump(json_final, f, indent=4)

        tiempo = round(time.time() - start_time, 1)
        print(f"  ✅ [WORKER] Finalizado: {nombre_archivo_json} ({tiempo}s)")
        
        del image
        sys.exit(0)

    except Exception as e:
        print(f"  ❌ [WORKER] Error Fatal: {e}")
        sys.exit(1)

if __name__ == "__main__":
    if len(sys.argv) < 2: 
        print("Uso: python worker.py <ID_CARPETA>")
        sys.exit(1)
    procesar_muestra(sys.argv[1])