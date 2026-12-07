# -*- coding: utf-8 -*-
"""Eventos comerciales para las alertas y el resumen diario (RF-10; memoria, subapartado 5.3.6.4).

`fact_evento_comercial` (tipo de evento × producto × tienda × día) compara cada oferta con su
observación anterior en la misma tienda (no necesariamente el día anterior: los días sin captura
dejan huecos y `dias_desde_anterior` lo deja ver; `hueco_observacion` marca más de 3 días). Tipos:

    CAMBIO_PRECIO            con existencias en las dos observaciones y |venta / venta anterior − 1| ≥ umbral,
                             salvo que sea un FIN_PROMOCION
    AGOTADO                  tenía existencias y ya no
    FIN_PROMOCION            con existencias, tenía descuento anunciado (lista > venta), ya no lo tiene
                             y el precio de venta subió
    PRODUCTO_NUEVO           primera observación de la oferta en la tienda, con existencias, después del
                             primer día con datos de esa tienda y con una ficha (URL) que la tienda no
                             mostraba antes con otro código
    DESCUENTO_SIN_RESPALDO   el detector marca la oferta hoy y en la observación anterior la oferta fue
                             evaluada y respaldada, o tenía existencias sin descuento anunciado
    ENTRA_A_EVALUACION       el detector marca la oferta hoy y antes no era evaluable (sin historial
                             suficiente o sin observación anterior). Informativo: no es una alerta nueva
    DESAPARECIDO             tenía existencias y no aparece en la siguiente captura válida de su tienda
                             (sitio y día con una ejecución EXITOSA)

AGOTADO y DESCUENTO_SIN_RESPALDO no se repiten si el mismo producto y tienda tuvo el mismo tipo en los 7
días anteriores. Se reconstruye completa en cada corrida, como el resto de oro.
"""
from pyspark.sql import DataFrame, Window
from pyspark.sql import functions as F

from src.medallon.detector import parametros

TIPOS = ["CAMBIO_PRECIO", "AGOTADO", "FIN_PROMOCION", "PRODUCTO_NUEVO", "DESCUENTO_SIN_RESPALDO",
         "ENTRA_A_EVALUACION", "DESAPARECIDO"]
TEXTO = {"CAMBIO_PRECIO": "Cambio de precio", "AGOTADO": "Agotado", "FIN_PROMOCION": "Fin de promoción",
         "PRODUCTO_NUEVO": "Visto por primera vez", "DESCUENTO_SIN_RESPALDO": "Descuento sin respaldo nuevo",
         "ENTRA_A_EVALUACION": "Entra a evaluación", "DESAPARECIDO": "Desaparecido"}
SIN_REPETIR = ["AGOTADO", "DESCUENTO_SIN_RESPALDO"]
DIAS_SIN_REPETIR = 7
DIAS_HUECO = 3

COLUMNAS = ["fecha_key", "tipo_evento", "tipo_evento_texto", "orden_tipo", "producto_key", "tienda_key",
            "precio_anterior", "precio_actual", "variacion_pct", "lista_anterior", "precio_lista",
            "descuento_anunciado", "descuento_respaldado", "precio_referencia_30d", "dias_observados_30d",
            "disponible_anterior", "disponible_actual", "fecha_anterior_key", "dias_desde_anterior",
            "hueco_observacion", "revisar_atipico", "url", "ruta_bronze"]


def _fecha(c):
    """Columna AAAAMMDD convertida a fecha."""
    return F.to_date(F.col(c).cast("string"), "yyyyMMdd")


def _dia(c):
    """Número de día de una columna AAAAMMDD, para restar fechas."""
    return F.datediff(_fecha(c), F.lit("2000-01-01").cast("date"))


def _con_texto(df: DataFrame) -> DataFrame:
    """Agrega el nombre legible del tipo de evento y su orden."""
    texto = F.create_map(*[x for t in TIPOS for x in (F.lit(t), F.lit(TEXTO[t]))])
    orden = F.create_map(*[x for i, t in enumerate(TIPOS) for x in (F.lit(t), F.lit(i + 1))])
    return (df.withColumn("tipo_evento_texto", texto[F.col("tipo_evento")])
              .withColumn("orden_tipo", orden[F.col("tipo_evento")])
              .withColumn("hueco_observacion", F.col("dias_desde_anterior") > DIAS_HUECO))


