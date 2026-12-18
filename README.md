# Respaldo de Correo para WHM

Plugin de WHM que respalda buzones de correo de cPanel en un almacenamiento S3 (Amazon S3, MinIO u otro compatible), y los restaura desde la misma pantalla. Funciona con **restic**.

- **Incremental:** cada respaldo sube solo lo nuevo, pero cada uno se puede restaurar como una foto completa del buzón en ese momento.
- **Cifrado:** los respaldos se cifran en el servidor antes de subir al S3.
- **Restauración sin riesgo:** lo restaurado aparece en una carpeta `Restaurado-AAAA-MM-DD_HHMM` del mismo buzón. No borra ni sobrescribe correos.
- **Retención escalonada:** por ejemplo 14 diarios, 8 semanales y 12 mensuales.
- **Alertas por correo:** cuando un buzón se reduce de golpe (por ejemplo, alguien borró todo) o cuando falla un respaldo.
- **Verificación semanal:** los domingos revisa el repositorio y descarga al azar un 5 % de los datos para comprobar que no estén dañados. Esa descarga puede tener costo en tu proveedor de S3.
- **Solo root:** aparece en WHM → Plugins y exige sesión de root.

## Requisitos

- cPanel & WHM en AlmaLinux, Rocky o CloudLinux 8/9.
- Python 3.6 o más nuevo (viene con el sistema).
- Un bucket de S3 y una llave de acceso con permiso de leer, escribir, listar y borrar **solo en ese bucket**.
- restic: el instalador lo instala desde EPEL si no está.

## Instalación

En el servidor, como root:

```bash
git clone https://github.com/rosauceda/whm-respaldo-correos.git
cd whm-respaldo-correos
git checkout "$(git describe --tags --abbrev=0)"   # la última versión publicada
bash install.sh
```

Cada versión se publica como un tag firmado (en GitHub aparece como *Verified*). Instala siempre desde un tag y no desde lo último de `main`.

Después, en **WHM → Plugins → Respaldo de Correo → Configuración**:

1. Llena los datos del S3 y da clic en **Guardar y probar conexión**.
2. Da clic en **Inicializar repositorio** (solo la primera vez).
3. Da clic en **Mostrar** en "Contraseña del repositorio" y guárdala en tu gestor de contraseñas. **Sin ella los respaldos no se pueden recuperar.**
4. Elige las cuentas a respaldar. "Todas" en un dominio incluye también las cuentas que se creen después.
5. Revisa la hora, la retención y el correo de alertas, y guarda.

Para actualizar a una versión nueva, en esa carpeta:

```bash
git fetch --tags origin
git checkout "$(git describe --tags --abbrev=0 origin/main)"
bash install.sh
```

Se conservan la configuración, la contraseña y el historial.

Si antes usabas los scripts manuales (`/root/.config/respaldo-correo`), el instalador importa su configuración y su contraseña. Quita la línea de `respaldo_buzon.sh` de `crontab -e` para no respaldar dos veces.

## Uso

| Pestaña | Para qué |
|---|---|
| Estado | Último respaldo por cuenta, tamaño, alertas y errores. Botón para respaldar una cuenta o todas ahora. |
| Restaurar | Elige la cuenta, ve sus respaldos y restaura el que quieras. |
| Configuración | S3, contraseña, horario, retención, alertas y cuentas. |
| Registro | Historial de trabajos y log general. |

También funciona desde la terminal:

```bash
respaldo-correo respaldar                          # respaldar las cuentas configuradas
respaldo-correo respaldar usuario@midominio.com       # respaldar una cuenta
respaldo-correo snapshots usuario@midominio.com       # ver sus respaldos
respaldo-correo restaurar usuario@midominio.com latest
respaldo-correo probar                             # probar la conexión con el S3
respaldo-correo --help
```

## Dónde queda cada cosa

| Ruta | Contenido |
|---|---|
| `/etc/respaldo-correo/config.env` | Configuración (incluye las llaves del S3). Permisos 600. |
| `/etc/respaldo-correo/restic-password` | Contraseña del repositorio. Permisos 600. |
| `/etc/respaldo-correo/cuentas.txt` | Cuentas a respaldar (`cuenta@dominio` o `@dominio`). |
| `/etc/cron.d/respaldo-correo` | Horario del respaldo automático (lo genera el plugin). |
| `/var/lib/respaldo-correo/` | Estado por cuenta y trabajos. |
| `/var/log/respaldo-correo.log` | Registro general (rota cada mes). |
| `/usr/local/respaldo-correo/` | Programa. |
| `/usr/local/cpanel/whostmgr/docroot/cgi/respaldo_correo/` | Pantalla de WHM. |

## Recomendaciones de seguridad

- **Activa el versionado del bucket** y una regla que conserve unos 30 días las versiones borradas. restic necesita permiso de borrar para limpiar respaldos vencidos; con el versionado, aunque alguien entre al servidor y borre el repositorio, se puede recuperar desde el S3.
- Usa un **bucket exclusivo** para esto y una llave que solo tenga acceso a ese bucket.
- Con MinIO u otro S3, usa un endpoint **https://**. El plugin rechaza `http://` salvo que marques «Permitir HTTP sin cifrar», pensado solo para un S3 en una red privada de confianza.
- Si el S3 está en la misma infraestructura que el servidor, no es un respaldo externo. Para el correo conviene otra ubicación.

## Desinstalar

```bash
bash /usr/local/respaldo-correo/uninstall.sh            # conserva configuración y contraseña
bash /usr/local/respaldo-correo/uninstall.sh --purgar   # borra todo (deja una copia de la contraseña en /root)
```

Desinstalar nunca borra los respaldos que están en el S3.

## Pruebas

```bash
python3 -m unittest discover -s tests -v
```

No necesitan root, restic, cPanel ni S3: restic se simula con un repositorio en memoria y las rutas del sistema se cambian por una carpeta temporal. Cubren el manejo de enlaces simbólicos, la revisión de que todo lo respaldado y lo restaurado sea del dueño del buzón, la clasificación de respaldos incompletos, la confirmación de los pendientes (incluida la migración desde la 1.0.4), las alertas por correo, la restauración y la configuración (incluido el uso de HTTP). Corren en GitHub Actions con Python 3.6, 3.9 y 3.12 en cada cambio.

## Licencia

MIT. Consulta el archivo [LICENSE](LICENSE).
