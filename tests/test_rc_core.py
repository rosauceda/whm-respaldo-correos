"""Pruebas del nucleo (lib/rc_core.py).

No necesitan root, restic, cPanel ni S3: restic se simula con un repositorio en
memoria y todas las rutas del sistema (/etc, /var) se cambian por una carpeta temporal.

    python3 -m unittest discover -s tests -v
"""

import contextlib
import datetime as dt
import fcntl
import io
import json
import os
import pwd
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import rc_core as rc  # noqa: E402

# Las funciones reales, para las pruebas que las necesitan (Base las reemplaza).
REAL = {n: getattr(rc, n) for n in ("restic", "enviar_alerta", "verificar_carpeta_buzon")}

RUTAS = {
    "CONF_DIR": "etc", "CONFIG_FILE": "etc/config.env", "PASSWORD_FILE": "etc/restic-password",
    "CUENTAS_FILE": "etc/cuentas.txt", "STATE_DIR": "var", "ESTADO_DIR": "var/estado",
    "JOBS_DIR": "var/trabajos", "ULTIMA_FILE": "var/ultima_ejecucion.json",
    "PROGRAMADO_FILE": "var/ultimo_programado.json", "PROGRAMADO_DESDE_FILE": "var/programado_desde.json",
    "PENDIENTES_FILE": "var/etiquetas_pendientes.json", "REPO_FILE": "var/repositorio.json",
    "PASS_GUARDADA_FLAG": "var/password_guardada", "LOCK_FILE": "var/respaldo.lock",
    "CACHE_DIR": "cache", "LOG_FILE": "respaldo-correo.log", "CRON_FILE": "cron.d/respaldo-correo",
    "USERDOMAINS": "userdomains",
}

ANA = "ana@ejemplo.com"
BUCKET = "respaldos"


def R(codigo=0, err="", out=""):
    """Resultado de un comando, como el de subprocess.run."""
    return types.SimpleNamespace(returncode=codigo, stderr=err, stdout=out)


class ResticFalso:
    """Simula restic con un repositorio en memoria por bucket.

    `respuestas[comando]` reemplaza la respuesta de un comando: un resultado, o una
    funcion que recibe los argumentos y regresa un resultado (o None para seguir normal).
    `codigo_backup` y `err_backup` definen como termina `backup`; con 0 y 3 el respaldo
    se guarda, como en restic. `ids` fija los IDs de los siguientes respaldos.
    `ls` lista la carpeta respaldada y las de arriba como del usuario que corre las
    pruebas, mas lo que haya en `ajenos[id]`; con `backup_ajeno` cada respaldo nuevo
    trae un archivo de otro usuario."""

    def __init__(self):
        self.repos, self.llamadas, self.respuestas = {}, [], {}
        self.codigo_backup, self.err_backup, self.contador, self.ids = 0, "", 0, []
        self.ajenos, self.backup_ajeno = {}, False

    def snaps(self, bucket=BUCKET):
        return self.repos.setdefault(bucket, [])

    def comandos(self, cmd=None):
        return [a for a, _ in self.llamadas if cmd is None or a[0] == cmd]

    def __call__(self, args, cfg=None, timeout=None, esperar=False):
        args = list(args)
        self.llamadas.append((args, esperar))
        snaps = self.snaps((cfg or rc.leer_config()).get("S3_BUCKET", ""))
        if args[0] in self.respuestas:
            r = self.respuestas[args[0]]
            r = r(args) if callable(r) else r
            if r is not None:
                return r
        return getattr(self, "_" + args[0], lambda a, s: R(0))(args, snaps)

    def _backup(self, args, snaps):
        if self.codigo_backup not in (0, 3):
            return R(self.codigo_backup, self.err_backup)
        self.contador += 1
        sid = self.ids.pop(0) if self.ids else "{:08x}{:056x}".format(0xC0FFEE00 + self.contador, self.contador)
        snaps.append({"id": sid, "short_id": sid[:8], "time": rc.ahora().isoformat(),
                      "tags": [args[args.index("--tag") + 1]], "paths": [args[1]]})
        if self.backup_ajeno:
            self.ajenos[sid] = [(args[1] + "/cur/robado", "file", os.getuid() + 1)]
        return R(self.codigo_backup, self.err_backup, "Files: 1 new\nsnapshot {} saved\n".format(sid[:8]))

    def _snapshots(self, args, snaps):
        etiquetas, ids, i = [], [], 2
        while i < len(args):
            if args[i] in ("--tag", "--latest"):
                if args[i] == "--tag":
                    etiquetas.append(args[i + 1])
                i += 2
            else:
                ids.append(args[i])
                i += 1
        lista = [s for s in snaps if (not etiquetas or set(etiquetas) & set(s["tags"]))
                 and (not ids or any(s["id"].startswith(x) for x in ids))]
        return R(0, out=json.dumps(lista))

    def _ls(self, args, snaps):
        coinciden = [s for s in snaps if s["id"].startswith(args[-1])]
        if len(coinciden) != 1:
            return R(1, "Fatal: no matching ID found")
        s = coinciden[0]
        lineas = [{"struct_type": "snapshot", "id": s["id"], "paths": s.get("paths", [])}]
        uid = os.getuid()
        for ruta in s.get("paths", []):
            arriba = [str(a) for a in reversed(Path(ruta).parents) if str(a) != "/"]
            nodos = [(a, "dir", uid) for a in arriba] + [
                (ruta, "dir", uid), (ruta + "/cur", "dir", uid), (ruta + "/cur/1", "file", uid)]
            lineas += [{"path": r, "type": t, "uid": u, "struct_type": "node"}
                       for r, t, u in nodos + self.ajenos.get(s["id"], [])]
        return R(0, out="".join(json.dumps(x) + "\n" for x in lineas))

    def _forget(self, args, snaps):
        if len(args) == 2 and not args[1].startswith("-"):  # forget ID
            coinciden = [s for s in snaps if s["id"].startswith(args[1])]
            if len(coinciden) != 1:
                return R(1, "Fatal: no matching ID found")
            snaps.remove(coinciden[0])
        return R(0)

    def _tag(self, args, snaps):
        coinciden = [s for s in snaps if s["id"].startswith(args[3])]
        if len(coinciden) != 1:
            return R(1, "Fatal: no matching ID found or prefix is ambiguous")
        coinciden[0]["tags"] = [args[2]]
        return R(0)


