# -*- coding: utf-8 -*-
"""Reproceso desde bronce: corrige tablas de productos ya capturadas con las respuestas guardadas, sin
pedir nada a los sitios. Se usa cuando se corrige un extractor.

Cada fila de la tabla de productos original se reconstruye así:
  - si tiene evidencia (`ruta_bronze`) y su estado salió del parseo (OK, SIN_STOCK, NO_ENCONTRADO o
    ERROR_PARSEO, sin un error HTTP), se vuelve a parsear con el código actual;
  - si no (errores HTTP, bloqueos, robots), se conserva tal cual.
Se mantienen `id_ejecucion` y las fechas de captura originales; la clasificación (alcance) se recalcula.
Las respuestas de VTEX traen varios vendedores en un archivo: se parsean una vez y dan todas sus filas.

En el lago no se borra ni se sobrescribe nada: la versión corregida queda junto a la original con un manifiesto.

    crudo/AAAA/MM/DD/productos_{sitio}_{ts}.csv        original (sin cambios)
    crudo/AAAA/MM/DD/productos_{sitio}_{ts}_r1.csv     versión 1, reconstruida con el extractor corregido
    reprocesos/reproceso_{ts}_r1.json                  motivo, origen, destino y cambios campo a campo

Conformidad carga las dos versiones (trazabilidad) y plata usa solo la última versión de cada archivo.
Si la reconstrucción no cambia nada frente a la última versión, no se escribe ninguna versión nueva.

Uso (sin --aplicar solo muestra lo que cambiaría):
    python -m src.nube.reproceso --sitios alkosto,ktronix --motivo "precios >= 10 M en notación científica"
    python -m src.nube.reproceso --sitios alkosto,ktronix --motivo "..." --aplicar
    python -m src.nube.reproceso ... --lago-local /lago        # ensayo sin Azure
"""
import argparse
import csv
import gzip
import io
import json
import logging
import re
import sys
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from src.extraccion import clasificacion
from src.extraccion.ejecutar import METODOS, cargar_config, csv_capturas, parsear_respuesta
from src.extraccion.modelos import EstadoExtraccion, RegistroCaptura
from src.extraccion.sitios.base import Contexto
from src.nube import lago

log = logging.getLogger("reproceso")

VERSION = re.compile(r"^(?P<base>.+/productos_[a-z]+_\d{8}_\d{6})(?:_r(?P<n>\d+))?\.csv$")
REPARSEABLES = {EstadoExtraccion.OK, EstadoExtraccion.SIN_STOCK, EstadoExtraccion.NO_ENCONTRADO,
                EstadoExtraccion.ERROR_PARSEO}
FECHAS = ("fecha_captura_utc", "fecha_captura_col")


def _reparseable(fila: dict) -> bool:
    """La fila tiene evidencia guardada y su estado salió del parseo, no de un error HTTP."""
    return (bool(fila.get("ruta_bronze")) and EstadoExtraccion(fila["estado_extraccion"]) in REPARSEABLES
            and not (fila.get("mensaje") or "").startswith("HTTP "))


def _sin_vacios(fila: dict) -> dict:
    """Quita los campos vacíos para que el modelo use sus valores por defecto."""
    return {k: v for k, v in fila.items() if v not in ("", None)}


def reprocesar(filas: list[dict], leer_evidencia: Callable[[str], str | None], sitio: str,
               fuente: dict) -> list[RegistroCaptura]:
    """Filas del CSV original -> registros reconstruidos con el extractor actual (mismo orden)."""
    salida: list[RegistroCaptura] = []
    vistas: set[str] = set()
    por_respuesta: dict[str, list[dict]] = {}
    for fila in filas:
        if _reparseable(fila):
            por_respuesta.setdefault(fila["ruta_bronze"], []).append(fila)
    for fila in filas:
        ruta = fila.get("ruta_bronze")
        if not _reparseable(fila):
            salida.append(RegistroCaptura(**_sin_vacios(fila)))
            continue
        if ruta in vistas:           # otra fila de la misma respuesta (VTEX con varios vendedores)
            continue
        vistas.add(ruta)
        texto = leer_evidencia(ruta)
        if texto is None:
            raise FileNotFoundError(f"No está la evidencia {ruta} de {fila['url']}")
        ctx = Contexto(fila["id_ejecucion"], sitio, fuente["cadena"], METODOS[fuente["tipo"]],
                       str(fuente["vendedor_propio"]))
        # Cada fila conserva su momento de captura (en VTEX, cada vendedor tiene el suyo).
        originales = {_clave(f): f for f in por_respuesta[ruta]}
        for r in parsear_respuesta(fuente["tipo"], texto, fila["url"], ctx, ruta):
            previa = originales.get(_clave(r.model_dump(mode="json")), fila)
            r = RegistroCaptura(**{**r.model_dump(), **{k: previa[k] for k in FECHAS}})
            salida.append(clasificacion.clasificar(r))
    return salida


def _texto(valor) -> str:
    """Valor como texto para comparar, con None como cadena vacía."""
    return "" if valor is None else str(valor)


def _clave(fila: dict) -> tuple:
    """Identifica una fila: la respuesta guardada y, dentro de ella, la oferta. Las fichas retiradas
    redirigen todas a la misma página, así que la URL sola no basta."""
    return tuple(_texto(fila.get(k)) for k in ("ruta_bronze", "url", "sku_tienda", "vendedor"))


