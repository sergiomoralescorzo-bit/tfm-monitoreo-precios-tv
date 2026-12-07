# -*- coding: utf-8 -*-
"""Métricas de validación (fase 6 de la metodología) sobre plata y oro del lago.

Dos pasos, porque el entorno local (Python 3.14) no tiene Spark y la imagen del medallón no tiene az login:

    1. bajar    (equipo local, con az login): copia plata/ y oro/ del lago a una carpeta y anota las
                rutas de evidencia de bronce (para medir la trazabilidad).
                python -m src.validacion.metricas bajar --lago <carpeta>
    2. calcular (imagen tfm-medallon, Spark 3.4 + Delta 2.4): calcula las métricas y escribe el informe.
                docker run --rm -v "<proyecto>:/app" -v "<carpeta>:/lago" --entrypoint python \
                    <imagen tfm-medallon> -m src.validacion.metricas calcular --lago /lago \
                    --salida /app/data/validacion [--muestra 12] [--hasta 20261130]
    3. cifras   (misma imagen): cifras descriptivas de la serie con corte en --hasta (cifras_memoria.json).
                ... -m src.validacion.metricas cifras --lago /lago --salida /app/data/validacion --hasta 20261130

Métricas automáticas, con sus metas:
    completitud      registros con identificador, precio, título y fecha / registros con datos  ≥ 90 %
    cobertura        fichas con datos / (fichas descubiertas − retiradas)                         ≥ 90 %
    emparejamiento   (a) ofertas emparejadas / ofertas con stock (definición del informe de captura)
                     (b) productos en ≥2 cadenas / (esos + productos que la regla no unió)       ≥ 80 %
    identificación   hipótesis 1, en censo y automática: unidos consistentes en marca, pulgadas y
                     referencia / (unidos + productos que una búsqueda sin GTIN halla sin unir)   ≥ 80 %
    precisión        unidos consistentes / unidos                                                ≥ 80 %
                     (las dos, también tras la revisión: un unido con el mismo GTIN válido es correcto)
    tiempo           duración de pl_orquestador_diario, captura + medallón (RNF-01)            < 150 min
    duplicados y trazabilidad (RNF-04 y RNF-05)
    precios atípicos (control de calidad, ver src/validacion/reglas.py)
La exactitud de precio y la reducción de esfuerzo se miden a mano: `--muestra N` deja una muestra
aleatoria de N ofertas por tienda del último día, para contrastarla a mano con el sitio.
"""
import argparse
import csv
import json
import logging
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from src.validacion import reglas

log = logging.getLogger("validacion")

# La canalización del medallón tuvo antes el nombre pl_medallon_semanal. Se aceptan los dos nombres para
# que el tiempo de proceso cubra toda la serie.
PIPELINES_MEDALLON = ("pl_medallon_diario", "pl_medallon_semanal")
ORQUESTADOR = "pl_orquestador_diario"   # encadena captura y medallón

CAPAS = ["plata", "oro"]
EVIDENCIA = "validacion/rutas_bronce.txt"
PIPELINES = "validacion/pipelines_synapse.json"
METAS = {"completitud": 0.90, "cobertura": 0.90, "emparejamiento": 0.80, "identificacion": 0.80,
         "precision": 0.80, "tiempo_min": 150}


# --------------------------------------------------------------------------- paso 1: bajar

def bajar(destino, raiz: Path, sitios: list[str], synapse: bool = True) -> dict:
    """Copia plata/ y oro/, lista las respuestas de bronce (no baja la evidencia en sí) y guarda las
    corridas de las pipelines de Synapse."""
    from src.nube import lago
    raiz = Path(raiz)
    remotos = {}
    for capa in CAPAS:
        remotos |= destino.listar(capa)
    for remota in sorted(remotos):
        ruta = raiz / remota
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_bytes(destino.bajar(remota))
    evidencia = sorted(r for s in sitios for r in destino.listar(f"{lago.ATERRIZAJE}/{s}/capturas"))
    (raiz / EVIDENCIA).parent.mkdir(parents=True, exist_ok=True)
    (raiz / EVIDENCIA).write_text("\n".join(evidencia), encoding="utf-8")
    corridas = pipelines_synapse() if synapse else []
    (raiz / PIPELINES).write_text(json.dumps(corridas, indent=1), encoding="utf-8")
    return {"archivos": len(remotos), "bytes": sum(remotos.values()), "evidencia": len(evidencia),
            "corridas_synapse": len(corridas)}


