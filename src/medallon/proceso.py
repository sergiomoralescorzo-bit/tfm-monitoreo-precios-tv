# -*- coding: utf-8 -*-
"""Proceso del medallón: bronce/aterrizaje -> bronce/conformidad -> plata -> oro.

Lo ejecuta a diario el contenedor del medallón (src/nube/tarea_medallon.py). Las pruebas de tests_spark/
lo corren sobre una carpeta que imita al lago.
"""
import time

from pyspark.sql import SparkSession

from src.medallon import conformidad, oro, plata
from src.medallon.rutas import SITIOS, Rutas


def ejecutar(spark: SparkSession, base: str, sitios: list[str] = SITIOS) -> dict[str, dict[str, int]]:
    """Corre conformidad, plata y oro en orden y devuelve el resumen de cada paso con su duración en segundos."""
    spark.conf.set("spark.sql.session.timeZone", "UTC")
    rutas = Rutas(base)
    resumen = {}
    for nombre, paso in (("conformidad", conformidad.cargar), ("plata", plata.construir), ("oro", oro.construir)):
        t0 = time.monotonic()
        resumen[nombre] = paso(spark, rutas, sitios)
        resumen[nombre]["_segundos"] = round(time.monotonic() - t0)
        print(f"{nombre}: {resumen[nombre]}")
    return resumen
