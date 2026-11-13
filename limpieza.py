"""Limpieza automática de copias viejas para hacer lugar a las nuevas.

Cada carpeta puede tener en config.json un bloque "limpieza" con estas reglas (todas opcionales):

  "libre_minimo_gb":   borra las copias más viejas hasta que el disco tenga al menos X GB libres
  "limite_gb":         borra las copias más viejas hasta que la carpeta ocupe como máximo X GB
  "liberar_gb":        en cada limpieza borra las copias más viejas hasta liberar X GB
  "dias_retencion":    borra las copias de más de N días

Protecciones (siempre se respetan):
  "conservar_minimo":  nunca borra las N copias más nuevas de cada sector o sistema (por defecto 3)
  "edad_minima_dias":  nunca borra archivos con menos de N días (por defecto 2)
  "extensiones":       solo borra archivos con estas extensiones (ej. [".7z", ".zip"])

Y además:
  "activa":            si se ejecuta sola periódicamente
  "simulacion":        true = solo muestra lo que borraría, no borra nada
  "cada_horas":        cada cuántas horas se ejecuta
"""

import json
import os
import posixpath
import re
import shutil
import threading
import time
from collections import defaultdict, namedtuple
from datetime import datetime

from monitor import conectar_ssh, preparar_ruta

GB = 1024 ** 3
MAX_ARCHIVOS_EN_PLAN = 2000  # cuántos archivos del plan se devuelven a la página
Uso = namedtuple("Uso", "total used free")


def fecha(ts):
    return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M:%S")


def gb(b):
    return f"{b / GB:.1f} GB"


# ---------- Acceso a los archivos (carpeta montada / de red, o SSH) ----------

class AccesoRuta:
    def __init__(self, srv):
        self.base = os.path.abspath(preparar_ruta(srv))

    def listar(self):
        archivos = []
        for raiz, _, nombres in os.walk(self.base):
            for a in nombres:
                p = os.path.join(raiz, a)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                archivos.append((st.st_mtime, st.st_size, os.path.relpath(p, self.base)))
        return archivos, shutil.disk_usage(self.base)

    def borrar(self, rel, mtime, tamano):
        p = os.path.abspath(os.path.join(self.base, rel))
        if os.path.commonpath([p, self.base]) != self.base or p == self.base:
            raise RuntimeError("ruta fuera de la carpeta de copias")
        st = os.stat(p)
        if abs(st.st_mtime - mtime) > 2 or st.st_size != tamano:
            raise RuntimeError("el archivo cambió desde que se planificó la limpieza")
        os.remove(p)

    def cerrar(self):
        pass


class AccesoSSH:
    def __init__(self, srv):
        self.base = srv["ruta_backups"].rstrip("/").replace("'", "")
        self.cli = conectar_ssh(srv)
        self.sftp = self.cli.open_sftp()

    def _run(self, cmd):
        _, out, _ = self.cli.exec_command(cmd, timeout=300)
        return out.read().decode(errors="replace")

    def listar(self):
        out = self._run(f"find '{self.base}' -type f -printf '%T@\\t%s\\t%P\\n' 2>/dev/null")
        archivos = []
        for linea in out.splitlines():
            try:
                t, s, p = linea.split("\t", 2)
                archivos.append((float(t), int(s), p))
            except ValueError:
                continue
        df = self._run(f"df -P -B1 '{self.base}' | tail -1").split()
        uso = Uso(int(df[1]), int(df[2]), int(df[3]))
        return archivos, uso

    def borrar(self, rel, mtime, tamano):
        if rel.startswith("/") or ".." in rel.split("/"):
            raise RuntimeError("ruta fuera de la carpeta de copias")
        p = posixpath.join(self.base, rel)
        st = self.sftp.stat(p)
        if abs(st.st_mtime - mtime) > 2 or st.st_size != tamano:
            raise RuntimeError("el archivo cambió desde que se planificó la limpieza")
        self.sftp.remove(p)

    def cerrar(self):
        self.cli.close()


def abrir_acceso(srv):
    return AccesoSSH(srv) if srv.get("modo") == "ssh" else AccesoRuta(srv)


# ---------- Plan: qué archivos borrar y por qué ----------

FECHA_EN_NOMBRE = re.compile(r"(19|20)\d{2}[-_. ]?[01]\d[-_. ]?[0-3]\d")


FECHA_HORA = re.compile(r"((?:19|20)\d{2})[-_. ]?([01]\d)[-_. ]?([0-3]\d)"
                        r"(?:[T _-]?([0-2]\d)[;:._-]?([0-5]\d)(?:[;:._-]?([0-5]\d))?)?")


