"""Chequeos de los servidores de copias: conexión, almacenamiento y última copia."""

import heapq
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta

import avisos

try:
    import paramiko  # solo necesario para servidores en modo "ssh"
except ImportError:
    paramiko = None


class SinAcceso(Exception):
    """El servidor responde pero rechaza usuario/contraseña (o faltan configurarlos)."""


def hacer_ping(host, timeout_s=2):
    flag = "-n" if platform.system() == "Windows" else "-c"
    tflag = ["-w", str(timeout_s * 1000)] if platform.system() == "Windows" else ["-W", str(timeout_s)]
    try:
        r = subprocess.run(["ping", flag, "1", *tflag, host],
                           capture_output=True, timeout=timeout_s + 3)
    except Exception:
        return False
    if platform.system() == "Windows":
        # En Windows, "Host de destino inaccesible" también termina con código 0:
        # solo es una respuesta real si trae TTL=
        return r.returncode == 0 and b"TTL=" in r.stdout.upper()
    return r.returncode == 0


def probar_puerto(host, puerto, timeout_s=3):
    try:
        with socket.create_connection((host, puerto), timeout=timeout_s):
            return True
    except OSError:
        return False


def fecha(ts):
    return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M:%S")


# ---------- Horario de copias (ej. solo de 05:00 a 17:30) ----------

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _hhmm(texto):
    h, m = str(texto).strip().split(":")
    minutos = int(h) * 60 + int(m)
    if not 0 <= minutos <= 24 * 60:
        raise ValueError(f"hora inválida: {texto}")
    return minutos


def ventanas_horario(horario):
    """Tramos del día (en minutos) en que se hacen copias. Admite horarios que cruzan la medianoche."""
    ini, fin = _hhmm(horario.get("desde", "00:00")), _hhmm(horario.get("hasta", "24:00"))
    if ini == fin:
        return [(0, 24 * 60)]
    return [(ini, fin)] if ini < fin else [(0, fin), (ini, 24 * 60)]


def minutos_en_horario(desde, hasta, horario):
    """Minutos entre dos momentos que caen dentro del horario de copias.
    Sin horario, son los minutos totales. Así no se avisa de noche si las copias solo se hacen de día."""
    if hasta <= desde:
        return 0
    if not horario:
        return (hasta - desde) / 60
    tramos = ventanas_horario(horario)
    dias = horario.get("dias")  # 0 = lunes ... 6 = domingo; sin "dias" = todos
    total = 0.0
    dia = datetime.fromtimestamp(desde).date()
    ultimo = datetime.fromtimestamp(hasta).date()
    while dia <= ultimo:
        if dias is None or dia.weekday() in dias:
            base = datetime.combine(dia, datetime.min.time()).timestamp()
            for a, b in tramos:
                ini, fin = max(desde, base + a * 60), min(hasta, base + b * 60)
                if fin > ini:
                    total += fin - ini
        dia += timedelta(days=1)
    return total / 60


def texto_minutos(m):
    m = round(m)
    if m < 60:
        return f"{m} min"
    if m < 48 * 60:
        h, resto = divmod(m, 60)
        return f"{h} h {resto} min" if resto else f"{h} h"
    return f"{m // 1440} días"


def texto_horario(horario):
    if not horario:
        return None
    t = f"de {horario.get('desde', '00:00')} a {horario.get('hasta', '24:00')}"
    if horario.get("dias") is not None:
        t += " (" + ", ".join(DIAS[d] for d in sorted(horario["dias"])) + ")"
    return t


# Robocopy le pone fecha 01/01/1980 a un archivo mientras lo está copiando (o si la copia quedó cortada),
# y le pone la fecha real cuando termina. Esos archivos son copias "en curso", no copias terminadas.
MARCA_INCOMPLETA = datetime(1981, 1, 1).timestamp()
RECIEN_ESCRITO_SEG = 15 * 60  # un archivo modificado hace menos que esto puede estar copiándose todavía


