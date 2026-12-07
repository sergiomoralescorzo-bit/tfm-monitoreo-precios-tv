# -*- coding: utf-8 -*-
"""Oro: modelo estrella y tablas de indicadores. Se reconstruye completo.

    dimensiones/dim_producto      producto_key (GTIN-14, o sitio:sku si no se emparejó) y atributos
    dimensiones/dim_tienda        tienda_key, sitio, cadena (Alkosto y Ktronix son la misma cadena)
    dimensiones/dim_calendario    fecha_key AAAAMMDD, del primer al último día con datos
    hechos/fact_precio_diario     producto × tienda × día, con la ÚLTIMA captura del día (RF-06)
    hechos/fact_ejecucion         corrida × sitio (duración, estados, conteos)
    hechos/fact_evento_comercial  tipo de evento × producto × tienda × día (alertas y resumen, src/medallon/eventos.py)

fact_precio_diario lleva además las columnas del detector de descuentos (src/medallon/detector.py) y las
de la observación anterior de la misma oferta (fecha_anterior_key, precio_anterior, disponible_anterior,
dias_desde_anterior), que permiten comparar los mismos modelos entre dos fechas.
    kpis/kpi_brecha_precio        producto × día con ≥2 cadenas: mínimo, máximo, brecha, cadenas en el mínimo
                                  (sin desempate) y tiendas y fichas de los dos extremos
    kpis/kpi_brecha_cadena        producto × día × cadena de los mismos productos: precio, tiendas, ficha y
                                  si es el mínimo (solo o empatado) o el máximo del día
    kpis/kpi_calidad_captura      sitio × día (última corrida): completitud y emparejamiento
"""
from delta.tables import DeltaTable
from pyspark.sql import DataFrame, SparkSession, Window
from pyspark.sql import functions as F

from src.medallon import detector, eventos
from src.medallon.rutas import SITIOS, Rutas
from src.medallon.plata import guardar

TIENDAS = [  # tienda_key fija para que no cambie entre reconstrucciones
    (1, "alkosto", "Alkosto", "Colombiana de Comercio (Alkosto/Ktronix)"),
    (2, "ktronix", "Ktronix", "Colombiana de Comercio (Alkosto/Ktronix)"),
    (3, "jumbo", "Jumbo", "Cencosud (Jumbo)"),
    (4, "olimpica", "Olímpica", "Olímpica"),
    (5, "exito", "Éxito", "Grupo Éxito"),
]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
         "octubre", "noviembre", "diciembre"]
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def fecha_key(col):
    """Fecha como entero AAAAMMDD, la clave del calendario."""
    return F.date_format(col, "yyyyMMdd").cast("int")


def dim_tienda(spark: SparkSession) -> DataFrame:
    """Dimensión de tiendas con claves fijas."""
    return spark.createDataFrame(TIENDAS, "tienda_key int, sitio string, tienda string, cadena string")


def dim_calendario(spark: SparkSession, desde, hasta) -> DataFrame:
    """Un día por fila entre dos fechas, con mes, semana, día de la semana y la marca del último día."""
    df = spark.sql(f"SELECT explode(sequence(DATE'{desde}', DATE'{hasta}', INTERVAL 1 DAY)) AS fecha")
    dia_iso = (F.dayofweek("fecha") + 5) % 7 + 1          # 1 = lunes … 7 = domingo
    return df.select(
        fecha_key(F.col("fecha")).alias("fecha_key"), "fecha",
        F.year("fecha").alias("anio"), F.month("fecha").alias("mes"),
        F.element_at(F.array(*[F.lit(m) for m in MESES]), F.month("fecha")).alias("nombre_mes"),
        F.date_format("fecha", "yyyy-MM").alias("anio_mes"),
        F.weekofyear("fecha").alias("semana_iso"),
        F.date_trunc("week", "fecha").cast("date").alias("inicio_semana"),
        dia_iso.alias("dia_semana"),
        F.element_at(F.array(*[F.lit(d) for d in DIAS]), dia_iso).alias("nombre_dia"),
        (dia_iso >= 6).alias("es_fin_de_semana"),
        (F.col("fecha") == F.lit(hasta).cast("date")).alias("es_ultimo_dia"))


