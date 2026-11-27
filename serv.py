import http.server
import socketserver
import json
import os
import re
import shutil
import time
import random

# --- CONFIGURACIÓN DIRECTA A DESTINO FINAL ---
PORT = 8080
BASE_FOLDER = r"D:\server"

# Variable para recordar la muestra actual
CURRENT_SAMPLE_NAME = "Muestra_Sin_ID"

class VisionAssemblerHandler(http.server.BaseHTTPRequestHandler):
    
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        return

    def do_POST(self):
        global CURRENT_SAMPLE_NAME
        try:
            request_path = self.path
            is_image_upload = "uploadImage" in request_path
            content_length = int(self.headers.get('Content-Length', 0))
            
            print(f"\n[{time.strftime('%H:%M:%S')}] Recibiendo: {request_path} ({round(content_length/1024/1024, 2)} MB)")
            
            post_data = self.rfile.read(content_length)
            
            # --- LOGIN ---
            if b'"m":"Authorize"' in post_data or b'"m": "Authorize"' in post_data:
                print(" -> [LOGIN] Autorizado.")
                self.respond_json({"Success": True, "Message": ""})
                return

            # --- PROCESAMIENTO ---
            files_temp = []
            try:
                boundary = post_data.split(b'\r\n')[0]
                parts = post_data.split(boundary)
            except:
                parts = []

            temp_dir = os.path.join(BASE_FOLDER, "temp_processing")
            if os.path.exists(temp_dir): shutil.rmtree(temp_dir)
            os.makedirs(temp_dir, exist_ok=True)

            detected_id = None
            is_new_analysis = False

            for part in parts:
                if b'filename=' in part:
                    filename_match = re.search(b'filename="?([^";\r\n]+)"?', part)
                    if filename_match:
                        filename = filename_match.group(1).decode('utf-8')
                        header_end = part.find(b'\r\n\r\n')
                        if header_end != -1:
                            file_content = part[header_end+4:-2]
                            
                            temp_path = os.path.join(temp_dir, filename)
                            with open(temp_path, 'wb') as f:
                                f.write(file_content)
                            files_temp.append(filename)

                            if filename == "Analysis.json":
                                is_new_analysis = True
                                try:
                                    json_str = file_content.decode('utf-8-sig')
                                    json_data = json.loads(json_str)
                                    common = json_data.get("Analyses", {}).get("CommonData", {})
                                    detected_id = common.get("extid")
                                    if not detected_id:
                                        detected_id = common.get("uid")
                                except:
                                    pass

            # --- ORGANIZACIÓN (NOMBRE LIMPIO) ---
            if detected_id:
                clean_id = re.sub(r'\.(tiff?|mrxs|svs)(-\d+)?$', '', str(detected_id), flags=re.IGNORECASE)
                CURRENT_SAMPLE_NAME = "".join([c for c in clean_id if c.isalnum() or c in " ._-"]).strip()
                print(f" -> [NUEVA MUESTRA]: {CURRENT_SAMPLE_NAME}")
            
            # Rutas (Directo en D:\subidos\12ca)
            root_sample_path = os.path.join(BASE_FOLDER, CURRENT_SAMPLE_NAME)
            results_path = os.path.join(root_sample_path, "resultados")
            images_path = os.path.join(root_sample_path, "imagenes")

            for p in [root_sample_path, results_path, images_path]:
                if not os.path.exists(p): os.makedirs(p)

            if is_new_analysis:
                # Limpieza de inicio de sesión para evitar mezclar imágenes viejas
                for f in os.listdir(images_path):
                    try: os.remove(os.path.join(images_path, f))
                    except: pass
                print(f" -> [LIMPIEZA] Carpeta de imágenes reiniciada para {CURRENT_SAMPLE_NAME}")

            for filename in files_temp:
                src = os.path.join(temp_dir, filename)
                ext = os.path.splitext(filename)[1].lower()
                
                if ext in ['.json', '.xml', '.dat']:
                    dst = os.path.join(results_path, filename)
                    if os.path.exists(dst): os.remove(dst)
                    shutil.move(src, dst)
                    print(f" -> [GUARDADO] {filename} en resultados")
                else:
                    dst = os.path.join(images_path, filename)
                    with open(src, 'rb') as f_src:
                        chunk_data = f_src.read()
                        with open(dst, 'ab') as f_dst:
                            f_dst.write(chunk_data)
                    print(f" -> [ENSAMBLANDO] Agregado fragmento a {filename}")

            if os.path.exists(temp_dir): shutil.rmtree(temp_dir)

            # --- RESPUESTA ---
            numeric_id = random.randint(10000, 99999)
            response_data = { "Success": True, "Message": None }
            if is_image_upload:
                response_data["ImageUploaded"] = True
            else:
                response_data["SampleId"] = numeric_id
            
            self.respond_json(response_data)

        except Exception as e:
            print(f" -> [ERROR] {e}")
            self.send_error(500, str(e))

    def respond_json(self, data):
        response_bytes = json.dumps(data).encode('utf-8')
        self.send_response(200)
        self.send_header("Content-type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(response_bytes)))
        self.end_headers()
        self.wfile.write(response_bytes)

class ThreadedHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True

if __name__ == "__main__":
    if not os.path.exists(BASE_FOLDER): os.makedirs(BASE_FOLDER)
    print(f"--- SERVIDOR VISION V14 (DESTINO FINAL) LISTO EN PUERTO {PORT} ---")
    server = ThreadedHTTPServer(("", PORT), VisionAssemblerHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt: pass