# -*- coding: utf-8 -*-
"""Cifras descriptivas para la memoria (5.4 y 6.2) con corte a una fecha, leídas de oro y plata.

Corre en la imagen tfm-medallon (Spark 3.4 + Delta), sobre la carpeta que deja `metricas.py bajar`:

    docker run --rm -v "<proyecto>:/app" -v "<carpeta del lago>:/lago" -e PYTHONPATH=/app \
      --entrypoint python <imagen tfm-medallon> \
      -m src.validacion.cifras_memoria --lago /lago --salida /app/data/validacion/2026-11-30

Escribe cifras_memoria.json: días con datos, ofertas con existencias, estados de ejecución, brecha entre
cadenas, cadena más barata, detector por cadena (semana del Black Friday frente a la línea base) y cambio
de precio de los productos comparables.
"""
import argparse
import json
from pathlib import Path

from pyspark.sql import SparkSession, functions as F

BF = (20261123, 20261129)        # semana del Black Friday
BASE = (20261116, 20261122)      # línea base: la semana anterior


def leer(spark, lago, ruta):
    """Tabla Delta del lago local."""
    return spark.read.format("delta").load(f"{lago}/{ruta}")


def filas(df):
    """Filas de un DataFrame como lista de diccionarios."""
    return [r.asDict() for r in df.collect()]