def agregar_anterior(fact: DataFrame) -> DataFrame:
    """Observación anterior de la misma oferta (producto y tienda), que no siempre es el día anterior."""
    w = Window.partitionBy("producto_key", "tienda_key").orderBy("fecha_key")
    fecha = lambda c: F.to_date(F.col(c).cast("string"), "yyyyMMdd")  # noqa: E731
    return (fact.withColumn("fecha_anterior_key", F.lag("fecha_key").over(w))
                .withColumn("precio_anterior", F.lag("precio_venta").over(w))
                .withColumn("disponible_anterior", F.lag("disponible").over(w))
                .withColumn("dias_desde_anterior", F.datediff(fecha("fecha_key"), fecha("fecha_anterior_key"))))


def fact_precio_diario(ofertas: DataFrame, tiendas: DataFrame) -> DataFrame:
    # precio_medio_pago se queda en plata, pero no pasa a oro: ninguna tienda lo publica.
    """Precio diario por producto y tienda: la última captura comparable del día, con su descuento y su evidencia."""
    ventana = Window.partitionBy("producto_key", "sitio", "fecha_col") \
                    .orderBy(F.col("fecha_captura_utc").desc(), F.col("precio_venta").asc())
    ultima = ofertas.filter("comparable").withColumn("_n", F.row_number().over(ventana)).filter("_n = 1")
    return (ultima.join(F.broadcast(tiendas.select("sitio", "tienda_key")), "sitio")
            .select(fecha_key(F.col("fecha_col")).alias("fecha_key"), "producto_key", "tienda_key",
                    "precio_lista", "precio_venta",
                    F.when(F.col("precio_lista") > F.col("precio_venta"),
                           F.round(1 - F.col("precio_venta") / F.col("precio_lista"), 4)).alias("descuento_pct"),
                    "disponible", "stock", "metodo_emparejamiento", "fecha_captura_utc", "id_ejecucion",
                    F.col("ruta_bronze_lago").alias("ruta_bronze"), "url", "motivos_atipico"))


def fact_ejecucion(ejecuciones: DataFrame, tiendas: DataFrame) -> DataFrame:
    """Ejecuciones de captura con la clave de fecha y de tienda."""
    return (ejecuciones.join(F.broadcast(tiendas.select("sitio", "tienda_key")), "sitio")
            .select(fecha_key(F.col("fecha_col")).alias("fecha_key"), "tienda_key", "id_ejecucion", "modo",
                    "inicio", "fin", "duracion_s", "descubiertos", "consultados", "ok", "sin_stock",
                    "no_encontrados", "errores", "bloqueados", "registros", "en_alcance", "estado", "mensaje"))


def kpi_brecha_cadena(fact: DataFrame, tiendas: DataFrame) -> DataFrame:
    """Por producto, día y cadena: el menor precio de sus sitios, las tiendas que lo dan y una ficha.
    Solo productos con GTIN vendidos por al menos dos cadenas ese día y con stock. Los precios marcados
    como atípicos (motivos_atipico) no entran: un precio de lista publicado como venta puede duplicar la
    brecha media del día. Los empates en el mínimo
    quedan como empates (`es_minimo` en varias cadenas), sin desempate por nombre."""
    if "url" not in fact.columns:
        fact = fact.withColumn("url", F.lit(None).cast("string"))
    base = (fact.filter("disponible AND metodo_emparejamiento <> 'SIN_EMPAREJAR' AND motivos_atipico IS NULL")
            .join(F.broadcast(tiendas.select("tienda_key", "tienda", "cadena")), "tienda_key")
            .withColumn("_min_cadena", F.min("precio_venta").over(
                Window.partitionBy("fecha_key", "producto_key", "cadena"))))
    en_min = F.col("precio_venta") == F.col("_min_cadena")
    por_cadena = (base.groupBy("fecha_key", "producto_key", "cadena")
                  .agg(F.min("precio_venta").alias("precio"),
                       F.concat_ws(", ", F.array_sort(F.collect_set(F.when(en_min, F.col("tienda"))))).alias("tiendas"),
                       F.min(F.when(en_min, F.col("url"))).alias("url")))
    w = Window.partitionBy("fecha_key", "producto_key")
    return (por_cadena
            .withColumn("n_cadenas", F.count("*").over(w))
            .withColumn("_min", F.min("precio").over(w)).withColumn("_max", F.max("precio").over(w))
            .filter("n_cadenas >= 2")
            .withColumn("es_minimo", F.col("precio") == F.col("_min"))
            .withColumn("n_cadenas_en_minimo", F.sum(F.col("es_minimo").cast("int")).over(w))
            .withColumn("es_minimo_unico", F.col("es_minimo") & (F.col("n_cadenas_en_minimo") == 1))
            .withColumn("es_maximo", (F.col("precio") == F.col("_max")) & (F.col("_max") > F.col("_min")))
            .drop("_min", "_max"))


