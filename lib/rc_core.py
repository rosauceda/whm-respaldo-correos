"""Respaldo de Correo para cPanel/WHM: nucleo compartido por la linea de
comandos y el plugin de WHM.

Respalda buzones de correo con restic hacia un almacenamiento S3 y los
restaura a una carpeta "Restaurado-..." del mismo buzon, sin sobrescribir.
Compatible con Python 3.6+ (AlmaLinux / Rocky / CloudLinux 8 y 9).
"""

import datetime as dt
import fcntl
import io
import json
import os
import pwd
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from email.message import EmailMessage
from pathlib import Path

VERSION = "1.0.11"

# --- Rutas -------------------------------------------------------------------
CONF_DIR = Path("/etc/respaldo-correo")
CONFIG_FILE = CONF_DIR / "config.env"
PASSWORD_FILE = CONF_DIR / "restic-password"
CUENTAS_FILE = CONF_DIR / "cuentas.txt"
STATE_DIR = Path("/var/lib/respaldo-correo")
ESTADO_DIR = STATE_DIR / "estado"
JOBS_DIR = STATE_DIR / "trabajos"
ULTIMA_FILE = STATE_DIR / "ultima_ejecucion.json"
PROGRAMADO_FILE = STATE_DIR / "ultimo_programado.json"      # cuando arranco el ultimo respaldo de cron
PROGRAMADO_DESDE_FILE = STATE_DIR / "programado_desde.json"  # cuando se programo el horario actual
PENDIENTES_FILE = STATE_DIR / "etiquetas_pendientes.json"   # {id: etiqueta} de respaldos por confirmar
REPO_FILE = STATE_DIR / "repositorio.json"
PASS_GUARDADA_FLAG = STATE_DIR / "password_guardada"
LOCK_FILE = STATE_DIR / "respaldo.lock"
CACHE_DIR = Path("/var/cache/respaldo-correo")
LOG_FILE = Path("/var/log/respaldo-correo.log")
CRON_FILE = Path("/etc/cron.d/respaldo-correo")
BIN = "/usr/local/respaldo-correo/bin/respaldo-correo"
USERDOMAINS = Path("/etc/userdomains")
PATH_SEGURO = ("/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:"
               "/usr/local/cpanel/3rdparty/bin")

# --- Validaciones ------------------------------------------------------------
_ETIQ = r"[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
DOMINIO_RE = re.compile(r"^" + _ETIQ + r"(?:\." + _ETIQ + r")+$")
LOCAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}$")
SNAP_RE = re.compile(r"^[0-9a-f]{8,64}$")
JOB_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
USUARIO_RE = re.compile(r"^[a-z0-9_][a-z0-9_.\-]{0,31}$")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]$")
PREFIJO_RE = re.compile(r"^[A-Za-z0-9._\-]+(?:/[A-Za-z0-9._\-]+)*$")
ENDPOINT_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(?::[0-9]{1,5})?/?$")
REGION_RE = re.compile(r"^[a-z0-9\-]{0,40}$")
LLAVE_RE = re.compile(r"^[A-Za-z0-9/+=._\-]{1,256}$")
HORA_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")

# --- Configuracion -----------------------------------------------------------
CLAVES = [
    "S3_PROVEEDOR", "S3_ENDPOINT", "S3_PERMITIR_HTTP", "S3_REGION", "S3_BUCKET", "S3_PREFIJO",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "RESTIC_REPOSITORY",
    "ALERTA_EMAIL", "UMBRAL_CAIDA", "MIN_ALERTA_MB",
    "KEEP_DAILY", "KEEP_WEEKLY", "KEEP_MONTHLY",
    "PROGRAMADO", "HORA_RESPALDO",
]
DEFAULTS = {
    "S3_PROVEEDOR": "aws", "S3_ENDPOINT": "", "S3_PERMITIR_HTTP": "0", "S3_REGION": "us-west-1",
    "S3_BUCKET": "", "S3_PREFIJO": "",
    "AWS_ACCESS_KEY_ID": "", "AWS_SECRET_ACCESS_KEY": "", "RESTIC_REPOSITORY": "",
    "ALERTA_EMAIL": "", "UMBRAL_CAIDA": "50", "MIN_ALERTA_MB": "10",
    "KEEP_DAILY": "14", "KEEP_WEEKLY": "8", "KEEP_MONTHLY": "12",
    "PROGRAMADO": "1", "HORA_RESPALDO": "02:00",
}

# Cuando es True, log() tambien imprime en pantalla (linea de comandos y
# trabajos en segundo plano). El CGI lo deja en False.
ECO = False


class ErrorRC(Exception):
    """Error esperado, con un mensaje para mostrar al usuario."""


# =============================================================================
# Utilidades
# =============================================================================
def ahora():
    return dt.datetime.now().astimezone()


def ahora_iso():
    return ahora().isoformat(timespec="seconds")


def _stdout_utf8():
    """Garantiza salida UTF-8 aunque cron o systemd no definan LANG (Python 3.6)."""
    # Cada envoltura abre su propio objeto sobre el descriptor (closefd=False), asi que
    # cuando se descarta una envoltura anterior no cierra la salida.
    try:
        for fd, nombre in ((1, "stdout"), (2, "stderr")):
            crudo = io.BufferedWriter(io.FileIO(fd, "w", closefd=False))
            setattr(sys, nombre, io.TextIOWrapper(crudo, encoding="utf-8", errors="replace",
                                                  line_buffering=True))
    except (OSError, ValueError):
        pass


def log(msg):
    linea = "{} {}".format(ahora().strftime("%Y-%m-%d %H:%M:%S"), msg)
    if ECO:
        print(linea, flush=True)
    try:
        with open(str(LOG_FILE), "a", encoding="utf-8") as f:
            f.write(linea + "\n")
        os.chmod(str(LOG_FILE), 0o600)
    except OSError:
        pass


def log_excepcion(contexto):
    log("ERROR interno en {}: {}".format(
        contexto, traceback.format_exc().strip().replace("\n", " | ")))


