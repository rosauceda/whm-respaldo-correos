#!/usr/bin/python3 -I
# Respaldo de Correo - plugin de WHM (solo root).
# Sirve la pantalla del plugin y una API JSON que usa esa pantalla.
import json
import os
import subprocess
import sys
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, "/usr/local/respaldo-correo/lib")
import rc_core as rc  # noqa: E402

UI_FILE = "/usr/local/respaldo-correo/lib/ui.html"
PERL_CPANEL = "/usr/local/cpanel/3rdparty/bin/perl"
MARCO = "/usr/local/respaldo-correo/lib/marco_whm.pl"
INICIO_APP, FIN_APP = "<!--RC-APP-->", "<!--/RC-APP-->"


def salida(cuerpo, tipo="application/json; charset=utf-8", estado=None, extra=()):
    cabeceras = []
    if estado:
        cabeceras.append("Status: " + estado)
    cabeceras += ["Content-Type: " + tipo, "Cache-Control: no-store",
                  "X-Content-Type-Options: nosniff", "X-Frame-Options: SAMEORIGIN",
                  "Referrer-Policy: same-origin"]
    cabeceras += list(extra)
    datos = cuerpo if isinstance(cuerpo, bytes) else cuerpo.encode("utf-8")
    sys.stdout.buffer.write(("\r\n".join(cabeceras) + "\r\n\r\n").encode("ascii") + datos)
    sys.stdout.buffer.flush()