def fecha_en_ruta(rel):
    """Fecha (timestamp) escrita en el nombre del archivo o de su carpeta, o None."""
    for m in reversed(list(FECHA_HORA.finditer(rel.replace("\\", "/")))):
        a, me, d, h, mi, s = m.groups()
        try:
            return datetime(int(a), int(me), int(d), int(h or 0), int(mi or 0), int(s or 0)).timestamp()
        except ValueError:
            continue
    return None


def fecha_efectiva(mtime, rel):
    en_nombre = fecha_en_ruta(rel)
    return max(mtime, en_nombre) if en_nombre else mtime


def _sin_fecha(texto):
    """Lo que hay antes de la fecha ('ADMINISTRACION 2026-11-12 ...' -> 'administracion')."""
    m = FECHA_EN_NOMBRE.search(texto)
    return (texto[:m.start()] if m else texto).strip(" _-.").lower(), bool(m)


def grupo_de(rel):
    """Identifica a qué copia pertenece un archivo, para proteger las más nuevas de cada una.
    'ADMINISTRACION 2026-11-12 14;16;19 (Completo).7z'    -> '/administracion'
    'Atila7202611121707.zip'                            -> '/atila7'
    'Evaluaciones/snapshot_20261020T152000Z/database.sql' -> 'evaluaciones/snapshot/database.sql'"""
    partes = rel.replace("\\", "/").split("/")
    # Carpetas con fecha en el nombre (una carpeta por copia): se quita la fecha
    carpetas = []
    for c in partes[:-1]:
        sin, tenia = _sin_fecha(c)
        carpetas.append((sin or "*") if tenia else c)
    nombre = partes[-1]
    prefijo, tenia = _sin_fecha(nombre)
    if not tenia:
        # Sin fecha en el nombre: se agrupa ignorando los números ("copia_40d.zip" y "copia_50d.zip" van juntos)
        prefijo = re.sub(r"\d+", "", os.path.splitext(nombre)[0]).strip(" _-.").lower()
    return "/".join(carpetas) + "/" + (prefijo or nombre.lower())


def planificar(reglas, archivos, uso, ahora=None):
    ahora = ahora or time.time()
    exts = tuple(e.lower() for e in (reglas.get("extensiones") or []))
    conservar = int(reglas.get("conservar_minimo", 3))
    edad_min = float(reglas.get("edad_minima_dias", 2))
    total = sum(s for _, s, _ in archivos)

    # Fecha efectiva de cada copia: la más nueva entre la de modificación y la del nombre.
    # Así una fecha de modificación rota (ej. 01/01/1980) no hace parecer vieja a una copia nueva.
    # (fecha efectiva, tamaño, ruta, fecha de modificación real)
    archivos = [(fecha_efectiva(t, rel), s, rel, t) for t, s, rel in archivos]

    # Protegidos: los N más nuevos de cada grupo de copias
    # (grupo = subcarpeta + nombre antes de la fecha, ej. "ADMINISTRACION" o "Atila7")
    por_grupo = defaultdict(list)
    for a in archivos:
        if not exts or a[2].lower().endswith(exts):
            por_grupo[grupo_de(a[2])].append(a)
    protegidos = set()
    for lista in por_grupo.values():
        lista.sort(reverse=True)
        protegidos.update(x[2] for x in lista[:conservar])

    candidatos = sorted(  # del más viejo al más nuevo
        a for a in archivos
        if a[2] not in protegidos
        and (ahora - a[0]) / 86400 >= edad_min
        and (not exts or a[2].lower().endswith(exts))
    )

    borrar, elegidos, liberado = [], set(), 0

    def elegir(a, motivo):
        nonlocal liberado
        # "ts" es la fecha de modificación real: se usa para verificar el archivo antes de borrarlo
        borrar.append({"nombre": a[2], "ts": a[3], "fecha": fecha(a[0]), "tamano": a[1],
                       "dias": round((ahora - a[0]) / 86400, 1), "motivo": motivo})
        elegidos.add(a[2])
        liberado += a[1]

    # 1) Antigüedad
    dias = reglas.get("dias_retencion")
    if dias:
        for a in candidatos:
            if (ahora - a[0]) / 86400 > float(dias):
                elegir(a, f"tiene más de {dias} días")

    # 2) Espacio: se toma la regla que pida liberar más
    necesario, motivo = 0, ""
    if reglas.get("liberar_gb"):
        n = float(reglas["liberar_gb"]) * GB
        if n > necesario:
            necesario, motivo = n, f"liberar {reglas['liberar_gb']} GB por limpieza"
    if reglas.get("limite_gb"):
        n = total - float(reglas["limite_gb"]) * GB
        if n > necesario:
            necesario, motivo = n, f"la carpeta supera {reglas['limite_gb']} GB"
    if reglas.get("libre_minimo_gb"):
        n = float(reglas["libre_minimo_gb"]) * GB - uso.free
        if n > necesario:
            necesario, motivo = n, f"el disco tiene menos de {reglas['libre_minimo_gb']} GB libres"

    for a in candidatos:
        if liberado >= necesario:
            break
        if a[2] not in elegidos:
            elegir(a, motivo)

    falta = max(0, necesario - liberado)
    return {
        "carpeta_bytes": total,
        "archivos_total": len(archivos),
        "disco_total": uso.total,
        "disco_libre": uso.free,
        "protegidos": len(protegidos),
        "a_borrar": len(borrar),
        "liberaria": liberado,
        "libre_despues": uso.free + liberado,
        "carpeta_despues": total - liberado,
        "falta": falta,
        "archivos": borrar,
    }