def pipelines_synapse(espacio: str = "syn-tfm-webscraping", desde: str = "2026-10-01T00:00:00Z") -> list[dict]:
    """Corridas de captura y medallón en Synapse (duración de punta a punta en Azure), con la CLI de Azure."""
    import shutil
    import subprocess
    from datetime import timedelta, timezone
    az = shutil.which("az") or r"C:\Program Files\Microsoft SDKs\Azure\CLI2\wbin\az.cmd"
    hasta = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = [az, "synapse", "pipeline-run", "query-by-workspace", "--workspace-name", espacio,
            "--last-updated-after", desde, "--last-updated-before", hasta, "-o", "json"]
    nombres = ("pl_captura_diaria", ORQUESTADOR) + PIPELINES_MEDALLON
    corridas, token = [], None
    while True:   # la API devuelve 100 corridas por página
        crudo = subprocess.run(base + (["--continuation-token", token] if token else []),
                               capture_output=True, check=True).stdout
        try:
            pagina = json.loads(crudo.decode("utf-8"))
        except UnicodeDecodeError:   # en Windows la CLI escribe en la página de códigos del sistema
            pagina = json.loads(crudo.decode("cp1252"))
        corridas += [{"pipeline": r["pipelineName"], "estado": r["status"], "inicio_utc": r["runStart"],
                      "minutos": round((r.get("durationInMs") or 0) / 60000, 1), "run_id": r["runId"]}
                     for r in pagina.get("value", []) if r["pipelineName"] in nombres]
        token = pagina.get("continuationToken")
        if not token:
            return sorted(corridas, key=lambda c: c["inicio_utc"] or "")


# --------------------------------------------------------------------------- paso 2: calcular (Spark)

def _filas(df) -> list[dict]:
    """Filas de un DataFrame como lista de diccionarios."""
    return [r.asDict() for r in df.collect()]


def _pct(a, b):
    """Proporción a/b con cuatro decimales, o None si b es cero."""
    return round(a / b, 4) if b else None


def ultima_corrida(ofertas):
    """Ofertas de la última corrida de cada sitio y día (como el informe de captura y oro)."""
    from pyspark.sql import functions as F
    ultima = ofertas.groupBy("sitio", "fecha_col").agg(F.max("id_ejecucion").alias("id_ejecucion"))
    return ofertas.join(ultima, ["sitio", "fecha_col", "id_ejecucion"])


def completitud(ofertas) -> list[dict]:
    """Completitud por día y sitio sobre la última corrida: registros con identificador, precio, título y fecha."""
    from pyspark.sql import functions as F
    con_datos = ultima_corrida(ofertas).filter(F.col("estado_extraccion").isin("OK", "SIN_STOCK"))
    completo = F.col("completo") & F.col("fecha_captura_utc").isNotNull()
    df = (con_datos.groupBy("fecha_col", "sitio")
          .agg(F.count("*").alias("registros"), F.sum(completo.cast("int")).alias("completos"))
          .orderBy("fecha_col", "sitio"))
    return [{**f, "fecha": str(f.pop("fecha_col")), "pct": _pct(f["completos"], f["registros"])} for f in _filas(df)]


def cobertura(ejecuciones, ofertas) -> list[dict]:
    """Fichas (URL distintas) con datos / fichas que siguen publicadas (descubiertas menos retiradas). Las
    descubiertas que no se alcanzaron a consultar cuentan como faltantes. Se cuentan fichas y no registros
    porque una ficha puede traer varias ofertas (vendedores), como en Jumbo."""
    from pyspark.sql import Window
    from pyspark.sql import functions as F
    ventana = Window.partitionBy("sitio", "fecha_col").orderBy(F.col("id_ejecucion").desc())
    fichas = (ofertas.filter(F.col("estado_extraccion").isin("OK", "SIN_STOCK"))
              .groupBy("sitio", "id_ejecucion").agg(F.countDistinct("url").alias("con_datos")))
    df = (ejecuciones.withColumn("_n", F.row_number().over(ventana)).filter("_n = 1")
          .join(fichas, ["sitio", "id_ejecucion"], "left")
          .select("fecha_col", "sitio", "id_ejecucion", "modo", "estado", "descubiertos", "consultados",
                  "no_encontrados", "errores", "bloqueados", F.coalesce("con_datos", F.lit(0)).alias("con_datos"))
          .orderBy("fecha_col", "sitio"))
    salida = []
    for f in _filas(df):
        vigentes = (f["descubiertos"] or f["consultados"] or 0) - (f["no_encontrados"] or 0)
        salida.append({**f, "fecha": str(f.pop("fecha_col")), "vigentes": vigentes,
                       "pct": _pct(f["con_datos"], vigentes)})
    return salida


