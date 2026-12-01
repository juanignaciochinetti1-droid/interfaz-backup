"""Limpieza automática de copias viejas para hacer lugar a las nuevas.

Cada carpeta puede tener en config.json un bloque "limpieza" con estas reglas (todas opcionales):

  "libre_minimo_gb":   borra las copias más viejas hasta que el disco tenga al menos X GB libres
  "limite_gb":         borra las copias más viejas hasta que la carpeta ocupe como máximo X GB
  "liberar_gb":        en cada limpieza borra las copias más viejas hasta liberar X GB
  "solo_si_libre_menor_gb": con liberar_gb, solo libera si el disco tiene menos de X GB libres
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

from monitor import RECIEN_ESCRITO_SEG, conectar_ssh, en_transferencia, preparar_ruta

GB = 1024 ** 3
MAX_ARCHIVOS_EN_PLAN = 2000  # cuántos archivos del plan se devuelven a la página
REINTENTO_SEG = 30 * 60      # si una limpieza falla (ej. servidor caído), se reintenta a los 30 min


class EnSimulacion(Exception):
    """Se pidió borrar de verdad en una tarea que está en modo simulación."""


class Ocupado(Exception):
    """Ya hay una limpieza en curso."""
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
        if en_transferencia(st.st_mtime):
            raise RuntimeError("el archivo se está transfiriendo")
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
        if en_transferencia(st.st_mtime):
            raise RuntimeError("el archivo se está transfiriendo")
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


def _carpetas_sin_fecha(carpetas):
    """Quita la fecha de las carpetas que la tienen (una carpeta por copia)."""
    out = []
    for c in carpetas:
        sin, tenia = _sin_fecha(c)
        out.append((sin or "*") if tenia else c)
    return out


def unidad_de(rel):
    """Una copia es un archivo suelto o una carpeta con fecha que tiene varios archivos
    (ej. 'Evaluaciones/snapshot_20261020T152000Z/'). Devuelve (clave de la copia, es_carpeta).
    Así una copia en carpeta se borra completa y no queda a medias."""
    partes = rel.replace("\\", "/").split("/")
    for i in range(len(partes) - 2, -1, -1):
        if FECHA_EN_NOMBRE.search(partes[i]):
            return "/".join(partes[:i + 1]), True
    return rel.replace("\\", "/"), False


def grupo_de(rel, es_carpeta=False):
    """Identifica a qué serie pertenece una copia, para proteger las más nuevas de cada una.
    'ADMINISTRACION 2026-11-12 14;16;19 (Completo).7z'    -> '/administracion'
    'Atila7202611121707.zip'                            -> '/atila7'
    'Evaluaciones/snapshot_20261020T152000Z' (carpeta)   -> 'evaluaciones/snapshot'"""
    partes = rel.replace("\\", "/").split("/")
    if es_carpeta:
        return "/".join(_carpetas_sin_fecha(partes))
    carpetas = _carpetas_sin_fecha(partes[:-1])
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

    # Copias: un archivo suelto o una carpeta con fecha (se borra completa).
    # Los archivos con fecha 1980 se están transfiriendo (o la copia quedó cortada): no se borran
    # y tampoco cuentan como una de las copias buenas que se protegen.
    unidades = defaultdict(list)
    transfiriendo = 0
    for t, s, rel in archivos:
        # Mientras copia, robocopy alterna la fecha entre 1980 y la hora actual: un archivo
        # modificado hace muy poco también puede estar a medias
        if en_transferencia(t) or 0 <= ahora - t < RECIEN_ESCRITO_SEG:
            transfiriendo += 1
            continue
        if not exts or rel.lower().endswith(exts):
            unidades[unidad_de(rel)].append((t, s, rel))

    # Fecha efectiva de cada copia: la más nueva entre la de modificación y la del nombre.
    # Así una fecha de modificación rota (ej. 01/01/1980) no hace parecer vieja a una copia nueva.
    # (fecha efectiva, tamaño, clave, es_carpeta, [(fecha real, tamaño, ruta), ...])
    copias = [(max(fecha_efectiva(t, rel) for t, _, rel in fs), sum(s for _, s, _ in fs), clave, carpeta, fs)
              for (clave, carpeta), fs in unidades.items()]

    # Protegidas: las N más nuevas de cada serie de copias
    # (serie = subcarpeta + nombre antes de la fecha, ej. "ADMINISTRACION" o "Atila7")
    por_grupo = defaultdict(list)
    for c in copias:
        por_grupo[grupo_de(c[2], c[3])].append(c)
    protegidos = set()
    for lista in por_grupo.values():
        lista.sort(key=lambda c: (c[0], c[2]), reverse=True)
        protegidos.update(c[2] for c in lista[:conservar])

    candidatos = sorted(  # de la más vieja a la más nueva
        (c for c in copias if c[2] not in protegidos and (ahora - c[0]) / 86400 >= edad_min),
        key=lambda c: (c[0], c[2]))

    borrar, elegidos, liberado = [], set(), 0

    def elegir(c, motivo):
        nonlocal liberado
        for t, s, rel in sorted(c[4], key=lambda x: x[2]):
            # "ts" es la fecha de modificación real: se usa para verificar el archivo antes de borrarlo
            borrar.append({"nombre": rel, "ts": t, "fecha": fecha(c[0]), "tamano": s,
                           "dias": round((ahora - c[0]) / 86400, 1), "motivo": motivo})
        elegidos.add(c[2])
        liberado += c[1]

    # 1) Antigüedad
    dias = reglas.get("dias_retencion")
    if dias:
        for a in candidatos:
            if (ahora - a[0]) / 86400 > float(dias):
                elegir(a, f"tiene más de {dias} días")

    # 2) Espacio: se toma la regla que pida liberar más
    necesario, motivo = 0, ""
    umbral = reglas.get("solo_si_libre_menor_gb")
    if reglas.get("liberar_gb") and (not umbral or uso.free < float(umbral) * GB):
        n = float(reglas["liberar_gb"]) * GB
        if n > necesario:
            necesario, motivo = n, f"liberar {reglas['liberar_gb']} GB por limpieza" + (
                f" (el disco tiene menos de {umbral} GB libres)" if umbral else "")
    if reglas.get("limite_gb"):
        n = total - float(reglas["limite_gb"]) * GB
        if n > necesario:
            necesario, motivo = n, f"la carpeta supera {reglas['limite_gb']} GB"
    if reglas.get("libre_minimo_gb"):
        n = float(reglas["libre_minimo_gb"]) * GB - uso.free
        if n > necesario:
            necesario, motivo = n, f"el disco tiene menos de {reglas['libre_minimo_gb']} GB libres"

    for c in candidatos:
        if liberado >= necesario:
            break
        if c[2] not in elegidos:
            elegir(c, motivo)

    falta = max(0, necesario - liberado)
    return {
        "carpeta_bytes": total,
        "archivos_total": len(archivos),
        "copias_a_borrar": len(elegidos),
        "transfiriendo": transfiriendo,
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
        t = f"Liberar {reglas['liberar_gb']} GB en cada limpieza"
        if reglas.get("solo_si_libre_menor_gb"):
            t += f", solo si el disco tiene menos de {reglas['solo_si_libre_menor_gb']} GB libres"
        r.append(t)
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
        tareas = [{"nombre": s["nombre"], "srv": s, "reglas": s["limpieza"], "excluir": []}
                  for s in self.config["servidores"] if s.get("limpieza")]
        definidas = [t for t in self.config.get("limpiezas", []) if t.get("servidor") in servidores]

        def sub(t):
            return t.get("subcarpeta", "").replace("\\", "/").strip("/")

        for t in definidas:
            base = servidores[t["servidor"]]
            srv = dict(base)
            if sub(t):
                ruta = base["ruta_backups"].rstrip("\\/")
                sep = "/" if base.get("modo") == "ssh" or "\\" not in ruta else "\\"
                srv["ruta_backups"] = ruta + sep + sub(t).replace("/", sep)
            # Las subcarpetas que tienen su propia tarea no se tocan desde la tarea que las contiene
            # (ej. "TrueNAS" no borra en "Backups_Servernew", que tiene sus propias reglas).
            pre = sub(t) + "/" if sub(t) else ""
            excluir = [sub(o)[len(pre):] for o in definidas
                       if o is not t and o["servidor"] == t["servidor"]
                       and sub(o) and (sub(o).lower() + "/").startswith(pre.lower()) and sub(o) != sub(t)]
            tareas.append({"nombre": t["nombre"], "srv": srv, "reglas": t["reglas"],
                           "descripcion": t.get("descripcion", ""), "excluir": excluir})
        return tareas

    def _listar(self, t, acc):
        archivos, uso = acc.listar()
        if t.get("excluir"):
            fuera = tuple(e.lower() + "/" for e in t["excluir"])
            archivos = [a for a in archivos if not a[2].replace("\\", "/").lower().startswith(fuera)]
        return archivos, uso

    def _tarea(self, nombre):
        return next((t for t in self.carpetas() if t["nombre"] == nombre), None)

    def simular(self, nombre):
        t = self._tarea(nombre)
        if not t:
            raise KeyError(nombre)
        acc = abrir_acceso(t["srv"])
        try:
            archivos, uso = self._listar(t, acc)
        finally:
            acc.cerrar()
        return planificar(t["reglas"], archivos, uso)

    def ejecutar(self, nombre, real, origen):
        """Planifica y, si real=True, borra. Devuelve el resumen de lo hecho."""
        t = self._tarea(nombre)
        if not t:
            raise KeyError(nombre)
        if real and t["reglas"].get("simulacion", True):
            raise EnSimulacion("Esta tarea está en modo simulación: no borra archivos. "
                               "Para borrar de verdad hay que cambiar \"simulacion\" a false en la configuración.")
        with self.lock:
            if nombre in self.en_curso:
                raise Ocupado("Ya hay una limpieza en curso para esta carpeta")
            self.en_curso.add(nombre)
        # Una limpieza por vez: varias tareas pueden tocar el mismo disco.
        # Las automáticas esperan su turno; la manual avisa en lugar de dejar colgada la página.
        if not self.turno.acquire(blocking=origen != "manual"):
            with self.lock:
                self.en_curso.discard(nombre)
            raise Ocupado("Hay otra limpieza en curso. Probá de nuevo en unos minutos.")
        inicio = time.time()
        res = {"fecha": fecha(inicio), "ts": inicio, "origen": origen, "real": real}
        acc = None
        try:
            acc = abrir_acceso(t["srv"])
            archivos, uso = self._listar(t, acc)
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
        ultima = self.ultimas.get(t["nombre"]) or {}
        ult = ultima.get("ts")
        if not ult:  # nunca se ejecutó: corre apenas arranca el programador
            return self.arranque
        # Si falló (ej. servidor caído) se reintenta pronto, sin esperar el ciclo completo
        espera = REINTENTO_SEG if ultima.get("error") else float(t["reglas"].get("cada_horas", 24)) * 3600
        return max(ult + espera, self.arranque)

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