def describir_reglas(reglas):
    """Texto legible de las reglas, para mostrar en la página."""
    r = []
    if reglas.get("libre_minimo_gb"):
        r.append(f"Mantener al menos {reglas['libre_minimo_gb']} GB libres en el disco")
    if reglas.get("limite_gb"):
        r.append(f"La carpeta no puede ocupar más de {reglas['limite_gb']} GB")
    if reglas.get("liberar_gb"):
        r.append(f"Liberar {reglas['liberar_gb']} GB en cada limpieza")
    if reglas.get("dias_retencion"):
        r.append(f"Borrar copias de más de {reglas['dias_retencion']} días")
    r.append(f"Siempre conserva las {reglas.get('conservar_minimo', 3)} copias más nuevas de cada sector o sistema")
    r.append(f"Nunca borra copias de menos de {reglas.get('edad_minima_dias', 2)} días")
    if reglas.get("extensiones"):
        r.append("Solo borra archivos " + ", ".join(reglas["extensiones"]))
    return r


# ---------- Ejecución y programación ----------

class Limpiador:
    def __init__(self, monitor, carpeta_datos):
        self.monitor = monitor
        self.config = monitor.config
        self.archivo = os.path.join(carpeta_datos, "limpieza.json")   # última ejecución de cada carpeta
        self.log = os.path.join(carpeta_datos, "limpieza.log")        # un renglón por archivo borrado
        self.lock = threading.Lock()
        self.turno = threading.Lock()  # se ejecuta una limpieza por vez
        self.en_curso = set()
        self.arranque = time.time() + 60  # primera revisión, 1 minuto después de iniciar
        try:
            with open(self.archivo, encoding="utf-8") as f:
                self.ultimas = json.load(f)
        except (OSError, ValueError):
            self.ultimas = {}

    def _guardar(self):
        tmp = self.archivo + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.ultimas, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.archivo)

    def carpetas(self):
        """Tareas de limpieza: cada una es {nombre, srv (acceso a la carpeta), reglas}.

        Se definen en la lista "limpiezas" de la configuración, apuntando a una carpeta
        monitoreada ("servidor") y opcionalmente a una subcarpeta dentro de ella.
        También se acepta un bloque "limpieza" dentro de una carpeta de "servidores"."""
        servidores = {s["nombre"]: s for s in self.config["servidores"]}
        tareas = [{"nombre": s["nombre"], "srv": s, "reglas": s["limpieza"]}
                  for s in self.config["servidores"] if s.get("limpieza")]
        for t in self.config.get("limpiezas", []):
            base = servidores.get(t.get("servidor"))
            if not base:
                continue
            srv = dict(base)
            if t.get("subcarpeta"):
                ruta = base["ruta_backups"].rstrip("\\/")
                sep = "/" if base.get("modo") == "ssh" or "\\" not in ruta else "\\"
                srv["ruta_backups"] = ruta + sep + t["subcarpeta"].strip("\\/")
            tareas.append({"nombre": t["nombre"], "srv": srv, "reglas": t["reglas"],
                           "descripcion": t.get("descripcion", "")})
        return tareas

    def _tarea(self, nombre):
        return next((t for t in self.carpetas() if t["nombre"] == nombre), None)

    def simular(self, nombre):
        t = self._tarea(nombre)
        if not t:
            raise KeyError(nombre)
        acc = abrir_acceso(t["srv"])
        try:
            archivos, uso = acc.listar()
        finally:
            acc.cerrar()
        return planificar(t["reglas"], archivos, uso)

    def ejecutar(self, nombre, real, origen):
        """Planifica y, si real=True, borra. Devuelve el resumen de lo hecho."""
        t = self._tarea(nombre)
        if not t:
            raise KeyError(nombre)
        with self.lock:
            if nombre in self.en_curso:
                raise RuntimeError("ya hay una limpieza en curso para esta carpeta")
            self.en_curso.add(nombre)
        inicio = time.time()
        res = {"fecha": fecha(inicio), "ts": inicio, "origen": origen, "real": real}
        acc = None
        # Una limpieza por vez: varias tareas pueden tocar el mismo disco
        self.turno.acquire()
        try:
            acc = abrir_acceso(t["srv"])
            archivos, uso = acc.listar()
            plan = planificar(t["reglas"], archivos, uso)
            res.update({k: v for k, v in plan.items() if k != "archivos"})
            borrados, liberado, errores = 0, 0, []
            if real:
                with open(self.log, "a", encoding="utf-8") as log:
                    for a in plan["archivos"]:
                        try:
                            acc.borrar(a["nombre"], a["ts"], a["tamano"])
                            borrados += 1
                            liberado += a["tamano"]
                            log.write(json.dumps({"fecha": fecha(time.time()), "carpeta": nombre,
                                                  "archivo": a["nombre"], "tamano": a["tamano"],
                                                  "modificado": a["fecha"], "motivo": a["motivo"]},
                                                 ensure_ascii=False) + "\n")
                        except Exception as e:
                            errores.append(f"{a['nombre']}: {e}")
            res.update(borrados=borrados, liberado=liberado, errores=errores[:20], cant_errores=len(errores))
            self._registrar(nombre, res)
            return res
        except Exception as e:
            res.update(error=str(e))
            self.monitor.registrar_evento(nombre, f"Limpieza: no se pudo ejecutar ({e})", "limpieza")
            raise
        finally:
            if acc:
                acc.cerrar()
            self.turno.release()
            with self.lock:
                self.ultimas[nombre] = res
                self._guardar()
                self.en_curso.discard(nombre)

    def _registrar(self, nombre, res):
        tipo = "" if res["real"] else " (simulación)"
        if res["real"]:
            if res["borrados"]:
                msg = f"Limpieza{tipo}: se borraron {res['borrados']} archivos y se liberaron {gb(res['liberado'])}"
            else:
                msg = "Limpieza: no hizo falta borrar nada"
            if res["cant_errores"]:
                msg += f" · {res['cant_errores']} archivos no se pudieron borrar"
        else:
            msg = (f"Limpieza{tipo}: borraría {res['a_borrar']} archivos ({gb(res['liberaria'])})"
                   if res["a_borrar"] else f"Limpieza{tipo}: no haría falta borrar nada")
        if res["falta"] > 0:
            msg += f" · Atención: faltan {gb(res['falta'])} y no hay más copias que se puedan borrar"
        aviso = None
        if res["real"] and (res["borrados"] or res["cant_errores"]):
            aviso = "limpieza realizada"
        if res["falta"] > 0:
            aviso = "la limpieza no alcanza"
        self.monitor.registrar_evento(nombre, msg, "limpieza", aviso=aviso)

    def proxima(self, t):
        ult = self.ultimas.get(t["nombre"], {}).get("ts")
        if not ult:  # nunca se ejecutó: corre apenas arranca el programador
            return self.arranque
        return max(ult + float(t["reglas"].get("cada_horas", 24)) * 3600, self.arranque)

    def revisar_programadas(self):
        for t in self.carpetas():
            reglas = t["reglas"]
            if not reglas.get("activa") or time.time() < self.proxima(t):
                continue
            try:
                self.ejecutar(t["nombre"], real=not reglas.get("simulacion", True), origen="automática")
            except Exception as e:
                print(f"[limpieza] {t['nombre']}: {e}")

    def iniciar(self):
        def bucle():
            time.sleep(60)  # deja que el monitor haga su primer chequeo
            while True:
                self.revisar_programadas()
                time.sleep(300)
        threading.Thread(target=bucle, daemon=True).start()

    def resumen(self):
        out = []
        for t in self.carpetas():
            reglas = t["reglas"]
            n = t["nombre"]
            out.append({
                "nombre": n,
                "descripcion": t.get("descripcion", ""),
                "activa": bool(reglas.get("activa")),
                "simulacion": bool(reglas.get("simulacion", True)),
                "cada_horas": reglas.get("cada_horas", 24),
                "reglas": describir_reglas(reglas),
                "proxima": fecha(self.proxima(t)) if reglas.get("activa") else None,
                "en_curso": n in self.en_curso,
                "ultima": self.ultimas.get(n),
            })
        return out
