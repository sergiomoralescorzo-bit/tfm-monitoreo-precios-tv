# -*- coding: utf-8 -*-
"""Detector de descuentos (src/medallon/detector.py) y eventos comerciales (src/medallon/eventos.py),
con una serie sintética de fact_precio_diario. Corre en Docker con el resto de tests_spark."""
from datetime import date, timedelta

import pytest

from src.medallon import detector, eventos, oro
from tests_spark.test_medallon import spark  # noqa: F401  (fixture de sesión)

P = {"detector": {"ventana_dias": 30, "min_dias_observados": 20, "margen": 0.05},
     "alertas": {"umbral_cambio_precio": 0.10, "max_por_tipo_en_resumen": 5}}
INICIO = date(2026, 10, 20)
COLUMNAS = ("fecha_key int, producto_key string, tienda_key int, precio_lista long, precio_venta long, "
            "descuento_pct double, disponible boolean, url string, ruta_bronze string, motivos_atipico string")


def fila(dia: int, venta: int, lista: int, disponible=True, producto="P1", tienda=1):
    """Fila de fact_precio_diario para un día contado desde el inicio de la serie."""
    f = INICIO + timedelta(days=dia)
    descuento = round(1 - venta / lista, 4) if lista > venta else None
    return (int(f.strftime("%Y%m%d")), producto, tienda, lista, venta, descuento, disponible, f"u-{producto}", "b", None)


def fact(spark, filas):
    """DataFrame de la serie con las columnas del detector."""
    return detector.agregar_columnas(spark.createDataFrame(filas, COLUMNAS), P)


def por_dia(df, producto="P1"):
    """Filas de un producto por fecha."""
    return {r["fecha_key"]: r for r in df.filter(f"producto_key = '{producto}'").collect()}


def key(dia):
    """fecha_key de un día de la serie."""
    return int((INICIO + timedelta(days=dia)).strftime("%Y%m%d"))


def test_precio_inflado_antes_de_la_rebaja_se_marca(spark):  # noqa: F811
    # 30 días a 1.000.000 sin descuento; el día 30 la lista sube a 2.000.000 y la venta baja a 900.000:
    # anuncia 55 % pero frente al mínimo de 30 días solo hay 10 %.
    """Un precio de lista inflado antes de la rebaja deja el descuento sin respaldo."""
    filas = [fila(d, 1_000_000, 1_000_000) for d in range(30)] + [fila(30, 900_000, 2_000_000)]
    r = por_dia(fact(spark, filas))[key(30)]
    assert r["precio_referencia_30d"] == 1_000_000
    assert r["dias_observados_30d"] == 30
    assert r["descuento_respaldado"] == pytest.approx(0.10)
    assert r["descuento_sin_respaldo"] is True


def test_descuento_real_no_se_marca(spark):  # noqa: F811
    # La lista siempre fue el precio de venta habitual: la rebaja anunciada coincide con la respaldada.
    """Un descuento que se sostiene en el historial no se marca."""
    filas = [fila(d, 2_000_000, 2_000_000) for d in range(30)] + [fila(30, 1_500_000, 2_000_000)]
    r = por_dia(fact(spark, filas))[key(30)]
    assert r["descuento_respaldado"] == pytest.approx(0.25)
    assert r["descuento_sin_respaldo"] is False


def test_pocos_dias_observados_deja_el_indicador_nulo(spark):  # noqa: F811
    # Solo 19 días con existencias en la ventana: no se evalúa.
    """Sin días suficientes con existencias, el indicador queda nulo."""
    filas = ([fila(d, 1_000_000, 1_000_000) for d in range(19)]
             + [fila(d, 1_000_000, 1_000_000, disponible=False) for d in range(19, 30)]
             + [fila(30, 900_000, 2_000_000)])
    r = por_dia(fact(spark, filas))[key(30)]
    assert r["dias_observados_30d"] == 19
    assert r["descuento_respaldado"] is None and r["descuento_sin_respaldo"] is None


def test_la_ventana_no_incluye_el_dia_evaluado_ni_dias_viejos(spark):  # noqa: F811
    # Un precio bajo hace 31 días queda fuera de la ventana; el del propio día no cuenta como referencia.
    """La ventana de referencia excluye el día evaluado y los días de fuera de la ventana."""
    filas = ([fila(0, 500_000, 500_000)] + [fila(d, 1_000_000, 1_000_000) for d in range(1, 31)]
             + [fila(31, 800_000, 1_000_000)])
    r = por_dia(fact(spark, filas))[key(31)]
    assert r["precio_referencia_30d"] == 1_000_000
    assert r["descuento_sin_respaldo"] is False