def kpi_brecha_precio(fact: DataFrame, tiendas: DataFrame, por_cadena: DataFrame | None = None) -> DataFrame:
    """Por producto y día, la brecha entre cadenas (precio de cada cadena: el menor de sus sitios).

    `cadena_mas_barata` se conserva como antes (en un empate, la primera por nombre) por compatibilidad con
    el tablero; `cadena_mas_barata_unica` queda nula cuando hay empate en el mínimo y `cadenas_en_minimo`
    nombra a todas las empatadas. `tiendas_min`/`url_min` y `tiendas_max`/`url_max` identifican los extremos."""
    pc = por_cadena if por_cadena is not None else kpi_brecha_cadena(fact, tiendas)
    ventana = Window.partitionBy("fecha_key", "producto_key").orderBy("precio", "cadena")
    texto = lambda cond, col: F.concat_ws(", ", F.array_sort(F.collect_list(F.when(cond, F.col(col)))))  # noqa: E731
    n_max = F.sum(F.col("es_maximo").cast("int"))
    return (pc.withColumn("_n", F.row_number().over(ventana))
            .groupBy("fecha_key", "producto_key")
            .agg(F.count("*").alias("n_cadenas"), F.min("precio").alias("precio_min"),
                 F.max("precio").alias("precio_max"), F.round(F.avg("precio"), 0).alias("precio_promedio"),
                 F.first(F.when(F.col("_n") == 1, F.col("cadena")), ignorenulls=True).alias("cadena_mas_barata"),
                 F.max("n_cadenas_en_minimo").alias("n_cadenas_en_minimo"),
                 texto(F.col("es_minimo"), "cadena").alias("cadenas_en_minimo"),
                 F.first(F.when(F.col("es_minimo_unico"), F.col("cadena")), ignorenulls=True).alias("cadena_mas_barata_unica"),
                 n_max.alias("_n_max"),
                 F.first(F.when(F.col("es_maximo"), F.col("cadena")), ignorenulls=True).alias("_cadena_max"),
                 texto(F.col("es_minimo"), "tiendas").alias("tiendas_min"),
                 F.min(F.when(F.col("es_minimo"), F.col("url"))).alias("url_min"),
                 texto(F.col("es_maximo"), "tiendas").alias("tiendas_max"),
                 F.min(F.when(F.col("es_maximo"), F.col("url"))).alias("url_max"))
            .withColumn("cadena_mas_cara", F.when(F.col("_n_max") == 1, F.col("_cadena_max")))
            .drop("_n_max", "_cadena_max")
            .withColumn("brecha_abs", F.col("precio_max") - F.col("precio_min"))
            .withColumn("brecha_pct", F.round(F.col("brecha_abs") / F.col("precio_min"), 4))
            .withColumn("es_empate", F.col("brecha_abs") == 0))