def desaparecidos(fact: DataFrame, validas: DataFrame | None = None) -> DataFrame:
    """Ofertas con existencias que no aparecen en la siguiente captura válida de su tienda. El evento lleva
    la fecha de esa captura y, como anterior, la última observación con existencias antes de ella."""
    if validas is None:
        validas = fact.select("tienda_key", "fecha_key").distinct()
    v = validas.select("tienda_key", F.col("fecha_key").alias("fecha_valida"))
    con_stock = fact.filter("disponible")
    siguiente = (con_stock.join(v, "tienda_key").filter(F.col("fecha_valida") > F.col("fecha_key"))
                 .groupBy("producto_key", "tienda_key", "fecha_key").agg(F.min("fecha_valida").alias("fecha_valida")))
    presentes = fact.select("producto_key", "tienda_key", F.col("fecha_key").alias("fecha_valida")).distinct()
    faltan = siguiente.join(presentes, ["producto_key", "tienda_key", "fecha_valida"], "left_anti")
    # Varias observaciones pueden apuntar a la misma captura válida: queda la más reciente.
    w = Window.partitionBy("producto_key", "tienda_key", "fecha_valida").orderBy(F.col("fecha_key").desc())
    faltan = faltan.withColumn("_n", F.row_number().over(w)).filter("_n = 1").drop("_n")
    f = con_stock.alias("f")
    return (faltan.join(f, ["producto_key", "tienda_key", "fecha_key"])
            .select(F.col("fecha_valida").alias("fecha_key"), F.lit("DESAPARECIDO").alias("tipo_evento"),
                    "producto_key", "tienda_key", F.col("precio_venta").alias("precio_anterior"),
                    F.lit(None).cast("long").alias("precio_actual"), F.lit(None).cast("double").alias("variacion_pct"),
                    F.col("precio_lista").alias("lista_anterior"), F.lit(None).cast("long").alias("precio_lista"),
                    F.lit(None).cast("double").alias("descuento_anunciado"),
                    F.lit(None).cast("double").alias("descuento_respaldado"),
                    F.lit(None).cast("long").alias("precio_referencia_30d"),
                    F.lit(None).cast("int").alias("dias_observados_30d"),
                    F.lit(True).alias("disponible_anterior"), F.lit(None).cast("boolean").alias("disponible_actual"),
                    F.col("fecha_key").alias("fecha_anterior_key"),
                    F.datediff(_fecha("fecha_valida"), _fecha("fecha_key")).alias("dias_desde_anterior"),
                    F.col("motivos_atipico").isNotNull().alias("revisar_atipico"), "url", "ruta_bronze"))