def test_eventos_comerciales(spark):  # noqa: F811
    """Cambios de precio, fin de promoción, agotados, productos nuevos y desaparecidos."""
    filas = [
        # P1: precio estable, luego baja 20 % (cambio), luego se agota.
        fila(0, 1_000_000, 1_000_000), fila(1, 1_000_000, 1_000_000), fila(2, 800_000, 1_000_000),
        fila(3, 800_000, 1_000_000, disponible=False),
        # P2: promoción que termina con subida de precio.
        fila(0, 900_000, 1_000_000, producto="P2"), fila(1, 1_000_000, 1_000_000, producto="P2"),
        # P3: aparece el día 2 (nuevo); P4 está desde el primer día (no es nuevo).
        fila(2, 700_000, 700_000, producto="P3"), fila(0, 600_000, 600_000, producto="P4"),
    ]
    ev = eventos.fact_evento_comercial(fact(spark, filas), P)
    got = sorted((r["producto_key"], r["tipo_evento"], r["fecha_key"]) for r in ev.collect())
    assert got == sorted([
        ("P1", "CAMBIO_PRECIO", key(2)), ("P1", "AGOTADO", key(3)),
        ("P2", "FIN_PROMOCION", key(1)), ("P3", "PRODUCTO_NUEVO", key(2)),
        # Con existencias y ausentes en la siguiente captura de la tienda.
        ("P2", "DESAPARECIDO", key(2)), ("P3", "DESAPARECIDO", key(3)), ("P4", "DESAPARECIDO", key(1)),
    ])
    agotado = ev.filter("tipo_evento = 'AGOTADO'").first()
    assert agotado["disponible_anterior"] is True and agotado["disponible_actual"] is False
    assert agotado["tipo_evento_texto"] == "Agotado" and agotado["hueco_observacion"] is False
    cambio = ev.filter("tipo_evento = 'CAMBIO_PRECIO'").first()
    assert (cambio["precio_anterior"], cambio["precio_actual"], cambio["variacion_pct"]) == (1_000_000, 800_000, -0.2)
    assert cambio["dias_desde_anterior"] == 1


def test_descuento_sin_respaldo_avisa_solo_al_empezar(spark):  # noqa: F811
    """El descuento sin respaldo se avisa el primer día, no cada día que sigue."""
    filas = ([fila(d, 1_000_000, 1_000_000) for d in range(30)]
             + [fila(30, 900_000, 2_000_000), fila(31, 900_000, 2_000_000)])
    ev = eventos.fact_evento_comercial(fact(spark, filas), P).filter("tipo_evento = 'DESCUENTO_SIN_RESPALDO'")
    assert [r["fecha_key"] for r in ev.collect()] == [key(30)]


def test_brecha_no_usa_precios_atipicos(spark):  # noqa: F811
    """La brecha entre cadenas deja fuera los precios atípicos."""
    cols = ("fecha_key int, producto_key string, tienda_key int, precio_venta long, disponible boolean, "
            "metodo_emparejamiento string, motivos_atipico string")
    filas = [(20261119, "P1", 1, 1_000_000, True, "EAN", None),          # Alkosto
             (20261119, "P1", 3, 1_050_000, True, "EAN", None),          # Jumbo
             (20261119, "P1", 4, 3_000_000, True, "EAN", "CAMBIO_BRUSCO")]  # Olímpica, atípico
    b = oro.kpi_brecha_precio(spark.createDataFrame(filas, cols), oro.dim_tienda(spark)).first()
    assert b["n_cadenas"] == 2
    assert b["precio_max"] == 1_050_000
    assert b["brecha_pct"] == pytest.approx(0.05)


def test_entra_a_evaluacion_no_es_un_descuento_nuevo(spark):  # noqa: F811
    # La oferta siempre anunció descuento, pero solo desde el día 20 tiene historial suficiente: ese día
    # entra a evaluación ya marcada. No es una alerta nueva.
    """Una oferta que llega marcada al empezar a evaluarse no genera alerta."""
    filas = [fila(d, 900_000, 2_000_000) for d in range(21)]
    ev = eventos.fact_evento_comercial(fact(spark, filas), P)
    tipos = {(r["tipo_evento"], r["fecha_key"]) for r in ev.collect()}
    assert ("ENTRA_A_EVALUACION", key(20)) in tipos
    assert not any(t == "DESCUENTO_SIN_RESPALDO" for t, _ in tipos)


def test_descuento_sin_respaldo_no_rebota_en_siete_dias(spark):  # noqa: F811
    """Si el descuento se interrumpe un día y vuelve antes de siete, no se avisa de nuevo."""
    base = [fila(d, 1_000_000, 1_000_000) for d in range(30)]
    filas = base + [fila(30, 900_000, 2_000_000), fila(31, 1_000_000, 1_000_000), fila(32, 900_000, 2_000_000)]
    ev = eventos.fact_evento_comercial(fact(spark, filas), P).filter("tipo_evento = 'DESCUENTO_SIN_RESPALDO'")
    assert [r["fecha_key"] for r in ev.collect()] == [key(30)]