def pagina(html):
    """La pantalla dentro del marco de WHM (encabezado y menu lateral). Si la plantilla de
    WHM no esta o falla, la pantalla sola: el plugin nunca se queda sin mostrarse."""
    if INICIO_APP in html and FIN_APP in html and os.path.exists(PERL_CPANEL):
        app = html.split(INICIO_APP, 1)[1].split(FIN_APP, 1)[0].replace("{{MARCO}}", "whm")
        try:
            r = subprocess.run([PERL_CPANEL, MARCO], input=app.encode("utf-8"),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            # Se decide por la salida: la pagina de WHM completa con la pantalla adentro.
            if b'id="rc-app"' in r.stdout and b"</html>" in r.stdout.lower():
                return r.stdout
            rc.log("AVISO no se pudo mostrar el plugin dentro del marco de WHM (código {}): {}".format(
                r.returncode, rc.recortar(r.stderr.decode("utf-8", "replace"), 300)))
        except (OSError, subprocess.TimeoutExpired) as e:
            rc.log("AVISO no se pudo mostrar el plugin dentro del marco de WHM: {}".format(e))
    return html.replace("{{MARCO}}", "solo")


def json_resp(obj, estado=None):
    salida(json.dumps(obj, ensure_ascii=False), estado=estado)


def error(mensaje, estado="400 Bad Request"):
    json_resp({"ok": False, "error": mensaje}, estado)


# --- Acciones de lectura (GET) -------------------------------------------
def a_estado(_q, _d):
    cfg = rc.leer_config()
    errores = [rc.HTTP_SIN_PERMISO] if rc.http_sin_permiso(cfg) else []
    try:
        buzones = rc.listar_buzones()
        seleccion = rc.resolver_cuentas(buzones=buzones)
        for d in rc.dominios_sin_buzones(buzones=buzones):
            errores.append("El dominio {} está seleccionado, pero no se encontró ningún buzón: "
                           "no se está respaldando.".format(d[1:]))
    except rc.ErrorRC as e:
        buzones, seleccion = {}, []
        errores.append(str(e))
    repo = rc.repositorio(cfg)
    filas = []
    for email in sorted(set(seleccion) | set(rc.estados_guardados())):
        est = rc.estado_vigente(email, repo)
        filas.append({
            "email": email, "seleccionada": email in seleccion,
            "resultado": est.get("resultado", ""), "fecha": est.get("fecha", ""),
            "ultimo_ok": est.get("ultimo_ok", ""), "tam": est.get("tam"),
            "mensaje": est.get("mensaje", ""),
        })
    return {
        "version": rc.VERSION,
        "restic": rc.version_restic(),
        "configurado": rc.configurado(cfg),
        "repositorio": rc.repositorio(cfg),
        "repo_estado": rc.leer_json(rc.REPO_FILE),
        "password_guardada": rc.PASS_GUARDADA_FLAG.exists(),
        "programado": cfg.get("PROGRAMADO") == "1",
        "alerta_email": bool(cfg.get("ALERTA_EMAIL")),
        "programado_atrasado": rc.programado_atrasado(cfg),
        "hora": cfg.get("HORA_RESPALDO"),
        "proxima": rc.proxima_ejecucion(cfg),
        "ultima": rc.ultima_vigente(repo),
        "cuentas": filas,
        "total_buzones": sum(len(v) for v in buzones.values()),
        "trabajos_activos": rc.trabajos_activos(),
        "avisos": errores,
    }


def a_config(_q, _d):
    cfg = rc.leer_config()
    publica = {k: v for k, v in cfg.items() if k != "AWS_SECRET_ACCESS_KEY"}
    publica["TIENE_SECRET"] = bool(cfg.get("AWS_SECRET_ACCESS_KEY"))
    return {
        "config": publica,
        "repositorio": rc.repositorio(cfg),
        "cuentas": rc.leer_cuentas_cfg(),
        "buzones": rc.listar_buzones(),
    }


def a_snapshots(q, _d):
    email = q.get("email", [""])[0]
    return {"email": rc.normalizar_email(email), "snapshots": rc.snapshots(email)}


def a_trabajo(q, _d):
    return {"trabajo": rc.leer_trabajo(q.get("id", [""])[0])}


def a_trabajos(_q, _d):
    return {"trabajos": rc.trabajos_recientes(25)}


def a_log(_q, _d):
    try:
        with open(str(rc.LOG_FILE), encoding="utf-8", errors="replace") as f:
            lineas = f.read().splitlines()[-400:]
    except OSError:
        lineas = []
    return {"log": "\n".join(lineas)}


# --- Acciones que cambian algo (POST) ------------------------------------
def a_guardar_config(_q, d):
    rc.actualizar_config(d)
    return {"mensaje": "Configuración guardada"}


def a_probar(_q, _d):
    return {"repo_estado": rc.probar_repositorio()}


def a_inicializar(_q, _d):
    return {"repo_estado": rc.inicializar_repositorio()}


def a_respaldar(_q, d):
    cuentas = d.get("cuentas") or []
    if not isinstance(cuentas, list):
        raise rc.ErrorRC("Lista de cuentas no válida")
    cuentas = sorted({rc.normalizar_email(c) for c in cuentas})
    rc.verificar_configurado(rc.leer_config())
    return {"trabajo": rc.nuevo_trabajo("respaldo", {"cuentas": cuentas})}


def a_restaurar(_q, d):
    email = rc.normalizar_email(d.get("email", ""))
    snap = str(d.get("snapshot", ""))
    if snap != "latest" and not rc.SNAP_RE.match(snap):
        raise rc.ErrorRC("Identificador de respaldo no válido")
    rc.verificar_configurado(rc.leer_config())
    rc.log("Restauración solicitada desde WHM: {} snapshot {}".format(email, snap))
    return {"trabajo": rc.nuevo_trabajo("restauracion", {"email": email, "snapshot": snap})}


def a_mostrar_password(_q, _d):
    try:
        clave = rc.PASSWORD_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        raise rc.ErrorRC("No existe la contraseña del repositorio")
    rc.log("Se mostró la contraseña del repositorio en WHM")
    return {"password": clave}


def a_password_guardada(_q, d):
    if d.get("guardada"):
        rc.escribir_texto(rc.PASS_GUARDADA_FLAG, rc.ahora_iso() + "\n")
    else:
        try:
            rc.PASS_GUARDADA_FLAG.unlink()
        except OSError:
            pass
    return {}


GET = {"estado": a_estado, "config": a_config, "snapshots": a_snapshots,
       "trabajo": a_trabajo, "trabajos": a_trabajos, "log": a_log}
POST = {"guardar_config": a_guardar_config, "probar": a_probar, "inicializar": a_inicializar,
        "respaldar": a_respaldar, "restaurar": a_restaurar,
        "mostrar_password": a_mostrar_password, "password_guardada": a_password_guardada}


def main():
    # Solo root. WHM ya autentico la sesion (token cpsess en la URL).
    if os.environ.get("REMOTE_USER") != "root":
        return error("Este plugin solo lo puede usar root.", "403 Forbidden")

    metodo = os.environ.get("REQUEST_METHOD", "GET").upper()
    q = parse_qs(os.environ.get("QUERY_STRING", ""))
    accion = q.get("accion", [""])[0]

    if not accion and metodo == "GET":
        try:
            with open(UI_FILE, encoding="utf-8") as f:
                html = f.read().replace("{{VERSION}}", rc.VERSION)
        except OSError:
            return error("Falta la interfaz ({})".format(UI_FILE), "500 Internal Server Error")
        return salida(pagina(html), "text/html; charset=utf-8")

    datos = {}
    if accion in POST:
        if metodo != "POST":
            return error("Método no permitido", "405 Method Not Allowed")
        # Proteccion CSRF: un formulario de otro sitio no puede mandar JSON sin
        # que el navegador lo bloquee, y si el navegador manda Origin debe ser este host.
        if not os.environ.get("CONTENT_TYPE", "").lower().startswith("application/json"):
            return error("Solicitud no válida", "403 Forbidden")
        origen = os.environ.get("HTTP_ORIGIN", "")
        host = os.environ.get("HTTP_HOST", "")
        if origen and host and urlparse(origen).netloc.lower() != host.lower():
            return error("Solicitud de otro origen", "403 Forbidden")
        try:
            largo = int(os.environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            largo = 0
        if largo > 1000000:
            return error("Solicitud demasiado grande", "413 Payload Too Large")
        try:
            datos = json.loads(sys.stdin.buffer.read(largo).decode("utf-8") or "{}") if largo else {}
        except ValueError:
            return error("JSON no válido")
        if not isinstance(datos, dict):
            return error("JSON no válido")
        funcion = POST[accion]
    elif accion in GET:
        funcion = GET[accion]
    else:
        return error("Acción desconocida", "404 Not Found")

    try:
        resultado = funcion(q, datos)
        resultado["ok"] = True
        return json_resp(resultado)
    except rc.ErrorRC as e:
        return error(str(e))
    except Exception:  # noqa: BLE001
        rc.log_excepcion("WHM accion " + accion)
        return error("Error interno. Revisa el registro en la pestaña Registro.", "500 Internal Server Error")


if __name__ == "__main__":
    main()