def emparejamiento(ofertas, kpi_calidad) -> tuple[list[dict], list[dict], list[dict]]:
    """(resumen por día, productos que la regla no unió, fallos de la identificación). Alkosto y Ktronix
    son la misma cadena. Los atributos y el título son los que publicó cada tienda en su oferta."""
    from pyspark.sql import functions as F
    from src.medallon.oro import TIENDAS
    cadena = {sitio: c for _, sitio, _, c in TIENDAS}
    ofertas_dia = {str(f["fecha_key"]): f for f in _filas(
        kpi_calidad.groupBy("fecha_key").agg(F.sum("emparejadas").alias("emparejadas"),
                                             F.sum("ofertas_con_stock").alias("ofertas_con_stock")))}
    productos = _filas(ultima_corrida(ofertas).filter("comparable AND disponible")
                       .select("fecha_col", "producto_key", "sitio", "marca", "pulgadas", "referencia", "titulo")
                       .distinct())
    por_dia = defaultdict(list)
    for p in productos:
        por_dia[str(p["fecha_col"])].append({**p, "cadena": cadena.get(p["sitio"], p["sitio"])})

    resumen, perdidos, fallos = [], [], []
    for fecha in sorted(por_dia):
        filas = por_dia[fecha]
        cadenas = defaultdict(set)
        for p in filas:
            cadenas[p["producto_key"]].add(p["cadena"])
        en_varias = sum(len(c) >= 2 for c in cadenas.values())
        faltan = reglas.pares_perdidos(filas)
        no_unidos = len({f["clave"] for f in faltan})   # cada clave es un producto real que la regla separó
        perdidos += [{"fecha": fecha, **f} for f in faltan]
        o = ofertas_dia.get(fecha.replace("-", ""), {})
        ident, detalle = reglas.identificacion(filas)
        fallos += [{"fecha": fecha, **d} for d in detalle]
        resumen.append({**ident, "fecha": fecha, "productos": len(cadenas), "en_2_o_mas_cadenas": en_varias,
                        "no_unidos": no_unidos, "pct_productos": _pct(en_varias, en_varias + no_unidos),
                        "ofertas_con_stock": o.get("ofertas_con_stock"), "ofertas_emparejadas": o.get("emparejadas"),
                        "pct_ofertas": _pct(o.get("emparejadas") or 0, o.get("ofertas_con_stock") or 0)})
    return resumen, perdidos, fallos


def tiempos(ejecuciones, carpeta_medallon: Path) -> tuple[list[dict], list[dict]]:
    """(capturas por corrida, corridas del medallón). La captura corre los sitios en paralelo."""
    from pyspark.sql import functions as F
    df = (ejecuciones.groupBy("id_ejecucion")
          .agg(F.min("inicio").alias("inicio"), F.max("fin").alias("fin"), F.first("modo").alias("modo"),
               F.countDistinct("sitio").alias("sitios"), F.max("duracion_s").alias("sitio_mas_lento_s"))
          .orderBy("id_ejecucion"))
    capturas = []
    for f in _filas(df):
        capturas.append({**f, "inicio": str(f["inicio"]), "fin": str(f["fin"]),
                         "minutos": round((f["fin"] - f["inicio"]).total_seconds() / 60, 1)})
    medallon = []
    for ruta in sorted(Path(carpeta_medallon).glob("medallon_*.json")):
        r = json.loads(ruta.read_text(encoding="utf-8"))
        ini, fin = (datetime.fromisoformat(r[k]) for k in ("inicio_utc", "fin_utc"))
        medallon.append({"archivo": ruta.name, "inicio_utc": r["inicio_utc"],
                         "minutos": round((fin - ini).total_seconds() / 60, 1),
                         "spark_s": r.get("medallon", {}).get("_segundos")})
    return capturas, medallon


def atipicos(fact, tiendas, productos) -> list[dict]:
    """Aplica `src.medallon.atipicos` a fact_precio_diario (última captura del día). Se recalcula aquí,
    y no se lee la columna de plata, para validar también datos de antes de que existiera."""
    from pyspark.sql import functions as F
    from src.medallon import atipicos as reglas_precio
    filas = _filas(fact.join(tiendas.select("tienda_key", "sitio", "cadena"), "tienda_key")
                   .join(productos.select("producto_key", "descripcion"), "producto_key", "left")
                   .select(F.col("fecha_key").alias("fecha"), "producto_key", "sitio", "cadena", "precio_lista",
                           "precio_venta", "metodo_emparejamiento", "disponible", "url", "descripcion"))
    return [{**f, "motivos": f.pop("motivos_atipico")} for f in reglas_precio.marcar(filas) if f["motivos_atipico"]]


def control_hechos(fact, evidencia: set[str]) -> dict:
    """Duplicados y trazabilidad de fact_precio_diario: filas repetidas y rutas de evidencia que existen en el lago."""
    from pyspark.sql import functions as F
    total = fact.count()
    distintos = fact.select("fecha_key", "producto_key", "tienda_key").distinct().count()
    rutas = [r["ruta_bronze"] for r in fact.select("ruta_bronze").collect()]
    con_ruta = sum(1 for r in rutas if r)
    en_lago = sum(1 for r in rutas if r in evidencia) if evidencia else None
    dias = fact.agg(F.min("fecha_key"), F.max("fecha_key"), F.countDistinct("fecha_key")).first()
    return {"filas": total, "duplicados": total - distintos, "con_ruta_bronze": con_ruta,
            "ruta_existe_en_lago": en_lago, "pct_trazables": _pct(en_lago or 0, total) if evidencia else None,
            "primer_dia": dias[0], "ultimo_dia": dias[1], "dias": dias[2]}


