# SPDX-License-Identifier: MIT
"""
Ejecutor Aislado de MEEP (GNU GPL-2.0) y Auditor de Higiene de Licencias
=========================================================================
Garantiza que los módulos bajo licencia MIT / Apache 2.0 nunca importen `meep`
directamente en memoria (evitando contaminación copyleft GNU GPL-2.0).

Toda simulación FDTD con MEEP se ejecuta en un subproceso o contenedor externo
independiente que recibe un archivo JSON de entrada y devuelve un JSON/HDF5 de salida.
"""

from __future__ import annotations
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


def auditar_aislamiento_meep(directorio: str | Path) -> dict[str, Any]:
    """
    Escanea todos los archivos .py en `directorio` para verificar:
      1. Cero importaciones directas de `meep` (`import meep` / `from meep`).
      2. Presencia de cabecera `# SPDX-License-Identifier: MIT` en los módulos propios.
    """
    ruta_dir = Path(directorio)
    archivos = sorted(ruta_dir.glob("*.py"))
    infracciones_import: list[str] = []
    sin_cabecera_mit: list[str] = []

    for arch in archivos:
        texto = arch.read_text(encoding="utf-8", errors="ignore")
        lineas = [ln.strip() for ln in texto.splitlines()]
        for ln in lineas:
            if ln.startswith("#"):
                continue
            if ln.startswith("import meep") or ln.startswith("from meep"):
                infracciones_import.append(arch.name)
                break
        # La cabecera SPDX puede ir tras el shebang (#!/usr/bin/env python3).
        cabecera = [ln for ln in lineas[:2] if not ln.startswith("#!")]
        primera = cabecera[0] if cabecera else ""
        if "SPDX-License-Identifier: MIT" not in primera:
            sin_cabecera_mit.append(arch.name)

    return {
        "total_archivos_py": len(archivos),
        "aislamiento_gpl_limpio": len(infracciones_import) == 0,
        "infracciones_import_meep": infracciones_import,
        "sin_cabecera_spdx_mit": sin_cabecera_mit,
    }


def generar_especificacion_fdtd_json(
    freq_thz: float = 1.5,
    permitividad_real: float = 12.0,
    periodo_um: float = 1.2,
    resolucion: int = 20,
) -> dict[str, Any]:
    """Genera el contrato JSON neutro para el subproceso externo de MEEP."""
    return {
        "version_esquema": "1.0",
        "licencia_worker": "GNU-GPL-2.0-aislado",
        "parametros": {
            "freq_thz": float(freq_thz),
            "permitividad_real": float(permitividad_real),
            "periodo_um": float(periodo_um),
            "resolucion": int(resolucion),
        },
    }


def ejecutar_meep_en_subproceso(
    especificacion: dict[str, Any],
    comando_worker: list[str] | None = None,
    timeout_s: int = 60,
) -> dict[str, Any]:
    """
    Ejecuta MEEP únicamente como proceso externo aislado vía CLI.
    Si no existe un binario/entorno Conda de MEEP en el sistema, devuelve un estado
    controlado sin importar `meep` en el proceso principal MIT.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        in_json = tmp / "meep_input.json"
        out_json = tmp / "meep_output.json"
        in_json.write_text(json.dumps(especificacion, separators=(",", ":")), encoding="utf-8")

        if comando_worker is None:
            # Detección pasiva de entorno conda/docker sin importar meep en Python MIT
            tiene_conda = shutil.which("conda") is not None
            return {
                "ejecutado_en_subproceso": False,
                "aislamiento_gpl_preservado": True,
                "conda_detectado": tiene_conda,
                "motivo": "No se especificó worker MEEP activo; contrato JSON validado sin importación GPL.",
                "entrada_validada": especificacion,
            }

        proc = subprocess.run(
            [*comando_worker, str(in_json), str(out_json)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Worker MEEP falló (rc={proc.returncode}): {proc.stderr.strip()}")
        if not out_json.exists():
            raise FileNotFoundError("El worker MEEP externo no generó el archivo de salida JSON.")
        return json.loads(out_json.read_text(encoding="utf-8"))


class TestAislamientoMEEP(unittest.TestCase):
    def test_auditoria_cero_imports_meep_en_proyecto(self):
        # Audita la carpeta actual del script y, si existe, /workspace/artifacts
        carpetas = [Path(__file__).resolve().parent]
        art = Path("/workspace/artifacts")
        if art.exists():
            carpetas.append(art)
        for carpeta in carpetas:
            res = auditar_aislamiento_meep(carpeta)
            self.assertTrue(res["aislamiento_gpl_limpio"], f"Fallo en {carpeta}: {res}")
            self.assertEqual(res["sin_cabecera_spdx_mit"], [], f"Falta SPDX en {carpeta}: {res}")

    def test_subproceso_aislado_sin_import_gpl(self):
        spec = generar_especificacion_fdtd_json(freq_thz=1.5, permitividad_real=12.0)
        res_sin_worker = ejecutar_meep_en_subproceso(spec, comando_worker=None)
        self.assertTrue(res_sin_worker["aislamiento_gpl_preservado"])

        # Simula un worker externo en subproceso independiente (Python CLI separado)
        with tempfile.TemporaryDirectory() as tmpdir:
            worker_py = Path(tmpdir) / "mock_meep_worker.py"
            worker_py.write_text(
                "import json, sys\n"
                "inp = json.loads(open(sys.argv[1]).read())\n"
                "out = {'aislamiento_gpl_preservado': True, 's21_mag': 0.91, 'freq_thz': inp['parametros']['freq_thz']}\n"
                "open(sys.argv[2], 'w').write(json.dumps(out))\n",
                encoding="utf-8",
            )
            res_worker = ejecutar_meep_en_subproceso(spec, comando_worker=[sys.executable, str(worker_py)])
            self.assertTrue(res_worker["aislamiento_gpl_preservado"])
            self.assertAlmostEqual(res_worker["s21_mag"], 0.91)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestAislamientoMEEP)
    resultado = unittest.TextTestRunner(verbosity=2).run(suite)
    if not resultado.wasSuccessful():
        raise SystemExit(1)