def en_transferencia(mtime):
    return mtime < MARCA_INCOMPLETA


def faltan_credenciales(srv):
    return "CAMBIAR" in str(srv.get("usuario", "")) or "CAMBIAR" in str(srv.get("password", ""))


# ---------- Modo "ruta": carpeta local, unidad de red o ruta UNC (\\servidor\backups) ----------

def conectar_recurso_red(ruta, usuario, password):
    """Si la ruta es de red (\\\\servidor\\recurso\\...) la conecta con usuario/contraseña (Windows)."""
    partes = [p for p in ruta.replace("/", "\\").split("\\") if p]
    if not ruta.startswith("\\\\") or len(partes) < 2:
        return
    recurso = f"\\\\{partes[0]}\\{partes[1]}"
    r = subprocess.run(["net", "use", recurso, password, f"/user:{usuario}", "/persistent:no"],
                       capture_output=True, timeout=30)
    if r.returncode != 0:
        salida = (r.stderr or r.stdout).decode("cp850", errors="replace")
        m = re.search(r"(\d+)\.", salida)
        codigo = m.group(1) if m else ""
        if codigo == "1219":  # ya hay una conexión abierta a ese servidor; se puede seguir
            return
        if codigo in ("5", "86", "1326"):
            raise SinAcceso("rechaza el usuario o la contraseña")
        if codigo in ("53", "67"):
            raise RuntimeError("no existe la carpeta compartida")
        raise RuntimeError("no se pudo conectar a la carpeta compartida")


def preparar_ruta(srv):
    """Deja accesible la carpeta (conecta la carpeta de red si hace falta) y devuelve su ruta."""
    ruta = srv["ruta_backups"]
    if srv.get("usuario") and not os.path.isdir(ruta):
        if faltan_credenciales(srv):
            raise SinAcceso("faltan configurar usuario y contraseña")
        conectar_recurso_red(ruta, srv["usuario"], srv.get("password", ""))
    if not os.path.isdir(ruta):
        raise RuntimeError("no se puede abrir la carpeta")
    return ruta


def info_ruta(srv, limite):
    ruta = preparar_ruta(srv)
    uso = shutil.disk_usage(ruta)

    archivos = []  # (mtime, tamaño, ruta relativa) — se guardan solo los más nuevos
    en_curso = []  # (inicio o None, tamaño, ruta relativa) — copias que se están transfiriendo
    base = ruta.rstrip("\\/")
    for raiz, dirs, nombres in os.walk(base):
        if raiz[len(base):].count(os.sep) >= 2:
            dirs[:] = []
        for a in nombres:
            p = os.path.join(raiz, a)
            try:
                st = os.stat(p)
            except OSError:
                continue
            rel = os.path.relpath(p, base)
            if en_transferencia(st.st_mtime):
                # En Windows st_birthtime es cuándo se creó el archivo = cuándo empezó a copiarse
                en_curso.append((getattr(st, "st_birthtime", None), st.st_size, rel))
                continue
            item = (st.st_mtime, st.st_size, rel)
            if len(archivos) < limite:
                heapq.heappush(archivos, item)
            else:
                heapq.heappushpop(archivos, item)
    archivos.sort(reverse=True)
    return uso.total, uso.used, uso.free, archivos, en_curso


# ---------- Modo "ssh": servidor Linux ----------

def conectar_ssh(srv):
    if paramiko is None:
        raise RuntimeError("falta instalar paramiko (pip install paramiko)")
    if faltan_credenciales(srv):
        raise SinAcceso("faltan configurar usuario y contraseña")
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        cli.connect(srv["host"], port=srv.get("puerto", 22), username=srv.get("usuario"),
                    password=srv.get("password") or None,
                    key_filename=srv.get("clave_privada") or None, timeout=8,
                    allow_agent=False, look_for_keys=False)
    except paramiko.AuthenticationException:
        raise SinAcceso("rechaza el usuario o la contraseña")
    return cli


