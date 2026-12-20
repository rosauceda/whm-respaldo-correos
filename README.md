<div align="center">

<img src="docs/img/logo.svg" width="88" alt="">

# Respaldo de Correo para cPanel / WHM

**Plugin de WHM para respaldar y restaurar los buzones de correo de cPanel en Amazon S3, MinIO o cualquier almacenamiento compatible con S3.**<br>
Incremental, cifrado y con alertas por correo. Funciona con [restic](https://restic.net).

*WHM plugin to back up and restore cPanel email accounts to Amazon S3 or MinIO with restic: incremental, encrypted, with email alerts.*

[![Pruebas](https://github.com/rosauceda/whm-respaldo-correos/actions/workflows/pruebas.yml/badge.svg)](https://github.com/rosauceda/whm-respaldo-correos/actions/workflows/pruebas.yml)
[![Versión](https://img.shields.io/github/v/release/rosauceda/whm-respaldo-correos?label=versi%C3%B3n&sort=semver)](https://github.com/rosauceda/whm-respaldo-correos/releases/latest)
[![Licencia MIT](https://img.shields.io/badge/licencia-MIT-blue)](LICENSE)
![cPanel & WHM](https://img.shields.io/badge/cPanel%20%26%20WHM-plugin-ff6c2c)
![AlmaLinux · Rocky · CloudLinux 8 y 9](https://img.shields.io/badge/AlmaLinux%20%C2%B7%20Rocky%20%C2%B7%20CloudLinux-8%20y%209-1f5fbf)
![Python 3.6+](https://img.shields.io/badge/python-3.6%2B-3776ab)

[Instalación](#instalación) · [Cómo funciona](#cómo-funciona) · [Restaurar un buzón](#restaurar-un-buzón) · [Seguridad](#seguridad) · [Preguntas frecuentes](#preguntas-frecuentes)

<br>

<img src="docs/img/estado.png" width="900" alt="Pestaña Estado del plugin en WHM: último respaldo, próximo respaldo, cuentas respaldadas y el resultado de cada buzón, con una alerta porque un buzón bajó de 3.4 GB a 512 MB">

<sub>Pestaña <b>Estado</b> con datos de ejemplo.</sub>

</div>

---

## ¿Qué hace?

<table>
<tr>
<td width="50%" valign="top">

### 🔁 Respaldo incremental diario
Cada noche respalda las cuentas que elijas. Solo sube lo nuevo, pero cada respaldo se puede restaurar como una foto completa del buzón en ese momento.

</td>
<td width="50%" valign="top">

### 🔐 Cifrado en el servidor
Los correos se cifran **antes** de salir del servidor. Quien tenga acceso al bucket no puede leer nada sin la contraseña del repositorio.

</td>
</tr>
<tr>
<td valign="top">

### ♻️ Restauración sin riesgo
Lo restaurado aparece en una carpeta nueva `Restaurado-AAAA-MM-DD_HHMM` del mismo buzón. **No borra ni sobrescribe ningún correo.**

</td>
<td valign="top">

### 🗓️ Retención escalonada
Por ejemplo 14 respaldos diarios, 8 semanales y 12 mensuales: puedes regresar hasta un año atrás sin guardar todo.

</td>
</tr>
<tr>
<td valign="top">

### 🚨 Alertas por correo
Te avisa si un buzón se reduce de golpe (por ejemplo, alguien borró todo), si falla un respaldo o si algo no se pudo confirmar.

</td>
<td valign="top">

### 🩺 Verificación semanal
Los domingos libera espacio y revisa el repositorio, descargando al azar un 5 % de los datos para comprobar que no estén dañados.

</td>
</tr>
<tr>
<td valign="top">

### 🖥️ Todo desde WHM
Configuración, estado, restauración y registro en **WHM → Plugins → Respaldo de Correo**. Solo lo puede usar root.

</td>
<td valign="top">

### ⌨️ También por terminal
El comando `respaldo-correo` hace lo mismo desde SSH: respaldar, ver respaldos, restaurar y probar la conexión.

</td>
</tr>
</table>

## Cómo funciona

```mermaid
flowchart TD
    A["Buzones de cPanel<br/>/home/usuario/mail/dominio/cuenta"] -->|"cada noche, con cron"| B["restic<br/>respaldo incremental y cifrado"]
    B -->|"solo lo nuevo, por HTTPS"| C[("Amazon S3<br/>MinIO u otro S3")]
    B -.->|"si algo falla o un buzón se vacía"| E["Correo de alerta<br/>al administrador"]
    C -->|"Restaurar desde WHM"| D["Carpeta Restaurado-…<br/>en el mismo buzón"]
```

1. A la hora que elijas (02:00 por defecto), cron llama al plugin, que respalda una por una las cuentas seleccionadas.
2. restic lee el buzón, separa lo que cambió desde el respaldo anterior, lo cifra con la contraseña del repositorio y lo sube al bucket.
3. Antes de dar un respaldo por bueno, el plugin revisa que todo lo guardado sea del dueño del buzón. Después aplica la retención y borra los respaldos vencidos.
4. Si un buzón bajó mucho de tamaño, si algo falló o si un respaldo no se pudo confirmar, te llega un correo.
5. Para restaurar, eliges la cuenta y la fecha en WHM. El respaldo se descarga y se importa con Dovecot en una carpeta nueva del mismo buzón.

## Requisitos

- **cPanel & WHM** en AlmaLinux, Rocky Linux o CloudLinux **8 o 9**.
- Acceso **root** por SSH para instalar.
- **Python 3.6** o más nuevo. Ya viene con el sistema.
- **restic**. Si no está, el instalador lo instala desde EPEL.
- Un **bucket de S3** y una llave de acceso con permiso de leer, escribir, listar y borrar **solo en ese bucket**.

<details>
<summary><b>Ejemplo de política de IAM para Amazon S3</b></summary>

Cambia `respaldos-correo` por el nombre de tu bucket y asígnala a un usuario de IAM exclusivo para los respaldos:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
      "Resource": "arn:aws:s3:::respaldos-correo"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::respaldos-correo/*"
    }
  ]
}
```

</details>

## Instalación

En el servidor, como root:

```bash
curl -fLO https://github.com/rosauceda/whm-respaldo-correos/releases/latest/download/whm-respaldo-correos.tar.gz &&
  tar xzf whm-respaldo-correos.tar.gz && cd whm-respaldo-correos && bash install.sh
```

> [!TIP]
> Esto baja la última versión publicada en [Releases](https://github.com/rosauceda/whm-respaldo-correos/releases). Cada una sale de un **tag firmado** (en GitHub aparece como *Verified*), GitHub Actions la arma y la prueba antes de publicarla, y es **inmutable**: una vez publicada, nadie puede cambiar sus archivos ni mover su tag. No instales desde lo último de `main`.

El instalador:

- Instala restic desde EPEL si no está.
- Copia el programa a `/usr/local/respaldo-correo` y deja el comando `respaldo-correo`.
- Genera la contraseña del repositorio en `/etc/respaldo-correo/restic-password`. Nunca la reemplaza si ya existe.
- Registra el plugin en WHM y programa el respaldo diario.
- Se puede volver a correr para actualizar: conserva la configuración, la contraseña y el historial.

### Comprobar el paquete antes de instalarlo (recomendado)

El instalador corre como root, así que conviene comprobar el paquete antes de correrlo. Es lo mismo de arriba, con dos revisiones entre la descarga y la instalación:

```bash
# sha256sum: que no se dañó al bajarlo
# gh attestation verify: que lo armó este repositorio en GitHub Actions
cd "$(mktemp -d)" &&
  curl -fLO https://github.com/rosauceda/whm-respaldo-correos/releases/latest/download/whm-respaldo-correos.tar.gz &&
  curl -fLO https://github.com/rosauceda/whm-respaldo-correos/releases/latest/download/whm-respaldo-correos.tar.gz.sha256 &&
  sha256sum -c whm-respaldo-correos.tar.gz.sha256 &&
  gh attestation verify whm-respaldo-correos.tar.gz -R rosauceda/whm-respaldo-correos &&
  tar xzf whm-respaldo-correos.tar.gz &&
  cd whm-respaldo-correos &&
  bash install.sh
```

- **Todo va encadenado con `&&`.** Si una descarga o una revisión falla, se detiene ahí y no instala nada, aunque pegues el bloque completo. `curl -f` cuenta como falla una respuesta de error del servidor.
- **Corre en una carpeta nueva de `mktemp -d`.** Así no puede revisar ni instalar un paquete viejo que hubiera quedado en la carpeta donde estás.

`gh attestation verify` necesita [GitHub CLI](https://cli.github.com). Si no la tienes en el servidor, baja el mismo archivo en tu computadora, córrelo ahí y compara el SHA-256 con el del servidor.

### Configuración inicial

Entra a **WHM → Plugins → Respaldo de Correo → Configuración**:

1. Elige **Amazon S3** o **MinIO u otro compatible**, llena los datos del bucket y da clic en **Guardar y probar conexión**.
2. Da clic en **Inicializar repositorio** (solo la primera vez).
3. Da clic en **Mostrar** en «Contraseña del repositorio» y guárdala en tu gestor de contraseñas.
4. Elige las cuentas a respaldar. «Todas» en un dominio incluye también las cuentas que se creen después.
5. Revisa la hora, la retención y el correo de alertas, y da clic en **Guardar configuración**.

> [!IMPORTANT]
> **Sin la contraseña del repositorio los respaldos no se pueden recuperar.** Si pierdes el servidor y no la guardaste, no hay forma de abrirlos.

<div align="center">
<img src="docs/img/configuracion.png" width="820" alt="Pestaña Configuración: datos del bucket S3, contraseña del repositorio, horario y retención">
</div>

### Actualizar

En el servidor, como root:

```bash
cat /usr/local/respaldo-correo/VERSION      # la versión que tienes

cd "$(mktemp -d)" &&
  curl -fLO https://github.com/rosauceda/whm-respaldo-correos/releases/latest/download/whm-respaldo-correos.tar.gz &&
  tar xzf whm-respaldo-correos.tar.gz && cd whm-respaldo-correos && bash install.sh
```

- **`mktemp -d`** crea una carpeta nueva y vacía para bajar el paquete. Así no se pisa ni se borra nada de lo que tengas, como un paquete viejo o un clon con cambios.
- **El instalador** copia el programa a `/usr/local/respaldo-correo` y conserva la configuración, la contraseña del repositorio y el historial. Después de instalar, la carpeta temporal ya no se usa.
- **Para comprobar el paquete**, usa en su lugar el bloque de [Comprobar el paquete](#comprobar-el-paquete-antes-de-instalarlo-recomendado): hace lo mismo, con las dos revisiones.
- **Para ver qué cambió** en cada versión, revisa [Releases](https://github.com/rosauceda/whm-respaldo-correos/releases).

<details>
<summary><b>Si lo instalaste con <code>git clone</code></b></summary>

En la carpeta del repositorio:

```bash
git fetch --tags --force origin &&
  TAG="$(git describe --tags --abbrev=0 origin/main)" &&
  git show origin/main:.github/firmantes > .git/firmantes &&
  git -c gpg.ssh.allowedSignersFile=.git/firmantes -c gpg.minTrustLevel=fully verify-tag "$TAG" &&
  git checkout --detach "refs/tags/$TAG" &&
  git diff --exit-code --stat "refs/tags/$TAG^{commit}" -- &&
  bash install.sh
```

- **Todo va encadenado con `&&`.** Si falla la descarga, la firma o el cambio de versión, se detiene ahí y no instala nada.
- **`verify-tag`** comprueba que el tag esté firmado con una llave de [`.github/firmantes`](.github/firmantes), igual que el workflow que publica las versiones. Necesita git 2.34 o más nuevo; con uno más viejo falla y no instala.
- **`git diff`** revisa que los archivos sean exactamente los del tag. Si cambiaste algo en la carpeta, `git checkout` puede conservar esos cambios; en ese caso muestra qué archivos tienen cambios y no instala. Guárdalos con `git stash` (o descártalos) y vuelve a correr el bloque.

</details>

Si antes usabas los scripts manuales (`/root/.config/respaldo-correo`), el instalador importa su configuración y su contraseña. Quita la línea de `respaldo_buzon.sh` de `crontab -e` para no respaldar dos veces.

## Uso

| Pestaña | Para qué sirve |
|---|---|
| **Estado** | Último respaldo de cada cuenta, tamaño, alertas y errores. Botones para respaldar una cuenta o todas en ese momento. |
| **Restaurar** | Elige la cuenta, ve sus respaldos y restaura el que quieras. |
| **Configuración** | S3, contraseña, horario, retención, alertas y cuentas a respaldar. |
| **Registro** | Historial de trabajos y log general. |

### Línea de comandos

```bash
respaldo-correo respaldar                        # todas las cuentas configuradas
respaldo-correo respaldar ventas@midominio.com   # una sola cuenta
respaldo-correo snapshots ventas@midominio.com   # lista sus respaldos
respaldo-correo restaurar ventas@midominio.com latest
respaldo-correo restaurar ventas@midominio.com 3fa91c27
respaldo-correo cuentas                          # buzones y cuáles se respaldan
respaldo-correo probar                           # prueba la conexión con el S3
respaldo-correo --help
```

`restaurar` acepta `latest` (el respaldo completo más reciente) o el ID que muestra `snapshots`.

## Restaurar un buzón

1. Entra a **WHM → Plugins → Respaldo de Correo → Restaurar**.
2. Elige la cuenta y da clic en **Ver respaldos**.
3. Da clic en **Restaurar** junto a la fecha que necesitas.
4. Al terminar, en el buzón aparece la carpeta `Restaurado-AAAA-MM-DD_HHMM` con todas sus subcarpetas. El usuario la ve en Outlook, Thunderbird o el webmail, mueve lo que necesite y después la puede borrar.

<div align="center">
<img src="docs/img/restaurar.png" width="820" alt="Pestaña Restaurar: lista de respaldos de una cuenta con fecha, ID, tamaño y botón Restaurar">
</div>

Si restauras el mismo respaldo dos veces, la segunda carpeta se llama `Restaurado-…-2` para no duplicar correos.

En la lista, un respaldo puede aparecer como:

- **Incompleto:** restic no pudo leer todos los archivos. Se conserva y se puede restaurar a propósito, pero nunca cuenta como respaldo completo.
- **Sin confirmar:** se guardó, pero todavía no se revisa. Se revisa al empezar el siguiente respaldo.

## Alertas por correo

Llega un correo al «Correo de alertas» cuando:

| Situación | Qué hace el plugin |
|---|---|
| Un buzón baja de golpe (más del 50 % por defecto, en buzones de más de 10 MB) | Avisa y **no** borra respaldos anteriores en esa corrida. |
| Falla el respaldo de una cuenta | Avisa con el error. La cuenta sigue intentándose cada noche. |
| Un dominio seleccionado ya no tiene buzones | Avisa. Puede ser una cuenta borrada, movida o suspendida. |
| Un respaldo trae archivos que no son del dueño del buzón | Lo descarta y avisa (ver [Seguridad](#seguridad)). |
| Falla la limpieza o la verificación semanal | Avisa. Si falló la verificación, el repositorio puede estar dañado. |
| El respaldo programado no pudo ni empezar | Avisa. Por ejemplo: sin configurar o sin cuentas. |

En la pestaña **Estado** también aparece un aviso si el respaldo automático no ha corrido en más de 36 horas.

## Seguridad

Lo que hace el plugin:

- **Solo root.** La pantalla exige una sesión de root en WHM.
- **Cifrado antes de subir.** restic cifra con AES-256 y autentica cada dato, así que el proveedor de S3 no puede leer ni alterar los respaldos sin que se note.
- **Contraseña protegida.** Se genera al instalar, queda con permisos 600 y en pantalla se oculta sola después de un minuto.
- **Protección contra enlaces simbólicos.** El usuario de cPanel controla su carpeta home. El plugin no sigue enlaces simbólicos y revisa que todo lo respaldado, y luego lo restaurado, sea del dueño del buzón. Así nadie puede colarse archivos de root o de otra cuenta.
- **HTTPS obligatorio.** Un endpoint `http://` se rechaza, salvo que marques «Permitir HTTP sin cifrar» para un S3 en una red privada de confianza.
- **Versiones firmadas e inmutables.** Cada Release sale de un tag firmado, se publica con una atestación de origen que se comprueba con `gh attestation verify` y, una vez publicada, sus archivos y su tag no se pueden cambiar. Las pruebas corren en cada cambio.

Recomendaciones:

- **Activa el versionado del bucket** y una regla que conserve unos 30 días las versiones borradas. restic necesita permiso de borrar para limpiar respaldos vencidos; con el versionado, aunque alguien entre al servidor y borre el repositorio, se puede recuperar desde el S3.
- Usa un **bucket exclusivo** y una llave que solo tenga acceso a ese bucket.
- Guarda los respaldos **fuera de la infraestructura del servidor**. Si el S3 está en el mismo lugar, no es un respaldo externo.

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

## Preguntas frecuentes

<details>
<summary><b>¿Restaurar borra o sobrescribe correos?</b></summary>

No. Lo restaurado siempre va a una carpeta nueva `Restaurado-…` dentro del mismo buzón. Los correos actuales no se tocan.

</details>

<details>
<summary><b>¿Qué cuentas respalda?</b></summary>

Las cuentas de correo creadas en cPanel (`usuario@dominio`), que viven en `/home/USUARIO/mail/DOMINIO/CUENTA`. Puedes elegir cuentas sueltas o «Todas» las de un dominio, incluidas las que se creen después. El buzón predeterminado del usuario de cPanel (el que no lleva dominio) no se respalda.

</details>

<details>
<summary><b>¿Funciona con Wasabi, Backblaze B2, DigitalOcean Spaces u otros?</b></summary>

Con cualquier almacenamiento compatible con S3 que funcione con restic. Elige «MinIO u otro compatible con S3», escribe el endpoint `https://` de tu proveedor y usa **Guardar y probar conexión** para comprobarlo.

</details>

<details>
<summary><b>¿Cuánto espacio ocupa en el S3?</b></summary>

El primer respaldo ocupa más o menos lo que pesan los buzones, o menos si el repositorio se creó con restic 0.14 o más nuevo, que comprime. Los siguientes solo suben lo que cambió, y lo repetido entre cuentas o entre fechas se guarda una sola vez.

</details>

<details>
<summary><b>Perdí el servidor. ¿Cómo recupero los correos?</b></summary>

Necesitas la contraseña del repositorio que guardaste:

1. Instala cPanel y el plugin en el servidor nuevo y crea las cuentas de correo.
2. Pon la contraseña guardada en `/etc/respaldo-correo/restic-password` (permisos 600), en lugar de la que generó el instalador.
3. En **Configuración**, escribe los mismos datos del bucket y da clic en **Guardar y probar conexión**. **No** inicialices el repositorio: ya existe.
4. Restaura cada cuenta desde la pestaña **Restaurar**.

</details>

<details>
<summary><b>¿Cuánto cuesta?</b></summary>

El plugin es gratuito (licencia MIT). Solo pagas el almacenamiento de tu proveedor de S3. Toma en cuenta que la verificación semanal descarga un 5 % de los datos, y eso puede tener costo.

</details>

<details>
<summary><b>¿Por qué una cuenta aparece con «Alerta»?</b></summary>

Lo más común es que el buzón bajó mucho de tamaño desde el respaldo anterior. Si fue intencional (alguien limpió su correo), no hay que hacer nada. Si no, los respaldos anteriores siguen disponibles en la pestaña **Restaurar**. El mensaje junto a la alerta dice exactamente qué pasó.

</details>

## Desinstalar

```bash
bash /usr/local/respaldo-correo/uninstall.sh           # conserva configuración y contraseña
bash /usr/local/respaldo-correo/uninstall.sh --purgar  # borra todo
```

Con `--purgar` queda una copia de la contraseña en `/root`. Desinstalar **nunca** borra los respaldos que están en el S3.

## Desarrollo y pruebas

```bash
python3 -m unittest discover -s tests -v
```

No necesitan root, restic, cPanel ni S3: restic se simula con un repositorio en memoria y las rutas del sistema se cambian por una carpeta temporal. Cubren el manejo de enlaces simbólicos, la revisión de que todo lo respaldado y lo restaurado sea del dueño del buzón, la clasificación de respaldos incompletos, la confirmación de los pendientes (incluida la migración desde la 1.0.4), las alertas por correo, la restauración y la configuración (incluido el uso de HTTP). Corren en GitHub Actions con Python 3.6, 3.9 y 3.12 en cada cambio.

### Publicar una versión

1. Cambia el número en `VERSION` y en `VERSION = "…"` de `lib/rc_core.py`, y haz el commit «Versión X.Y.Z».
2. Crea el tag firmado y súbelo:

   ```bash
   git tag -s vX.Y.Z -m "Versión X.Y.Z"
   git push origin main vX.Y.Z
   ```

El workflow [Publicar versión](.github/workflows/publicar.yml) revisa que el tag esté firmado con una llave de [`.github/firmantes`](.github/firmantes), que apunte a un commit de `main` y que coincida con `VERSION`. Luego arma `whm-respaldo-correos.tar.gz`, lo prueba y lo publica como Release inmutable con su SHA-256 y su atestación. Una Release publicada no se reemplaza: si algo salió mal, se corrige con una versión nueva.

## Licencia

MIT. Consulta el archivo [LICENSE](LICENSE).

<sub>**Palabras clave:** cPanel, WHM, plugin de WHM, plugin de cPanel, respaldo de correo, respaldo de buzones, backup de correo, copia de seguridad de correo electrónico, restaurar correos, email backup, mailbox backup, cPanel email backup, WHM backup plugin, Dovecot, Maildir, mdbox, restic, Amazon S3, AWS S3, MinIO, S3 compatible, AlmaLinux, Rocky Linux, CloudLinux.</sub>