def muestra_exactitud(fact, tiendas, productos, por_tienda: int) -> list[dict]:
    """Muestra estratificada de ofertas con existencias del último día, para contrastar a mano con cada sitio."""
    from pyspark.sql import functions as F
    ultimo = fact.agg(F.max("fecha_key")).first()[0]
    filas = _filas(fact.filter((F.col("fecha_key") == ultimo) & F.col("disponible"))
                   .join(tiendas.select("tienda_key", "sitio", "tienda"), "tienda_key")
                   .join(productos.select("producto_key", "descripcion", "marca", "pulgadas", "referencia"), "producto_key", "left")
                   .select("fecha_key", "tienda", "sitio", "producto_key", "descripcion", "marca", "pulgadas", "referencia",
                           "precio_venta", "precio_lista", "fecha_captura_utc", "url"))
    elegidas = reglas.muestra_estratificada(filas, por_tienda, semilla=int(ultimo))
    return [{"n": i, **{k: (str(v) if k == "fecha_captura_utc" else v) for k, v in f.items()},
             "precio_observado": "", "fecha_hora_revision": "", "coincide_S_N": "", "observacion": ""}
            for i, f in enumerate(elegidas, 1)]


def calcular(spark, raiz: Path, muestra: int = 0, hasta: int | None = None) -> dict:
    """`hasta` (AAAAMMDD) deja fuera los días posteriores al corte."""
    from pyspark.sql import functions as F
    from src.medallon.rutas import Rutas
    raiz = Path(raiz)
    rutas = Rutas(raiz.as_posix())
    leer = lambda ruta: spark.read.format("delta").load(ruta)
    corte = datetime.strptime(str(hasta), "%Y%m%d").date() if hasta else None
    hasta_dia = (lambda df: df.filter(F.col("fecha_col") <= F.lit(corte))) if corte else (lambda df: df)
    hasta_key = (lambda df: df.filter(F.col("fecha_key") <= hasta)) if corte else (lambda df: df)
    ofertas = hasta_dia(leer(rutas.plata("precios/ofertas"))).cache()
    ejecuciones = hasta_dia(leer(rutas.plata("control/ejecuciones")))
    fact = hasta_key(leer(rutas.oro("hechos/fact_precio_diario"))).cache()
    tiendas = leer(rutas.oro("dimensiones/dim_tienda"))
    productos = leer(rutas.oro("dimensiones/dim_producto"))
    evidencia = set((raiz / EVIDENCIA).read_text(encoding="utf-8").split("\n")) if (raiz / EVIDENCIA).exists() else set()

    empar, perdidos, fallos = emparejamiento(ofertas, hasta_key(leer(rutas.oro("kpis/kpi_calidad_captura"))))
    capturas, medallon = tiempos(ejecuciones, raiz / "plata" / "control" / "medallon")
    pipelines = json.loads((raiz / PIPELINES).read_text(encoding="utf-8")) if (raiz / PIPELINES).exists() else []
    if corte:
        limite = corte.isoformat()
        medallon = [m for m in medallon if m["inicio_utc"][:10] <= limite]
        pipelines = [p for p in pipelines if (p["inicio_utc"] or "")[:10] <= limite]
    resultado = {
        "completitud": completitud(ofertas),
        "cobertura": cobertura(ejecuciones, ofertas),
        "emparejamiento": empar,
        "no_unidos": perdidos,
        "fallos_identificacion": fallos,
        "capturas": capturas,
        "medallon": medallon,
        "hechos": control_hechos(fact, evidencia),
        "atipicos": atipicos(fact, tiendas, productos),
        "pipelines": pipelines,
    }
    if muestra:
        resultado["muestra"] = muestra_exactitud(fact, tiendas, productos, muestra)
    fact.unpersist()
    ofertas.unpersist()
    return resultado


# --------------------------------------------------------------------------- cifras descriptivas (Spark)

BLACK_FRIDAY = (20261123, 20261129)   # semana del Black Friday
LINEA_BASE = (20261116, 20261122)     # la semana anterior


def _leer(spark, lago: Path, ruta: str):
    """Tabla Delta de la copia local del lago."""
    return spark.read.format("delta").load(f"{Path(lago).as_posix()}/{ruta}")