def info_ssh(srv, limite):
    cli = conectar_ssh(srv)
    try:
        ruta = srv["ruta_backups"].replace("'", "")

        def run(cmd):
            _, out, err = cli.exec_command(cmd, timeout=60)
            return out.read().decode(errors="replace").strip(), err.read().decode(errors="replace").strip()

        out, _ = run(f"df -P -B1 '{ruta}' | tail -1")
        if not out:
            raise RuntimeError("no se encuentra la carpeta")
        partes = out.split()
        total, usado, libre = int(partes[1]), int(partes[2]), int(partes[3])

        out, _ = run(f"find '{ruta}' -maxdepth 3 -type f -newermt 1981-01-01 -printf '%T@\\t%s\\t%P\\n' 2>/dev/null "
                     f"| sort -nr | head -{int(limite)}")
        archivos = []
        for linea in out.splitlines():
            try:
                t, s, p = linea.split("\t", 2)
                archivos.append((float(t), int(s), p))
            except ValueError:
                continue
        # Copias en transferencia (fecha 1980)
        out, _ = run(f"find '{ruta}' -maxdepth 3 -type f ! -newermt 1981-01-01 -printf '%s\\t%P\\n' 2>/dev/null | head -50")
        en_curso = []
        for linea in out.splitlines():
            try:
                s, p = linea.split("\t", 1)
                en_curso.append((None, int(s), p))
            except ValueError:
                continue
        return total, usado, libre, archivos, en_curso
    finally:
        cli.close()


# ---------- Monitor ----------

TEXTO_ESTADO = {"ok": "OK", "alerta": "ALERTA", "sin_acceso": "SIN ACCESO", "error": "SIN CONEXIÓN"}
TIEMPO_MAX_CHEQUEO = 300  # segundos: si un chequeo tarda más, la carpeta se marca como que no responde