def test_producto_nuevo_no_cuenta_una_ficha_que_cambio_de_codigo(spark):  # noqa: F811
    """Una ficha que ya existía con otro código no cuenta como producto nuevo."""
    cols = COLUMNAS
    filas = [(key(0), "P1", 1, 1_000_000, 1_000_000, None, True, "u1", "b", None),
             (key(1), "P1", 1, 1_000_000, 1_000_000, None, True, "u1", "b", None),
             (key(2), "P2", 1, 1_000_000, 1_000_000, None, True, "u1", "b", None),   # misma ficha, otro código
             (key(2), "P3", 1, 500_000, 500_000, None, True, "u3", "b", None)]       # ficha nueva
    ev = eventos.fact_evento_comercial(detector.agregar_columnas(spark.createDataFrame(filas, cols), P), P)
    nuevos = sorted(r["producto_key"] for r in ev.filter("tipo_evento = 'PRODUCTO_NUEVO'").collect())
    assert nuevos == ["P3"]


def test_desaparecido_usa_la_siguiente_captura_valida(spark):  # noqa: F811
    """Un producto desaparece según la siguiente captura válida de la tienda, no el día siguiente."""
    filas = [fila(0, 1_000_000, 1_000_000), fila(0, 800_000, 800_000, producto="P2"),
             fila(1, 800_000, 800_000, producto="P2"), fila(3, 800_000, 800_000, producto="P2")]
    validas = spark.createDataFrame([(1, key(0)), (1, key(3))], "tienda_key int, fecha_key int")
    ev = eventos.fact_evento_comercial(fact(spark, filas), P, validas).filter("tipo_evento = 'DESAPARECIDO'")
    r = ev.collect()
    assert [(x["producto_key"], x["fecha_key"], x["fecha_anterior_key"], x["dias_desde_anterior"]) for x in r] ==         [("P1", key(3), key(0), 3)]


def test_detector_estado_y_fecha_de_referencia(spark):  # noqa: F811
    """Estado del detector y fecha del precio de referencia."""
    filas = ([fila(d, 1_000_000, 1_000_000) for d in range(25)] + [fila(d, 950_000, 950_000) for d in range(25, 30)]
             + [fila(30, 900_000, 2_000_000), fila(31, 900_000, 900_000, disponible=False)])
    d = por_dia(fact(spark, filas))
    assert d[key(30)]["estado_detector"] == "SIN_RESPALDO"
    assert str(d[key(30)]["fecha_precio_referencia"]) == str(INICIO + timedelta(days=29))
    assert d[key(29)]["estado_detector"] == "SIN_DESCUENTO"
    assert d[key(31)]["estado_detector"] == "SIN_EXISTENCIAS"
    pocos = por_dia(fact(spark, [fila(0, 1_000_000, 1_000_000), fila(1, 900_000, 2_000_000)]))
    assert pocos[key(1)]["estado_detector"] == "HISTORIAL_INSUFICIENTE"


def test_brecha_sin_desempate_alfabetico(spark):  # noqa: F811
    """Con precios iguales, la brecha no elige la cadena por orden alfabético."""
    cols = ("fecha_key int, producto_key string, tienda_key int, precio_venta long, disponible boolean, "
            "metodo_emparejamiento string, motivos_atipico string, url string")
    filas = [(20261121, "P1", 1, 1_000_000, True, "EAN", None, "a"),    # Alkosto
             (20261121, "P1", 2, 1_000_000, True, "EAN", None, "k"),    # Ktronix (misma cadena)
             (20261121, "P1", 3, 1_000_000, True, "EAN", None, "j"),    # Jumbo: empata en el mínimo
             (20261121, "P1", 4, 1_200_000, True, "EAN", None, "o")]    # Olímpica: más cara
    f = spark.createDataFrame(filas, cols)
    t = oro.dim_tienda(spark)
    b = oro.kpi_brecha_precio(f, t).first()
    assert b["cadena_mas_barata_unica"] is None and b["n_cadenas_en_minimo"] == 2
    assert b["cadenas_en_minimo"] == "Cencosud (Jumbo), Colombiana de Comercio (Alkosto/Ktronix)"
    assert b["cadena_mas_cara"] == "Olímpica" and b["tiendas_max"] == "Olímpica" and b["url_max"] == "o"
    assert b["tiendas_min"] == "Alkosto, Ktronix, Jumbo" and b["es_empate"] is False
    c = {r["cadena"]: r for r in oro.kpi_brecha_cadena(f, t).collect()}
    assert c["Olímpica"]["es_maximo"] and not c["Olímpica"]["es_minimo"]
    assert c["Cencosud (Jumbo)"]["es_minimo"] and not c["Cencosud (Jumbo)"]["es_minimo_unico"]
    assert c["Colombiana de Comercio (Alkosto/Ktronix)"]["tiendas"] == "Alkosto, Ktronix"


def test_precio_diario_con_observacion_anterior(spark):  # noqa: F811
    """Cada día lleva el precio y la existencia de la observación anterior."""
    filas = [fila(0, 1_000_000, 1_000_000), fila(3, 900_000, 1_000_000, disponible=False)]
    d = por_dia(oro.agregar_anterior(fact(spark, filas)))
    assert d[key(3)]["precio_anterior"] == 1_000_000 and d[key(3)]["disponible_anterior"] is True
    assert d[key(3)]["dias_desde_anterior"] == 3 and d[key(0)]["fecha_anterior_key"] is None
