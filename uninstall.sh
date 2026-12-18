#!/bin/bash
# Desinstalador del plugin "Respaldo de Correo" para WHM.
# Uso:  bash uninstall.sh            -> quita el plugin; conserva configuracion, contrasena e historial
#       bash uninstall.sh --purgar   -> ademas borra configuracion e historial
#                                       (la contrasena se guarda en /root antes de borrarla)
# Nunca borra nada del S3: los respaldos siguen ahi.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Corre el desinstalador como root." >&2; exit 1; }
PURGAR=0
[ "${1:-}" = "--purgar" ] && PURGAR=1

echo "-> Quitando el plugin de WHM..."
rm -f /usr/local/cpanel/whostmgr/docroot/addon_plugins/respaldo_correo.png
rm -rf /usr/local/cpanel/whostmgr/docroot/cgi/respaldo_correo
if [ -x /usr/local/cpanel/bin/unregister_appconfig ] && [ -f /var/cpanel/apps/respaldo_correo.conf ]; then
  /usr/local/cpanel/bin/unregister_appconfig /var/cpanel/apps/respaldo_correo.conf >/dev/null || true
fi
rm -f /var/cpanel/apps/respaldo_correo.conf

echo "-> Quitando el respaldo programado y el programa..."
rm -f /etc/cron.d/respaldo-correo /etc/logrotate.d/respaldo-correo /usr/local/sbin/respaldo-correo
rm -rf /usr/local/respaldo-correo
rmdir /home*/.respaldo-correo-restaura 2>/dev/null || true

if [ "$PURGAR" -eq 1 ]; then
  if [ -f /etc/respaldo-correo/restic-password ]; then
    COPIA="/root/respaldo-correo-restic-password.$(date +%Y%m%d%H%M%S)"
    cp -p /etc/respaldo-correo/restic-password "$COPIA"
    chmod 600 "$COPIA"
    echo "-> Copia de la contrasena del repositorio: $COPIA"
    echo "   Sin ella no podras leer los respaldos que estan en el S3."
  fi
  rm -rf /etc/respaldo-correo /var/lib/respaldo-correo /var/cache/respaldo-correo /var/log/respaldo-correo.log*
else
  echo "-> Se conservaron /etc/respaldo-correo (configuracion y contrasena) y /var/lib/respaldo-correo."
fi

[ -x /scripts/restartsrv_cpsrvd ] && /scripts/restartsrv_cpsrvd >/dev/null 2>&1 || true
echo "Desinstalado. Los respaldos que estan en el S3 no se tocaron."
