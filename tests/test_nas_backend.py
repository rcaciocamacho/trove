"""Tests del backend usbsync: el NAS se resuelve por descubrimiento, nunca por IP fija.

Sin red: `homelab.discovery` se sustituye por un módulo falso en `sys.modules`,
`subprocess.run` se mockea y la config/log van a un tmpdir (nunca a los del usuario).

    cd trove-plasmoid && python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ / "backend"))

import usbsync_backend as be  # noqa: E402


def _modulo_discovery(resolver):
    """Módulo `homelab.discovery` falso con el `resolver` dado."""
    paquete = types.ModuleType("homelab")
    modulo = types.ModuleType("homelab.discovery")
    modulo.resolver = resolver
    paquete.discovery = modulo
    return {"homelab": paquete, "homelab.discovery": modulo}


class Hallazgo:
    def __init__(self, ip, origen="barrido"):
        self.ip = ip
        self.origen = origen


class BaseBackend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        raiz = Path(self.tmp.name)
        for objetivo, valor in (
            ("CONFIG_DIR", raiz / "config"),
            ("CONFIG_FILE", raiz / "config" / "config.json"),
            ("STATE_DIR", raiz / "state"),
            ("LOG_FILE", raiz / "state" / "usbsync.log"),
        ):
            parche = mock.patch.object(be, objetivo, valor)
            parche.start()
            self.addCleanup(parche.stop)
        be.state["config"] = copy.deepcopy(be.DEFAULT_CONFIG)
        be.state["nas"] = {"host": "", "estado": "desconocido", "msg": "", "origen": "",
                           "ts": 0.0, "resolving": False}

    def usar_descubrimiento(self, resolver):
        modulos = _modulo_discovery(resolver)
        for nombre, modulo in modulos.items():
            parche = mock.patch.dict(sys.modules, {nombre: modulo})
            parche.start()
            self.addCleanup(parche.stop)

    def config_remota(self, **extra):
        rb = be.state["config"]["remote_backup"]
        rb.update(extra)
        return rb


class ResolucionNasTests(BaseBackend):
    def test_resuelve_el_nas_por_descubrimiento(self):
        self.usar_descubrimiento(lambda nombres, forzar=False: {"truenas": Hallazgo("10.0.0.20")})

        nas = be._resolver_nas_sync()

        self.assertEqual(nas["estado"], "resuelto")
        self.assertEqual(nas["host"], "10.0.0.20")
        self.assertEqual(nas["origen"], "barrido")
        self.assertEqual(be._remote_host(), "10.0.0.20")

    def test_nas_apagado_no_inventa_ip_y_lo_dice(self):
        self.usar_descubrimiento(lambda nombres, forzar=False: {})

        nas = be._resolver_nas_sync()

        self.assertEqual(nas["estado"], "no_localizado")
        self.assertEqual(nas["host"], "", "sin NAS no se devuelve ninguna IP")
        self.assertIn("NAS no localizado", nas["msg"])
        self.assertIn("apagado o con IP nueva", nas["msg"])
        self.assertEqual(be._remote_host(), "")

    def test_nas_con_ip_nueva_es_otro_mensaje(self):
        # el NAS se ha movido: el descubrimiento lo encuentra en otra IP
        self.usar_descubrimiento(lambda nombres, forzar=False: {"truenas": Hallazgo("10.0.0.99")})

        nas = be._resolver_nas_sync()

        self.assertEqual(nas["estado"], "resuelto")
        self.assertIn("10.0.0.99", nas["msg"])
        self.assertNotIn("no localizado", nas["msg"].lower())

    def test_servicio_ausente_del_catalogo_es_no_localizado(self):
        def revienta(nombres, forzar=False):
            raise KeyError("servicio/host desconocido: truenas")

        self.usar_descubrimiento(revienta)
        nas = be._resolver_nas_sync()

        self.assertEqual(nas["estado"], "no_localizado")
        self.assertIn("catálogo", nas["msg"])

    def test_detector_roto_no_tumba_el_backend(self):
        def revienta(nombres, forzar=False):
            raise OSError("red caída")

        self.usar_descubrimiento(revienta)
        nas = be._resolver_nas_sync()

        self.assertEqual(nas["estado"], "no_localizado")
        self.assertIn("descubrimiento no disponible", nas["msg"])
        self.assertFalse(nas["resolving"], "el flag se libera aunque falle")

    def test_override_manual_gana_y_no_consulta_el_descubrimiento(self):
        self.config_remota(host="nas.midominio")

        def prohibido(*_a, **_k):
            raise AssertionError("con host manual no se debe resolver")

        self.usar_descubrimiento(prohibido)
        self.assertEqual(be._remote_host(), "nas.midominio")

    def test_estado_caducado_reintenta_y_encuentra_la_ip_nueva(self):
        self.usar_descubrimiento(lambda nombres, forzar=False: {})
        be._resolver_nas_sync()
        self.assertEqual(be._remote_host(), "")

        # el NAS vuelve con otra IP y el estado cacheado ya caducó
        self.usar_descubrimiento(lambda nombres, forzar=False: {"truenas": Hallazgo("10.0.0.77")})
        be.state["nas"]["ts"] = time.time() - be.NAS_TTL - 1

        self.assertEqual(be._remote_host(), "10.0.0.77")

    def test_cache_evita_repetir_la_resolucion(self):
        llamadas = []

        def resolver(nombres, forzar=False):
            llamadas.append(nombres)
            return {"truenas": Hallazgo("10.0.0.20")}

        self.usar_descubrimiento(resolver)
        be._resolver_nas_sync()
        be._resolver_nas_sync()

        self.assertEqual(len(llamadas), 1, "dentro del TTL no se vuelve a barrer")


class BackupSinNasTests(BaseBackend):
    def test_backup_sin_nas_falla_con_mensaje_propio(self):
        self.config_remota(enabled=True, host="")
        self.usar_descubrimiento(lambda nombres, forzar=False: {})

        with mock.patch.object(be.subprocess, "run") as run:
            r = be.run_remote_backup("manual")

        self.assertFalse(r["ok"])
        self.assertIn("NAS no localizado", r["msg"])
        self.assertNotIn("SSH", r["msg"], "no es un fallo genérico de conexión")
        run.assert_not_called()
        self.assertIn("NAS no localizado", be.state["config"]["remote_backup"]["last_msg"])
        self.assertFalse(be.state["config"]["remote_backup"]["last_ok"])

    def test_ssh_sin_host_no_ejecuta_nada(self):
        self.usar_descubrimiento(lambda nombres, forzar=False: {})
        be._resolver_nas_sync()

        with mock.patch.object(be.subprocess, "run") as run:
            r = be._remote_ssh_cmd("ls /backups")

        self.assertEqual(r.returncode, 2)
        self.assertIn("NAS no localizado", r.stderr)
        run.assert_not_called()

    def test_ssh_usa_el_host_resuelto(self):
        self.usar_descubrimiento(lambda nombres, forzar=False: {"truenas": Hallazgo("10.0.0.20")})
        be._resolver_nas_sync()

        capturado = {}

        def falso_run(cmd, **_kw):
            capturado["cmd"] = cmd
            return be.subprocess.CompletedProcess(cmd, 0, "ok", "")

        with mock.patch.object(be.subprocess, "run", falso_run):
            be._remote_ssh_cmd("ls /backups")

        self.assertIn("rccamacho@10.0.0.20", capturado["cmd"])


class EstadoApiTests(BaseBackend):
    def test_estado_nas_dispara_resolucion_en_segundo_plano(self):
        with mock.patch.object(be, "_resolver_nas_async") as async_:
            nas = be._estado_nas()
        async_.assert_called_once()
        self.assertEqual(nas["estado"], "desconocido")
        self.assertIsNot(nas, be.state["nas"], "devuelve una copia, no el dict vivo")


class SinIpHardcodeadaTests(unittest.TestCase):
    def test_el_codigo_no_lleva_ninguna_ip_de_la_lan(self):
        fuente = (RAIZ / "backend" / "usbsync_backend.py").read_text(encoding="utf-8")
        self.assertNotRegex(fuente, r"\b192\.168\.\d+\.\d+\b", "el NAS se resuelve, no se clava")
        self.assertNotRegex(fuente, r"\b10\.0\.0\.\d+\b")


if __name__ == "__main__":
    unittest.main()
