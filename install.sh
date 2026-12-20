#!/bin/bash
# Instalador del plugin "Respaldo de Correo" para WHM.
# Uso:  bash install.sh
# Se puede correr de nuevo para actualizar: conserva la configuracion,
# la contrasena del repositorio y el historial.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIJO=/usr/local/respaldo-correo
CGI_DIR=/usr/local/cpanel/whostmgr/docroot/cgi/respaldo_correo
ICONOS=/usr/local/cpanel/whostmgr/docroot/addon_plugins
APPS=/var/cpanel/apps
CONF=/etc/respaldo-correo

verde() { printf '\033[32m%s\033[0m\n' "$*"; }
amarillo() { printf '\033[33m%s\033[0m\n' "$*"; }
falla() { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || falla "Corre el instalador como root."
[ -x /usr/local/cpanel/bin/register_appconfig ] || falla "No se encontro WHM/cPanel en este servidor."
command -v python3 >/dev/null || falla "Se necesita python3 (dnf install -y python3)."
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 6) else 1)' || falla "Se necesita Python 3.6 o mas nuevo."

NUEVA="$(tr -d '[:space:]' < "$DIR/VERSION")"
# La version instalada antes de copiar los archivos nuevos ("" si es la primera vez).
ANTERIOR=""
if [ -f "$PREFIJO/VERSION" ]; then ANTERIOR="$(tr -d '[:space:]' < "$PREFIJO/VERSION")"; fi

if [ -n "$ANTERIOR" ] && [ "$ANTERIOR" != "$NUEVA" ]; then
  echo "== Respaldo de Correo: de $ANTERIOR a $NUEVA =="
else
  echo "== Respaldo de Correo $NUEVA =="
fi

# 1) restic
if ! command -v restic >/dev/null 2>&1; then
  echo "-> Instalando restic (desde EPEL)..."
  if ! rpm -q epel-release >/dev/null 2>&1; then
    dnf install -y epel-release >/dev/null || falla "No se pudo instalar epel-release."
  fi
  dnf install -y restic >/dev/null || falla "No se pudo instalar restic."
fi
echo "-> $(restic version | cut -d' ' -f1-2)"

# 2) Archivos del programa
echo "-> Copiando archivos..."
install -d -m 755 "$PREFIJO" "$PREFIJO/bin" "$PREFIJO/lib"
install -m 644 "$DIR/lib/rc_core.py" "$PREFIJO/lib/rc_core.py"
install -m 644 "$DIR/lib/ui.html" "$PREFIJO/lib/ui.html"
install -m 644 "$DIR/lib/marco_whm.pl" "$PREFIJO/lib/marco_whm.pl"
install -m 755 "$DIR/bin/respaldo-correo" "$PREFIJO/bin/respaldo-correo"
install -m 644 "$DIR/VERSION" "$PREFIJO/VERSION"
install -m 755 "$DIR/uninstall.sh" "$PREFIJO/uninstall.sh"
ln -sf "$PREFIJO/bin/respaldo-correo" /usr/local/sbin/respaldo-correo
rm -rf "$PREFIJO/lib/__pycache__"

# 3) Configuracion (nunca se sobrescribe)
install -d -m 700 "$CONF"
if [ -d /root/.config/respaldo-correo ] && [ ! -f "$CONF/config.env" ]; then
  echo "-> Importando la configuracion de los scripts anteriores..."
  "$PREFIJO/bin/respaldo-correo" migrar /root/.config/respaldo-correo
fi
python3 -I -c '
import sys; sys.path.insert(0, "/usr/local/respaldo-correo/lib")
import rc_core as rc
if rc.asegurar_password():
    print("-> Se genero la contrasena del repositorio en", rc.PASSWORD_FILE)
if not rc.CONFIG_FILE.exists():
    rc.escribir_config(rc.leer_config())
if not rc.CUENTAS_FILE.exists():
    rc.escribir_cuentas_cfg([])
