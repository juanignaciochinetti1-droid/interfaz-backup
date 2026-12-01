# interfaz-backup

Interfaz web en Python (Flask) para monitorear servidores de copias de seguridad.

## Qué controla
- **Conexión**: ping al servidor, puerto del servicio (22 SSH / 445 carpeta compartida) y acceso a la carpeta de copias.
- **Almacenamiento**: total, usado, libre y % del disco donde están las copias.
- **Copias**: busca el archivo más reciente. Si pasó más de `intervalo_minutos` + `tolerancia_minutos` (por defecto 30 + 5) marca **ALERTA: no se hizo la copia**.
- **Estados**: OK · Copia atrasada · Sin acceso (usuario/contraseña) · Sin conexión (el servidor no responde).

## Funciones de la interfaz

**Vista Estado** (`/`)
- Filtros por estado con contador (Todas, Con problemas, OK, Copia atrasada, Sin acceso, Sin conexión).
- Ordenar por problemas, nombre, copia más vieja o disco más lleno.
- Vista en tarjetas o en tabla.
- Botón **Chequear** por carpeta y **Chequear todo**.
- **Silenciar** las alertas de una carpeta por 30 min, 1 h, 4 h o 24 h (por ejemplo, durante un mantenimiento).
- Historial de eventos con filtro por carpeta y tipo, y botón para limpiarlo. Se guarda en `data/monitor.json`.

**Vista Archivos** (`/archivos`)
- Últimos archivos modificados de cada carpeta.
- Buscador por nombre, filtro por fecha (última hora, hoy, 7 días, 30 días) y cantidad (20/50/100).
- Ordenar haciendo clic en las columnas.
- Exportar a Excel (CSV).

**Avisos**
- En pantalla: botón 🔔 para activar sonido y notificación del navegador cuando una carpeta pasa a alerta.
  Las notificaciones del navegador solo funcionan entrando por `localhost` o HTTPS; el sonido funciona siempre.
- Por mail y/o Telegram: se configuran en la sección `avisos` de `config.json`. Se envía un aviso cada vez que una carpeta cambia de estado (no si está silenciada).
  Para probarlos: `POST /api/avisos/probar`.

Las preferencias (filtros, orden, vista) se recuerdan en el navegador.

**Limpieza automática** (`/limpieza`)
- Borra las copias más viejas para hacer lugar a las nuevas, según reglas por carpeta.
- Modo **simulación**: solo registra lo que borraría, sin borrar nada. Conviene dejarlo así unos días y revisar.
- Botón **Ver qué borraría**: lista los archivos, el motivo y el espacio que se liberaría.
- Botón **Limpiar ahora**: borra de verdad, pidiendo la `clave_limpieza` de la configuración.
  Solo aparece en las tareas que no están en simulación. Con la clave vacía o `CAMBIAR` (la del ejemplo) está deshabilitado.
- Cada archivo borrado queda anotado en `data/limpieza.log`, y cada limpieza en el historial (y por mail/Telegram si están activos).

## Configuración
Los archivos con contraseñas **no se suben al repositorio**. Hay que crearlos a partir de los ejemplos:

| Archivo | Se crea desde | Para qué |
|---|---|---|
| `config.json` | `config.example.json` | Ejecutar en Windows sin Docker |
| `docker/config.json` | `docker/config.example.json` | Ejecutar con Docker |
| `.env` | `.env.example` | Servidores y credenciales de las carpetas compartidas (Docker) |

Cada carpeta en `servidores` puede ser:
- `"modo": "ssh"` → servidor Linux. Usa `usuario` + `password` o `clave_privada`, y `ruta_backups` (ej. `/backups`).
- `"modo": "ruta"` → carpeta local, unidad de red o ruta compartida (ej. `\\\\servidor\\backups`). En Windows, si tiene `usuario`/`password`, se conecta sola con `net use`.

Otros campos: `intervalo_minutos` (30), `tolerancia_minutos` (5), `alerta_disco_porcentaje` (90), `chequeo_cada_segundos` (60), `archivos_por_carpeta` (100), `eventos_a_guardar` (500).

**Publicada dentro de otra dirección** (ej. `http://hores.local/copias/` con nginx): poner `"ruta_base": "/copias"`
en la configuración (o la variable `BACKUP_RUTA_BASE`, o que nginx mande el encabezado `X-Forwarded-Prefix`).
nginx tiene que quitar el prefijo al pasar el pedido: `location /copias/ { proxy_pass http://127.0.0.1:5050/; }`.

**Horario de copias** (opcional): si las copias solo se hacen en ciertas horas, el monitor no avisa fuera de ese horario.
```json
"intervalo_minutos": 120, "tolerancia_minutos": 15,
"horario": { "desde": "05:00", "hasta": "17:30", "dias": [0, 1, 2, 3, 4] }
```
`dias` es opcional (0 = lunes … 6 = domingo; sin `dias` = todos los días). También admite horarios que cruzan la medianoche (ej. de 22:00 a 06:00).