def cambios(antes: list[dict], despues: list[RegistroCaptura]) -> list[dict]:
    """Diferencias campo a campo entre una versión del CSV y los registros reconstruidos."""
    previas = {}
    for f in antes:
        previas.setdefault(_clave(f), f)
    nuevas = [r.model_dump(mode="json") for r in despues]
    diferencias = []
    for f in nuevas:
        vieja = previas.pop(_clave(f), None)
        if vieja is None:
            diferencias.append({"url": f["url"], "ruta_bronze": _texto(f.get("ruta_bronze")), "campo": "(fila nueva)", "antes": "", "despues": f["sitio"]})
            continue
        for campo, valor in f.items():
            if _texto(valor) != _texto(vieja.get(campo)):
                diferencias.append({"url": f["url"], "ruta_bronze": _texto(f.get("ruta_bronze")), "campo": campo, "antes": _texto(vieja.get(campo)),
                                    "despues": _texto(valor)})
    for vieja in previas.values():
        diferencias.append({"url": vieja["url"], "ruta_bronze": vieja.get("ruta_bronze") or "",
                            "campo": "(fila eliminada)", "antes": vieja["sitio"], "despues": ""})
    return diferencias



def leer_csv(contenido: bytes) -> list[dict]:
    """Filas de una tabla de productos en CSV."""
    return list(csv.DictReader(io.StringIO(contenido.decode("utf-8-sig")), delimiter=";"))


def versiones(destino: lago.Destino, sitio: str, fecha: str | None = None) -> dict[str, list[tuple[int, str]]]:
    """Tablas de productos del sitio -> [(versión, ruta)], de la original (0) a la última."""
    prefijo = f"{lago.ATERRIZAJE}/{sitio}/crudo" + (f"/{fecha.replace('-', '/')}" if fecha else "")
    grupos: dict[str, list[tuple[int, str]]] = {}
    for ruta in destino.listar(prefijo):
        m = VERSION.match(ruta)
        if m:
            grupos.setdefault(m["base"], []).append((int(m["n"] or 0), ruta))
    return {base: sorted(v) for base, v in sorted(grupos.items())}


def lector_evidencia(destino: lago.Destino):
    """Función que lee del lago la respuesta guardada de una fila, o None si falta."""
    def leer(ruta_bronze: str) -> str | None:
        """Respuesta descomprimida de la ruta de bronce, o None si no está en el lago."""
        contenido = destino.bajar(lago.ruta_en_lago(ruta_bronze))
        return None if contenido is None else gzip.decompress(contenido).decode("utf-8")
    return leer


def reprocesar_sitio(destino: lago.Destino, sitio: str, fuente: dict, motivo: str, aplicar: bool,
                     fecha: str | None = None) -> list[dict]:
    """Reprocesa cada tabla de productos del sitio. Devuelve un resumen por tabla."""
    resumen = []
    for base, lista in versiones(destino, sitio, fecha).items():
        n_ultima, ultima = lista[-1]
        original = leer_csv(destino.bajar(lista[0][1]))
        registros = reprocesar(original, lector_evidencia(destino), sitio, fuente)
        diferencias = cambios(leer_csv(destino.bajar(ultima)), registros)
        fila = {"origen": lista[0][1], "ultima_version": n_ultima, "filas": len(registros),
                "filas_cambiadas": len({(d["ruta_bronze"], d["url"]) for d in diferencias}),
                "campos": dict(Counter(d["campo"] for d in diferencias))}
        if diferencias and aplicar:
            n = n_ultima + 1
            fila["destino"] = f"{base}_r{n}.csv"
            destino.subir(csv_capturas(registros).encode("utf-8-sig"), fila["destino"])
            manifiesto = {"fecha_reproceso_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "motivo": motivo, "version": n, "comparado_con": ultima, **fila, "cambios": diferencias}
            ts = base.rsplit("_", 2)[-2] + "_" + base.rsplit("_", 1)[-1]
            destino.subir(json.dumps(manifiesto, ensure_ascii=False, indent=1).encode("utf-8"),
                          f"{lago.ATERRIZAJE}/{sitio}/reprocesos/reproceso_{ts}_r{n}.json")
        resumen.append(fila)
    return resumen


def main(argv: list[str] | None = None) -> int:
    """Punto de entrada por consola. Sin --aplicar solo informa los cambios."""
    config = cargar_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sitios", required=True)
    ap.add_argument("--motivo", required=True, help="por qué se reprocesa (queda en el manifiesto)")
    ap.add_argument("--fecha", help="solo ese día (AAAA-MM-DD)")
    ap.add_argument("--aplicar", action="store_true", help="escribe las versiones nuevas; sin esto, solo informa")
    ap.add_argument("--lago-local", help="carpeta que reemplaza a ADLS (ensayo sin Azure)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("azure").setLevel(logging.WARNING)

    destino = lago.DestinoLocal(Path(args.lago_local)) if args.lago_local else lago.destino_desde_entorno()
    for sitio in [s.strip() for s in args.sitios.split(",") if s.strip()]:
        for fila in reprocesar_sitio(destino, sitio, config["fuentes"][sitio], args.motivo, args.aplicar, args.fecha):
            print(json.dumps({"sitio": sitio, **fila}, ensure_ascii=False))
    if not args.aplicar:
        print("Ensayo: no se escribió nada. Use --aplicar para guardar las versiones nuevas.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