rc.actualizar_cron()
'
chmod 600 "$CONF"/* 2>/dev/null || true

# 4) Estado, cache, log y rotacion
install -d -m 700 /var/lib/respaldo-correo /var/lib/respaldo-correo/estado /var/lib/respaldo-correo/trabajos /var/cache/respaldo-correo
touch /var/log/respaldo-correo.log && chmod 600 /var/log/respaldo-correo.log
install -m 644 "$DIR/conf/logrotate" /etc/logrotate.d/respaldo-correo

# 5) Plugin de WHM
echo "-> Registrando el plugin en WHM..."
install -d -m 755 "$CGI_DIR" "$ICONOS" "$APPS"
install -o root -g root -m 755 "$DIR/whm/index.cgi" "$CGI_DIR/index.cgi"
install -o root -g root -m 644 "$DIR/whm/marco.tmpl" "$CGI_DIR/marco.tmpl"
install -m 644 "$DIR/whm/respaldo_correo.png" "$ICONOS/respaldo_correo.png"
install -m 644 "$DIR/whm/respaldo_correo.conf" "$APPS/respaldo_correo.conf"
/usr/local/cpanel/bin/register_appconfig "$APPS/respaldo_correo.conf" >/dev/null
if [ -x /scripts/restartsrv_cpsrvd ]; then
  /scripts/restartsrv_cpsrvd >/dev/null 2>&1 || amarillo "Aviso: no se pudo reiniciar cpsrvd; el icono aparecera en unos minutos."
fi

# 6) Avisos
if crontab -l 2>/dev/null | grep -q "respaldo_buzon.sh"; then
  amarillo "Aviso: tu crontab de root todavia llama a /root/scripts/respaldo_buzon.sh."
  amarillo "       El plugin ya programa sus propios respaldos; quita esa linea con 'crontab -e' para no respaldar dos veces."
fi

# 7) Resumen: que se hizo y que falta
ESTADO_CFG="$(python3 -I -c '
import sys; sys.path.insert(0, "/usr/local/respaldo-correo/lib")
import rc_core as rc
cfg = rc.leer_config()
print("sin-s3" if not rc.repositorio(cfg) else "http" if rc.http_sin_permiso(cfg) else "ok")
' 2>/dev/null || echo sin-s3)"

echo
if [ -z "$ANTERIOR" ]; then
  verde "Instalado: Respaldo de Correo $NUEVA. Entra a WHM > Plugins > Respaldo de Correo."
  [ "$ESTADO_CFG" = sin-s3 ] || echo "Se uso la configuracion que ya estaba en $CONF."
else
  if [ "$ANTERIOR" = "$NUEVA" ]; then
    verde "Reinstalada la version $NUEVA."
  elif [ "$(printf '%s\n%s\n' "$ANTERIOR" "$NUEVA" | sort -V | tail -n 1)" = "$NUEVA" ]; then
    verde "Actualizado de $ANTERIOR a $NUEVA."
  else
    amarillo "Se regreso de la version $ANTERIOR a la $NUEVA."
  fi
  echo "Se conservaron la configuracion, la contrasena del repositorio y el historial."
  [ "$ANTERIOR" = "$NUEVA" ] || echo "Que cambio: https://github.com/rosauceda/whm-respaldo-correos/releases"
fi

case "$ESTADO_CFG" in
  sin-s3)
    echo
    echo "Siguientes pasos en WHM > Plugins > Respaldo de Correo > Configuracion:"
    echo "  1. Llena los datos del S3 y da clic en 'Guardar y probar conexion'."
    echo "  2. Da clic en 'Inicializar repositorio' (solo la primera vez)."
    echo "  3. Guarda la contrasena del repositorio en tu gestor de contrasenas."
    echo "  4. Elige las cuentas a respaldar y guarda."
    ;;
  http)
    echo
    amarillo "Aviso: el endpoint del S3 usa http:// (sin cifrar) y asi no se respalda."
    amarillo "       Cambialo a https:// o marca 'Permitir HTTP sin cifrar' en la pestana Configuracion."
    ;;
  *)
    echo "Para revisar la conexion con el S3: respaldo-correo probar"
    ;;
esac
echo
echo "Linea de comandos: respaldo-correo --help"