def escribir_json(ruta, datos, modo=0o600):
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta.with_name("." + ruta.name + ".tmp")
    with open(str(tmp), "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
    os.chmod(str(tmp), modo)
    os.replace(str(tmp), str(ruta))


def leer_json(ruta, defecto=None):
    try:
        with open(str(ruta), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return defecto


def escribir_texto(ruta, texto, modo=0o600):
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta.with_name("." + ruta.name + ".tmp")
    with open(str(tmp), "w", encoding="utf-8") as f:
        f.write(texto)
    os.chmod(str(tmp), modo)
    os.replace(str(tmp), str(ruta))


def fmt_bytes(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "-"
    for unidad in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unidad == "TB":
            return ("{:.0f} {}" if unidad == "B" else "{:.1f} {}").format(n, unidad)
        n /= 1024.0
    return "-"


def recortar(texto, maximo=600):
    texto = (texto or "").strip()
    return texto if len(texto) <= maximo else "..." + texto[-maximo:]


def normalizar_email(email):
    email = (email or "").strip().lower()
    if email.count("@") != 1:
        raise ErrorRC("Cuenta de correo no válida: {}".format(email or "(vacia)"))
    local, dominio = email.split("@")
    if not LOCAL_RE.match(local) or not DOMINIO_RE.match(dominio):
        raise ErrorRC("Cuenta de correo no válida: {}".format(email))
    return email


def email_valido(email):
    try:
        normalizar_email(email)
        return True
    except ErrorRC:
        return False


# =============================================================================
# Configuracion
# =============================================================================
def _parsear_env(texto):
    datos = {}
    for linea in texto.splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#"):
            continue
        if linea.startswith("export "):
            linea = linea[7:].strip()
        if "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        clave = clave.strip()
        if not re.match(r"^[A-Z_][A-Z0-9_]*$", clave):
            continue
        try:
            partes = shlex.split(valor, comments=True)
        except ValueError:
            continue
        datos[clave] = partes[0] if partes else ""
    return datos


def leer_config():
    cfg = dict(DEFAULTS)
    try:
        cfg.update({k: v for k, v in _parsear_env(CONFIG_FILE.read_text(encoding="utf-8")).items()
                    if k in DEFAULTS})
    except OSError:
        pass
    return cfg


def escribir_config(cfg):
    lineas = ["# Respaldo de Correo - configuración. Se edita desde WHM > Plugins > Respaldo de Correo."]
    for clave in CLAVES:
        lineas.append("{}={}".format(clave, shlex.quote(str(cfg.get(clave, DEFAULTS[clave])))))
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(str(CONF_DIR), 0o700)
    escribir_texto(CONFIG_FILE, "\n".join(lineas) + "\n", 0o600)


def repositorio(cfg):
    """Arma la URL del repositorio restic a partir de los campos de S3."""
    bucket = cfg.get("S3_BUCKET", "").strip()
    if not bucket:
        return cfg.get("RESTIC_REPOSITORY", "").strip()
    prefijo = cfg.get("S3_PREFIJO", "").strip().strip("/")
    sufijo = bucket + ("/" + prefijo if prefijo else "")
    if cfg.get("S3_PROVEEDOR") == "aws":
        region = cfg.get("S3_REGION", "").strip()
        host = "s3.{}.amazonaws.com".format(region) if region else "s3.amazonaws.com"
        return "s3:{}/{}".format(host, sufijo)
    endpoint = cfg.get("S3_ENDPOINT", "").strip().rstrip("/")
    return "s3:{}/{}".format(endpoint, sufijo)


def parsear_repositorio(repo):
    """Intenta separar una URL de restic en los campos de S3 (para migrar)."""
    m = re.match(r"^s3:(?:https://)?s3(?:[.-]([a-z0-9\-]+))?\.amazonaws\.com/([^/]+)(?:/(.+))?$", repo or "")
    if m:
        return {"S3_PROVEEDOR": "aws", "S3_REGION": m.group(1) or "", "S3_BUCKET": m.group(2),
                "S3_PREFIJO": (m.group(3) or "").strip("/")}
    m = re.match(r"^s3:(https?://[^/]+)/([^/]+)(?:/(.+))?$", repo or "")
    if m:
        return {"S3_PROVEEDOR": "otro", "S3_ENDPOINT": m.group(1), "S3_BUCKET": m.group(2),
                "S3_PREFIJO": (m.group(3) or "").strip("/")}
    return {}


def configurado(cfg=None):
    cfg = cfg or leer_config()
    return bool(repositorio(cfg)) and PASSWORD_FILE.exists()


HTTP_SIN_PERMISO = ("El repositorio usa http:// (sin cifrar): cualquiera en la red puede ver y alterar el "
                    "tráfico con el S3. Cambia el endpoint a https:// o, si el S3 está en una red privada "
                    "de confianza, marca «Permitir HTTP sin cifrar» en la pestaña Configuración.")


def http_sin_permiso(cfg):
    """El repositorio va por HTTP sin cifrar y nadie lo autorizó a propósito."""
    return repositorio(cfg).lower().startswith("s3:http://") and cfg.get("S3_PERMITIR_HTTP") != "1"


def verificar_configurado(cfg):
    if not repositorio(cfg):
        raise ErrorRC("Falta configurar el almacenamiento S3 (pestaña Configuración).")
    if http_sin_permiso(cfg):
        raise ErrorRC(HTTP_SIN_PERMISO)
    if not PASSWORD_FILE.exists():
        raise ErrorRC("Falta la contraseña del repositorio ({}).".format(PASSWORD_FILE))


def _entero(datos, clave, minimo, maximo, errores, etiqueta):
    valor = str(datos.get(clave, "")).strip()
    if not re.match(r"^[0-9]{1,7}$", valor) or not minimo <= int(valor) <= maximo:
        errores.append("{} debe ser un número entre {} y {}".format(etiqueta, minimo, maximo))
        return None
    return str(int(valor))


def actualizar_config(datos):
    """Valida y guarda la configuración que manda la pantalla de WHM."""
    cfg = leer_config()
    bucket_anterior = cfg.get("S3_BUCKET", "")
    errores = []

    proveedor = datos.get("S3_PROVEEDOR", "aws")
    if proveedor not in ("aws", "otro"):
        errores.append("Proveedor de S3 no válido")
    bucket = str(datos.get("S3_BUCKET", "")).strip()
    if bucket and not BUCKET_RE.match(bucket):
        errores.append("Nombre de bucket no válido (minúsculas, números, puntos y guiones)")
    prefijo = str(datos.get("S3_PREFIJO", "")).strip().strip("/")
    if prefijo and not PREFIJO_RE.match(prefijo):
        errores.append("La carpeta dentro del bucket solo admite letras, números, . _ - y /")
    region = str(datos.get("S3_REGION", "")).strip()
    if not REGION_RE.match(region):
        errores.append("Región no válida (ejemplo: us-west-1)")
    endpoint = str(datos.get("S3_ENDPOINT", "")).strip()
    permitir_http = proveedor == "otro" and datos.get("S3_PERMITIR_HTTP") in (True, "1", 1, "true")
    if proveedor == "otro" and bucket and not ENDPOINT_RE.match(endpoint):
        errores.append("El endpoint debe ser una URL como https://minio.midominio.com")
    elif proveedor == "otro" and bucket and endpoint.startswith("http://") and not permitir_http:
        errores.append("El endpoint usa http:// (sin cifrar). Usa https:// o, si el S3 está en una red "
                       "privada de confianza, marca «Permitir HTTP sin cifrar»")
    llave = str(datos.get("AWS_ACCESS_KEY_ID", "")).strip()
    if llave and not LLAVE_RE.match(llave):
        errores.append("Access Key no válida")
    secreto = str(datos.get("AWS_SECRET_ACCESS_KEY", "")).strip()
    if secreto and not LLAVE_RE.match(secreto):
        errores.append("Secret Key no válida")
    alerta = str(datos.get("ALERTA_EMAIL", "")).strip().lower()
    if alerta and not email_valido(alerta):
        errores.append("Correo de alertas no válido")
    hora = str(datos.get("HORA_RESPALDO", "")).strip()
    if not HORA_RE.match(hora):
        errores.append("La hora debe tener el formato HH:MM (24 horas)")

    numeros = {
        "UMBRAL_CAIDA": _entero(datos, "UMBRAL_CAIDA", 5, 99, errores, "El porcentaje de alerta"),
        "MIN_ALERTA_MB": _entero(datos, "MIN_ALERTA_MB", 0, 1000000, errores, "El tamaño mínimo para alertar"),
        "KEEP_DAILY": _entero(datos, "KEEP_DAILY", 1, 3650, errores, "Los respaldos diarios"),
        "KEEP_WEEKLY": _entero(datos, "KEEP_WEEKLY", 0, 520, errores, "Los respaldos semanales"),
        "KEEP_MONTHLY": _entero(datos, "KEEP_MONTHLY", 0, 600, errores, "Los respaldos mensuales"),
    }

    entradas = datos.get("CUENTAS", [])
    if not isinstance(entradas, list):
        errores.append("Lista de cuentas no válida")
        entradas = []
    entradas_ok = []
    for e in entradas:
        e = str(e).strip().lower()
        if e.startswith("@") and DOMINIO_RE.match(e[1:]):
            entradas_ok.append(e)
        elif email_valido(e):
            entradas_ok.append(e)
        else:
            errores.append("Cuenta no válida en la lista: {}".format(e))

    if errores:
        raise ErrorRC("; ".join(errores))

    cfg.update({
        "S3_PROVEEDOR": proveedor, "S3_BUCKET": bucket, "S3_PREFIJO": prefijo,
        "S3_REGION": region, "S3_ENDPOINT": endpoint if proveedor == "otro" else "",
        "S3_PERMITIR_HTTP": "1" if permitir_http else "0",
        "AWS_ACCESS_KEY_ID": llave, "ALERTA_EMAIL": alerta, "HORA_RESPALDO": hora,
        "PROGRAMADO": "1" if datos.get("PROGRAMADO") in (True, "1", 1, "true") else "0",
    })
    if secreto:
        cfg["AWS_SECRET_ACCESS_KEY"] = secreto
    cfg.update(numeros)
    repo_anterior = repositorio(leer_config())
    if bucket:
        cfg["RESTIC_REPOSITORY"] = repositorio(cfg)
    elif bucket_anterior:
        # Se vacio el bucket: no seguir respaldando al repositorio anterior sin que se vea.
        # (Si nunca hubo bucket, RESTIC_REPOSITORY viene de una configuracion migrada y se conserva.)
        cfg["RESTIC_REPOSITORY"] = ""
    escribir_config(cfg)
    escribir_cuentas_cfg(entradas_ok)
    actualizar_cron(cfg)
    if repositorio(cfg) != repo_anterior:
        try:
            REPO_FILE.unlink()
        except OSError:
            pass
        _reiniciar_estados()
    log("Configuración actualizada desde WHM")
    return cfg


def _reiniciar_estados():
    """Al cambiar de repositorio, lo respaldado en el anterior no esta en el nuevo: las
    cuentas dejan de verse "OK" hasta su primer respaldo ahi. Se conserva el tamaño del
    buzon, que sirve para detectar si se vacia de golpe."""
    for email in estados_guardados():
        est = leer_estado(email) or {}
        est.update({"resultado": "", "fecha": "", "ultimo_ok": "",
                    "mensaje": "Se cambió el repositorio: todavía no hay respaldo en el nuevo."})
        est.pop("retencion_error", None)
        escribir_json(archivo_estado(email), est)
    try:
        ULTIMA_FILE.unlink()
    except OSError:
        pass
    log("Se cambió el repositorio: se reinició el estado de las cuentas")


def asegurar_password():
    """Crea la contraseña del repositorio si no existe. Nunca la reemplaza."""
    if PASSWORD_FILE.exists():
        return False
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(str(CONF_DIR), 0o700)
    escribir_texto(PASSWORD_FILE, secrets.token_urlsafe(32) + "\n", 0o600)
    return True


def migrar_desde(dir_viejo):
    """Importa la configuración de los scripts manuales anteriores."""
    viejo = Path(dir_viejo)
    if not viejo.is_dir():
        return "No hay configuración anterior en {}".format(viejo)
    hechos = []
    if not PASSWORD_FILE.exists() and (viejo / "restic-password").exists():
        CONF_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(viejo / "restic-password"), str(PASSWORD_FILE))
        os.chmod(str(PASSWORD_FILE), 0o600)
        hechos.append("contraseña del repositorio")
    if not CONFIG_FILE.exists() and (viejo / "env").exists():
        anterior = _parsear_env((viejo / "env").read_text(encoding="utf-8"))
        cfg = dict(DEFAULTS)
        cfg.update({k: v for k, v in anterior.items() if k in DEFAULTS})
        cfg.update(parsear_repositorio(cfg.get("RESTIC_REPOSITORY", "")))
        escribir_config(cfg)
        hechos.append("configuración de S3, alertas y retención")
    if not CUENTAS_FILE.exists() and (viejo / "cuentas.txt").exists():
        shutil.copy2(str(viejo / "cuentas.txt"), str(CUENTAS_FILE))
        os.chmod(str(CUENTAS_FILE), 0o600)
        hechos.append("lista de cuentas")
    return "Migrado: " + ", ".join(hechos) if hechos else "Nada que migrar"


# =============================================================================
# Buzones de cPanel
# =============================================================================
def dominios_usuarios():
    """{dominio: usuario_cpanel} a partir de /etc/userdomains."""
    mapa = {}
    try:
        lineas = USERDOMAINS.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return mapa
    for linea in lineas:
        if ":" not in linea:
            continue
        dominio, usuario = [x.strip() for x in linea.split(":", 1)]
        dominio = dominio.lower()
        if usuario in ("", "nobody") or not DOMINIO_RE.match(dominio) or not USUARIO_RE.match(usuario):
            continue
        mapa[dominio] = usuario
    return mapa


def usuario_de_dominio(dominio):
    usuario = dominios_usuarios().get(dominio)
    if usuario:
        return usuario
    try:
        r = subprocess.run(["/scripts/whoowns", dominio], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=30)
        usuario = r.stdout.strip()
        if r.returncode == 0 and USUARIO_RE.match(usuario):
            return usuario
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise ErrorRC("No se encontró la cuenta de cPanel del dominio {}".format(dominio))


def home_de(usuario):
    try:
        return Path(pwd.getpwnam(usuario).pw_dir)
    except KeyError:
        raise ErrorRC("El usuario de sistema {} no existe".format(usuario))


def ruta_buzon(email):
    email = normalizar_email(email)
    cuenta, dominio = email.split("@")
    usuario = usuario_de_dominio(dominio)
    return usuario, home_de(usuario) / "mail" / dominio / cuenta


def verificar_carpeta_buzon(usuario, ruta):
    """Revisa que mail/, el dominio y la cuenta sean carpetas reales y no enlaces
    simbolicos. El usuario de cPanel controla su home: con un enlace podria hacer que
    root respalde (y despues le restaure) el correo de otra cuenta o archivos de root."""
    home = home_de(usuario)
    actual = home
    for parte in ruta.relative_to(home).parts:
        actual = actual / parte
        try:
            modo = os.lstat(str(actual)).st_mode
        except FileNotFoundError:
            raise ErrorRC("No existe el buzón ({})".format(ruta))
        if not stat.S_ISDIR(modo):
            raise ErrorRC("{} no es una carpeta normal (¿enlace simbólico?); no se respalda".format(actual))


def listar_buzones():
    """{dominio: [cuentas]} con los buzones que existen en el servidor."""
    resultado = {}
    for dominio, usuario in sorted(dominios_usuarios().items()):
        try:
            home = home_de(usuario)
        except ErrorRC:
            continue
        base = home / "mail" / dominio
        if (home / "mail").is_symlink() or base.is_symlink() or not base.is_dir():
            continue
        cuentas = sorted(p.name.lower() for p in base.iterdir()
                         if p.is_dir() and not p.is_symlink() and LOCAL_RE.match(p.name))
        if cuentas:
            resultado[dominio] = cuentas
    return resultado


def leer_cuentas_cfg():
    try:
        lineas = CUENTAS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    entradas = []
    for linea in lineas:
        linea = linea.split("#", 1)[0].strip().lower()
        if not linea:
            continue
        if (linea.startswith("@") and DOMINIO_RE.match(linea[1:])) or email_valido(linea):
            if linea not in entradas:
                entradas.append(linea)
    return entradas


def escribir_cuentas_cfg(entradas):
    texto = ("# Cuentas a respaldar: una por línea, o @dominio para todas las cuentas\n"
             "# del dominio (incluye las que se creen después).\n")
    texto += "".join(e + "\n" for e in entradas)
    escribir_texto(CUENTAS_FILE, texto, 0o600)


def resolver_cuentas(entradas=None, buzones=None):
    entradas = leer_cuentas_cfg() if entradas is None else entradas
    buzones = listar_buzones() if buzones is None else buzones
    cuentas = []
    for e in entradas:
        if e.startswith("@"):
            dominio = e[1:]
            cuentas.extend("{}@{}".format(c, dominio) for c in buzones.get(dominio, []))
        else:
            cuentas.append(e)
    return sorted(set(cuentas))


def dominios_sin_buzones(entradas=None, buzones=None):
    """Los "@dominio" seleccionados de los que no se encontro ningun buzon (cuenta borrada,
    movida o suspendida, o un problema al leer /etc/userdomains): no deben pasar en silencio."""
    entradas = leer_cuentas_cfg() if entradas is None else entradas
    buzones = listar_buzones() if buzones is None else buzones
    return [e for e in entradas if e.startswith("@") and not buzones.get(e[1:])]


def tamano(ruta):
    try:
        r = subprocess.run(["du", "-sb", str(ruta)], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=600)
        return int(r.stdout.split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        total = 0
        for raiz, _dirs, archivos in os.walk(str(ruta)):
            for a in archivos:
                try:
                    total += os.lstat(os.path.join(raiz, a)).st_size
                except OSError:
                    pass
        return total


# =============================================================================
# restic
# =============================================================================
def entorno_restic(cfg=None):
    cfg = cfg or leer_config()
    env = {
        "PATH": PATH_SEGURO, "HOME": "/root", "LANG": "C.UTF-8",
        "RESTIC_REPOSITORY": repositorio(cfg),
        "RESTIC_PASSWORD_FILE": str(PASSWORD_FILE),
        "RESTIC_CACHE_DIR": str(CACHE_DIR),
        "AWS_ACCESS_KEY_ID": cfg.get("AWS_ACCESS_KEY_ID", ""),
        "AWS_SECRET_ACCESS_KEY": cfg.get("AWS_SECRET_ACCESS_KEY", ""),
    }
    if cfg.get("S3_REGION"):
        env["AWS_DEFAULT_REGION"] = cfg["S3_REGION"]
    return env


_ACEPTA_RETRY_LOCK = []


def _acepta_retry_lock():
    """--retry-lock existe desde restic 0.16."""
    if not _ACEPTA_RETRY_LOCK:
        m = re.search(r"(\d+)\.(\d+)", version_restic())
        _ACEPTA_RETRY_LOCK.append(bool(m) and (int(m.group(1)), int(m.group(2))) >= (0, 16))
    return _ACEPTA_RETRY_LOCK[0]


def restic(args, cfg=None, timeout=None, esperar=False):
    """Corre restic. Con esperar=True (trabajos de fondo), si otra operacion tiene
    bloqueado el repositorio (una restauracion, alguien viendo la lista de respaldos),
    restic reintenta hasta 10 minutos en vez de fallar al instante. `tag`, `forget` y
    `prune` necesitan el repositorio para ellos solos."""
    extra = ["--retry-lock", "10m"] if esperar and _acepta_retry_lock() else []
    try:
        return subprocess.run(["restic"] + extra + list(args), env=entorno_restic(cfg),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise ErrorRC("restic no está instalado en el servidor")
    except subprocess.TimeoutExpired:
        raise ErrorRC("restic no respondió a tiempo (revisa la conexión con el S3)")


def version_restic():
    try:
        r = subprocess.run(["restic", "version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace", timeout=20, env={"PATH": PATH_SEGURO})
        return r.stdout.strip().split(" compiled")[0] if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _error_restic(r):
    # Los errores van a stderr; stdout solo se usa si no hay nada ahi (el resumen del
    # respaldo en stdout taparia el error al recortar).
    texto = recortar((r.stderr or "").strip() or (r.stdout or ""))
    if "AccessDenied" in texto or "SignatureDoesNotMatch" in texto or "InvalidAccessKeyId" in texto:
        return "El S3 rechazó las llaves de acceso. Revisa Access Key, Secret Key y permisos del bucket. " + texto
    if "wrong password" in texto:
        return "La contraseña del repositorio no coincide con la de este repositorio. " + texto
    if "NoSuchBucket" in texto:
        return "El bucket no existe. Créalo primero en tu proveedor de S3. " + texto
    return texto or "restic terminó con código {}".format(r.returncode)


def probar_repositorio(cfg=None):
    cfg = cfg or leer_config()
    verificar_configurado(cfg)
    r = restic(["cat", "config"], cfg, timeout=90)
    texto = (r.stderr or "") + (r.stdout or "")
    if r.returncode == 0:
        res = {"conecta": True, "inicializado": True, "mensaje": "Conexión correcta. El repositorio está listo."}
    elif r.returncode == 10 or "does not exist" in texto or "Is there a repository" in texto:
        res = {"conecta": True, "inicializado": False,
               "mensaje": "Conecta con el S3, pero el repositorio todavía no está inicializado."}
    else:
        res = {"conecta": False, "inicializado": False, "mensaje": _error_restic(r)}
    res["fecha"] = ahora_iso()
    res["repositorio"] = repositorio(cfg)
    escribir_json(REPO_FILE, res)
    return res


def inicializar_repositorio():
    cfg = leer_config()
    verificar_configurado(cfg)
    estado = probar_repositorio(cfg)
    if estado["inicializado"]:
        return estado
    if not estado["conecta"]:
        raise ErrorRC(estado["mensaje"])
    r = restic(["init"], cfg, timeout=180)
    if r.returncode != 0:
        raise ErrorRC(_error_restic(r))
    log("Repositorio inicializado: {}".format(repositorio(cfg)))
    return probar_repositorio(cfg)


def _fecha_local(iso):
    """Convierte la fecha de restic (RFC 3339 con nanosegundos) a hora local."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})$",
                 (iso or "").strip())
    if not m:
        return None
    zona = m.group(7)
    if zona == "Z":
        tz = dt.timezone.utc
    else:
        desfase = dt.timedelta(hours=int(zona[1:3]), minutes=int(zona[4:6]))
        tz = dt.timezone(-desfase if zona[0] == "-" else desfase)
    try:
        return dt.datetime(*[int(x) for x in m.groups()[:6]], tzinfo=tz).astimezone()
    except ValueError:
        return None


def snapshots(email):
    email = normalizar_email(email)
    cfg = leer_config()
    verificar_configurado(cfg)
    # Varios --tag: los completos, los parciales y los sin confirmar de esta cuenta.
    r = restic(["snapshots", "--json", "--tag", email, "--tag", etiqueta_incompleto(email),
                "--tag", etiqueta_pendiente(email)], cfg, timeout=180)
    if r.returncode != 0:
        raise ErrorRC(_error_restic(r))
    lista = []
    for s in json.loads(r.stdout or "[]") or []:
        fecha = _fecha_local(s.get("time", ""))
        resumen = s.get("summary") or {}
        lista.append({
            "id": s.get("id", ""), "short_id": s.get("short_id") or s.get("id", "")[:8],
            "fecha": fecha.strftime("%Y-%m-%d %H:%M") if fecha else s.get("time", ""),
            "fecha_iso": fecha.isoformat(timespec="seconds") if fecha else "",
            "tam": resumen.get("total_bytes_processed"),
            "archivos": resumen.get("total_files_processed"),
            "incompleto": etiqueta_incompleto(email) in (s.get("tags") or []),
            "sin_confirmar": etiqueta_pendiente(email) in (s.get("tags") or []),
        })
    lista.sort(key=lambda x: x["fecha_iso"], reverse=True)
    return lista


# =============================================================================
# Respaldo
# =============================================================================
def archivo_estado(email):
    return ESTADO_DIR / "{}.json".format(normalizar_email(email))


def leer_estado(email):
    return leer_json(archivo_estado(email))


def estado_vigente(email, repo):
    """El estado de la cuenta si se hizo en el repositorio actual. Si es de otro (se cambio
    de bucket, incluso con un respaldo corriendo), solo se conserva el tamaño."""
    est = leer_estado(email) or {}
    if est.get("repositorio", repo) != repo:
        return {"tam": est.get("tam"), "mensaje": "Se cambió el repositorio: todavía no hay respaldo en el nuevo."}
    return est


def ultima_vigente(repo):
    u = leer_json(ULTIMA_FILE)
    return u if u and u.get("repositorio", repo) == repo else None


def estados_guardados():
    if not ESTADO_DIR.is_dir():
        return []
    return sorted(p.stem for p in ESTADO_DIR.glob("*.json") if email_valido(p.stem))


def enviar_alerta(cfg, asunto, cuerpo):
    destino = cfg.get("ALERTA_EMAIL", "").strip()
    if not destino:
        return
    msg = EmailMessage()
    msg["To"] = destino
    msg["From"] = "Respaldo de correo <root@{}>".format(socket.getfqdn())
    msg["Subject"] = "[Respaldo de correo] {}".format(asunto)
    msg.set_content(cuerpo + "\n\n-- \nWHM > Plugins > Respaldo de Correo ({})\n".format(socket.getfqdn()))
    try:
        r = subprocess.run(["/usr/sbin/sendmail", "-t", "-oi"], input=msg.as_bytes(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if r.returncode != 0:
            log("AVISO sendmail rechazó la alerta para {} (código {}): {}".format(
                destino, r.returncode, recortar(r.stderr.decode("utf-8", "replace"), 300)))
    except (OSError, subprocess.TimeoutExpired):
        log("AVISO no se pudo enviar el correo de alerta a {}".format(destino))


MAX_DESAPARECIDOS = 50  # correos que pueden moverse durante un respaldo sin que cuente como incompleto
_DESAPARECIDO_RE = re.compile(r"(/.*): no such file or directory\s*$", re.I)


def _desaparicion_normal(ruta):
    """Si es normal que ese archivo desaparezca a media copia: un correo que Dovecot movio
    de new/ a cur/ o borro, o un archivo interno de Dovecot que se reescribe. Una carpeta
    completa que desaparece (o un archivo de mdbox) no es normal: falta correo en el respaldo."""
    p = Path(ruta)
    return (p.parent.name in ("cur", "new", "tmp") or p.name.startswith("dovecot")
            or p.name == "maildirsize")


def _lectura_incompleta(r):
    """Para el codigo 3 de restic (el respaldo se guardo, pero faltaron archivos por leer).

    Regresa los problemas que importan, o [] si solo desaparecieron unos cuantos correos
    mientras se respaldaba. Si restic no explica el codigo 3, se toma como incompleto
    (mejor una alerta de mas que un respaldo incompleto marcado como bueno).
    """
    lineas = [x.strip() for x in (r.stderr or "").splitlines() if x.strip()]
    errores = [x for x in lineas
               if x.lower().startswith("error") or "no such file or directory" in x.lower()]
    if not errores:
        return lineas or ["restic terminó con código 3 sin explicar qué no pudo leer"]
    normales, otros = [], []
    for x in errores:
        m = _DESAPARECIDO_RE.search(x)
        (normales if m and _desaparicion_normal(m.group(1)) else otros).append(x)
    if otros:
        return otros
    if len(normales) > MAX_DESAPARECIDOS:
        return ["Desaparecieron {} correos mientras se respaldaba (¿se movió o borró una carpeta?)".format(
            len(normales))]
    return []


# Etiquetas de los respaldos en restic:
#   pendiente:cuenta   recien creado, todavia sin revisar
#   cuenta             completo: el unico que usan "restaurar latest" y la retencion
#   incompleto:cuenta  parcial: se ve en la pantalla y se puede restaurar a proposito
# Un respaldo solo pasa a "cuenta" despues de revisarlo. Si el cambio de etiqueta falla,
# se queda como pendiente (nunca como completo) y se reintenta en el siguiente respaldo.
def etiqueta_pendiente(email):
    return "pendiente:" + email


def etiqueta_incompleto(email):
    return "incompleto:" + email


_SNAP_GUARDADO_RE = re.compile(r"^snapshot ([0-9a-f]{8,64}) saved", re.M)


def _cuenta_de(etiqueta):
    """La cuenta a la que pertenece una etiqueta (cuenta, incompleto:cuenta o pendiente:cuenta)."""
    return etiqueta.split(":", 1)[1] if etiqueta.startswith(("incompleto:", "pendiente:")) else etiqueta


def _id_respaldo(r, email, cfg):
    """ID del respaldo que se acaba de crear. restic lo escribe en "snapshot XXXXXXXX saved"
    (tambien con codigo 3) y con ese ID corto se etiqueta directo: `restic tag` rechaza un
    prefijo que coincida con mas de un respaldo, asi que no puede marcar otro. No hace falta
    otra consulta (que podria fallar y dejar el respaldo sin anotar). Si no aparece, el unico
    pendiente de la cuenta. Nunca por fecha: un reloj desfasado podria hacer que se marque otro."""
    m = _SNAP_GUARDADO_RE.search(r.stdout or "")
    if m:
        return m.group(1)
    rs = restic(["snapshots", "--json", "--tag", etiqueta_pendiente(email)], cfg, timeout=600, esperar=True)
    lista = json.loads(rs.stdout or "[]") if rs.returncode == 0 else []
    lista = [x for x in lista or [] if etiqueta_pendiente(email) in (x.get("tags") or [])]
    return lista[0].get("id", "") if len(lista) == 1 else ""


# Registro en el servidor de que etiqueta le toca a cada respaldo pendiente, separado por
# repositorio: {repositorio: {id: etiqueta}} (id corto o completo). Asi, respaldar en otro
# bucket no borra lo anotado para el anterior. La version 1.0.4 lo guardaba sin separar:
# esas entradas se siguen leyendo y solo se borran despues de confirmar su respaldo.
def _leer_registro():
    datos = leer_json(PENDIENTES_FILE, {}) or {}
    return datos if isinstance(datos, dict) else {}


def _registro_pendientes(repo):
    datos = _leer_registro()
    propio = datos.get(repo) if isinstance(datos.get(repo), dict) else {}
    viejo = {k: v for k, v in datos.items() if isinstance(v, str)}
    return propio, viejo


def _guardar_registro(repo, propio, quitar_viejas=()):
    datos = _leer_registro()
    if propio:
        datos[repo] = propio
    else:
        datos.pop(repo, None)
    for k in quitar_viejas:
        datos.pop(k, None)
    escribir_json(PENDIENTES_FILE, datos)


def _anotar_pendiente(repo, sid, etiqueta):
    """Se anota antes de intentar poner la etiqueta: si el cambio falla, el siguiente
    respaldo sabe cual le tocaba. Si ese ID ya estaba anotado (otro respaldo pendiente
    con el mismo ID corto), ya no se puede saber que etiqueta es de cual: se anota como
    incompleto, que nunca se usa como completo."""
    propio, _viejo = _registro_pendientes(repo)
    propio[sid] = etiqueta_incompleto(_cuenta_de(etiqueta)) if sid in propio else etiqueta
    _guardar_registro(repo, propio)


def _quitar_pendiente(repo, sid):
    propio, _viejo = _registro_pendientes(repo)
    if propio.pop(sid, None) is not None:
        _guardar_registro(repo, propio)


def _etiquetar(sid, etiqueta, cfg):
    """Pone la etiqueta definitiva. Regresa "" o el error."""
    try:
        r = restic(["tag", "--set", etiqueta, sid], cfg, esperar=True)
    except ErrorRC as e:
        return str(e)
    return "" if r.returncode == 0 else _error_restic(r)


def _limpiar_incompletos(email, cfg):
    """Conserva los ultimos 7 respaldos parciales de la cuenta: si el problema sigue,
    son lo mas reciente que hay. Regresa "" o el error."""
    r = restic(["forget", "--tag", etiqueta_incompleto(email), "--keep-last", "7", "--quiet"],
               cfg, esperar=True)
    return "" if r.returncode == 0 else _error_restic(r)


# Revision del contenido. verificar_carpeta_buzon() revisa el camino antes de respaldar,
# pero restic lo lee despues, como root y por nombre: en ese intervalo (o mientras dura el
# respaldo) el usuario de cPanel puede cambiar una carpeta de su home por un enlace
# simbolico y hacer que entren al respaldo archivos de root o de otra cuenta. Desde afuera
# de restic no se puede impedir, pero si detectar: todo lo guardado de mail/ para abajo
# tiene que ser del dueño del home, que el usuario no puede cambiar (esta en una carpeta de
# root). Se revisa lo que quedo guardado, que ya no cambia, antes de confirmar un respaldo,
# y otra vez lo restaurado antes de entregarselo al usuario.
def _partes_buzon(ruta):
    """(home, mail, dominio, cuenta) de la carpeta de un buzón: home/mail/dominio/cuenta."""
    ruta = str(ruta).rstrip("/")
    partes = ruta.split("/")
    if len(partes) < 5 or partes[0] != "" or partes[-3] != "mail" or "" in partes[1:]:
        raise ErrorRC("La ruta del respaldo no es la de un buzón: {}".format(ruta or "(vacía)"))
    return "/".join(partes[:-3]), "/".join(partes[:-2]), "/".join(partes[:-1]), ruta


def _revisar_nodos(nodos, ruta):
    """nodos: (ruta, tipo, uid) de lo que contiene el respaldo; ruta: la carpeta del buzón.

    Regresa "" o el problema encontrado (el respaldo trae algo que no debe). Lanza ErrorRC
    si no se puede revisar: en ese caso no se sabe si el respaldo es bueno o no."""
    home, mail, dominio, cuenta = _partes_buzon(ruta)
    camino = (mail, dominio, cuenta)
    dueno, tipos = None, {}
    for p, tipo, uid in nodos:
        if p == home:
            dueno = (tipo, uid)
        elif p in camino:
            tipos[p] = tipo
    if dueno is None or dueno[0] != "dir":
        raise ErrorRC("El respaldo no incluye la carpeta {}: no se puede revisar de quién es".format(home))
    for c in camino:
        if c not in tipos:
            raise ErrorRC("El respaldo no incluye la carpeta {}: no se puede revisar".format(c))
        if tipos[c] != "dir":
            return "no trae {} como carpeta (¿se cambió por un enlace simbólico?)".format(c)
    ajenos = [p for p, _tipo, uid in nodos if (p == mail or p.startswith(mail + "/")) and uid != dueno[1]]
    if ajenos:
        return ("trae {} archivo(s) que no son del dueño del buzón, por ejemplo {} (¿se cambió una "
                "carpeta por un enlace simbólico mientras se respaldaba?)".format(len(ajenos), ajenos[0]))
    return ""


def _revisar_respaldo(sid, ruta, cfg):
    """Revisa un respaldo guardado en el repositorio (ver _revisar_nodos)."""
    r = restic(["ls", "--json", sid], cfg, timeout=3600, esperar=True)
    if r.returncode != 0:
        raise ErrorRC("No se pudo revisar el contenido del respaldo: " + _error_restic(r))
    nodos = []
    for linea in (r.stdout or "").splitlines():
        if not linea.strip():
            continue
        # Toda linea tiene que entenderse: saltarse una dejaria sin revisar lo que describe.
        try:
            n = json.loads(linea)
        except ValueError:
            n = None
        if isinstance(n, dict) and (n.get("message_type") or n.get("struct_type")) == "snapshot":
            continue  # la primera linea describe el respaldo, no un archivo
        if not isinstance(n, dict) or not isinstance(n.get("path"), str):
            raise ErrorRC("restic devolvió una línea que no se entiende ({}): no se puede revisar "
                          "el respaldo".format(recortar(linea, 120)))
        if not isinstance(n.get("uid"), int):
            raise ErrorRC("restic no dijo de quién es {}: no se puede revisar el respaldo".format(n["path"]))
        nodos.append((n["path"], n.get("type"), n["uid"]))
    return _revisar_nodos(nodos, ruta)


def _tipo_nodo(st):
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    return "symlink" if stat.S_ISLNK(st.st_mode) else "file"


def _revisar_restaurado(tmp, ruta):
    """Revisa lo que restic restauró en tmp antes de pasárselo al usuario y de que doveadm
    lo lea. Cubre también los respaldos hechos antes de la versión 1.0.10, que no se
    revisaban. No sigue enlaces simbólicos. Regresa "" o el problema; lanza ErrorRC si
    no se puede revisar."""
    home, mail, _dominio, _cuenta = _partes_buzon(ruta)
    tmp = Path(tmp)
    actual, st = tmp, None
    for parte in home.strip("/").split("/"):
        actual = actual / parte
        try:
            st = os.lstat(str(actual))
        except FileNotFoundError:
            raise ErrorRC("El respaldo no incluye la carpeta {}: no se puede revisar de quién es".format(home))
        if not stat.S_ISDIR(st.st_mode):
            return "no trae /{} como carpeta (¿se cambió por un enlace simbólico?)".format(actual.relative_to(tmp))
    nodos = [(home, "dir", st.st_uid)]
    carpeta_mail = tmp / mail.lstrip("/")
    try:
        st = os.lstat(str(carpeta_mail))
        nodos.append((mail, _tipo_nodo(st), st.st_uid))
    except FileNotFoundError:
        pass  # _revisar_nodos avisa que falta
    for raiz, dirs, archivos, dfd in os.fwalk(str(carpeta_mail)):
        base = "/" + os.path.relpath(raiz, str(tmp))
        for nombre in dirs + archivos:
            st = os.stat(nombre, dir_fd=dfd, follow_symlinks=False)
            nodos.append((base + "/" + nombre, _tipo_nodo(st), st.st_uid))
    return _revisar_nodos(nodos, ruta)


def _descartar(sid, email, problema, cfg):
    """Borra un respaldo que trae lo que no debe. Regresa (mensaje, si se borró)."""
    log("ALERTA el respaldo {} de {} {}".format(sid[:8], email, problema))
    r = restic(["forget", sid], cfg, esperar=True)
    if r.returncode == 0:
        log("Se descartó el respaldo {} de {}".format(sid[:8], email))
        return "Se descartó el respaldo {}: {}".format(sid[:8], problema), True
    return ("El respaldo {} {}. No se pudo borrar ({}): queda sin confirmar y se volverá a intentar "
            "al empezar el próximo respaldo.".format(sid[:8], problema, _error_restic(r)), False)


def _confirmar_pendientes(cfg):
    """Al empezar cada respaldo: termina de etiquetar los que quedaron como pendientes en
    este repositorio (fallo el cambio de etiqueta o se corto el proceso).

    Una anotacion vale para un solo respaldo: el pendiente de la misma cuenta cuyo ID
    empieza con ella. Si coincide con mas de uno, se descarta para siempre: aunque despues
    solo quede uno, no se sabe si era el suyo. Si dos anotaciones distintas apuntan al mismo
    respaldo, tampoco se usan. Sin anotacion valida, el respaldo queda incompleto: no hay
    forma de saber si termino bien. Una anotacion valida solo se borra cuando su respaldo
    ya quedo etiquetado. Antes de etiquetar se revisa su contenido; si trae algo que no
    debe, se descarta.

    Regresa (sin_confirmar, sin_limpiar, descartados): listas de mensajes para el correo."""
    repo = repositorio(cfg)
    r = restic(["snapshots", "--json"], cfg, timeout=900, esperar=True)
    if r.returncode != 0:
        return ["No se pudieron revisar los respaldos sin confirmar: " + _error_restic(r)], [], []
    pendientes = []
    for s in json.loads(r.stdout or "[]") or []:
        pend = [t for t in (s.get("tags") or []) if t.startswith("pendiente:")]
        email = _cuenta_de(pend[0]) if pend else ""
        if email_valido(email) and s.get("id"):
            pendientes.append((s, email))

    def candidatos(clave, etiqueta):
        return [s for s, email in pendientes if s["id"].startswith(clave) and _cuenta_de(etiqueta) == email]

    propio, viejo = _registro_pendientes(repo)
    quitar_viejas = []

    def quitar(anotaciones):
        """Las borra del registro y lo guarda en ese momento: si el proceso se corta a la
        mitad, una anotacion descartada o ya usada no debe volver a aplicarse."""
        for origen, clave in anotaciones:
            if origen == "propio":
                propio.pop(clave, None)
            else:
                quitar_viejas.append(clave)
        if anotaciones:
            _guardar_registro(repo, propio, quitar_viejas)

    etiquetas, anotaciones, descartadas = {}, {}, []  # por id completo: etiquetas y de donde salen
    for origen, reg in (("propio", propio), ("viejo", viejo)):
        for clave, etiqueta in reg.items():
            c = candidatos(clave, etiqueta)
            if len(c) == 1:
                etiquetas.setdefault(c[0]["id"], set()).add(etiqueta)
                anotaciones.setdefault(c[0]["id"], []).append((origen, clave))
            elif len(c) > 1 or origen == "propio":
                # Ambigua, o (de este repositorio) ya se etiqueto en un intento anterior.
                # Las de la 1.0.4 sin pendiente se conservan: pueden ser de otro repositorio.
                descartadas.append((origen, clave))
    quitar(descartadas)

    sin_confirmar, sin_limpiar, descartados = [], [], []
    for s, email in pendientes:
        try:
            problema = _revisar_respaldo(s["id"], (s.get("paths") or [""])[0], cfg)
        except ErrorRC as e:
            sin_confirmar.append("{} ({}): {}".format(email, s.get("short_id", s["id"][:8]), e))
            continue
        if problema:
            mensaje, borrado = _descartar(s["id"], email, problema, cfg)
            if borrado:
                quitar(anotaciones.get(s["id"], []))
            descartados.append("{}: {}".format(email, mensaje))
            continue
        propias = etiquetas.get(s["id"], set())
        etiqueta = next(iter(propias)) if len(propias) == 1 else etiqueta_incompleto(email)
        error = _etiquetar(s["id"], etiqueta, cfg)
        if error:
            sin_confirmar.append("{} ({}): {}".format(email, s.get("short_id", s["id"][:8]), error))
            continue
        quitar(anotaciones.get(s["id"], []))
        log("Respaldo {} de {} confirmado como {}".format(s.get("short_id", s["id"][:8]), email, etiqueta))
        if etiqueta == etiqueta_incompleto(email):
            error = _limpiar_incompletos(email, cfg)
            if error:
                sin_limpiar.append("{} (parciales viejos): {}".format(email, error))
                log("ERROR no se pudieron borrar los parciales viejos de {}: {}".format(email, error))
    return sin_confirmar, sin_limpiar, descartados


def respaldar_cuenta(email, cfg):
    email = normalizar_email(email)
    repo = repositorio(cfg)
    anterior = leer_estado(email) or {}
    previo = int(anterior.get("tam") or 0)
    # El estado guarda en que repositorio se hizo: si se cambia de bucket mientras corre
    # un respaldo, lo que escriba despues no se confunde con el repositorio nuevo.
    mismo_repo = anterior.get("repositorio", repo) == repo
    estado = {"email": email, "repositorio": repo, "fecha": ahora_iso(),
              "ultimo_ok": anterior.get("ultimo_ok", "") if mismo_repo else "",
              "tam": previo, "tam_previo": previo, "resultado": "ERROR", "mensaje": ""}
    try:
        usuario, ruta = ruta_buzon(email)
        verificar_carpeta_buzon(usuario, ruta)
        tam = tamano(ruta)
        # Sin --quiet: restic escribe "snapshot XXXXXXXX saved" con el ID exacto.
        r = restic(["backup", str(ruta), "--tag", etiqueta_pendiente(email)], cfg, esperar=True)
        mensajes, no_leidos = [], []
        if r.returncode == 3:
            no_leidos = _lectura_incompleta(r)
            if not no_leidos:
                mensajes.append("Algunos correos se movieron o borraron mientras se respaldaba (normal si estaba llegando correo).")
        elif r.returncode != 0:
            raise ErrorRC(_error_restic(r))

        sid = _id_respaldo(r, email, cfg)
        if not sid:
            raise ErrorRC("No se pudo identificar el respaldo recién creado. Quedó sin confirmar: no se "
                          "usará como completo y se revisará al empezar el próximo respaldo.")
        destino = etiqueta_incompleto(email) if no_leidos else email
        _anotar_pendiente(repo, sid, destino)
        try:
            problema = _revisar_respaldo(sid, ruta, cfg)
        except ErrorRC as e:
            # Sin revisar no se confirma: queda pendiente y se revisa al empezar el próximo.
            problema, error_tag = "", str(e)
        else:
            error_tag = "" if problema else _etiquetar(sid, destino, cfg)
        if problema:
            mensaje, borrado = _descartar(sid, email, problema, cfg)
            if borrado:
                _quitar_pendiente(repo, sid)
            raise ErrorRC(mensaje)
        if not error_tag:
            _quitar_pendiente(repo, sid)

        if no_leidos:
            # No se marca OK ni se aplica la retencion: un parcial no debe desplazar a los completos.
            if error_tag:
                extra = (" Quedó sin confirmar (no se usará como completo); se volverá a intentar "
                         "marcarlo como incompleto: " + error_tag)
            else:
                limpieza = _limpiar_incompletos(email, cfg)
                extra = " No se pudieron borrar los parciales viejos: " + limpieza if limpieza else ""
            raise ErrorRC("Respaldo incompleto: se guardó un respaldo parcial y no se aplicó la "
                          "retención. {}{}".format(recortar("\n".join(no_leidos), 400), extra))

        estado["tam"] = tam
        if error_tag:
            estado.update({"resultado": "ALERTA", "sin_confirmar": error_tag})
            mensajes.append("El respaldo se guardó, pero no se pudo confirmar como completo: mientras "
                            "tanto 'latest' usa el anterior. Se reintentará al empezar el próximo respaldo. "
                            + error_tag)
        else:
            estado.update({"resultado": "OK", "ultimo_ok": ahora_iso()})
        umbral = int(cfg.get("UMBRAL_CAIDA") or 50)
        minimo = int(cfg.get("MIN_ALERTA_MB") or 0) * 1024 * 1024
        redujo = previo > minimo and tam < previo * (100 - umbral) / 100.0
        if redujo:
            estado["resultado"] = "ALERTA"
            mensajes.insert(0, "El buzón bajó de {} a {} desde el respaldo anterior.".format(
                fmt_bytes(previo), fmt_bytes(tam)))
            enviar_alerta(cfg, "El buzón {} se redujo mucho".format(email),
                          "El buzón {} pasó de {} a {} desde el respaldo anterior.\n\n"
                          "Si no fue intencional, los respaldos anteriores siguen disponibles en\n"
                          "WHM > Plugins > Respaldo de Correo > Restaurar.".format(
                              email, fmt_bytes(previo), fmt_bytes(tam)))

        if redujo:
            # Si el buzon se redujo de golpe no se borra ningun respaldo anterior en esta corrida.
            mensajes.append("No se aplicó la retención en esta corrida para conservar todos los respaldos anteriores.")
        elif estado["resultado"] == "OK":
            rf = restic(["forget", "--tag", email, "--quiet",
                         "--keep-daily", cfg["KEEP_DAILY"], "--keep-weekly", cfg["KEEP_WEEKLY"],
                         "--keep-monthly", cfg["KEEP_MONTHLY"]], cfg, esperar=True)
            if rf.returncode != 0:
                estado["resultado"] = "ALERTA"
                estado["retencion_error"] = _error_restic(rf)
                mensajes.append("No se pudo aplicar la retención: " + estado["retencion_error"])
        estado["mensaje"] = " ".join(mensajes)
    except ErrorRC as e:
        estado["mensaje"] = str(e)
    except Exception as e:  # noqa: BLE001 - se registra y se sigue con la siguiente cuenta
        log_excepcion("respaldo de " + email)
        estado["mensaje"] = "Error inesperado: {}".format(e)
    escribir_json(archivo_estado(email), estado)
    log("{} {} ({}) {}".format(estado["resultado"], email, fmt_bytes(estado["tam"]), estado["mensaje"]).rstrip())
    return estado


# El check semanal descarga al azar esta parte de los datos y la compara con su hash:
# detecta archivos danados en el S3 antes de necesitarlos. Cada semana toca otra muestra.
MUESTRA_CHECK = "5%"


def _opcion_no_soportada(r):
    """Si restic rechazo --read-data-subset (version vieja), no si encontro danos."""
    texto = ((r.stderr or "") + (r.stdout or "")).lower()
    return "unknown flag" in texto or "read-data-subset" in texto


class Candado:
    """Evita que dos respaldos corran al mismo tiempo. El segundo espera su turno, pero
    no para siempre: si el primero se colgo, hay que enterarse."""

    ESPERA_MAX = 6 * 3600

    def __enter__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.f = open(str(LOCK_FILE), "w")
        limite = time.monotonic() + self.ESPERA_MAX
        avisado = False
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= limite:
                    self.f.close()
                    raise ErrorRC("Otro respaldo lleva más de {} horas en curso; revisa si se quedó "
                                  "colgado (pestaña Registro).".format(self.ESPERA_MAX // 3600))
                if not avisado:
                    log("Hay otro respaldo en curso; esperando turno...")
                    avisado = True
                time.sleep(30)

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def ejecutar_respaldo(cuentas=None, programado=False):
    """Respalda las cuentas indicadas o, si no se indican, las de cuentas.txt."""
    cfg = leer_config()
    verificar_configurado(cfg)
    todas = not cuentas
    with Candado():
        restic(["unlock", "--quiet"], cfg, timeout=120)
        errores_conf, errores_limpieza, descartados = _confirmar_pendientes(cfg)
        for e in errores_conf:
            log("ERROR no se pudo confirmar un respaldo anterior: " + e)
        sin_buzones = []
        if todas:
            entradas, buzones = leer_cuentas_cfg(), listar_buzones()
            lista = resolver_cuentas(entradas, buzones)
            sin_buzones = dominios_sin_buzones(entradas, buzones)
        else:
            lista = sorted({normalizar_email(c) for c in cuentas})
        if not lista:
            if sin_buzones:
                raise ErrorRC("No se encontraron buzones en los dominios seleccionados: {}".format(
                    ", ".join(d[1:] for d in sin_buzones)))
            raise ErrorRC("No hay cuentas seleccionadas para respaldar (pestaña Configuración).")
        inicio = ahora_iso()
        log("Inicio de respaldo {} de {} cuenta(s)".format("programado" if programado else "manual", len(lista)))
        for d in sin_buzones:
            log("ERROR el dominio {} está seleccionado, pero no se encontraron buzones".format(d[1:]))
        resultados = [respaldar_cuenta(c, cfg) for c in lista]
        fallas = [r["email"] for r in resultados if r["resultado"] == "ERROR"]
        fallas += ["(sin buzones: {})".format(d) for d in sin_buzones]
        fallas += ["(respaldo descartado: {})".format(d.split(":", 1)[0]) for d in descartados]
        alertas = [r["email"] for r in resultados if r["resultado"] == "ALERTA"]

        mantenimiento = ""
        errores_mant = []
        if programado and ahora().isoweekday() == 7:
            log("Mantenimiento semanal: prune y check del repositorio (leyendo el {} de los datos)".format(
                MUESTRA_CHECK))
            for paso in (["prune", "--quiet"], ["check", "--quiet", "--read-data-subset=" + MUESTRA_CHECK]):
                r = restic(paso, cfg, esperar=True)
                if r.returncode != 0 and paso[0] == "check" and _opcion_no_soportada(r):
                    log("AVISO esta versión de restic no acepta --read-data-subset={}; se verificó el "
                        "repositorio sin leer los datos. Actualiza restic.".format(MUESTRA_CHECK))
                    r = restic(["check", "--quiet"], cfg, esperar=True)
                if r.returncode != 0:
                    fallas.append("(mantenimiento: {})".format(paso[0]))
                    errores_mant.append("- restic {}: {}".format(paso[0], _error_restic(r)))
                    log("ERROR mantenimiento {}: {}".format(paso[0], _error_restic(r)))
            mantenimiento = "prune y check"

        con_error = [r for r in resultados if r["resultado"] == "ERROR"]
        sin_retencion = ["{}: {}".format(r["email"], r["retencion_error"]) for r in resultados
                         if r.get("retencion_error")] + errores_limpieza
        sin_confirmar = ["{}: {}".format(r["email"], r["sin_confirmar"]) for r in resultados if r.get("sin_confirmar")]
        sin_confirmar += errores_conf
        if con_error or errores_mant or sin_retencion or sin_buzones or sin_confirmar or descartados:
            partes, asunto = [], []
            if descartados:
                asunto.append("se descartaron {} respaldo(s) con archivos ajenos".format(len(descartados)))
                partes.append("Estos respaldos traían archivos que no son del dueño del buzón. Puede ser que "
                              "alguien cambiara una carpeta por un enlace simbólico durante el respaldo para "
                              "copiar archivos de root o de otra cuenta. Revisa esas cuentas:\n\n" + "\n".join(
                                  "- " + x for x in descartados))
            if con_error:
                asunto.append("fallaron {} respaldo(s)".format(len(con_error)))
                partes.append("Estas cuentas no se pudieron respaldar:\n\n" + "\n".join(
                    "- {}: {}".format(r["email"], r["mensaje"]) for r in con_error))
            if sin_buzones:
                asunto.append("{} dominio(s) sin buzones".format(len(sin_buzones)))
                partes.append("Estos dominios están seleccionados, pero no se encontró ningún buzón y no "
                              "se respaldaron (¿se borró, movió o suspendió la cuenta?):\n\n" + "\n".join(
                                  "- {}".format(d[1:]) for d in sin_buzones))
            if errores_mant:
                asunto.append("falló el mantenimiento del repositorio")
                partes.append("Falló el mantenimiento semanal del repositorio. Si falló 'check', el "
                              "repositorio puede estar dañado:\n\n" + "\n".join(errores_mant))
            if sin_retencion:
                asunto.append("no se aplicó la retención en {} caso(s)".format(len(sin_retencion)))
                partes.append("Se respaldaron, pero no se pudieron borrar los respaldos vencidos "
                              "(el repositorio va a seguir creciendo):\n\n" + "\n".join(
                                  "- " + x for x in sin_retencion))
            if sin_confirmar:
                asunto.append("{} respaldo(s) sin confirmar".format(len(sin_confirmar)))
                partes.append("Estos respaldos se guardaron, pero no se pudo cambiar su etiqueta para "
                              "confirmarlos. Mientras tanto no se usan como completos; se reintentará "
                              "al empezar el próximo respaldo:\n\n" + "\n".join("- " + x for x in sin_confirmar))
            asunto = ", ".join(asunto)
            enviar_alerta(cfg, asunto[0].upper() + asunto[1:],
                          "\n\n".join(partes) + "\n\nRevisa el registro en "
                          "WHM > Plugins > Respaldo de Correo > Registro.")
        ok = len([r for r in resultados if r["resultado"] == "OK"])
        if todas:
            escribir_json(ULTIMA_FILE, {
                "inicio": inicio, "fin": ahora_iso(), "programado": programado,
                "repositorio": repositorio(cfg), "cuentas": len(lista), "ok": ok,
                "fallas": fallas, "alertas": alertas, "mantenimiento": mantenimiento,
            })
        log("Fin de respaldo: {} cuenta(s), {} OK, {} con alerta, {} con error".format(
            len(lista), ok, len(alertas), len(fallas)))
        return {"cuentas": len(lista), "ok": ok, "fallas": fallas, "alertas": alertas}


# =============================================================================
# Restauracion
# =============================================================================
def _carpeta_temporal_restauracion(home):
    """Crea la carpeta temporal donde se descarga un respaldo antes de importarlo.

    Va junto a los home (misma particion, por el espacio) dentro de una carpeta de root.
    No puede ir dentro del home del usuario: ahi el usuario puede renombrarla y poner en
    su lugar un enlace simbolico a / o a /etc mientras root trabaja en ella.
    """
    base = home.parent
    st = os.lstat(str(base))
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise ErrorRC("{} debe ser una carpeta de root sin permiso de escritura para otros".format(base))
    contenedor = base / ".respaldo-correo-restaura"
    try:
        os.mkdir(str(contenedor), 0o711)
    except FileExistsError:
        pass
    st = os.lstat(str(contenedor))
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
        raise ErrorRC("{} debe ser una carpeta de root".format(contenedor))
    os.chmod(str(contenedor), 0o711)  # el usuario la atraviesa para que doveadm lea lo restaurado
    return Path(tempfile.mkdtemp(prefix="r-", dir=str(contenedor)))  # 700, de root


def _chown_recursivo(raiz, usuario):
    """Pasa lo restaurado al usuario sin seguir enlaces simbolicos.

    Va de abajo hacia arriba con descriptores (os.fwalk) y cambia la raiz al final:
    mientras tanto la raiz sigue siendo de root con permisos 700 y el usuario no
    puede tocar nada de adentro.
    """
    info = pwd.getpwnam(usuario)
    for _actual, dirs, archivos, dfd in os.fwalk(str(raiz), topdown=False):
        for nombre in dirs + archivos:
            os.chown(nombre, info.pw_uid, info.pw_gid, dir_fd=dfd, follow_symlinks=False)
    os.chown(str(raiz), info.pw_uid, info.pw_gid, follow_symlinks=False)


def _dovecot(programa, args, timeout=None):
    return subprocess.run([programa] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          env={"PATH": PATH_SEGURO, "LANG": "C.UTF-8"})


def _prefijo_dovecot(email, doveadm):
    """Prefijo del namespace de la bandeja de entrada ("INBOX." en cPanel)."""
    try:
        r = _dovecot(doveadm, ["mailbox", "list", "-u", email], timeout=60)
        for nombre in r.stdout.split():
            for sep in (".", "/"):
                if nombre.startswith("INBOX" + sep):
                    return "INBOX" + sep
        doveconf = shutil.which("doveconf", path=PATH_SEGURO)
        if doveconf:
            r = _dovecot(doveconf, ["-h", "namespace/inbox/prefix"], timeout=30)
            if r.returncode == 0:
                return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "INBOX."


def restaurar(email, snap):
    """Restaura un snapshot en la carpeta "Restaurado-FECHA" del buzón."""
    email = normalizar_email(email)
    cfg = leer_config()
    verificar_configurado(cfg)
    usuario, _ruta = ruta_buzon(email)
    if snap == "latest":
        # Solo los completos llevan la etiqueta del correo: "latest" nunca elige un parcial.
        r = restic(["snapshots", "--json", "--tag", email, "--latest", "1"], cfg, timeout=180)
    elif SNAP_RE.match(snap or ""):
        r = restic(["snapshots", "--json", snap], cfg, timeout=180)
    else:
        raise ErrorRC("Identificador de respaldo no válido")
    if r.returncode != 0:
        raise ErrorRC(_error_restic(r))
    lista = json.loads(r.stdout or "[]") or []
    if not lista:
        raise ErrorRC("No se encontró un respaldo completo de {}".format(email) if snap == "latest"
                      else "No se encontró ese respaldo")
    # --latest 1 da uno por cada ruta (si la cuenta cambio de usuario de cPanel): el mas nuevo.
    s = max(lista, key=lambda x: _fecha_local(x.get("time", "")) or ahora())
    etiquetas = s.get("tags") or []
    propias = (email, etiqueta_incompleto(email), etiqueta_pendiente(email))
    if not any(t in etiquetas for t in propias):
        raise ErrorRC("Ese respaldo no pertenece a {}".format(email))
    if email not in etiquetas:
        log("Aviso: se va a restaurar un respaldo {} de {}".format(
            "INCOMPLETO" if etiqueta_incompleto(email) in etiquetas else "SIN CONFIRMAR", email))
    sid = s.get("short_id") or s["id"][:8]
    fecha = _fecha_local(s.get("time", ""))
    etiqueta = fecha.strftime("%Y-%m-%d_%H%M") if fecha else sid
    carpeta = "Restaurado-{}".format(etiqueta)
    ruta_snap = (s.get("paths") or [""])[0]

    tmp = None
    log("Restaurando {} snapshot {} ({}) en la carpeta {}".format(email, sid, etiqueta, carpeta))
    try:
        tmp = _carpeta_temporal_restauracion(home_de(usuario))
        rr = restic(["restore", s["id"], "--target", str(tmp)], cfg, esperar=True)
        if rr.returncode != 0:
            raise ErrorRC("No se pudo descargar el respaldo: " + _error_restic(rr))
        problema = _revisar_restaurado(tmp, ruta_snap)
        if problema:
            log("ALERTA no se restauró el respaldo {} de {}: {}".format(sid, email, problema))
            raise ErrorRC("No se restauró: el respaldo " + problema)
        origen = tmp / ruta_snap.lstrip("/")
        if not origen.is_dir():
            raise ErrorRC("El respaldo no contiene la carpeta del buzón ({})".format(ruta_snap))
        _chown_recursivo(tmp, usuario)
        formato = "mdbox" if (origen / "storage").is_dir() else "maildir"
        doveadm = shutil.which("doveadm", path=PATH_SEGURO) or "doveadm"
        # cPanel guarda las carpetas bajo el prefijo "INBOX." (Maildir++). Se prueba
        # primero el prefijo detectado y, si Dovecot no puede crear la carpeta, los demas.
        detectado = _prefijo_dovecot(email, doveadm)
        # Si ese respaldo ya se restauro antes, usar otro nombre para no duplicar correos.
        try:
            existentes = set(_dovecot(doveadm, ["mailbox", "list", "-u", email], timeout=60).stdout.split())
        except (OSError, subprocess.TimeoutExpired):
            existentes = set()
        base, n = carpeta, 2
        while detectado + carpeta in existentes:
            carpeta = "{}-{}".format(base, n)
            n += 1
        intentos = [detectado] + [p for p in ("INBOX.", "INBOX/", "") if p != detectado]
        errores = []
        for prefijo in intentos:
            d = _dovecot(doveadm, ["import", "-u", email, "-s", "{}:{}".format(formato, origen),
                                   prefijo + carpeta, "all"])
            if d.returncode == 0:
                break
            salida = d.stderr + d.stdout
            errores.append(salida)
            if "can't be created" not in salida and "not found" not in salida.lower():
                break  # otro tipo de error: no tiene caso probar otro prefijo
        else:
            d = None
        if d is None or d.returncode != 0:
            raise ErrorRC("doveadm import falló: " + recortar(errores[-1] if errores else ""))
    finally:
        if tmp is not None:
            shutil.rmtree(str(tmp), ignore_errors=True)
    log("OK restauración de {} ({}) en la carpeta {}".format(email, sid, carpeta))
    return {"email": email, "snapshot": sid, "fecha": fecha.strftime("%Y-%m-%d %H:%M") if fecha else "",
            "carpeta": carpeta}


# =============================================================================
# Programacion (cron)
# =============================================================================
def actualizar_cron(cfg=None):
    cfg = cfg or leer_config()
    m = HORA_RE.match(cfg.get("HORA_RESPALDO", ""))
    lineas = ["# Generado por el plugin Respaldo de Correo (WHM). Se cambia desde la pantalla del plugin.",
              "SHELL=/bin/bash", "LANG=C.UTF-8", "PATH=" + PATH_SEGURO]
    if cfg.get("PROGRAMADO") == "1" and m:
        lineas.append("{} {} * * * root {} respaldar --programado >/dev/null 2>&1".format(
            int(m.group(2)), int(m.group(1)), BIN))
    else:
        lineas.append("# El respaldo programado está desactivado.")
    texto = "\n".join(lineas) + "\n"
    try:
        anterior = CRON_FILE.read_text(encoding="utf-8")
    except OSError:
        anterior = None
    escribir_texto(CRON_FILE, texto, 0o644)
    if texto != anterior or not PROGRAMADO_DESDE_FILE.exists():
        escribir_json(PROGRAMADO_DESDE_FILE, {"fecha": ahora_iso()})


def programado_atrasado(cfg=None):
    """Fecha desde la que no ha corrido ningun respaldo programado, si ya pasaron mas de
    36 horas; "" si va bien. Usa el arranque de cron (no el ultimo respaldo general, que
    tambien puede ser manual) y detecta cuando cron nunca ha corrido desde que se programo."""
    cfg = cfg or leer_config()
    if cfg.get("PROGRAMADO") != "1":
        return ""
    fechas = [_fecha_local((leer_json(PROGRAMADO_FILE) or {}).get("inicio", "")),
              _fecha_local((leer_json(PROGRAMADO_DESDE_FILE) or {}).get("fecha", ""))]
    fechas = [f for f in fechas if f]
    if not fechas:
        return ""
    referencia = max(fechas)
    return referencia.isoformat(timespec="seconds") if ahora() - referencia > dt.timedelta(hours=36) else ""


def proxima_ejecucion(cfg=None):
    cfg = cfg or leer_config()
    m = HORA_RE.match(cfg.get("HORA_RESPALDO", ""))
    if cfg.get("PROGRAMADO") != "1" or not m:
        return ""
    ya = ahora()
    prox = ya.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    if prox <= ya:
        prox += dt.timedelta(days=1)
    return prox.isoformat(timespec="minutes")


# =============================================================================
# Trabajos en segundo plano (para la pantalla de WHM)
# =============================================================================
def _ruta_trabajo(jid, ext="json"):
    if not JOB_RE.match(jid or ""):
        raise ErrorRC("Trabajo no válido")
    return JOBS_DIR / "{}.{}".format(jid, ext)


def _trabajo_vivo(t):
    """Si su proceso sigue corriendo. Un trabajo que fallo al arrancar o que se corto
    (reinicio del servidor) se quedaria "en curso" para siempre y bloquearia repetirlo."""
    if t.get("estado") == "en_cola":
        # Pasa a "ejecutando" en cuanto arranca el proceso: unos segundos.
        creado = _fecha_local(t.get("creado", ""))
        return creado is not None and ahora() - creado < dt.timedelta(minutes=10)
    try:
        cmdline = Path("/proc/{}/cmdline".format(int(t.get("pid")))).read_bytes()
    except (OSError, TypeError, ValueError):
        return False
    return t.get("id", "").encode() in cmdline


def _revisar_interrumpido(t):
    """Marca como error un trabajo en curso cuyo proceso ya no existe."""
    if t.get("estado") not in ("en_cola", "ejecutando") or _trabajo_vivo(t):
        return t
    ruta = _ruta_trabajo(t.get("id", ""))
    actual = leer_json(ruta) or {}
    if actual.get("estado") != t.get("estado"):
        return actual or t  # termino justo ahora
    actual.update({"estado": "error", "fin": ahora_iso(),
                   "mensaje": "El trabajo se interrumpió sin terminar (falló al arrancar o se reinició "
                              "el servidor). Puedes volver a lanzarlo."})
    escribir_json(ruta, actual)
    log("Trabajo {} marcado como interrumpido".format(t.get("id")))
    return actual


def trabajos_activos():
    activos = []
    for t in trabajos_recientes(30):
        if t.get("estado") in ("en_cola", "ejecutando"):
            t = _revisar_interrumpido(t)
            if t.get("estado") in ("en_cola", "ejecutando"):
                activos.append(t)
    return activos


def nuevo_trabajo(tipo, params):
    if tipo not in ("respaldo", "restauracion"):
        raise ErrorRC("Tipo de trabajo no válido")
    for t in trabajos_activos():
        if t.get("tipo") == tipo and t.get("params") == params:
            return t  # ya hay uno igual en curso
    jid = "{}-{}".format(ahora().strftime("%Y%m%d-%H%M%S"), secrets.token_hex(3))
    trabajo = {"id": jid, "tipo": tipo, "params": params, "estado": "en_cola", "creado": ahora_iso()}
    escribir_json(_ruta_trabajo(jid), trabajo)
    env = {"PATH": PATH_SEGURO, "HOME": "/root", "LANG": "C.UTF-8"}
    cmd = [BIN, "trabajo", jid]
    if shutil.which("systemd-run", path=PATH_SEGURO) and Path("/run/systemd/system").is_dir():
        r = subprocess.run(["systemd-run", "--quiet", "--collect",
                            "--unit=respaldo-correo-{}".format(jid)] + cmd, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=60)
        if r.returncode != 0:
            trabajo.update({"estado": "error", "mensaje": "No se pudo iniciar: " + recortar(r.stderr)})
            escribir_json(_ruta_trabajo(jid), trabajo)
            raise ErrorRC(trabajo["mensaje"])
    else:
        subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    _limpiar_trabajos()
    return trabajo


def _limpiar_trabajos(conservar=60):
    if not JOBS_DIR.is_dir():
        return
    todos = sorted(JOBS_DIR.glob("*.json"), reverse=True)
    for viejo in todos[conservar:]:
        for ext in ("json", "log"):
            try:
                viejo.with_suffix("." + ext).unlink()
            except OSError:
                pass


def leer_trabajo(jid, lineas_log=60):
    t = leer_json(_ruta_trabajo(jid))
    if not t:
        raise ErrorRC("No existe ese trabajo")
    t = _revisar_interrumpido(t)
    try:
        texto = _ruta_trabajo(jid, "log").read_text(encoding="utf-8", errors="replace")
        t["log"] = "\n".join(texto.splitlines()[-lineas_log:])
    except OSError:
        t["log"] = ""
    return t


def trabajos_recientes(n=20):
    if not JOBS_DIR.is_dir():
        return []
    res = []
    for p in sorted(JOBS_DIR.glob("*.json"), reverse=True)[:n]:
        t = leer_json(p)
        if t:
            res.append(t)
    return res


def ejecutar_trabajo(jid):
    ruta = _ruta_trabajo(jid)
    t = leer_json(ruta)
    if not t:
        raise ErrorRC("No existe el trabajo {}".format(jid))
    salida = os.open(str(_ruta_trabajo(jid, "log")), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(salida, 1)
    os.dup2(salida, 2)
    _stdout_utf8()
    global ECO
    ECO = True
    t.update({"estado": "ejecutando", "inicio": ahora_iso(), "pid": os.getpid()})
    escribir_json(ruta, t)
    try:
        p = t.get("params") or {}
        if t["tipo"] == "respaldo":
            res = ejecutar_respaldo(p.get("cuentas") or None, programado=False)
            t["resultado"] = res
            t["estado"] = "error" if res["fallas"] else "ok"
            t["mensaje"] = "{} cuenta(s) respaldada(s){}{}".format(
                res["ok"] + len(res["alertas"]),
                ", {} con error".format(len(res["fallas"])) if res["fallas"] else "",
                ", {} con alerta".format(len(res["alertas"])) if res["alertas"] else "")
        else:
            res = restaurar(p.get("email", ""), p.get("snapshot", ""))
            t["resultado"] = res
            t["estado"] = "ok"
            t["mensaje"] = "Restaurado en la carpeta {} del buzón {}".format(res["carpeta"], res["email"])
    except ErrorRC as e:
        t.update({"estado": "error", "mensaje": str(e)})
        log("ERROR {}: {}".format(t["tipo"], e))
    except Exception as e:  # noqa: BLE001
        log_excepcion("trabajo " + jid)
        t.update({"estado": "error", "mensaje": "Error inesperado: {}".format(e)})
    t["fin"] = ahora_iso()
    escribir_json(ruta, t)
    return 0 if t["estado"] == "ok" else 1


# =============================================================================
# Linea de comandos
# =============================================================================
AYUDA = """Respaldo de Correo {v} (restic + cPanel)

Uso: respaldo-correo <comando> [opciones]

  respaldar [cuenta@dominio ...]   Respalda esas cuentas, o las configuradas si no se indica ninguna
  snapshots cuenta@dominio         Lista los respaldos de una cuenta
  restaurar cuenta@dominio ID      Restaura un respaldo (ID o 'latest') en la carpeta Restaurado-...
  cuentas                          Lista los buzones del servidor y los que se respaldan
  probar                           Prueba la conexion con el repositorio S3
  inicializar                      Inicializa el repositorio en el S3 (solo la primera vez)
  cron                             Regenera {cron} con el horario configurado
  migrar [carpeta]                 Importa la configuracion de los scripts manuales anteriores
  version                          Muestra la version
"""


def main(argv):
    global ECO
    ECO = True
    _stdout_utf8()
    if not argv or argv[0] in ("-h", "--help", "ayuda"):
        print(AYUDA.format(v=VERSION, cron=CRON_FILE))
        return 0
    if os.geteuid() != 0:
        print("Debe ejecutarse como root", file=sys.stderr)
        return 1
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "respaldar":
            programado = "--programado" in args
            if programado:
                # Prueba de que cron sigue llamando al respaldo (ver programado_atrasado).
                escribir_json(PROGRAMADO_FILE, {"inicio": ahora_iso()})
            cuentas = [a for a in args if not a.startswith("--")]
            res = ejecutar_respaldo(cuentas or None, programado=programado)
            return 1 if res["fallas"] else 0
        if cmd == "snapshots" and len(args) == 1:
            for s in snapshots(args[0]):
                print("{}  {}  {}{}".format(s["short_id"], s["fecha"], fmt_bytes(s["tam"]) if s["tam"] else "",
                                            "  INCOMPLETO" if s["incompleto"] else
                                            "  SIN CONFIRMAR" if s["sin_confirmar"] else ""))
            return 0
        if cmd == "restaurar" and len(args) == 2:
            res = restaurar(args[0], args[1])
            print("Listo: revisa la carpeta '{}' en el buzón {}".format(res["carpeta"], res["email"]))
            return 0
        if cmd == "cuentas":
            seleccion = set(resolver_cuentas())
            for dominio, cuentas in listar_buzones().items():
                for c in cuentas:
                    email = "{}@{}".format(c, dominio)
                    print("{} {}".format("[x]" if email in seleccion else "[ ]", email))
            return 0
        if cmd == "probar":
            res = probar_repositorio()
            print(res["mensaje"])
            return 0 if res["inicializado"] else 1
        if cmd == "inicializar":
            print(inicializar_repositorio()["mensaje"])
            return 0
        if cmd == "cron":
            actualizar_cron()
            print("Programacion actualizada en {}".format(CRON_FILE))
            return 0
        if cmd == "migrar":
            print(migrar_desde(args[0] if args else "/root/.config/respaldo-correo"))
            return 0
        if cmd == "trabajo" and len(args) == 1:
            return ejecutar_trabajo(args[0])
        if cmd == "version":
            print(VERSION)
            return 0
        print(AYUDA.format(v=VERSION, cron=CRON_FILE), file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001
        if isinstance(e, ErrorRC):
            log("ERROR: {}".format(e))
            detalle = str(e)
        else:
            log_excepcion("comando " + cmd)
            detalle = "Error interno: {}".format(e)
        # cron descarta la salida: si el respaldo programado no pudo ni empezar
        # (sin configurar, sin cuentas, otro colgado, error interno), avisar por correo.
        if cmd == "respaldar" and "--programado" in args:
            enviar_alerta(leer_config(), "No se hizo el respaldo programado",
                          "El respaldo programado no se pudo hacer:\n\n{}\n\nRevisa "
                          "WHM > Plugins > Respaldo de Correo.".format(detalle))
        return 1