def main():
    """Calcula las cifras con corte en --hasta y las escribe en cifras_memoria.json."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--lago", required=True)
    ap.add_argument("--salida", required=True)
    ap.add_argument("--hasta", type=int, default=20261130)
    a = ap.parse_args()
    spark = (SparkSession.builder.master("local[*]").appName("cifras")
             .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
             .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
             .config("spark.sql.shuffle.partitions", "8").getOrCreate())
    spark.sparkContext.setLogLevel("ERROR")
    L = a.lago
    tiendas = leer(spark, L, "oro/dimensiones/dim_tienda")
    fact = leer(spark, L, "oro/hechos/fact_precio_diario").filter(F.col("fecha_key") <= a.hasta) \
        .join(F.broadcast(tiendas.select("tienda_key", "sitio", "cadena")), "tienda_key")
    brecha = leer(spark, L, "oro/kpis/kpi_brecha_precio").filter(F.col("fecha_key") <= a.hasta)
    ejec = leer(spark, L, "oro/hechos/fact_ejecucion").filter(F.col("fecha_key") <= a.hasta) \
        .join(F.broadcast(tiendas.select("tienda_key", "sitio")), "tienda_key")
    out = {"corte": a.hasta, "bf": BF, "base": BASE}

    # Serie
    out["dias_con_datos"] = fact.select("fecha_key").distinct().count()
    out["dias_por_sitio"] = {r["sitio"]: r["n"] for r in filas(
        fact.groupBy("sitio").agg(F.countDistinct("fecha_key").alias("n")))}
    out["filas_fact"] = fact.count()
    out["productos_distintos"] = fact.select("producto_key").distinct().count()
    stock_dia = fact.filter("disponible").groupBy("fecha_key").count()
    out["ofertas_stock_dia"] = filas(stock_dia.agg(F.avg("count").alias("media"), F.min("count").alias("min"),
                                                   F.max("count").alias("max")))[0]
    out["ofertas_stock_dia_por_sitio"] = {r["sitio"]: round(r["m"], 1) for r in filas(
        fact.filter("disponible").groupBy("sitio", "fecha_key").count().groupBy("sitio")
        .agg(F.avg("count").alias("m")))}
    # Estados de ejecución no exitosos (última por sitio y día)
    out["ejecuciones_no_exitosas"] = filas(
        ejec.filter("estado <> 'EXITOSA'").select("fecha_key", "sitio", "estado", "consultados", "ok",
                                                  "sin_stock", "errores", "bloqueados", "duracion_s")
        .orderBy("fecha_key", "sitio"))
    out["ejecuciones_por_estado"] = {r["estado"]: r["count"] for r in filas(ejec.groupBy("estado").count())}

    # Brecha entre cadenas
    surtido = fact.filter("disponible").groupBy("fecha_key").agg(F.countDistinct("producto_key").alias("surtido"))
    comp = brecha.groupBy("fecha_key").agg(F.count("*").alias("comparables"),
                                           F.avg("brecha_pct").alias("brecha_media"))
    d = comp.join(surtido, "fecha_key").withColumn("pct", F.col("comparables") / F.col("surtido"))
    out["comparables_dia"] = filas(d.agg(F.min("comparables").alias("min"), F.max("comparables").alias("max"),
                                         F.avg("comparables").alias("media"), F.min("pct").alias("pct_min"),
                                         F.max("pct").alias("pct_max"), F.avg("brecha_media").alias("media_de_medias"),
                                         F.min("brecha_media").alias("media_dia_min"),
                                         F.max("brecha_media").alias("media_dia_max")))[0]
    out["comparables_distintos"] = brecha.select("producto_key").distinct().count()
    out["brecha_filas"] = filas(brecha.agg(F.count("*").alias("n"), F.avg("brecha_pct").alias("media"),
                                           F.expr("percentile_approx(brecha_pct, 0.5, 10000)").alias("mediana"),
                                           F.expr("percentile_approx(brecha_pct, 0.9, 10000)").alias("p90")))[0]
    tot = brecha.count()
    out["cadena_mas_barata"] = {r["cadena_mas_barata"]: round(r["count"] / tot, 4) for r in filas(
        brecha.groupBy("cadena_mas_barata").count())}
    out["brecha_por_ncadenas"] = {r["n_cadenas"]: r["count"] for r in filas(brecha.groupBy("n_cadenas").count())}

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
        out[f"detector_{nombre}"] = filas(g.orderBy("cadena"))
        out[f"detector_{nombre}_total"] = filas(e.agg(
            F.count("*").alias("evaluables"), F.avg(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas_pct"),
            F.sum(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas"),
            F.avg("descuento_pct").alias("anunciado_medio"), F.avg("descuento_respaldado").alias("respaldado_medio"),
            F.sum((F.col("descuento_respaldado") >= 0.05).cast("int")).alias("rebaja_real_5")))[0]
        # nulos: con stock y descuento anunciado, pero sin 20 días observados
        nul = p.filter("disponible AND descuento_pct IS NOT NULL AND descuento_respaldado IS NULL")
        out[f"detector_{nombre}_nulos"] = {r["cadena"]: r["count"] for r in filas(nul.groupBy("cadena").count())}
        out[f"detector_{nombre}_ofertas_dia"] = filas(
            e.groupBy("fecha_key").agg(F.count("*").alias("evaluables"),
                                       F.sum(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas"),
                                       F.sum((F.col("descuento_respaldado") >= 0.05).cast("int")).alias("rebaja5"))
            .orderBy("fecha_key"))
    out["detector_primer_dia"] = filas(evalu.groupBy("fecha_key").agg(
        F.count("*").alias("evaluables"), F.sum(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas"))
        .orderBy("fecha_key").limit(3))
    out["detector_periodo_total"] = filas(evalu.agg(
        F.count("*").alias("evaluables"), F.avg(F.col("descuento_sin_respaldo").cast("int")).alias("marcadas_pct"),
        F.min("fecha_key").alias("desde")))[0]

    # Precio de los comparables: BF frente a base, por producto presente en ambos periodos (precio mínimo)
    pb = brecha.filter(periodo(BASE)).groupBy("producto_key").agg(F.avg("precio_min").alias("p0"))
    pf = brecha.filter(periodo(BF)).groupBy("producto_key").agg(F.avg("precio_min").alias("p1"))
    par = pb.join(pf, "producto_key")
    out["precio_comparables"] = filas(par.agg(
        F.count("*").alias("productos"), F.sum("p0").alias("s0"), F.sum("p1").alias("s1"),
        F.avg(F.col("p1") / F.col("p0") - 1).alias("cambio_medio"),
        F.expr("percentile_approx(p1/p0 - 1, 0.5, 10000)").alias("cambio_mediana"),
        F.sum((F.col("p1") < F.col("p0") * 0.95).cast("int")).alias("bajaron_5"),
        F.sum((F.col("p1") > F.col("p0") * 1.05).cast("int")).alias("subieron_5")))[0]
    for nombre, rango in (("bf", BF), ("base", BASE)):
        out[f"brecha_{nombre}"] = filas(brecha.filter(periodo(rango)).agg(
            F.count("*").alias("n"), F.avg("brecha_pct").alias("media"),
            F.expr("percentile_approx(brecha_pct, 0.5, 10000)").alias("mediana")))[0]

    # Eventos comerciales
    try:
        ev = leer(spark, L, "oro/hechos/fact_evento_comercial").filter(F.col("fecha_key") <= a.hasta)
        out["eventos_por_tipo"] = {r["tipo_evento"]: r["count"] for r in filas(ev.groupBy("tipo_evento").count())}
        out["eventos_bf_base"] = {n: {r["tipo_evento"]: r["count"] for r in filas(
            ev.filter(periodo(rg)).groupBy("tipo_evento").count())} for n, rg in (("bf", BF), ("base", BASE))}
    except Exception as exc:  # noqa: BLE001
        out["eventos_error"] = str(exc)[:300]

    Path(a.salida).mkdir(parents=True, exist_ok=True)
    Path(a.salida, "cifras_memoria.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, default=str)[:4000])


if __name__ == "__main__":
    main()
