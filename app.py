"""Interfaz web de monitoreo de servidores de copias.

Uso:  python app.py   ->  abrir http://localhost:5050
"""

import hmac
import json
import os
import sys

from flask import Flask, jsonify, render_template, request

import avisos
from limpieza import MAX_ARCHIVOS_EN_PLAN, EnSimulacion, Limpiador, Ocupado
from monitor import Monitor

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("BACKUP_CONFIG", os.path.join(BASE, "config.json"))
DATOS = os.environ.get("BACKUP_DATOS", os.path.join(BASE, "data"))

with open(CONFIG, encoding="utf-8") as f:
    config = json.load(f)

app = Flask(__name__)
monitor = Monitor(config, DATOS)
limpiador = Limpiador(monitor, DATOS)


def ruta_base():
    """Prefijo cuando la app se publica dentro de otra dirección (ej. http://hores.local/copias/).
    Se toma de "ruta_base" en la configuración, de la variable BACKUP_RUTA_BASE
    o del encabezado X-Forwarded-Prefix que manda el proxy (nginx)."""
    base = (config.get("ruta_base") or os.environ.get("BACKUP_RUTA_BASE")
            or request.headers.get("X-Forwarded-Prefix") or "")
    base = "/" + base.strip().strip("/") if base.strip().strip("/") else ""
    return base if all(c.isalnum() or c in "/-_." for c in base) else ""


@app.context_processor
def variables_de_pagina():
    return {"base": ruta_base()}


def nombre_pedido():
    return (request.get_json(silent=True) or {}).get("nombre")


def clave_limpieza():
    """Clave para la limpieza manual. Vacía o la del ejemplo ("CAMBIAR") = deshabilitada,
    porque el ejemplo es público."""
    clave = str(config.get("clave_limpieza") or "").strip()
    return "" if clave.upper() == "CAMBIAR" else clave


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/archivos")
def archivos():
    return render_template("archivos.html")


@app.route("/limpieza")
def limpieza():
    return render_template("limpieza.html")


@app.route("/api/estado")
def api_estado():
    return jsonify(monitor.resumen())


@app.route("/api/chequear", methods=["POST"])
def api_chequear():
    nombre = nombre_pedido()
    # La página no espera más de 90 s: si una carpeta está colgada, el monitor la marca solo
    if nombre:
        if not monitor._buscar(nombre):
            return jsonify(error="No existe esa carpeta"), 404
        monitor.chequear_uno(nombre, espera=90)
    else:
        monitor.chequear_todos(espera=90)
    return jsonify(monitor.resumen())


@app.route("/api/silenciar", methods=["POST"])
def api_silenciar():
    datos = request.get_json(silent=True) or {}
    nombre = datos.get("nombre")
    if not monitor._buscar(nombre):
        return jsonify(error="No existe esa carpeta"), 404
    try:
        minutos = int(datos.get("minutos") or 0)
    except (TypeError, ValueError):
        return jsonify(error="Cantidad de minutos inválida"), 400
    if not 0 <= minutos <= 7 * 24 * 60:
        return jsonify(error="Se puede silenciar hasta 7 días"), 400
    monitor.silenciar(nombre, minutos)
    return jsonify(monitor.resumen())


@app.route("/api/historial/limpiar", methods=["POST"])
def api_limpiar_historial():
    monitor.limpiar_historial()
    return jsonify(monitor.resumen())


@app.route("/api/avisos/probar", methods=["POST"])
def api_probar_avisos():
    if not avisos.activos(config.get("avisos")):
        return jsonify(error="No hay avisos por mail ni Telegram activados en la configuración"), 400
    res = avisos.enviar(config.get("avisos"), "[Copias] Prueba de aviso",
                        "Si ves este mensaje, los avisos del monitor de copias funcionan.", esperar=True)
    return jsonify(resultados=res)


# ---------- Limpieza ----------

@app.route("/api/limpieza")
def api_limpieza():
    eventos = [a for a in monitor.resumen()["alertas"] if a["nivel"] == "limpieza"]
    return jsonify(carpetas=limpiador.resumen(), historial=eventos,
                   manual_habilitada=bool(clave_limpieza()))


@app.route("/api/limpieza/simular", methods=["POST"])
def api_limpieza_simular():
    try:
        plan = limpiador.simular(nombre_pedido())
    except KeyError:
        return jsonify(error="Esa carpeta no tiene limpieza configurada"), 404
    except Exception as e:
        return jsonify(error=f"No se pudo leer la carpeta: {e}"), 500
    plan["recortado"] = len(plan["archivos"]) > MAX_ARCHIVOS_EN_PLAN
    plan["archivos"] = plan["archivos"][:MAX_ARCHIVOS_EN_PLAN]
    return jsonify(plan)


@app.route("/api/limpieza/ejecutar", methods=["POST"])
def api_limpieza_ejecutar():
    datos = request.get_json(silent=True) or {}
    clave = clave_limpieza()
    if not clave:
        return jsonify(error="La limpieza manual está deshabilitada "
                             "(falta definir clave_limpieza en la configuración)"), 403
    if not hmac.compare_digest(str(datos.get("clave", "")).encode(), clave.encode()):
        return jsonify(error="Clave incorrecta"), 403
    try:
        res = limpiador.ejecutar(datos.get("nombre"), real=True, origen="manual")
    except KeyError:
        return jsonify(error="Esa carpeta no tiene limpieza configurada"), 404
    except (EnSimulacion, Ocupado) as e:
        return jsonify(error=str(e)), 409
    except Exception as e:
        return jsonify(error=str(e)), 500
    return jsonify(res)


if __name__ == "__main__":
    # Que los mensajes aparezcan en el log al momento (aunque la salida vaya a un archivo)
    for salida in (sys.stdout, sys.stderr):
        try:
            salida.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):
            pass
    monitor.iniciar()
    limpiador.iniciar()
    host, puerto = config.get("host_web", "0.0.0.0"), config.get("puerto_web", 5050)
    try:
        from waitress import serve  # servidor web estable para dejarlo corriendo
        print(f"Monitor de copias en http://{host}:{puerto}")
        serve(app, host=host, port=puerto, threads=8)
    except ImportError:
        app.run(host=host, port=puerto)