class Base(unittest.TestCase):
    """Rutas en una carpeta temporal, restic simulado y correos capturados."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        for nombre, rel in RUTAS.items():
            self.parchar(nombre, self.tmp / rel)
        rc.PASSWORD_FILE.parent.mkdir(parents=True)
        rc.PASSWORD_FILE.write_text("clave\n")
        self.cfg = dict(rc.DEFAULTS, S3_BUCKET=BUCKET, ALERTA_EMAIL="admin@ejemplo.com")
        rc.escribir_config(self.cfg)
        self.restic = ResticFalso()
        self.parchar("restic", self.restic)
        self.correos = []
        self.parchar("enviar_alerta", lambda cfg, asunto, cuerpo: self.correos.append((asunto, cuerpo)))
        self.buzon = self.tmp / "home/usuario/mail/ejemplo.com/ana"
        (self.buzon / "cur").mkdir(parents=True)
        self.parchar("ruta_buzon", lambda email: ("usuario", self.buzon))
        self.parchar("verificar_carpeta_buzon", lambda usuario, ruta: None)
        self.parchar("ECO", False)

    def parchar(self, nombre, valor, objeto=rc):
        p = mock.patch.object(objeto, nombre, valor)
        p.start()
        self.addCleanup(p.stop)

    def log(self):
        return rc.LOG_FILE.read_text(encoding="utf-8") if rc.LOG_FILE.exists() else ""

    def pendiente(self, sid, email, bucket=BUCKET):
        self.restic.snaps(bucket).append({"id": sid, "short_id": sid[:8], "tags": ["pendiente:" + email],
                                          "paths": [str(self.buzon)]})

    def repo(self):
        return rc.repositorio(rc.leer_config())


# =============================================================================
class TestSeguridad(Base):
    """El usuario de cPanel controla su home: no debe poder hacer que root respalde o
    restaure otra cosa con enlaces simbolicos."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "h"
        (self.home / "mail/propio.com/ana").mkdir(parents=True)
        (self.tmp / "ajeno/victima").mkdir(parents=True)
        (self.home / "mail/otro.com").symlink_to(self.tmp / "ajeno")
        self.parchar("home_de", lambda u: self.home)

    def test_rechaza_enlaces_simbolicos_en_el_camino_del_buzon(self):
        verificar = REAL["verificar_carpeta_buzon"]
        verificar("u", self.home / "mail/propio.com/ana")
        with self.assertRaisesRegex(rc.ErrorRC, "enlace"):
            verificar("u", self.home / "mail/otro.com/victima")
        with self.assertRaisesRegex(rc.ErrorRC, "No existe"):
            verificar("u", self.home / "mail/propio.com/nadie")

    def test_listar_buzones_ignora_dominios_que_son_enlaces(self):
        self.parchar("dominios_usuarios", lambda: {"propio.com": "u", "otro.com": "u"})
        self.assertEqual(rc.listar_buzones(), {"propio.com": ["ana"]})

    def test_carpeta_temporal_rechaza_base_con_escritura_para_otros(self):
        base = self.tmp / "home"
        os.chmod(str(base), 0o777)
        with self.assertRaisesRegex(rc.ErrorRC, "sin permiso de escritura"):
            rc._carpeta_temporal_restauracion(base / "usuario")

    def test_chown_no_sigue_enlaces_y_cambia_la_raiz_al_final(self):
        arbol = self.tmp / "arbol"
        (arbol / "a").mkdir(parents=True)
        (arbol / "a/correo").write_text("x")
        (arbol / "a/enlace").symlink_to(self.tmp / "ajeno")
        llamadas, real = [], os.chown

        def espia(ruta, uid, gid, dir_fd=None, follow_symlinks=True):
            llamadas.append((ruta, follow_symlinks))
            return real(ruta, uid, gid, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        self.parchar("chown", espia, rc.os)
        rc._chown_recursivo(arbol, pwd.getpwuid(os.getuid()).pw_name)
        self.assertEqual(sorted(r for r, _ in llamadas[:-1]), ["a", "correo", "enlace"])
        self.assertTrue(all(not seguir for _, seguir in llamadas))
        self.assertEqual(llamadas[-1][0], str(arbol))


# =============================================================================
class TestLecturaIncompleta(unittest.TestCase):
    """Codigo 3 de restic: el respaldo se guardo, pero algo no se pudo leer."""

    B = "/home/u/mail/ejemplo.com/ana"
    RESUMEN = "Warning: at least one source file could not be read"

    def clasificar(self, err):
        return rc._lectura_incompleta(R(3, err))

    def test_pocos_correos_movidos_y_archivos_de_dovecot_son_normales(self):
        movidos = "\n".join("error: open {}/new/{}: no such file or directory".format(self.B, i) for i in range(3))
        self.assertEqual(self.clasificar(movidos + "\n" + self.RESUMEN), [])
        self.assertEqual(self.clasificar("error: open {}/dovecot.index.tmp: no such file or directory".format(self.B)), [])

    def test_carpeta_desaparecida_es_incompleto(self):
        linea = "error: open {}/.Archivo: no such file or directory".format(self.B)
        self.assertEqual(self.clasificar(linea), [linea])

    def test_demasiados_correos_desaparecidos_es_incompleto(self):
        muchos = "\n".join("error: open {}/.A/cur/{}: no such file or directory".format(self.B, i) for i in range(60))
        self.assertIn("Desaparecieron 60", self.clasificar(muchos)[0])

    def test_permiso_negado_o_sin_explicacion_es_incompleto(self):
        self.assertTrue(self.clasificar("error: open {}/cur/x: permission denied".format(self.B)))
        self.assertEqual(self.clasificar(self.RESUMEN), [self.RESUMEN])
        self.assertTrue(self.clasificar(""))


# =============================================================================
class TestRespaldo(Base):
    CARPETA = "error: open /h/mail/ejemplo.com/ana/.Archivo: no such file or directory"

    def respaldar(self):
        return rc.respaldar_cuenta(ANA, rc.leer_config())

    def sin_linea_de_id(self, args):
        r = self.restic._backup(args, self.restic.snaps())
        return R(r.returncode, r.stderr, "Files: 1 new\n")

    def test_normal_nace_pendiente_se_revisa_y_se_confirma(self):
        e = self.respaldar()
        self.assertEqual(e["resultado"], "OK")
        self.assertEqual(e["repositorio"], self.repo())
        self.assertEqual([a[0] for a in self.restic.comandos()], ["backup", "ls", "tag", "forget"])
        self.assertEqual(self.restic.comandos("ls")[0], ["ls", "--json", "c0ffee01"])
        backup = self.restic.comandos("backup")[0]
        self.assertEqual(backup[-2:], ["--tag", "pendiente:" + ANA])
        self.assertNotIn("--quiet", backup)
        self.assertEqual(self.restic.comandos("tag")[0], ["tag", "--set", ANA, "c0ffee01"])
        self.assertEqual(self.restic.snaps()[0]["tags"], [ANA])
        self.assertTrue(all(esperar for _, esperar in self.restic.llamadas))
        self.assertEqual(rc._leer_registro(), {})

    def test_si_falla_la_etiqueta_queda_pendiente_y_anotado(self):
        self.restic.respuestas["tag"] = R(1, "Fatal: unable to create lock")
        e = self.respaldar()
        self.assertEqual(e["resultado"], "ALERTA")
        self.assertTrue(e.get("sin_confirmar"))
        self.assertEqual(self.restic.snaps()[0]["tags"], ["pendiente:" + ANA])
        self.assertEqual(self.restic.comandos("forget"), [])
        self.assertEqual(rc._registro_pendientes(self.repo())[0], {"c0ffee01": ANA})

    def test_parcial_se_etiqueta_incompleto_sin_retencion_normal(self):
        self.restic.codigo_backup, self.restic.err_backup = 3, self.CARPETA
        e = self.respaldar()
        self.assertEqual(e["resultado"], "ERROR")
        self.assertIn("incompleto", e["mensaje"])
        self.assertEqual(e["ultimo_ok"], "")
        self.assertEqual(self.restic.snaps()[0]["tags"], ["incompleto:" + ANA])
        self.assertEqual(self.restic.comandos("forget"),
                         [["forget", "--tag", "incompleto:" + ANA, "--keep-last", "7", "--quiet"]])

    def test_parcial_avisa_si_no_puede_borrar_parciales_viejos(self):
        self.restic.codigo_backup, self.restic.err_backup = 3, self.CARPETA
        self.restic.respuestas["forget"] = R(1, "Fatal: lock")
        self.assertIn("parciales viejos", self.respaldar()["mensaje"])

    def test_parcial_con_falla_de_etiqueta_nunca_queda_completo(self):
        self.restic.codigo_backup, self.restic.err_backup = 3, self.CARPETA
        self.restic.respuestas["tag"] = R(1, "Fatal: lock")
        self.assertEqual(self.respaldar()["resultado"], "ERROR")
        self.assertEqual(self.restic.snaps()[0]["tags"], ["pendiente:" + ANA])
        self.assertEqual(rc._registro_pendientes(self.repo())[0], {"c0ffee01": "incompleto:" + ANA})

    def test_pocos_correos_movidos_sigue_ok(self):
        self.restic.codigo_backup = 3
        self.restic.err_backup = "error: open /h/mail/ejemplo.com/ana/new/1: no such file or directory"
        self.assertEqual(self.respaldar()["resultado"], "OK")

    def test_falla_de_retencion_es_alerta(self):
        self.restic.respuestas["forget"] = R(1, "Fatal: lock")
        e = self.respaldar()
        self.assertEqual(e["resultado"], "ALERTA")
        self.assertTrue(e.get("retencion_error"))

    def test_buzon_que_se_vacia_alerta_y_no_aplica_retencion(self):
        rc.escribir_json(rc.archivo_estado(ANA), {"tam": 500 * 1024 * 1024})
        self.parchar("tamano", lambda ruta: 1024)
        self.assertEqual(self.respaldar()["resultado"], "ALERTA")
        self.assertEqual(self.restic.comandos("forget"), [])
        self.assertTrue(any("se redujo" in asunto for asunto, _ in self.correos))

    def test_sin_id_en_la_salida_usa_el_unico_pendiente(self):
        self.restic.respuestas["backup"] = self.sin_linea_de_id
        self.assertEqual(self.respaldar()["resultado"], "OK")
        self.assertEqual(self.restic.snaps()[0]["tags"], [ANA])

    def test_sin_id_y_varios_pendientes_no_etiqueta_nada(self):
        self.pendiente("ab" * 32, ANA)
        self.restic.respuestas["backup"] = self.sin_linea_de_id
        self.assertEqual(self.respaldar()["resultado"], "ERROR")
        self.assertEqual(self.restic.comandos("tag"), [])


# =============================================================================
class TestConfirmarPendientes(Base):
    """Al empezar cada respaldo se terminan de etiquetar los que quedaron pendientes."""

    def confirmar(self, cfg=None):
        return rc._confirmar_pendientes(cfg or rc.leer_config())

    def test_cambiar_de_repositorio_no_pierde_lo_anotado(self):
        cfg_a, cfg_b = dict(self.cfg, S3_BUCKET="bucket-a"), dict(self.cfg, S3_BUCKET="bucket-b")
        self.restic.respuestas["tag"] = R(1, "Fatal: lock")
        rc.respaldar_cuenta(ANA, cfg_a)
        del self.restic.respuestas["tag"]
        self.confirmar(cfg_b)
        rc.respaldar_cuenta(ANA, cfg_b)
        self.confirmar(cfg_a)
        self.assertEqual(self.restic.snaps("bucket-a")[0]["tags"], [ANA])
        self.assertEqual(rc._leer_registro(), {})

    def test_sin_anotacion_queda_incompleto(self):
        self.pendiente("7" * 64, "beto@ejemplo.com")
        self.confirmar()
        self.assertEqual(self.restic.snaps()[0]["tags"], ["incompleto:beto@ejemplo.com"])

    def test_mismo_prefijo_en_dos_cuentas_cada_una_su_etiqueta(self):
        x, y = "abcdef12" + "1" * 56, "abcdef12" + "2" * 56
        self.pendiente(x, ANA)
        self.pendiente(y, "beto@ejemplo.com")
        # Una anotacion de esta version (ID completo) y una de la 1.0.4 (ID corto).
        rc.escribir_json(rc.PENDIENTES_FILE, {self.repo(): {x: ANA}, "abcdef12": "beto@ejemplo.com"})
        self.confirmar()
        self.assertEqual([s["tags"] for s in self.restic.snaps()], [[ANA], ["beto@ejemplo.com"]])
        self.assertEqual(rc._leer_registro(), {})

    def test_mismo_prefijo_en_la_misma_cuenta_no_confirma_ninguno(self):
        for registro in ({"deadbeef": ANA}, {self.repo(): {"deadbeef": ANA}}):
            self.restic.repos[BUCKET] = []
            self.pendiente("deadbeef" + "1" * 56, ANA)
            self.pendiente("deadbeef" + "2" * 56, ANA)
            rc.escribir_json(rc.PENDIENTES_FILE, registro)
            self.confirmar()
            self.assertEqual([s["tags"] for s in self.restic.snaps()], [["incompleto:" + ANA]] * 2)
            self.assertEqual(rc._leer_registro(), {})

    def reintentos_con_el_mismo_prefijo(self, no_se_etiqueta):
        """Un parcial y un completo de la misma cuenta con el mismo ID corto quedan
        pendientes; al reconfirmar solo uno se puede etiquetar. En el siguiente intento,
        el que quedo no debe tomar la etiqueta de completo."""
        parcial, completo = "deadbeef" + "1" * 56, "deadbeef" + "2" * 56
        self.restic.ids = [parcial, completo]
        self.restic.respuestas["tag"] = R(1, "Fatal: lock")
        self.restic.codigo_backup, self.restic.err_backup = 3, TestRespaldo.CARPETA
        rc.respaldar_cuenta(ANA, rc.leer_config())
        self.confirmar()
        self.restic.codigo_backup, self.restic.err_backup = 0, ""
        rc.respaldar_cuenta(ANA, rc.leer_config())
        falla = {"parcial": parcial, "completo": completo}[no_se_etiqueta]
        self.restic.respuestas["tag"] = lambda a: R(1, "Fatal: lock") if a[3] == falla else None
        self.confirmar()
        del self.restic.respuestas["tag"]
        self.confirmar()
        etiquetas = {s["id"]: s["tags"] for s in self.restic.snaps()}
        self.assertEqual(etiquetas[parcial], ["incompleto:" + ANA])
        self.assertEqual(rc._leer_registro(), {})
        return etiquetas

    def test_reintentos_sucesivos_queda_el_parcial(self):
        self.reintentos_con_el_mismo_prefijo("parcial")

    def test_reintentos_sucesivos_queda_el_completo(self):
        self.reintentos_con_el_mismo_prefijo("completo")

    def interrumpir_en_la_etiqueta(self, numero):
        """El proceso se corta (reinicio, kill) al poner la etiqueta numero `numero`."""
        class Corte(BaseException):
            pass
        cuenta = []

        def tag(args):
            cuenta.append(args)
            if len(cuenta) == numero:
                raise Corte()
        self.restic.respuestas["tag"] = tag
        with self.assertRaises(Corte):
            self.confirmar()
        del self.restic.respuestas["tag"]

    def test_corte_tras_descartar_una_anotacion_ambigua_no_la_revive(self):
        # Anotacion ambigua heredada de una version anterior (1.0.4 o 1.0.6).
        for registro in ({"deadbeef": ANA}, {self.repo(): {"deadbeef": ANA}}):
            self.restic.repos[BUCKET] = []
            self.pendiente("deadbeef" + "1" * 56, ANA)
            self.pendiente("deadbeef" + "2" * 56, ANA)
            rc.escribir_json(rc.PENDIENTES_FILE, registro)
            self.interrumpir_en_la_etiqueta(2)
            self.assertEqual(rc._leer_registro(), {})
            self.confirmar()
            self.assertEqual([s["tags"] for s in self.restic.snaps()], [["incompleto:" + ANA]] * 2)

    def test_corte_tras_etiquetar_ya_no_deja_su_anotacion(self):
        a, b = "1a2b3c4d" + "0" * 56, "5e6f7a8b" + "0" * 56
        self.pendiente(a, ANA)
        self.pendiente(b, ANA)
        rc.escribir_json(rc.PENDIENTES_FILE, {"1a2b3c4d": ANA, self.repo(): {b: ANA}})
        self.interrumpir_en_la_etiqueta(2)
        self.assertEqual(self.restic.snaps()[0]["tags"], [ANA])
        self.assertEqual(rc._leer_registro(), {self.repo(): {b: ANA}})
        self.confirmar()
        self.assertEqual(self.restic.snaps()[1]["tags"], [ANA])
        self.assertEqual(rc._leer_registro(), {})

    def test_anotacion_con_un_id_que_ya_estaba_anotado_queda_incompleta(self):
        rc._anotar_pendiente(self.repo(), "deadbeef", "incompleto:" + ANA)
        rc._anotar_pendiente(self.repo(), "deadbeef", ANA)
        self.assertEqual(rc._registro_pendientes(self.repo())[0], {"deadbeef": "incompleto:" + ANA})

    def test_dos_anotaciones_distintas_para_el_mismo_respaldo_queda_incompleto(self):
        sid = "deadbeef" + "1" * 56
        self.pendiente(sid, ANA)
        rc.escribir_json(rc.PENDIENTES_FILE, {self.repo(): {sid: "incompleto:" + ANA}, "deadbeef": ANA})
        self.confirmar()
        self.assertEqual(self.restic.snaps()[0]["tags"], ["incompleto:" + ANA])
        self.assertEqual(rc._leer_registro(), {})

    def test_migracion_104_no_borra_la_anotacion_si_falla(self):
        self.pendiente("1a2b3c4d" + "0" * 56, ANA)
        rc.escribir_json(rc.PENDIENTES_FILE, {"1a2b3c4d": ANA})
        self.restic.respuestas["tag"] = R(1, "Fatal: lock")
        sin_confirmar, _, _ = self.confirmar()
        self.assertTrue(sin_confirmar)
        self.assertEqual(rc._leer_registro(), {"1a2b3c4d": ANA})
        del self.restic.respuestas["tag"]
        self.confirmar()
        self.assertEqual(self.restic.snaps()[0]["tags"], [ANA])
        self.assertEqual(rc._leer_registro(), {})

    def test_entrada_104_de_otra_cuenta_no_se_aplica_ni_se_borra(self):
        self.pendiente("abcdef12" + "1" * 56, ANA)
        rc.escribir_json(rc.PENDIENTES_FILE, {"abcdef12": "beto@ejemplo.com"})
        self.confirmar()
        self.assertEqual(self.restic.snaps()[0]["tags"], ["incompleto:" + ANA])
        self.assertEqual(rc._leer_registro(), {"abcdef12": "beto@ejemplo.com"})

    def test_falla_de_red_tras_el_respaldo_se_confirma_despues(self):
        self.restic.respuestas["tag"] = R(1, "Fatal: connection reset")
        rc.respaldar_cuenta(ANA, rc.leer_config())
        del self.restic.respuestas["tag"]
        self.assertEqual(self.confirmar(), ([], [], []))
        self.assertEqual(self.restic.snaps()[0]["tags"], [ANA])
        self.assertEqual(rc._leer_registro(), {})

    def test_si_no_puede_listar_los_respaldos_lo_reporta(self):
        self.restic.respuestas["snapshots"] = R(1, "Fatal: lock")
        sin_confirmar, _, _ = self.confirmar()
        self.assertIn("No se pudieron revisar", sin_confirmar[0])

    def test_falla_al_limpiar_parciales_se_reporta(self):
        self.pendiente("9" * 64, "carla@ejemplo.com")
        self.restic.respuestas["forget"] = R(1, "Fatal: lock")
        sin_confirmar, sin_limpiar, _ = self.confirmar()
        self.assertEqual(sin_confirmar, [])
        self.assertIn("carla@ejemplo.com", sin_limpiar[0])
        self.assertIn("parciales viejos de carla@ejemplo.com", self.log())


# =============================================================================
class TestRevisionContenido(Base):
    """restic lee el buzón como root y por nombre, despues de verificar_carpeta_buzon():
    si mientras tanto el usuario cambia una carpeta por un enlace simbolico, el respaldo
    trae archivos de root o de otra cuenta. Se detecta revisando de quien es lo guardado."""

    B = "/home/u/mail/ejemplo.com/ana"

    def respaldar(self):
        return rc.respaldar_cuenta(ANA, rc.leer_config())

    def nodos(self, *cambios, uid=1000):
        base = {"/home": ("dir", 0), "/home/u": ("dir", uid), "/home/u/mail": ("dir", uid),
                "/home/u/mail/ejemplo.com": ("dir", uid), self.B: ("dir", uid),
                self.B + "/cur": ("dir", uid), self.B + "/cur/1": ("file", uid)}
        for ruta, tipo, dueno in cambios:
            base[ruta] = (tipo, dueno)
        return [(r, t, u) for r, (t, u) in base.items()]

    def test_revisar_nodos(self):
        self.assertEqual(rc._revisar_nodos(self.nodos(), self.B), "")
        self.assertEqual(rc._revisar_nodos(self.nodos((self.B + "/cur/enlace", "symlink", 1000)), self.B), "")
        self.assertIn("no son del dueño", rc._revisar_nodos(self.nodos((self.B + "/cur/x", "file", 0)), self.B))
        self.assertIn("enlace simbólico", rc._revisar_nodos(
            self.nodos(("/home/u/mail/ejemplo.com", "symlink", 1000)), self.B))
        with self.assertRaisesRegex(rc.ErrorRC, "no se puede revisar"):
            rc._revisar_nodos([n for n in self.nodos() if n[0] != "/home/u"], self.B)
        with self.assertRaisesRegex(rc.ErrorRC, "no es la de un buzón"):
            rc._revisar_nodos(self.nodos(), "/p")

    def test_respaldo_con_archivos_ajenos_se_descarta(self):
        self.restic.backup_ajeno = True
        e = self.respaldar()
        self.assertEqual(e["resultado"], "ERROR")
        self.assertIn("Se descartó el respaldo c0ffee01", e["mensaje"])
        self.assertIn("robado", e["mensaje"])
        self.assertEqual(self.restic.snaps(), [])
        self.assertEqual(self.restic.comandos("tag"), [])
        self.assertEqual(rc._leer_registro(), {})
        self.assertIn("ALERTA el respaldo c0ffee01", self.log())

    def test_si_no_puede_borrarlo_queda_pendiente_y_se_descarta_despues(self):
        self.restic.backup_ajeno = True
        self.restic.respuestas["forget"] = R(1, "Fatal: unable to create lock")
        e = self.respaldar()
        self.assertEqual(e["resultado"], "ERROR")
        self.assertIn("No se pudo borrar", e["mensaje"])
        self.assertEqual(self.restic.snaps()[0]["tags"], ["pendiente:" + ANA])
        self.assertEqual(rc._registro_pendientes(self.repo())[0], {"c0ffee01": ANA})
        del self.restic.respuestas["forget"]
        sin_confirmar, _, descartados = rc._confirmar_pendientes(rc.leer_config())
        self.assertEqual(sin_confirmar, [])
        self.assertIn(ANA + ": Se descartó", descartados[0])
        self.assertEqual(self.restic.snaps(), [])
        self.assertEqual(self.restic.comandos("tag"), [])
        self.assertEqual(rc._leer_registro(), {})

    def test_si_no_puede_revisarlo_no_lo_confirma(self):
        self.restic.respuestas["ls"] = R(1, "Fatal: unable to create lock")
        e = self.respaldar()
        self.assertEqual(e["resultado"], "ALERTA")
        self.assertIn("No se pudo revisar", e["sin_confirmar"])
        self.assertEqual(self.restic.comandos("tag"), [])
        self.assertEqual(self.restic.snaps()[0]["tags"], ["pendiente:" + ANA])
        sin_confirmar, _, _ = rc._confirmar_pendientes(rc.leer_config())
        self.assertIn("No se pudo revisar", sin_confirmar[0])
        del self.restic.respuestas["ls"]
        self.assertEqual(rc._confirmar_pendientes(rc.leer_config()), ([], [], []))
        self.assertEqual(self.restic.snaps()[0]["tags"], [ANA])

    def test_sin_dueno_en_la_salida_de_restic_no_lo_confirma(self):
        nodo = {"path": str(self.buzon), "type": "dir", "struct_type": "node"}
        self.restic.respuestas["ls"] = R(0, out=json.dumps(nodo) + "\n")
        e = self.respaldar()
        self.assertEqual(e["resultado"], "ALERTA")
        self.assertIn("no dijo de quién es", e["sin_confirmar"])
        self.assertEqual(self.restic.snaps()[0]["tags"], ["pendiente:" + ANA])

    def respaldar_con_linea_en_ls(self, linea):
        """Respalda metiendo `linea` en medio de la salida normal de `restic ls --json`."""
        normal = self.restic._ls

        def ls(args):
            lineas = normal(args, self.restic.snaps()).stdout.splitlines()
            return R(0, out="\n".join(lineas[:3] + [linea] + lineas[3:]) + "\n")
        self.restic.respuestas["ls"] = ls
        return self.respaldar()

    def test_linea_que_no_se_entiende_no_lo_confirma(self):
        # Una linea cortada que describia un archivo de otro usuario: antes se saltaba y el
        # respaldo se confirmaba sin haber revisado ese archivo.
        cortada = '{"path": "%s/cur/robado", "type": "file", "uid": 0, "struct_t' % self.buzon
        for linea in (cortada, "[]", '"texto"', json.dumps({"type": "file", "uid": 0, "struct_type": "node"})):
            with self.subTest(linea=linea):
                self.restic.repos.clear()
                rc.escribir_json(rc.PENDIENTES_FILE, {})
                e = self.respaldar_con_linea_en_ls(linea)
                self.assertEqual(e["resultado"], "ALERTA")
                self.assertIn("no se entiende", e["sin_confirmar"])
                self.assertEqual(self.restic.comandos("tag"), [])
                self.assertEqual(self.restic.snaps()[0]["tags"], ["pendiente:" + ANA])

    def test_lineas_vacias_y_la_del_respaldo_se_ignoran(self):
        for linea in ("", "   ", json.dumps({"message_type": "snapshot", "id": "x", "paths": []})):
            with self.subTest(linea=linea):
                self.restic.repos.clear()
                e = self.respaldar_con_linea_en_ls(linea)
                self.assertEqual(e["resultado"], "OK")
                self.assertEqual(self.restic.snaps()[0]["tags"], [ANA])

    def test_pendiente_con_archivos_ajenos_se_descarta_al_confirmar(self):
        sid = "ab" * 32
        self.pendiente(sid, ANA)
        self.restic.ajenos[sid] = [(str(self.buzon) + "/cur/shadow", "file", os.getuid() + 1)]
        rc.escribir_json(rc.PENDIENTES_FILE, {self.repo(): {sid[:8]: ANA}})
        _, _, descartados = rc._confirmar_pendientes(rc.leer_config())
        self.assertEqual(len(descartados), 1)
        self.assertEqual(self.restic.snaps(), [])
        self.assertEqual(rc._leer_registro(), {})


# =============================================================================
class TestRevisionRestaurado(Base):
    """Lo restaurado se revisa antes de pasarselo al usuario: cubre tambien los respaldos
    hechos antes de la 1.0.10, que no se revisaban."""

    B = "/home/u/mail/ejemplo.com/ana"

    def setUp(self):
        super().setUp()
        self.destino = self.tmp / "restaurado"
        (self.destino / self.B.lstrip("/") / "cur").mkdir(parents=True)
        (self.destino / self.B.lstrip("/") / "cur/1").write_text("correo")

    def test_buzon_normal_pasa(self):
        (self.destino / self.B.lstrip("/") / "cur/enlace").symlink_to("1")
        self.assertEqual(rc._revisar_restaurado(self.destino, self.B), "")

    def test_carpeta_cambiada_por_enlace_simbolico(self):
        dominio = self.destino / "home/u/mail/ejemplo.com"
        shutil.rmtree(str(dominio))
        (self.tmp / "otro/ana").mkdir(parents=True)
        dominio.symlink_to(self.tmp / "otro")
        self.assertIn("enlace simbólico", rc._revisar_restaurado(self.destino, self.B))

    def test_archivo_de_otro_dueno(self):
        (self.destino / self.B.lstrip("/") / "cur/robado").write_text("x")
        real = os.stat

        def stat_falso(ruta, *a, **k):
            st = real(ruta, *a, **k)
            if ruta == "robado":
                campos = list(st[:10])
                campos[4] = st.st_uid + 1
                return os.stat_result(campos)
            return st
        self.parchar("stat", stat_falso, rc.os)
        self.assertIn("no son del dueño", rc._revisar_restaurado(self.destino, self.B))

    def test_sin_home_no_se_puede_revisar(self):
        with self.assertRaisesRegex(rc.ErrorRC, "no se puede revisar"):
            rc._revisar_restaurado(self.destino, "/otra/u/mail/ejemplo.com/ana")

    def test_restaurar_no_entrega_un_respaldo_con_enlaces(self):
        sid = "e" * 64
        self.restic.snaps().append({"id": sid, "short_id": sid[:8], "tags": [ANA], "paths": [self.B],
                                    "time": "2026-12-17T02:00:00Z"})

        def restaurar(args):
            destino = Path(args[args.index("--target") + 1])
            (destino / "home/u/mail").mkdir(parents=True)
            (destino / "home/u/mail/ejemplo.com").symlink_to(self.tmp / "otro")
            return R(0)
        self.restic.respuestas["restore"] = restaurar
        tmp = self.tmp / "tmp-restauracion"
        tmp.mkdir()
        self.parchar("_carpeta_temporal_restauracion", lambda home: tmp)
        self.parchar("home_de", lambda u: self.tmp)
        self.parchar("_chown_recursivo", lambda *a: self.fail("no debe pasarle nada al usuario"))
        self.parchar("_dovecot", lambda *a, **k: self.fail("doveadm no debe leer nada"))
        with self.assertRaisesRegex(rc.ErrorRC, "No se restauró"):
            rc.restaurar(ANA, sid[:8])
        self.assertIn("ALERTA no se restauró", self.log())
        self.assertFalse(tmp.exists())


# =============================================================================
class TestEjecutarRespaldo(Base):
    def setUp(self):
        super().setUp()
        self.parchar("leer_cuentas_cfg", lambda: [ANA])
        self.parchar("listar_buzones", lambda: {"ejemplo.com": ["ana"]})

    def domingo(self):
        dia = dt.datetime(2026, 12, 20, 2, 0).astimezone()
        self.parchar("ahora", lambda: dia)

    def test_dominio_sin_buzones_es_error_con_correo(self):
        self.parchar("leer_cuentas_cfg", lambda: ["@ejemplo.com", "@borrado.com"])
        res = rc.ejecutar_respaldo(None)
        self.assertIn("(sin buzones: @borrado.com)", res["fallas"])
        self.assertIn("borrado.com", self.correos[0][1])

    def test_solo_dominios_sin_buzones_falla(self):
        self.parchar("leer_cuentas_cfg", lambda: ["@borrado.com"])
        with self.assertRaisesRegex(rc.ErrorRC, "borrado.com"):
            rc.ejecutar_respaldo(None)

    def test_contador_ok_no_incluye_alertas(self):
        self.restic.respuestas["forget"] = R(1, "Fatal: lock")
        rc.ejecutar_respaldo(None)
        u = rc.leer_json(rc.ULTIMA_FILE)
        self.assertEqual((u["ok"], u["alertas"], u["repositorio"]), (0, [ANA], self.repo()))
        self.assertIn("retención", self.correos[0][0])

    def test_correo_separa_cuentas_y_mantenimiento(self):
        self.domingo()
        self.restic.codigo_backup, self.restic.err_backup = 1, "Fatal: AccessDenied"
        self.restic.respuestas["check"] = R(1, "Pack ID does not match")
        rc.ejecutar_respaldo(None, programado=True)
        asunto, cuerpo = self.correos[0]
        self.assertIn("fallaron 1", asunto.lower())
        self.assertIn("mantenimiento", asunto)
        self.assertIn("Pack ID", cuerpo)

    def test_correo_incluye_respaldos_sin_confirmar(self):
        self.restic.respuestas["tag"] = R(1, "Fatal: lock")
        rc.ejecutar_respaldo(None)
        self.assertIn("sin confirmar", self.correos[0][0])

    def test_correo_avisa_respaldos_descartados(self):
        sid = "ab" * 32
        self.pendiente(sid, "beto@ejemplo.com")
        self.restic.ajenos[sid] = [(str(self.buzon) + "/cur/shadow", "file", os.getuid() + 1)]
        rc.ejecutar_respaldo(None)
        asunto, cuerpo = self.correos[0]
        self.assertIn("archivos ajenos", asunto)
        self.assertIn("beto@ejemplo.com", cuerpo)

    def test_check_semanal_lee_una_muestra_de_los_datos(self):
        self.domingo()
        rc.ejecutar_respaldo(None, programado=True)
        self.assertEqual(self.restic.comandos("check"), [["check", "--quiet", "--read-data-subset=5%"]])
        self.assertEqual(self.correos, [])

    def test_check_con_restic_viejo_reintenta_sin_la_opcion(self):
        self.domingo()
        self.restic.respuestas["check"] = lambda a: R(1, "unknown flag: --read-data-subset") if len(a) > 2 else R(0)
        rc.ejecutar_respaldo(None, programado=True)
        self.assertEqual(self.restic.comandos("check")[-1], ["check", "--quiet"])
        self.assertIn("no acepta --read-data-subset", self.log())
        self.assertEqual(self.correos, [])

    def test_sin_mantenimiento_en_respaldo_manual(self):
        self.domingo()
        rc.ejecutar_respaldo(None)
        self.assertEqual(self.restic.comandos("check"), [])

    def test_candado_no_espera_para_siempre(self):
        rc.STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(str(rc.LOCK_FILE), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.parchar("ESPERA_MAX", 0, rc.Candado)
            with self.assertRaisesRegex(rc.ErrorRC, "horas en curso"):
                with rc.Candado():
                    pass


# =============================================================================
class TestLineaDeComandos(Base):
    def setUp(self):
        super().setUp()
        self.parchar("geteuid", lambda: 0, rc.os)
        self.parchar("_stdout_utf8", lambda: None)
        self.parchar("leer_cuentas_cfg", lambda: [])
        self.parchar("listar_buzones", lambda: {})

    def main(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return rc.main(list(argv))

    def test_programado_sin_cuentas_manda_correo(self):
        self.assertEqual(self.main("respaldar", "--programado"), 1)
        self.assertIn("No hay cuentas", self.correos[0][1])

    def test_error_interno_programado_manda_correo_y_queda_en_el_log(self):
        def roto():
            raise ZeroDivisionError("prueba")
        self.parchar("leer_cuentas_cfg", roto)
        self.assertEqual(self.main("respaldar", "--programado"), 1)
        self.assertIn("Error interno", self.correos[0][1])
        self.assertIn("ZeroDivisionError", self.log())

    def test_respaldo_manual_no_manda_correo(self):
        self.assertEqual(self.main("respaldar"), 1)
        self.assertEqual(self.correos, [])


# =============================================================================
class TestRestaurar(Base):
    def setUp(self):
        super().setUp()

        class Alto(Exception):
            """Detiene la restauracion antes de descargar (aqui solo importa que elige)."""
        self.Alto = Alto

        def detener(home):
            raise Alto()
        self.parchar("_carpeta_temporal_restauracion", detener)
        self.parchar("home_de", lambda u: self.tmp)

    def snap(self, sid, etiqueta, dia):
        self.restic.snaps().append({"id": sid, "short_id": sid[:8], "tags": [etiqueta], "paths": ["/p"],
                                    "time": "2026-12-{}T02:00:00Z".format(dia)})

    def restaurar(self, snap):
        with self.assertRaises(self.Alto):
            rc.restaurar(ANA, snap)

    def test_latest_solo_usa_completos(self):
        self.snap("a" * 64, ANA, 17)
        self.snap("b" * 64, "incompleto:" + ANA, 18)
        self.restaurar("latest")
        self.assertEqual(self.restic.comandos("snapshots")[0],
                         ["snapshots", "--json", "--tag", ANA, "--latest", "1"])
        self.assertIn("snapshot aaaaaaaa", self.log())

    def test_latest_sin_completos_no_restaura_nada(self):
        self.snap("b" * 64, "incompleto:" + ANA, 18)
        with self.assertRaisesRegex(rc.ErrorRC, "No se encontró un respaldo completo"):
            rc.restaurar(ANA, "latest")

    def test_por_id_permite_parcial_o_sin_confirmar_con_aviso(self):
        self.snap("b" * 64, "incompleto:" + ANA, 18)
        self.snap("c" * 64, "pendiente:" + ANA, 18)
        self.restaurar("b" * 8)
        self.restaurar("c" * 8)
        self.assertIn("INCOMPLETO de " + ANA, self.log())
        self.assertIn("SIN CONFIRMAR de " + ANA, self.log())

    def test_por_id_rechaza_respaldo_de_otra_cuenta(self):
        self.snap("d" * 64, "beto@ejemplo.com", 18)
        with self.assertRaisesRegex(rc.ErrorRC, "no pertenece"):
            rc.restaurar(ANA, "d" * 8)

    def test_lista_marca_parciales_y_sin_confirmar(self):
        self.snap("a" * 64, ANA, 17)
        self.snap("b" * 64, "incompleto:" + ANA, 18)
        self.snap("c" * 64, "pendiente:" + ANA, 18)
        lista = {s["id"][0]: s for s in rc.snapshots(ANA)}
        self.assertTrue(lista["b"]["incompleto"])
        self.assertTrue(lista["c"]["sin_confirmar"])
        self.assertFalse(lista["a"]["incompleto"] or lista["a"]["sin_confirmar"])


# =============================================================================
class TestConfiguracion(Base):
    def guardar(self, **cambios):
        datos = dict(self.cfg, CUENTAS=[])
        datos.update(cambios)
        return rc.actualizar_config(datos)

    def test_endpoint_http_exige_permiso_explicito(self):
        with self.assertRaisesRegex(rc.ErrorRC, "http://"):
            self.guardar(S3_PROVEEDOR="otro", S3_ENDPOINT="http://minio.local:9000")
        self.guardar(S3_PROVEEDOR="otro", S3_ENDPOINT="http://minio.local:9000", S3_PERMITIR_HTTP="1")
        cfg = rc.leer_config()
        self.assertEqual(cfg["S3_PERMITIR_HTTP"], "1")
        self.assertEqual(self.repo(), "s3:http://minio.local:9000/" + BUCKET)
        rc.verificar_configurado(cfg)

    def test_endpoint_https_no_necesita_permiso(self):
        self.guardar(S3_PROVEEDOR="otro", S3_ENDPOINT="https://minio.ejemplo.com")
        self.assertEqual(rc.leer_config()["S3_PERMITIR_HTTP"], "0")
        rc.verificar_configurado(rc.leer_config())

    def test_amazon_nunca_guarda_el_permiso_de_http(self):
        self.guardar(S3_PERMITIR_HTTP="1")
        self.assertEqual(rc.leer_config()["S3_PERMITIR_HTTP"], "0")

    def test_http_configurado_antes_no_respalda_sin_permiso(self):
        rc.escribir_config(dict(self.cfg, S3_PROVEEDOR="otro", S3_ENDPOINT="http://minio.local:9000"))
        with self.assertRaisesRegex(rc.ErrorRC, "Permitir HTTP sin cifrar"):
            rc.verificar_configurado(rc.leer_config())
        rc.escribir_config(dict(self.cfg, S3_BUCKET="", RESTIC_REPOSITORY="s3:http://10.0.0.5:9000/b"))
        self.assertTrue(rc.http_sin_permiso(rc.leer_config()))

    def test_vaciar_el_bucket_desactiva_el_repositorio(self):
        self.guardar()
        self.assertTrue(rc.leer_config()["RESTIC_REPOSITORY"])
        self.guardar(S3_BUCKET="")
        self.assertEqual(self.repo(), "")

    def test_configuracion_migrada_sin_bucket_se_conserva(self):
        rc.escribir_config(dict(self.cfg, S3_BUCKET="", RESTIC_REPOSITORY="sftp:host:/repo"))
        self.guardar(S3_BUCKET="")
        self.assertEqual(self.repo(), "sftp:host:/repo")

    def test_cambio_de_bucket_reinicia_estados_y_conserva_tamano(self):
        rc.escribir_json(rc.archivo_estado(ANA), {"resultado": "OK", "ultimo_ok": "x", "tam": 500})
        rc.escribir_json(rc.ULTIMA_FILE, {"fin": "x"})
        self.guardar(S3_BUCKET="nuevo")
        est = rc.leer_estado(ANA)
        self.assertEqual((est["resultado"], est["ultimo_ok"], est["tam"]), ("", "", 500))
        self.assertFalse(rc.ULTIMA_FILE.exists())

    def test_respaldo_viejo_que_termina_tras_cambiar_de_bucket_no_se_muestra_ok(self):
        viejo = rc.leer_config()
        self.guardar(S3_BUCKET="nuevo")
        rc.respaldar_cuenta(ANA, viejo)
        self.assertEqual(rc.leer_estado(ANA)["resultado"], "OK")
        self.assertNotIn("resultado", rc.estado_vigente(ANA, self.repo()))
        rc.escribir_json(rc.ULTIMA_FILE, {"fin": "x", "repositorio": rc.repositorio(viejo)})
        self.assertIsNone(rc.ultima_vigente(self.repo()))
        self.assertIsNotNone(rc.ultima_vigente(rc.repositorio(viejo)))


# =============================================================================
class TestProgramado(Base):
    def hace(self, horas):
        return (rc.ahora() - dt.timedelta(hours=horas)).isoformat(timespec="seconds")

    def test_avisa_si_cron_nunca_corrio_en_36_horas(self):
        rc.actualizar_cron()
        self.assertEqual(rc.programado_atrasado(), "")
        viejo = self.hace(40)
        rc.escribir_json(rc.PROGRAMADO_DESDE_FILE, {"fecha": viejo})
        rc.actualizar_cron()  # mismo horario: no reinicia la fecha
        self.assertEqual(rc.programado_atrasado(), viejo)

    def test_cambiar_el_horario_reinicia_la_fecha(self):
        rc.actualizar_cron()
        rc.escribir_json(rc.PROGRAMADO_DESDE_FILE, {"fecha": self.hace(40)})
        rc.actualizar_cron(dict(self.cfg, HORA_RESPALDO="03:30"))
        self.assertEqual(rc.programado_atrasado(), "")

    def test_respaldo_manual_no_oculta_el_aviso_pero_cron_si(self):
        self.parchar("geteuid", lambda: 0, rc.os)
        self.parchar("_stdout_utf8", lambda: None)
        self.parchar("leer_cuentas_cfg", lambda: [])
        self.parchar("listar_buzones", lambda: {})
        viejo = self.hace(40)
        rc.escribir_json(rc.PROGRAMADO_DESDE_FILE, {"fecha": viejo})
        with contextlib.redirect_stdout(io.StringIO()):
            rc.main(["respaldar"])
            self.assertEqual(rc.programado_atrasado(), viejo)
            rc.main(["respaldar", "--programado"])
        self.assertEqual(rc.programado_atrasado(), "")


# =============================================================================
class TestTrabajos(Base):
    def test_trabajos_atorados_se_marcan_interrumpidos(self):
        viejo = (rc.ahora() - dt.timedelta(minutes=30)).isoformat(timespec="seconds")
        trabajos = {
            "20261218-010000-aaaaaa": {"estado": "en_cola", "creado": viejo},
            "20261218-010001-bbbbbb": {"estado": "ejecutando", "creado": viejo, "pid": 999999},
            "20261218-010002-cccccc": {"estado": "en_cola", "creado": rc.ahora_iso()},
        }
        for jid, t in trabajos.items():
            rc.escribir_json(rc.JOBS_DIR / (jid + ".json"), dict(t, id=jid, tipo="respaldo", params={"j": jid}))
        self.assertEqual([t["id"] for t in rc.trabajos_activos()], ["20261218-010002-cccccc"])
        for jid in ("20261218-010000-aaaaaa", "20261218-010001-bbbbbb"):
            self.assertEqual(rc.leer_json(rc.JOBS_DIR / (jid + ".json"))["estado"], "error")


# =============================================================================
class TestEnvolturas(Base):
    def test_retry_lock_solo_con_restic_016_y_en_trabajos_de_fondo(self):
        self.parchar("restic", REAL["restic"])
        for version, usa in (("restic 0.16.4", True), ("restic 0.15.2", False)):
            argvs = []
            with mock.patch.object(rc, "version_restic", lambda v=version: v), \
                    mock.patch.object(rc, "_ACEPTA_RETRY_LOCK", []), \
                    mock.patch.object(rc.subprocess, "run", lambda argv, **k: argvs.append(argv) or R(0)):
                rc.restic(["tag", "x"], self.cfg, esperar=True)
                rc.restic(["snapshots"], self.cfg)
            self.assertEqual("--retry-lock" in argvs[0], usa, version)
            self.assertNotIn("--retry-lock", argvs[1])

    def test_sendmail_que_rechaza_queda_en_el_log(self):
        self.parchar("enviar_alerta", REAL["enviar_alerta"])
        self.parchar("getfqdn", lambda: "servidor.ejemplo.com", rc.socket)
        rechazo = types.SimpleNamespace(returncode=1, stderr=b"relay denied")
        with mock.patch.object(rc.subprocess, "run", lambda *a, **k: rechazo):
            rc.enviar_alerta(self.cfg, "asunto", "cuerpo")
        self.assertIn("sendmail rechazó", self.log())
        self.assertIn("relay denied", self.log())


# =============================================================================
class TestPantallaWHM(Base):
    """index.cgi pone la pantalla dentro del marco de WHM o, si no puede, la muestra sola."""

    def setUp(self):
        super().setUp()
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        raiz = Path(__file__).resolve().parent.parent
        cargador = SourceFileLoader("index_cgi", str(raiz / "whm/index.cgi"))
        self.cgi = module_from_spec(spec_from_loader("index_cgi", cargador))
        cargador.exec_module(self.cgi)
        self.html = (raiz / "lib/ui.html").read_text(encoding="utf-8")
        self.perl = self.tmp / "perl"

    def perl_falso(self, programa):
        """Un "perl" de cPanel falso: un script de Python que hace de plantilla de WHM."""
        self.perl.write_text("#!{}\n{}".format(sys.executable, programa))
        self.perl.chmod(0o755)
        self.parchar("PERL_CPANEL", str(self.perl), self.cgi)
        self.parchar("MARCO", "-", self.cgi)

    def test_dentro_del_marco_de_whm(self):
        self.perl_falso("import sys\nsys.stdout.write('<html><nav>WHM</nav>' + sys.stdin.read() + '</html>')")
        salida = self.cgi.pagina(self.html).decode("utf-8")
        self.assertTrue(salida.startswith("<html><nav>WHM</nav>"))
        self.assertIn('data-marco="whm"', salida)
        self.assertNotIn("<!DOCTYPE", salida)
        self.assertIn("<script>", salida)

    def test_si_la_plantilla_falla_se_muestra_sola(self):
        self.perl_falso("import sys\nsys.stderr.write('Template error')\nsys.exit(1)")
        salida = self.cgi.pagina(self.html)
        self.assertTrue(salida.startswith("<!DOCTYPE html>"))
        self.assertIn('data-marco="solo"', salida)
        self.assertIn("Template error", self.log())

    def test_sin_cpanel_se_muestra_sola(self):
        self.parchar("PERL_CPANEL", str(self.tmp / "no-existe"), self.cgi)
        self.assertIn('data-marco="solo"', self.cgi.pagina(self.html))

    def test_la_pantalla_no_deja_nada_global_en_la_pagina_de_whm(self):
        app = self.html.split(self.cgi.INICIO_APP, 1)[1].split(self.cgi.FIN_APP, 1)[0]
        script = app.split("<script>", 1)[1].split("</script>", 1)[0].strip()
        self.assertTrue(script.startswith("(function () {") and script.endswith("})();"))
        estilos = app.split("</template>", 1)[0]
        self.assertNotIn(":root", estilos)
        self.assertNotIn("body {", estilos)


if __name__ == "__main__":
    unittest.main()