def fact_evento_comercial(fact: DataFrame, p: dict | None = None, validas: DataFrame | None = None) -> DataFrame:
    """`fact` es fact_precio_diario con las columnas del detector. `validas` (tienda_key, fecha_key): capturas
    válidas para los desaparecidos; si falta, se usan los días con datos de cada tienda."""
    umbral = float((p or parametros())["alertas"]["umbral_cambio_precio"])
    w = Window.partitionBy("producto_key", "tienda_key").orderBy("fecha_key")
    df = (fact
          .withColumn("fecha_anterior_key", F.lag("fecha_key").over(w))
          .withColumn("precio_anterior", F.lag("precio_venta").over(w))
          .withColumn("lista_anterior", F.lag("precio_lista").over(w))
          .withColumn("disponible_anterior", F.lag("disponible").over(w))
          .withColumn("descuento_anterior", F.lag("descuento_pct").over(w))
          .withColumn("sin_respaldo_anterior", F.lag("descuento_sin_respaldo").over(w))
          .withColumn("atipico_anterior", F.lag("motivos_atipico").over(w))
          .withColumn("_primer_dia_tienda", F.min("fecha_key").over(Window.partitionBy("tienda_key")))
          .withColumn("_primer_dia_url", F.min("fecha_key").over(Window.partitionBy("tienda_key", "url")))
          .withColumn("variacion_pct",
                      F.when(F.col("precio_anterior") > 0,
                             F.round(F.col("precio_venta") / F.col("precio_anterior") - 1, 4)))
          .withColumn("dias_desde_anterior", F.datediff(_fecha("fecha_key"), _fecha("fecha_anterior_key"))))
    con_stock_ambos = F.col("disponible") & F.col("disponible_anterior")
    tenia_promo = F.col("lista_anterior") > F.col("precio_anterior")
    fin_promocion = (con_stock_ambos & tenia_promo & F.col("descuento_pct").isNull()
                     & (F.col("precio_venta") > F.col("precio_anterior")))
    marcada_hoy = F.coalesce(F.col("descuento_sin_respaldo"), F.lit(False))
    antes_sin_marca = ((F.col("sin_respaldo_anterior") == F.lit(False))
                       | (F.coalesce(F.col("disponible_anterior"), F.lit(False)) & F.col("descuento_anterior").isNull()))
    reglas = {
        # Si la subida es el fin de una promoción, se avisa solo como FIN_PROMOCION (un aviso por hecho).
        "CAMBIO_PRECIO": con_stock_ambos & (F.abs(F.col("variacion_pct")) >= umbral)
                         & ~F.coalesce(fin_promocion, F.lit(False)),
        "AGOTADO": F.col("disponible_anterior") & ~F.col("disponible"),
        "FIN_PROMOCION": fin_promocion,
        "PRODUCTO_NUEVO": F.col("fecha_anterior_key").isNull() & F.col("disponible")
                          & (F.col("fecha_key") > F.col("_primer_dia_tienda"))
                          & (F.col("_primer_dia_url") == F.col("fecha_key")),
        "DESCUENTO_SIN_RESPALDO": marcada_hoy & F.coalesce(antes_sin_marca, F.lit(False)),
        "ENTRA_A_EVALUACION": marcada_hoy & ~F.coalesce(antes_sin_marca, F.lit(False))
                              & F.col("sin_respaldo_anterior").isNull(),
    }
    partes = [df.filter(F.coalesce(cond, F.lit(False))).withColumn("tipo_evento", F.lit(tipo))
              for tipo, cond in reglas.items()]
    eventos = partes[0]
    for parte in partes[1:]:
        eventos = eventos.unionByName(parte)
    eventos = eventos.select(
        "fecha_key", "tipo_evento", "producto_key", "tienda_key", "precio_anterior",
        F.col("precio_venta").alias("precio_actual"), "variacion_pct", "lista_anterior", "precio_lista",
        F.col("descuento_pct").alias("descuento_anunciado"), "descuento_respaldado", "precio_referencia_30d",
        "dias_observados_30d", "disponible_anterior", F.col("disponible").alias("disponible_actual"),
        "fecha_anterior_key", "dias_desde_anterior",
        # Si el precio de hoy o el anterior está marcado como atípico (src/medallon/atipicos.py), el aviso
        # lo dice: un cambio puede venir de una rareza del sitio (p. ej. Éxito publicando la lista como venta).
        (F.col("motivos_atipico").isNotNull() | F.col("atipico_anterior").isNotNull()).alias("revisar_atipico"),
        "url", "ruta_bronze").unionByName(desaparecidos(fact, validas))
    # Sin rebotes: el mismo tipo para el mismo producto y tienda dentro de los 7 días anteriores no se repite.
    wr = (Window.partitionBy("producto_key", "tienda_key", "tipo_evento").orderBy("_dia")
          .rangeBetween(-DIAS_SIN_REPETIR, -1))
    eventos = (eventos.withColumn("_dia", _dia("fecha_key"))
               .withColumn("_previos", F.count("*").over(wr))
               .filter(~(F.col("tipo_evento").isin(SIN_REPETIR) & (F.col("_previos") > 0)))
               .drop("_dia", "_previos"))
    return _con_texto(eventos).select(*COLUMNAS)