**Una carpeta por destino**: si una carpeta compartida recibe copias de varios servidores (como la TrueNAS),
conviene monitorear cada subcarpeta por separado (ej. `\\\\servidor\\backups\\BackupSQL_Atila`).
Si se monitorea solo la carpeta general, las copias que siguen llegando de otro servidor esconden las que dejaron de llegar.

**Solo espacio**: con `"solo_espacio": true` la carpeta se controla solo por el espacio del disco (sirve para la
TrueNAS entera, que recibe copias de varios servidores y siempre tiene alguna nueva).

**Origen y destino**: si una carpeta recibe copias de otra que también se monitorea, con `"origen": "sql"`
se comparan las dos y la tarjeta muestra la **fila para copiarse**: la copia que se está transfiriendo y las que esperan su turno
(se da `margen_llegada_minutos`, 60 por defecto, antes de contar una copia como atrasada).

**Copias en transferencia**: robocopy le pone fecha 01/01/1980 a un archivo mientras lo copia. El monitor las muestra
como "Transfiriendo ahora", avisa si una tarda más de `transferencia_max_horas` (3 por defecto) y la limpieza nunca las borra.

Si un chequeo tarda más de 5 minutos (carpeta de red colgada), la carpeta se marca como que no responde y el resto se sigue chequeando.

### Limpieza
Se configura en la lista `limpiezas`: cada tarea apunta a una carpeta monitoreada (`servidor`) y,
opcionalmente, a una `subcarpeta` dentro de ella. La clave general `clave_limpieza` se pide para la limpieza manual.
Si una subcarpeta tiene su propia tarea, la tarea de la carpeta que la contiene no la toca.
```json
"limpiezas": [
  { "nombre": "Backups_Servernew", "servidor": "backups", "subcarpeta": "Backups_Servernew",
    "reglas": { ... } }
]
```
Reglas disponibles:
```json
"reglas": {
  "activa": true,            // se ejecuta sola cada "cada_horas"
  "simulacion": true,        // true = no borra nada, solo muestra lo que borraría
  "cada_horas": 6,
  "libre_minimo_gb": 100,    // borra las más viejas hasta que el disco tenga 100 GB libres
  "limite_gb": null,         // o: la carpeta no puede ocupar más de X GB
  "liberar_gb": null,        // o: liberar X GB en cada limpieza
  "solo_si_libre_menor_gb": null, // con liberar_gb: solo libera si el disco tiene menos de X GB libres
  "dias_retencion": null,    // o: borrar copias de más de N días
  "conservar_minimo": 3,     // protección: nunca borra las 3 más nuevas de cada sector o sistema
  "edad_minima_dias": 2,     // protección: nunca borra copias de menos de 2 días
  "extensiones": [".7z"]     // protección: solo borra archivos con estas extensiones
}
```
Los sectores o sistemas se reconocen por el nombre antes de la fecha (ej. `VENTAS 2026-11-12 ....7z` → `ventas`).
La antigüedad de cada copia se toma de la fecha más nueva entre la de modificación y la que figura en el nombre,
para que una fecha de modificación rota no haga parecer vieja a una copia nueva.
Las copias guardadas en una carpeta con fecha (ej. `snapshot_20261020T152000Z/`) se borran completas, nunca a medias.
Si una limpieza falla (por ejemplo, el servidor no responde), se reintenta a los 30 minutos.

Para que borre de verdad, cambiar `"simulacion": false` y reiniciar el monitor.
Con Docker, las carpetas con limpieza tienen que estar montadas con escritura (ver `docker-compose.yml`).

### Avisos por mail / Telegram
```json
"avisos": {
  "email":    { "activo": true, "servidor": "smtp.gmail.com", "puerto": 587,
                "usuario": "cuenta@gmail.com", "password": "contraseña de aplicación",
                "remitente": "", "destinatarios": ["sistemas@empresa.com"] },
  "telegram": { "activo": true, "token": "TOKEN_DEL_BOT", "chat_id": "ID_DEL_CHAT" }
}
```

## Ejecutar sin Docker (Windows)
```
pip install -r requirements.txt
copy config.example.json config.json   (y completar los datos)
python app.py
```
Abrir http://localhost:5050

## Ejecutar con Docker
```
copy .env.example .env                              (y completar)
copy docker\config.example.json docker\config.json  (y completar)
docker compose up -d --build     # crear / actualizar y arrancar
docker compose logs -f           # ver el log
docker compose down              # detener
```
Dentro del contenedor las carpetas compartidas se leen en `/datos/...` (las monta `docker-compose.yml`).
Si se cambia una contraseña en `.env`, hay que recrear los volúmenes:
```
docker compose down -v && docker compose up -d
```
El contenedor arranca solo con Docker (`restart: unless-stopped`).