class Monitor:
    def __init__(self, config, carpeta_datos):
        self.config = config
        self.estado = {}      # nombre -> último resultado
        self.en_chequeo = {}  # nombre -> cuándo empezó el chequeo en curso
        self.vistos = {}      # nombre -> {archivo en transferencia: cuándo empezó}
        self.lock = threading.Lock()
        os.makedirs(carpeta_datos, exist_ok=True)
        self.archivo_datos = os.path.join(carpeta_datos, "monitor.json")
        datos = self._leer_datos()
        self.alertas = datos.get("alertas", [])            # historial de eventos
        self.silencios = datos.get("silencios", {})        # nombre -> timestamp hasta cuándo
        self.limite_archivos = int(config.get("archivos_por_carpeta", 100))
        # Último estado anotado de cada carpeta antes de reiniciar: al arrancar no se repite el mismo aviso
        self.ultimo_anotado = {}
        for ev in reversed(self.alertas):  # del más viejo al más nuevo
            if ev.get("nivel") in TEXTO_ESTADO:
                self.ultimo_anotado[ev["servidor"]] = ev["nivel"]

    # ----- persistencia (historial y silencios sobreviven a reinicios) -----

    def _leer_datos(self):
        try:
            with open(self.archivo_datos, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _guardar_datos(self):
        tmp = self.archivo_datos + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"alertas": self.alertas, "silencios": self.silencios}, f, ensure_ascii=False)
        os.replace(tmp, self.archivo_datos)

    # ----- silencios -----

    def silenciado_hasta(self, nombre):
        hasta = self.silencios.get(nombre)
        if hasta and hasta > time.time():
            return hasta
        return None

    def silenciar(self, nombre, minutos):
        with self.lock:
            if minutos and minutos > 0:
                self.silencios[nombre] = time.time() + minutos * 60
                texto = f"Alertas silenciadas por {texto_minutos(minutos)}"
            else:
                self.silencios.pop(nombre, None)
                texto = "Se reactivaron las alertas"
            self._agregar_evento(nombre, texto, "info")
            if nombre in self.estado:
                self._marcar_silencio(self.estado[nombre])
            self._guardar_datos()

    def _marcar_silencio(self, r):
        hasta = self.silenciado_hasta(r["nombre"])
        r["silenciado"] = bool(hasta)
        r["silenciado_hasta"] = fecha(hasta) if hasta else None

    # ----- historial -----

    def _agregar_evento(self, servidor, mensaje, nivel):
        self.alertas.insert(0, {
            "fecha": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            "servidor": servidor, "mensaje": mensaje, "nivel": nivel,
        })
        del self.alertas[int(self.config.get("eventos_a_guardar", 500)):]

    def limpiar_historial(self):
        with self.lock:
            self.alertas = []
            self._guardar_datos()

    def registrar_evento(self, nombre, mensaje, nivel="info", aviso=None):
        """Agrega un evento al historial y, si se pide, manda un aviso por mail/Telegram."""
        with self.lock:
            self._agregar_evento(nombre, mensaje, nivel)
            self._guardar_datos()
        if aviso:
            avisos.enviar(self.config.get("avisos"), f"[Copias] {nombre}: {aviso}",
                          f"Carpeta: {nombre}\n{mensaje}\nFecha: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}")

    # ----- chequeos -----

    def _buscar(self, nombre):
        return next((s for s in self.config["servidores"] if s["nombre"] == nombre), None)

    def chequear(self, srv):
        nombre = srv["nombre"]
        intervalo = srv.get("intervalo_minutos", 30)
        tolerancia = srv.get("tolerancia_minutos", 5)
        horario = srv.get("horario")
        r = {
            "nombre": nombre, "intervalo": intervalo, "horario": texto_horario(horario),
            "origen": srv.get("origen"), "no_llegaron": [], "en_curso": [],
            "ping": None, "puerto_ok": None, "conectado": False,
            "total": None, "usado": None, "libre": None, "porcentaje": None,
            "ultima_copia": None, "minutos_desde_copia": None, "archivos": [],
            "estado": "error", "mensaje": "", "chequeado": datetime.now().strftime("%H:%M:%S"),
        }

        # 1) Conectividad
        if srv.get("host"):
            r["ping"] = hacer_ping(srv["host"])
            if srv.get("puerto"):
                r["puerto_ok"] = probar_puerto(srv["host"], srv["puerto"])

        if r["ping"] is False and r["puerto_ok"] is not True:
            r["mensaje"] = "El servidor no responde (apagado o sin red)"
            return self._registrar(nombre, r)

        # 2) Almacenamiento y archivos
        try:
            if srv.get("modo") == "ssh":
                total, usado, libre, archivos, en_curso = info_ssh(srv, self.limite_archivos)
            else:
                total, usado, libre, archivos, en_curso = info_ruta(srv, self.limite_archivos)
        except SinAcceso as e:
            r["estado"] = "sin_acceso"
            r["mensaje"] = f"El servidor responde, pero {e}"
            return self._registrar(nombre, r)
        except Exception as e:
            r["mensaje"] = f"El servidor responde, pero {e}" if r["ping"] or r["puerto_ok"] else f"Sin conexión: {e}"
            return self._registrar(nombre, r)

        r["conectado"] = True
        r.update(total=total, usado=usado, libre=libre,
                 porcentaje=round(usado * 100 / total, 1) if total else 0)
        ahora = time.time()
        # Mientras copia, robocopy alterna la fecha del archivo entre 01/01/1980 y la hora actual.
        # Si un archivo se vio con 1980 y ahora tiene una fecha de hace pocos minutos, sigue copiándose
        # (al terminar, robocopy le pone su fecha original, que es más vieja).
        with self.lock:
            antes = set(self.vistos.get(nombre, {}))
        if antes:
            siguen = {a[2] for a in archivos if a[2] in antes and ahora - a[0] < RECIEN_ESCRITO_SEG}
            if siguen:
                en_curso = list(en_curso) + [(None, s, p) for t, s, p in archivos if p in siguen]
                archivos = [a for a in archivos if a[2] not in siguen]
        r["archivos"] = [{"nombre": p, "fecha": fecha(t), "ts": t, "tamano": s,
                          "minutos": max(0, round((ahora - t) / 60))} for t, s, p in archivos]
        r["en_curso"] = self._en_curso(nombre, en_curso, ahora)

        # 3) ¿Se hizo la copia a tiempo? ¿Hay lugar en el disco?
        problemas = {}  # código -> texto (el código sirve para avisar cuando aparece un problema nuevo)
        # Una copia que tarda demasiado en transferirse frena a todas las que vienen detrás
        max_horas = float(srv.get("transferencia_max_horas", 3))
        lentas = [a for a in r["en_curso"] if a["minutos"] > max_horas * 60]
        if lentas:
            a = max(lentas, key=lambda x: x["minutos"])
            problemas["transferencia"] = (f"La transferencia de {a['nombre']} ({a['tamano'] / 1024**3:.1f} GB) lleva "
                                          f"{texto_minutos(a['minutos'])}: está muy lenta o trabada")
        # "solo_espacio": la carpeta se mira solo por el disco (ej. la TrueNAS entera, que recibe copias
        # de varios servidores: siempre hay alguna nueva, así que la fecha no dice nada)
        solo_espacio = bool(srv.get("solo_espacio"))
        r["solo_espacio"] = solo_espacio
        if solo_espacio:
            if archivos:
                r["ultima_copia"] = fecha(archivos[0][0])
                r["minutos_desde_copia"] = round(max(0, (ahora - archivos[0][0]) / 60))
        elif not archivos:
            problemas["sin_copias"] = "No se encontró ninguna copia en la carpeta"
        else:
            ultima = archivos[0][0]
            mins = max(0, (ahora - ultima) / 60)
            r["ultima_copia"] = fecha(ultima)
            r["minutos_desde_copia"] = round(mins)
            # Con horario, solo cuentan los minutos dentro del horario de copias (de noche no se espera ninguna)
            if minutos_en_horario(ultima, ahora, horario) > intervalo + tolerancia:
                problemas["atrasada"] = (f"No se hizo la copia: la última fue hace {texto_minutos(mins)} "
                                         f"(se espera cada {texto_minutos(intervalo)}"
                                         + (f", {r['horario']})" if horario else ")"))
        # ¿Llegaron todas las copias del origen? (ej. ServerNew -> TrueNAS)
        transfiriendo = {os.path.basename(a["nombre"].replace("\\", "/")).lower() for a in r["en_curso"]}
        faltan = [a for a in self._copias_que_no_llegaron(srv, archivos, ahora)
                  if a["nombre"].lower() not in transfiriendo]
        r["no_llegaron"] = faltan
        if faltan:
            vieja = max(a["minutos"] for a in faltan)
            texto = (f"{len(faltan)} {'copia espera' if len(faltan) == 1 else 'copias esperan'} para copiarse "
                     f"desde {srv['origen']} (la más vieja se hizo hace {texto_minutos(vieja)})")
            if transfiriendo:
                texto += f" · {len(transfiriendo)} copiándose ahora"
            problemas["no_llegaron"] = texto
        # El disco se revisa siempre, aunque la copia también esté atrasada
        if r["porcentaje"] >= srv.get("alerta_disco_porcentaje", 90):
            problemas["disco"] = f"Disco casi lleno ({r['porcentaje']}%)"
        r["problemas"] = sorted(problemas)
        if problemas:
            r["estado"], r["mensaje"] = "alerta", " · ".join(problemas.values())
        elif solo_espacio:
            r["estado"], r["mensaje"] = "ok", f"Espacio suficiente: {libre / 1024**3:,.0f} GB libres".replace(",", ".")
        else:
            r["estado"], r["mensaje"] = "ok", "Copias al día"

        return self._registrar(nombre, r)

    def _en_curso(self, nombre, en_curso, ahora):
        """Copias que se están transfiriendo y hace cuánto. Si el sistema no informa cuándo empezó
        (ej. Linux), se usa la primera vez que el monitor la vio."""
        with self.lock:
            vistos = self.vistos.setdefault(nombre, {})
            actuales = {}
            for inicio, s, p in en_curso:
                actuales[p] = vistos.get(p) or inicio or ahora
            self.vistos[nombre] = actuales  # se olvidan las que ya terminaron
        out = []
        for inicio, s, p in en_curso:
            desde = actuales[p]
            out.append({"nombre": p, "tamano": s, "desde": fecha(desde),
                         "minutos": max(0, round((ahora - desde) / 60))})
        return sorted(out, key=lambda a: -a["minutos"])

    def _copias_que_no_llegaron(self, srv, archivos, ahora):
        """Compara con la carpeta de origen ("origen": nombre de otra carpeta monitoreada) y devuelve
        las copias que están en el origen pero no en esta carpeta.

        Solo cuenta las copias del origen con más de "margen_llegada_minutos" (60), para dar tiempo
        a que se transfieran, y que no sean más viejas que lo que esta carpeta llega a listar."""
        origen = srv.get("origen")
        if not origen:
            return []
        with self.lock:
            o = self.estado.get(origen)
        if not o or not o.get("conectado"):
            return []  # el origen todavía no se chequeó o no responde (eso ya lo avisa su tarjeta)
        margen = float(srv.get("margen_llegada_minutos", 60))
        aca = {os.path.basename(p.replace("\\", "/")).lower() for _, _, p in archivos}
        # Solo se comparan los tipos de archivo que llegan acá (ej. .zip): un log u otro archivo
        # que esté solo en el origen no es una copia que falte
        tipos = {os.path.splitext(n)[1] for n in aca}
        # Esta carpeta solo lista sus N archivos más nuevos: no se compara lo más viejo que eso
        desde = min((t for t, _, _ in archivos), default=0) if len(archivos) >= self.limite_archivos else 0
        faltan = []
        for a in o["archivos"]:
            nombre = os.path.basename(a["nombre"].replace("\\", "/"))
            edad = (ahora - a["ts"]) / 60
            if tipos and os.path.splitext(nombre)[1].lower() not in tipos:
                continue
            if edad >= margen and a["ts"] >= desde and nombre.lower() not in aca:
                faltan.append({"nombre": nombre, "fecha": a["fecha"], "minutos": round(edad), "tamano": a["tamano"]})
        return sorted(faltan, key=lambda a: -a["minutos"])

    def _registrar(self, nombre, r):
        aviso = None
        with self.lock:
            self._marcar_silencio(r)
            anterior = self.estado.get(nombre)
            cambio = anterior is None or anterior["estado"] != r["estado"]
            # Seguir en alerta pero con un problema nuevo (ej. además se llenó el disco) también se avisa
            nuevos = set(r.get("problemas") or []) - set((anterior or {}).get("problemas") or [])
            if anterior is not None and r["estado"] == "alerta" == anterior["estado"] and nuevos:
                cambio = True
            # Primer chequeo después de reiniciar: si es el mismo estado que quedó anotado, no se repite
            if anterior is None and self.ultimo_anotado.get(nombre, "ok") == r["estado"]:
                cambio = False
            if cambio:
                self.ultimo_anotado[nombre] = r["estado"]
                # (si se recuperó mientras el monitor estaba apagado, queda anotado como recuperada)
                self._agregar_evento(nombre, r["mensaje"], r["estado"])
                self._guardar_datos()
                # Avisar por mail/Telegram (no al arrancar ni si está silenciada)
                if anterior is not None and not r["silenciado"]:
                    aviso = (f"[Copias] {nombre}: {TEXTO_ESTADO[r['estado']]}",
                             f"Carpeta: {nombre}\nEstado: {TEXTO_ESTADO[r['estado']]}\n"
                             f"Antes: {TEXTO_ESTADO[anterior['estado']]}\nDetalle: {r['mensaje']}\n"
                             f"Fecha: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}")
            self.estado[nombre] = r
        if aviso:
            avisos.enviar(self.config.get("avisos"), *aviso)
        return r

    def chequear_seguro(self, srv):
        """Chequea sin que un error inesperado deje la carpeta con un estado viejo."""
        try:
            return self.chequear(srv)
        except Exception as e:
            r = {"nombre": srv["nombre"], "intervalo": srv.get("intervalo_minutos", 30),
                 "horario": None, "ping": None, "puerto_ok": None, "conectado": False,
                 "total": None, "usado": None, "libre": None, "porcentaje": None,
                 "ultima_copia": None, "minutos_desde_copia": None, "archivos": [],
                 "estado": "error", "mensaje": f"Error al chequear: {e}",
                 "chequeado": datetime.now().strftime("%H:%M:%S")}
            return self._registrar(srv["nombre"], r)
        finally:
            with self.lock:
                self.en_chequeo.pop(srv["nombre"], None)

    def _lanzar(self, srv):
        """Inicia el chequeo de una carpeta, salvo que ya haya uno en curso (ej. servidor colgado)."""
        with self.lock:
            if srv["nombre"] in self.en_chequeo:
                return None
            self.en_chequeo[srv["nombre"]] = time.time()
        h = threading.Thread(target=self.chequear_seguro, args=(srv,), daemon=True)
        h.start()
        return h

    def chequear_uno(self, nombre, espera=TIEMPO_MAX_CHEQUEO):
        srv = self._buscar(nombre)
        if srv is None:
            return None
        h = self._lanzar(srv)
        if h:
            h.join(espera)
        else:  # ya había un chequeo en curso: se espera a que termine
            limite = time.time() + espera
            while nombre in self.en_chequeo and time.time() < limite:
                time.sleep(0.5)
        return self.estado.get(nombre)

    def chequear_todos(self, espera=TIEMPO_MAX_CHEQUEO):
        # Primero las carpetas de origen y después los destinos que se comparan con ellas,
        # para que la comparación use datos recién leídos.
        limite = time.time() + espera
        servidores = self.config["servidores"]
        for tanda in ([s for s in servidores if not s.get("origen")], [s for s in servidores if s.get("origen")]):
            hilos = [h for h in (self._lanzar(s) for s in tanda) if h]
            for h in hilos:
                h.join(max(0, limite - time.time()))
        self._marcar_colgados()

    def _marcar_colgados(self):
        """Si un chequeo lleva demasiado (carpeta de red colgada), se muestra como problema
        en lugar de dejar la tarjeta con el último estado bueno."""
        ahora = time.time()
        with self.lock:
            colgados = [n for n, t in self.en_chequeo.items() if ahora - t > TIEMPO_MAX_CHEQUEO]
        for n in colgados:
            anterior = self.estado.get(n) or {}
            if anterior.get("colgado"):
                continue
            r = dict(anterior) if anterior else {"nombre": n, "intervalo": None, "horario": None, "archivos": []}
            r.update(estado="error", colgado=True, conectado=False,
                     mensaje=f"El chequeo no termina (más de {TIEMPO_MAX_CHEQUEO // 60} min): "
                             "la carpeta no responde",
                     chequeado=datetime.now().strftime("%H:%M:%S"))
            self._registrar(n, r)

    def iniciar(self):
        def bucle():
            while True:
                try:
                    self.chequear_todos()
                except Exception as e:  # el monitor nunca debe dejar de chequear
                    print(f"[monitor] error en el ciclo de chequeo: {e}")
                time.sleep(self.config.get("chequeo_cada_segundos", 60))
        threading.Thread(target=bucle, daemon=True).start()

    def resumen(self):
        with self.lock:
            orden = [s["nombre"] for s in self.config["servidores"]]
            servidores = []
            for n in orden:
                if n in self.estado:
                    self._marcar_silencio(self.estado[n])  # por si venció el silencio
                    servidores.append(self.estado[n])
            return {
                "servidores": servidores,
                "alertas": list(self.alertas),
                "avisos": avisos.activos(self.config.get("avisos")),
                "ahora": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            }