def cifras(spark, lago: Path, hasta: int) -> dict:
    """Cifras descriptivas de la serie con corte en `hasta`: días con datos, ofertas con existencias, estados de
    ejecución, brecha entre cadenas, cadena más barata, detector por cadena (semana del Black Friday frente a la
    semana anterior), cambio de precio de los productos comparables y eventos comerciales."""
    from pyspark.sql import functions as F
    BF, BASE = BLACK_FRIDAY, LINEA_BASE
    tiendas = _leer(spark, lago, "oro/dimensiones/dim_tienda")
    fact = _leer(spark, lago, "oro/hechos/fact_precio_diario").filter(F.col("fecha_key") <= hasta) \
        .join(F.broadcast(tiendas.select("tienda_key", "sitio", "cadena")), "tienda_key")
    brecha = _leer(spark, lago, "oro/kpis/kpi_brecha_precio").filter(F.col("fecha_key") <= hasta)
    ejec = _leer(spark, lago, "oro/hechos/fact_ejecucion").filter(F.col("fecha_key") <= hasta) \
        .join(F.broadcast(tiendas.select("tienda_key", "sitio")), "tienda_key")
    out = {"corte": hasta, "bf": BF, "base": BASE}

    # Serie
    out["dias_con_datos"] = fact.select("fecha_key").distinct().count()
    out["dias_por_sitio"] = {r["sitio"]: r["n"] for r in _filas(
        fact.groupBy("sitio").agg(F.countDistinct("fecha_key").alias("n")))}
    out["filas_fact"] = fact.count()
    out["productos_distintos"] = fact.select("producto_key").distinct().count()
    stock_dia = fact.filter("disponible").groupBy("fecha_key").count()
    out["ofertas_stock_dia"] = _filas(stock_dia.agg(F.avg("count").alias("media"), F.min("count").alias("min"),
                                                   F.max("count").alias("max")))[0]
    out["ofertas_stock_dia_por_sitio"] = {r["sitio"]: round(r["m"], 1) for r in _filas(
        fact.filter("disponible").groupBy("sitio", "fecha_key").count().groupBy("sitio")
        .agg(F.avg("count").alias("m")))}
    # Estados de ejecución no exitosos (última por sitio y día)
    out["ejecuciones_no_exitosas"] = _filas(
        ejec.filter("estado <> 'EXITOSA'").select("fecha_key", "sitio", "estado", "consultados", "ok",
                                                  "sin_stock", "errores", "bloqueados", "duracion_s")
        .orderBy("fecha_key", "sitio"))
    out["ejecuciones_por_estado"] = {r["estado"]: r["count"] for r in _filas(ejec.groupBy("estado").count())}

    # Brecha entre cadenas
    surtido = fact.filter("disponible").groupBy("fecha_key").agg(F.countDistinct("producto_key").alias("surtido"))
    comp = brecha.groupBy("fecha_key").agg(F.count("*").alias("comparables"),
                                           F.avg("brecha_pct").alias("brecha_media"))
    d = comp.join(surtido, "fecha_key").withColumn("pct", F.col("comparables") / F.col("surtido"))
    out["comparables_dia"] = _filas(d.agg(F.min("comparables").alias("min"), F.max("comparables").alias("max"),
                                         F.avg("comparables").alias("media"), F.min("pct").alias("pct_min"),
                                         F.max("pct").alias("pct_max"), F.avg("brecha_media").alias("media_de_medias"),
                                         F.min("brecha_media").alias("media_dia_min"),
                                         F.max("brecha_media").alias("media_dia_max")))[0]
    out["comparables_distintos"] = brecha.select("producto_key").distinct().count()
    out["brecha_filas"] = _filas(brecha.agg(F.count("*").alias("n"), F.avg("brecha_pct").alias("media"),
                                           F.expr("percentile_approx(brecha_pct, 0.5, 10000)").alias("mediana"),
                                           F.expr("percentile_approx(brecha_pct, 0.9, 10000)").alias("p90")))[0]
    tot = brecha.count()
    out["cadena_mas_barata"] = {r["cadena_mas_barata"]: round(r["count"] / tot, 4) for r in _filas(
        brecha.groupBy("cadena_mas_barata").count())}
    out["brecha_por_ncadenas"] = {r["n_cadenas"]: r["count"] for r in _filas(brecha.groupBy("n_cadenas").count())}

    # Detector por cadena y periodo
    def periodo(rango):
        """Filtro de fecha_key dentro de un rango (desde, hasta)."""
        return F.col("fecha_key").between(*rango)
    evalu = fact.filter("descuento_respaldado IS NOT NULL")
    for nombre, rango in (("bf", BF), ("base", BASE)):
        p = fact.filter(periodo(rango))
        e = evalu.filter(periodo(rango))
        g = (e.groupBy("cadena").agg(
                F.count("*").alias("evaluables"),
                F.avg(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas_pct"),
                F.sum(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas"),
                F.avg("descuento_pct").alias("anunciado_medio"),
                F.avg("descuento_respaldado").alias("respaldado_medio"),
                F.sum((F.col("descuento_respaldado") >= 0.05).cast("int")).alias("rebaja_real_5"),
                F.countDistinct(F.when(F.col("descuento_respaldado") >= 0.05,
                                       F.concat_ws("|", "producto_key", "tienda_key"))).alias("ofertas_rebaja_real")))
        out[f"detector_{nombre}"] = _filas(g.orderBy("cadena"))
        out[f"detector_{nombre}_total"] = _filas(e.agg(
            F.count("*").alias("evaluables"), F.avg(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas_pct"),
            F.sum(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas"),
            F.avg("descuento_pct").alias("anunciado_medio"), F.avg("descuento_respaldado").alias("respaldado_medio"),
            F.sum((F.col("descuento_respaldado") >= 0.05).cast("int")).alias("rebaja_real_5")))[0]
        # nulos: con stock y descuento anunciado, pero sin 20 días observados
        nul = p.filter("disponible AND descuento_pct IS NOT NULL AND descuento_respaldado IS NULL")
        out[f"detector_{nombre}_nulos"] = {r["cadena"]: r["count"] for r in _filas(nul.groupBy("cadena").count())}
        out[f"detector_{nombre}_ofertas_dia"] = _filas(
            e.groupBy("fecha_key").agg(F.count("*").alias("evaluables"),
                                       F.sum(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas"),
                                       F.sum((F.col("descuento_respaldado") >= 0.05).cast("int")).alias("rebaja5"))
            .orderBy("fecha_key"))
    out["detector_primer_dia"] = _filas(evalu.groupBy("fecha_key").agg(
        F.count("*").alias("evaluables"), F.sum(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas"))
        .orderBy("fecha_key").limit(3))
    out["detector_periodo_total"] = _filas(evalu.agg(
        F.count("*").alias("evaluables"), F.avg(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas_pct"),
        F.min("fecha_key").alias("desde")))[0]

    # Precio de los comparables: BF frente a base, por producto presente en ambos periodos (precio mínimo)
    pb = brecha.filter(periodo(BASE)).groupBy("producto_key").agg(F.avg("precio_min").alias("p0"))
    pf = brecha.filter(periodo(BF)).groupBy("producto_key").agg(F.avg("precio_min").alias("p1"))
    par = pb.join(pf, "producto_key")
    out["precio_comparables"] = _filas(par.agg(
        F.count("*").alias("productos"), F.sum("p0").alias("s0"), F.sum("p1").alias("s1"),
        F.avg(F.col("p1") / F.col("p0") - 1).alias("cambio_medio"),
        F.expr("percentile_approx(p1/p0 - 1, 0.5, 10000)").alias("cambio_mediana"),
        F.sum((F.col("p1") < F.col("p0") * 0.95).cast("int")).alias("bajaron_5"),
        F.sum((F.col("p1") > F.col("p0") * 1.05).cast("int")).alias("subieron_5")))[0]
    for nombre, rango in (("bf", BF), ("base", BASE)):
        out[f"brecha_{nombre}"] = _filas(brecha.filter(periodo(rango)).agg(
            F.count("*").alias("n"), F.avg("brecha_pct").alias("media"),
            F.expr("percentile_approx(brecha_pct, 0.5, 10000)").alias("mediana")))[0]

    # Eventos comerciales
    try:
        ev = _leer(spark, lago, "oro/hechos/fact_evento_comercial").filter(F.col("fecha_key") <= hasta)
        out["eventos_por_tipo"] = {r["tipo_evento"]: r["count"] for r in _filas(ev.groupBy("tipo_evento").count())}
        out["eventos_bf_base"] = {n: {r["tipo_evento"]: r["count"] for r in _filas(
            ev.filter(periodo(rg)).groupBy("tipo_evento").count())} for n, rg in (("bf", BF), ("base", BASE))}
    except Exception as exc:  # noqa: BLE001
        out["eventos_error"] = str(exc)[:300]
    return out


# --------------------------------------------------------------------------- informe

def _tabla(filas: list[dict], columnas: list[str]) -> str:
    """Tabla en Markdown. Las proporciones se muestran como porcentaje."""
    def celda(c, v):
        """Texto de una celda."""
        if v is None:
            return ""
        if isinstance(v, float) and (c.startswith("pct") or c == "valor"):   # proporciones -> porcentaje
            return f"{v * 100:.1f} %".replace(".", ",")
        return str(v)
    lineas = ["| " + " | ".join(columnas) + " |", "|" + "---|" * len(columnas)]
    lineas += ["| " + " | ".join(celda(c, f.get(c)) for c in columnas) + " |" for f in filas]
    return "\n".join(lineas)


def _total(filas: list[dict], num: str, den: str):
    """Proporción total sumando numerador y denominador de todas las filas."""
    return _pct(sum(f[num] or 0 for f in filas), sum(f[den] or 0 for f in filas))


def resumen_metas(r: dict) -> list[dict]:
    """Una fila por métrica con el valor global y si cumple la meta."""
    # Tiempo: la corrida exitosa más larga de pl_orquestador_diario, que mide de punta a punta la captura y
    # el medallón del mismo día (incluye arrancar los contenedores y subir al lago). Sin orquestador, la
    # captura más larga más el medallón más largo; sin Synapse, el registro de ejecuciones.
    exitosas = [p for p in r.get("pipelines", []) if p["estado"] == "Succeeded"]
    orq = [p["minutos"] for p in exitosas if p["pipeline"] == ORQUESTADOR]
    cap = [p["minutos"] for p in exitosas if p["pipeline"] == "pl_captura_diaria"]
    med = [p["minutos"] for p in exitosas if p["pipeline"] in PIPELINES_MEDALLON]
    if not cap:
        cap = [c["minutos"] for c in r["capturas"] if c["sitios"] >= 5]
        med = [m["minutos"] for m in r["medallon"]]
    tiempo = (max(orq), 0) if orq else (max(cap) if cap else None, max(med) if med else None)
    empar = r["emparejamiento"]
    filas = [
        ("Completitud (RNF-02)", _total(r["completitud"], "completos", "registros"), METAS["completitud"]),
        ("Cobertura (RNF-03)", _total(r["cobertura"], "con_datos", "vigentes"), METAS["cobertura"]),
        ("Emparejamiento por ofertas", _total(empar, "ofertas_emparejadas", "ofertas_con_stock"),
         METAS["emparejamiento"]),
        ("Emparejamiento por productos",
         _pct(sum(e["en_2_o_mas_cadenas"] for e in empar), sum(e["en_2_o_mas_cadenas"] + e["no_unidos"] for e in empar)),
         METAS["emparejamiento"]),
    ]
    if empar and "unidos" in empar[0]:   # hipótesis 1
        correctos = sum(e["unidos_consistentes"] for e in empar)
        filas += [
            ("Identificación correcta (H1)",
             _pct(correctos, sum(e["unidos"] + e["no_unidos_candidatos"] for e in empar)), METAS["identificacion"]),
            ("Precisión del emparejamiento", _pct(correctos, sum(e["unidos"] for e in empar)), METAS["precision"]),
        ]
        if "unidos_correctos_revision" in empar[0]:
            revisados = sum(e["unidos_correctos_revision"] for e in empar)
            filas += [
                ("Identificación correcta (H1), tras la revisión",
                 _pct(revisados, sum(e["unidos"] + e["no_unidos_candidatos"] for e in empar)), METAS["identificacion"]),
                ("Precisión del emparejamiento, tras la revisión",
                 _pct(revisados, sum(e["unidos"] for e in empar)), METAS["precision"]),
            ]
    salida = [{"metrica": n, "valor": v, "meta": f"≥ {m * 100:.0f} %", "cumple": "Sí" if v is not None and v >= m else "No"}
              for n, v, m in filas]
    if tiempo[0] is not None:
        total = tiempo[0] + (tiempo[1] or 0)
        salida.append({"metrica": "Tiempo captura + medallón (RNF-01), peor caso", "valor": f"{total:.1f} min".replace(".", ","),
                       "meta": f"< {METAS['tiempo_min']} min", "cumple": "Sí" if total < METAS["tiempo_min"] else "No"})
    h = r["hechos"]
    salida.append({"metrica": "Duplicados en fact_precio_diario (RNF-04)", "valor": str(h["duplicados"]), "meta": "0",
                   "cumple": "Sí" if h["duplicados"] == 0 else "No"})
    if h["pct_trazables"] is not None:
        salida.append({"metrica": "Trazabilidad a bronce (RNF-05)", "valor": h["pct_trazables"], "meta": "100 %",
                       "cumple": "Sí" if h["ruta_existe_en_lago"] == h["filas"] else "No"})
    return salida


def informe(r: dict) -> str:
    """Informe en Markdown con el resumen frente a las metas y el detalle de cada métrica."""
    h = r["hechos"]
    conteo = defaultdict(int)
    for a in r["atipicos"]:
        for m in a["motivos"].split(","):
            conteo[m] += 1
    partes = [
        f"# Validación — datos del {h['primer_dia']} al {h['ultimo_dia']} ({h['dias']} días)",
        f"Generado el {datetime.now().strftime('%Y-%m-%d %H:%M')} con `python -m src.validacion.metricas`.",
        "## Resumen frente a las metas",
        _tabla(resumen_metas(r), ["metrica", "valor", "meta", "cumple"]),
        "## Completitud por sitio y día (última corrida)",
        _tabla(r["completitud"], ["fecha", "sitio", "registros", "completos", "pct"]),
        "## Cobertura por sitio y día (última corrida)",
        _tabla(r["cobertura"], ["fecha", "sitio", "modo", "estado", "descubiertos", "consultados",
                                "no_encontrados", "vigentes", "con_datos", "errores", "bloqueados", "pct"]),
        "## Emparejamiento por día",
        _tabla(r["emparejamiento"], ["fecha", "productos", "en_2_o_mas_cadenas", "no_unidos", "pct_productos",
                                     "ofertas_con_stock", "ofertas_emparejadas", "pct_ofertas"]),
        "`no_unidos`: productos reales que la regla dejó separados (misma marca, pulgadas y referencia "
        "normalizada en dos cadenas, con GTIN distinto). El detalle está en `no_unidos.csv`.",
        "## Identificación correcta y precisión del emparejamiento (hipótesis 1)",
        _tabla(r["emparejamiento"], ["fecha", "unidos", "unidos_consistentes", "no_unidos_candidatos",
                                     "pct_identificacion", "pct_precision", "unidos_correctos_revision",
                                     "pct_identificacion_revisada", "pct_precision_revisada"]),
        "Censo de cada día, sin muestra manual. `unidos`: productos con ofertas de dos o más cadenas. "
        "`unidos_consistentes`: sus ofertas no se contradicen en marca, pulgadas ni referencia normalizada "
        "(un atributo que la tienda no publicó no cuenta como contradicción). `no_unidos_candidatos`: "
        "productos que una búsqueda independiente del GTIN encuentra en dos o más cadenas sin unir (misma "
        "marca, pulgadas y referencia compatible, o título muy similar si falta la referencia); cuentan como "
        "fallos. Identificación = consistentes / (unidos + no unidos). Precisión = consistentes / unidos. "
        "Tras la revisión, un unido inconsistente cuenta como correcto si su clave es un GTIN válido (el mismo "
        "artículo con la referencia escrita de otra forma en cada tienda), según el criterio de aceptación "
        "de 3.3.2. El detalle está en `fallos_identificacion.csv` (columna `gtin_valido`).",
        "## Tiempos",
        _tabla(r["capturas"], ["id_ejecucion", "modo", "sitios", "inicio", "fin", "minutos", "sitio_mas_lento_s"]),
        _tabla(r["medallon"], ["archivo", "inicio_utc", "minutos", "spark_s"]) if r["medallon"] else
        "Sin resúmenes del medallón en plata/control/medallon.",
        "Pipelines de Synapse (de punta a punta en Azure; pl_orquestador_diario es la que cuenta para el RNF-01):",
        _tabla(r.get("pipelines", []), ["pipeline", "estado", "inicio_utc", "minutos", "run_id"]),
        "## Hechos: duplicados y trazabilidad",
        _tabla([h], ["filas", "duplicados", "con_ruta_bronze", "ruta_existe_en_lago", "pct_trazables"]),
        "## Precios atípicos (control de calidad)",
        f"{len(r['atipicos'])} de {h['filas']} filas de fact_precio_diario tienen al menos un motivo. "
        "El detalle está en `atipicos.csv`.",
        _tabla([{"motivo": m, "filas": n} for m, n in sorted(conteo.items())], ["motivo", "filas"]),
    ]
    return "\n\n".join(partes) + "\n"


def escribir_csv(ruta: Path, filas: list[dict]) -> None:
    """CSV con BOM y separador ; para abrirlo en Excel."""
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with open(ruta, "w", newline="", encoding="utf-8-sig") as f:   # BOM y ';' para abrirlo en Excel
        if not filas:
            return
        w = csv.DictWriter(f, fieldnames=list(filas[0]), delimiter=";")
        w.writeheader()
        w.writerows(filas)


def guardar(r: dict, salida: Path) -> Path:
    """Escribe metricas.json, los CSV de detalle, la muestra y el informe en la carpeta de salida."""
    salida = Path(salida)
    salida.mkdir(parents=True, exist_ok=True)
    (salida / "metricas.json").write_text(json.dumps(r, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    escribir_csv(salida / "no_unidos.csv", r["no_unidos"])
    escribir_csv(salida / "atipicos.csv", r["atipicos"])
    escribir_csv(salida / "fallos_identificacion.csv", r.get("fallos_identificacion", []))
    if r.get("muestra"):
        escribir_csv(salida / f"muestra_exactitud_{r['muestra'][0]['fecha_key']}.csv", r["muestra"])
    texto = informe(r)
    (salida / "informe_validacion.md").write_text(texto, encoding="utf-8")
    return salida / "informe_validacion.md"


def main(argv: list[str] | None = None) -> int:
    """Punto de entrada por consola: bajar la copia del lago, calcular las métricas o las cifras descriptivas."""
    from src.medallon.rutas import SITIOS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("accion", choices=["bajar", "calcular", "cifras"])
    ap.add_argument("--lago", required=True, help="carpeta con la copia local de plata/ y oro/")
    ap.add_argument("--salida", help="calcular: carpeta del informe (por defecto <lago>/validacion)")
    ap.add_argument("--muestra", type=int, default=0, help="calcular: ofertas por tienda para la muestra de exactitud")
    ap.add_argument("--hasta", type=int, help="calcular y cifras: último día incluido (AAAAMMDD), para un corte fijo")
    ap.add_argument("--lago-local", help="bajar: carpeta que reemplaza a ADLS (ensayo sin Azure)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("azure").setLevel(logging.WARNING)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if args.accion == "bajar":
        from src.nube import lago
        destino = lago.DestinoLocal(Path(args.lago_local)) if args.lago_local else lago.destino_desde_entorno()
        print(bajar(destino, Path(args.lago), SITIOS, synapse=not args.lago_local))
        return 0
    from src.nube.tarea_medallon import sesion_spark
    spark = sesion_spark()
    salida = Path(args.salida or Path(args.lago) / "validacion")
    try:
        if args.accion == "cifras":
            if not args.hasta:
                ap.error("cifras necesita --hasta")
            r = cifras(spark, Path(args.lago), args.hasta)
        else:
            r = calcular(spark, Path(args.lago), args.muestra, args.hasta)
    finally:
        spark.stop()
    if args.accion == "cifras":
        salida.mkdir(parents=True, exist_ok=True)
        (salida / "cifras_memoria.json").write_text(json.dumps(r, ensure_ascii=False, indent=1, default=str),
                                                    encoding="utf-8")
        print(json.dumps(r, ensure_ascii=False, default=str)[:4000])
        return 0
    ruta = guardar(r, salida)
    print(ruta.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