def kpi_calidad_captura(ofertas: DataFrame, catalogo: DataFrame, tiendas: DataFrame) -> DataFrame:
    """Por sitio y día, sobre la última corrida del día (como el informe de captura).
    Emparejada = oferta en alcance con stock cuyo producto está en el maestro o en ≥2 cadenas ese día."""
    ultima = ofertas.groupBy("sitio", "fecha_col").agg(F.max("id_ejecucion").alias("id_ejecucion"))
    o = ofertas.drop("cadena").join(ultima, ["sitio", "fecha_col", "id_ejecucion"]) \
               .join(F.broadcast(tiendas.select("sitio", "tienda_key", "cadena")), "sitio")
    vendibles = o.filter("comparable AND disponible")
    n_cadenas = (vendibles.filter("gtin14_producto IS NOT NULL").groupBy("fecha_col", "producto_key")
                 .agg(F.countDistinct("cadena").alias("n_cadenas")))
    vendibles = (vendibles.join(n_cadenas, ["fecha_col", "producto_key"], "left")
                 .join(catalogo.select("producto_key", "en_maestro"), "producto_key", "left")
                 .withColumn("emparejada", F.coalesce("en_maestro", F.lit(False))
                             | (F.coalesce("n_cadenas", F.lit(1)) >= 2)))
    con_datos = o.filter(F.col("estado_extraccion").isin("OK", "SIN_STOCK"))
    base = (o.groupBy("fecha_col", "tienda_key").agg(
                F.first("id_ejecucion").alias("id_ejecucion"), F.count("*").alias("registros"),
                F.sum(F.col("estado_extraccion").isin("OK", "SIN_STOCK").cast("int")).alias("registros_con_datos"),
                F.sum(F.col("comparable").cast("int")).alias("tv_en_alcance")))
    completitud = con_datos.groupBy("fecha_col", "tienda_key").agg(
        F.round(F.avg(F.col("completo").cast("double")), 4).alias("completitud_pct"))
    empar = vendibles.groupBy("fecha_col", "tienda_key").agg(
        F.count("*").alias("ofertas_con_stock"),
        F.sum((F.col("metodo_emparejamiento") == "EAN").cast("int")).alias("por_ean"),
        F.sum((F.col("metodo_emparejamiento") == "REFERENCIA").cast("int")).alias("por_referencia"),
        F.sum((F.col("metodo_emparejamiento") == "SIN_EMPAREJAR").cast("int")).alias("sin_emparejar"),
        F.sum(F.col("emparejada").cast("int")).alias("emparejadas"))
    return (base.join(completitud, ["fecha_col", "tienda_key"], "left")
            .join(empar, ["fecha_col", "tienda_key"], "left")
            .withColumn("emparejamiento_pct", F.round(F.col("emparejadas") / F.col("ofertas_con_stock"), 4))
            .withColumn("fecha_key", fecha_key(F.col("fecha_col"))).drop("fecha_col"))


def construir(spark: SparkSession, rutas: Rutas, sitios: list[str] = SITIOS) -> dict[str, int]:
    """Construye la capa oro completa desde plata: dimensiones, hechos, eventos e indicadores."""
    ofertas = spark.read.format("delta").load(rutas.plata("precios/ofertas")).cache()
    catalogo = spark.read.format("delta").load(rutas.plata("catalogo/productos"))
    tiendas = dim_tienda(spark)
    rango = ofertas.agg(F.min("fecha_col"), F.max("fecha_col")).first()

    p = detector.parametros()
    fact = agregar_anterior(detector.agregar_columnas(fact_precio_diario(ofertas, tiendas), p)).cache()
    hay_ejecuciones = DeltaTable.isDeltaTable(spark, rutas.plata("control/ejecuciones"))
    ejecuciones = spark.read.format("delta").load(rutas.plata("control/ejecuciones")) if hay_ejecuciones else None
    # Capturas válidas (sitio y día con una ejecución EXITOSA): referencia de los productos desaparecidos.
    validas = (fact_ejecucion(ejecuciones, tiendas).filter("estado = 'EXITOSA'")
               .select("tienda_key", "fecha_key").distinct()) if hay_ejecuciones else None
    brecha_cadena = kpi_brecha_cadena(fact, tiendas).cache()
    resumen = {
        "dimensiones/dim_tienda": guardar(tiendas, rutas.oro("dimensiones/dim_tienda")),
        "dimensiones/dim_producto": guardar(catalogo, rutas.oro("dimensiones/dim_producto")),
        "dimensiones/dim_calendario": guardar(dim_calendario(spark, rango[0], rango[1]),
                                              rutas.oro("dimensiones/dim_calendario")),
        "hechos/fact_precio_diario": guardar(fact, rutas.oro("hechos/fact_precio_diario")),
        "hechos/fact_evento_comercial": guardar(eventos.fact_evento_comercial(fact, p, validas),
                                                rutas.oro("hechos/fact_evento_comercial")),
        "kpis/kpi_brecha_precio": guardar(kpi_brecha_precio(fact, tiendas, brecha_cadena),
                                          rutas.oro("kpis/kpi_brecha_precio")),
        "kpis/kpi_brecha_cadena": guardar(brecha_cadena, rutas.oro("kpis/kpi_brecha_cadena")),
        "kpis/kpi_calidad_captura": guardar(kpi_calidad_captura(ofertas, catalogo, tiendas),
                                            rutas.oro("kpis/kpi_calidad_captura")),
    }
    if hay_ejecuciones:
        resumen["hechos/fact_ejecucion"] = guardar(fact_ejecucion(ejecuciones, tiendas),
                                                   rutas.oro("hechos/fact_ejecucion"))
    brecha_cadena.unpersist()
    fact.unpersist()
    ofertas.unpersist()
    return resumen
