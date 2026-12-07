# -*- coding: utf-8 -*-
"""Reglas de la validación y de precios atípicos, sin Spark."""
from src.medallon import atipicos
from src.validacion import reglas
from src.validacion.metricas import _tabla, resumen_metas


def producto(key, cadena, referencia="UN55U8000F", marca="SAMSUNG", pulgadas=55):
    """Producto de ejemplo en una cadena, con sus atributos."""
    return {"producto_key": key, "cadena": cadena, "marca": marca, "pulgadas": pulgadas, "referencia": referencia}


def test_pares_perdidos_misma_clave_en_otra_cadena():
    """Un mismo modelo con GTIN distinto en dos cadenas es un par perdido."""
    filas = [producto("A", "Éxito"), producto("B", "Jumbo"),            # mismo modelo, GTIN distinto
             producto("C", "Éxito", "QN65Q7F"), producto("C", "Jumbo", "QN65Q7F"),   # ya emparejado
             producto("D", "Éxito", "UN50U8000F", pulgadas=50)]          # solo una cadena, sin par
    salida = reglas.pares_perdidos(filas)
    assert {s["producto_key"] for s in salida} == {"A", "B"}
    assert len({s["clave"] for s in salida}) == 1
    assert salida[0]["cadenas_candidatas"] == "Jumbo"


def test_pares_perdidos_no_une_dentro_de_la_misma_cadena():
    # Alkosto y Ktronix son la misma cadena: dos GTIN del mismo modelo ahí no son un par perdido.
    """Dos GTIN del mismo modelo dentro de una cadena no son un par perdido."""
    filas = [producto("A", "Colombiana"), producto("B", "Colombiana")]
    assert reglas.pares_perdidos(filas) == []


def test_pares_perdidos_exige_mismas_pulgadas():
    """La misma serie en otro tamaño no es un par perdido."""
    filas = [producto("A", "Éxito", "U8000F", pulgadas=55), producto("B", "Jumbo", "U8000F", pulgadas=65)]
    assert reglas.pares_perdidos(filas) == []


def test_motivos_atipico():
    """Cada control de precio atípico por separado."""
    assert atipicos.motivos_atipico(2_000_000, 2_500_000, [2_100_000], 1_900_000) == []
    assert atipicos.motivos_atipico(0) == ["SIN_PRECIO"]
    assert "BAJO_RANGO" in atipicos.motivos_atipico(150_000)
    assert "SOBRE_RANGO" in atipicos.motivos_atipico(99_000_000)
    assert "VENTA_MAYOR_QUE_LISTA" in atipicos.motivos_atipico(3_000_000, 2_000_000)
    assert "DESCUENTO_EXCESIVO" in atipicos.motivos_atipico(500_000, 2_000_000)
    assert "LEJOS_DE_OTRAS_CADENAS" in atipicos.motivos_atipico(3_999_997, None, [39_999_900, 41_000_000])
    assert "CAMBIO_BRUSCO" in atipicos.motivos_atipico(1_000_000, None, None, 2_500_000)


def precio(fecha, sitio, cadena, venta, producto="P", disponible=True, lista=None, metodo="EAN"):
    """Precio diario de ejemplo de un producto en un sitio."""
    return {"fecha": fecha, "producto_key": producto, "sitio": sitio, "cadena": cadena, "precio_venta": venta,
            "precio_lista": lista, "disponible": disponible, "metodo_emparejamiento": metodo}


def test_marcar_compara_con_dos_o_mas_cadenas_con_stock():
    # El error de notación científica de SAP Commerce (3.999.997 en lugar de 39.999.900) se detecta
    # porque hay otras 2 cadenas con stock; con una sola no se marca a ninguna de las dos.
    """Un precio lejos de otras cadenas se marca solo con suficiente referencia."""
    dia = [precio(1, "alkosto", "A", 3_999_997), precio(1, "jumbo", "J", 39_999_900),
           precio(1, "exito", "E", 41_000_000), precio(1, "olimpica", "O", 1_000_000, disponible=False)]
    marcadas = {f["sitio"]: f["motivos_atipico"] for f in atipicos.marcar(dia)}
    assert marcadas == {"alkosto": "LEJOS_DE_OTRAS_CADENAS", "jumbo": None, "exito": None, "olimpica": None}
    # Con una sola cadena más solo se marca el sitio que no publica precio de lista (patrón de una lista
    # publicada como venta); si los dos publican lista, ninguno.
    dos = [precio(1, "alkosto", "A", 1_500_000, lista=1_800_000), precio(1, "exito", "E", 3_200_000)]
    assert {f["sitio"]: f["motivos_atipico"] for f in atipicos.marcar(dos)} == {
        "alkosto": None, "exito": "LEJOS_DE_OTRAS_CADENAS"}
    dos_con_lista = [precio(1, "alkosto", "A", 1_500_000, lista=1_800_000),
                     precio(1, "exito", "E", 3_200_000, lista=3_500_000)]
    assert all(f["motivos_atipico"] is None for f in atipicos.marcar(dos_con_lista))


def test_marcar_cambio_brusco_frente_al_dia_anterior():
    """Una variación de más del 50% frente al día anterior se marca como cambio brusco."""
    serie = [precio(2, "exito", "E", 900_000), precio(1, "exito", "E", 2_000_000), precio(3, "exito", "E", 950_000)]
    motivos = {f["fecha"]: f["motivos_atipico"] for f in atipicos.marcar(serie)}
    assert motivos == {1: None, 2: "CAMBIO_BRUSCO", 3: None}


def test_marcar_cambio_brusco_solo_entre_dias_con_stock():
    # Éxito (VTEX), sin stock, publica el precio de lista como precio (por ejemplo, un TCL de 65" pasa de
    # 3.999.900 a 7.999.900). Ese día no se compara ni sirve de referencia para la vuelta del stock.
    """Los días sin existencias no se comparan ni sirven de referencia."""
    serie = [precio(1, "exito", "E", 3_999_900, 7_999_900), precio(2, "exito", "E", 7_999_900, disponible=False),
             precio(3, "exito", "E", 3_999_900, 7_999_900)]
    marcadas = {f["fecha"]: f for f in atipicos.marcar(serie)}
    assert {k: f["motivos_atipico"] for k, f in marcadas.items()} == {1: None, 2: None, 3: None}
    assert marcadas[3]["precio_anterior"] == 3_999_900


def test_muestra_estratificada_reproducible():
    """La muestra estratificada se repite igual con la misma semilla."""
    filas = [{"sitio": s, "producto_key": str(i), "url": f"u{i}"} for s in ("a", "b") for i in range(20)]
    filas += [{"sitio": "c", "producto_key": "x", "url": "ux"}]
    m1 = reglas.muestra_estratificada(filas, 5, semilla=20261018)
    m2 = reglas.muestra_estratificada(list(reversed(filas)), 5, semilla=20261018)
    assert m1 == m2
    assert [f["sitio"] for f in m1].count("a") == 5 and [f["sitio"] for f in m1].count("c") == 1


def test_resumen_metas_y_tabla():
    """Resumen frente a las metas y tiempo de proceso según el origen de las corridas."""
    r = {"completitud": [{"completos": 95, "registros": 100}],
         "cobertura": [{"con_datos": 80, "vigentes": 100}],
         "emparejamiento": [{"en_2_o_mas_cadenas": 90, "no_unidos": 10, "ofertas_emparejadas": 87,
                             "ofertas_con_stock": 100}],
         "capturas": [{"minutos": 34.0, "sitios": 5}], "medallon": [{"minutos": 4.1}],
         "hechos": {"duplicados": 0, "pct_trazables": 1.0, "ruta_existe_en_lago": 10, "filas": 10}}
    filas = {f["metrica"]: f for f in resumen_metas(r)}
    assert filas["Completitud (RNF-02)"]["cumple"] == "Sí"
    assert filas["Cobertura (RNF-03)"]["cumple"] == "No"
    assert filas["Emparejamiento por productos"]["valor"] == 0.9
    assert filas["Tiempo captura + medallón (RNF-01), peor caso"]["valor"] == "38,1 min"
    # Con corridas de Synapse cuentan las pipelines (punta a punta), no el registro de ejecuciones.
    r["pipelines"] = [{"pipeline": "pl_captura_diaria", "estado": "Succeeded", "minutos": 34.3},
                      {"pipeline": "pl_medallon_semanal", "estado": "Succeeded", "minutos": 5.8},
                      {"pipeline": "pl_medallon_semanal", "estado": "Failed", "minutos": 50.0}]
    filas = {f["metrica"]: f for f in resumen_metas(r)}
    assert filas["Tiempo captura + medallón (RNF-01), peor caso"]["valor"] == "40,1 min"
    # Con el orquestador cuenta su corrida más larga, que ya suma captura y medallón del mismo día.
    r["pipelines"] += [{"pipeline": "pl_orquestador_diario", "estado": "Succeeded", "minutos": 127.4},
                       {"pipeline": "pl_orquestador_diario", "estado": "Succeeded", "minutos": 86.0},
                       {"pipeline": "pl_orquestador_diario", "estado": "Failed", "minutos": 200.0}]
    filas = {f["metrica"]: f for f in resumen_metas(r)}
    assert filas["Tiempo captura + medallón (RNF-01), peor caso"]["valor"] == "127,4 min"
    assert filas["Tiempo captura + medallón (RNF-01), peor caso"]["cumple"] == "Sí"
    assert "95,0 %" in _tabla([{"pct": 0.95}], ["pct"])
    assert "100,0 %" in _tabla([{"pct": 1.0}], ["pct"])


def oferta(key, cadena, referencia="UN55U8000F", marca="SAMSUNG", pulgadas=55, titulo=None):
    """Oferta de ejemplo con título."""
    return {**producto(key, cadena, referencia, marca, pulgadas), "titulo": titulo or f"Televisor {marca} {referencia}"}


def test_identificacion_unidos_consistentes_y_no_unidos():
    """Identificación: unidos consistentes, unidos con otra referencia y productos sin unir."""
    filas = [oferta("A", "Éxito"), oferta("A", "Jumbo", "55U8000F"),                 # unido y consistente
             oferta("B", "Éxito", "QN65Q7F", pulgadas=65), oferta("B", "Olímpica", "QN65Q8F", pulgadas=65),  # otra ref
             oferta("C", "Colombiana", "VGSCFH75SGMZX", pulgadas=75),                 # mismo modelo, otro GTIN
             oferta("D", "Éxito", "VGSCFH75SGMZX", pulgadas=75),
             oferta("E", "Jumbo", "UN50U8000F", pulgadas=50)]                         # solo una cadena, sin par
    resumen, detalle = reglas.identificacion(filas)
    assert resumen == {"unidos": 2, "unidos_consistentes": 1, "no_unidos_candidatos": 1,
                       "pct_identificacion": round(1 / 3, 4), "pct_precision": 0.5,
                       "unidos_correctos_revision": 1, "pct_identificacion_revisada": round(1 / 3, 4),
                       "pct_precision_revisada": 0.5}
    assert {(d["tipo"], d["productos"]) for d in detalle} == {("INCONSISTENTE", "B"), ("NO_UNIDO", "C,D")}


def test_identificacion_titulo_similar_solo_sin_referencia():
    """Un título parecido solo cuenta como candidato cuando no hay referencia."""
    sin_ref = [oferta("A", "Éxito", None, "KALLEY", 32, 'Televisor KALLEY 32" HD Smart Android K-ATV32'),
               oferta("B", "Jumbo", None, "KALLEY", 32, 'TV KALLEY 32 pulgadas HD Smart Android K-ATV32')]
    assert reglas.identificacion(sin_ref)[0]["no_unidos_candidatos"] == 1
    # Con referencias distintas no basta un título parecido (U8000F frente a U7000F).
    otra_ref = [oferta("A", "Éxito"), oferta("B", "Jumbo", "UN55U7000F")]
    assert reglas.identificacion(otra_ref)[0]["no_unidos_candidatos"] == 0
    # Ni con otro tamaño: los títulos de una serie solo cambian en las pulgadas.
    otro_tamano = [oferta("A", "Éxito", None, titulo="Televisor Samsung 55 Crystal"),
                   oferta("B", "Jumbo", None, pulgadas=65, titulo="Televisor Samsung 65 Crystal")]
    assert reglas.identificacion(otro_tamano)[0]["no_unidos_candidatos"] == 0


def test_identificacion_misma_cadena_no_es_par_perdido():
    """Dos productos de la misma cadena no cuentan como par sin unir."""
    filas = [oferta("A", "Colombiana"), oferta("B", "Colombiana")]
    assert reglas.identificacion(filas)[0] == {"unidos": 0, "unidos_consistentes": 0, "no_unidos_candidatos": 0,
                                               "pct_identificacion": None, "pct_precision": None,
                                               "unidos_correctos_revision": 0, "pct_identificacion_revisada": None,
                                               "pct_precision_revisada": None}


def test_identificacion_revisada_acepta_mismo_gtin_valido():
    # Challenger publica la referencia distinto en cada cadena, pero el GTIN es el mismo y es válido.
    """En la medida revisada, un unido con el mismo GTIN válido es correcto aunque cambie la referencia."""
    filas = [oferta("07705191046334", "Éxito", "KG290", "CHALLENGER", 65),
             oferta("07705191046334", "Olímpica", "QLED65KG290", "CHALLENGER", 65),
             oferta("07705191046335", "Éxito", "AAA111", "CHALLENGER", 55),      # dígito de control errado
             oferta("07705191046335", "Jumbo", "BBB222", "CHALLENGER", 55)]
    resumen, detalle = reglas.identificacion(filas)
    assert resumen["unidos_consistentes"] == 0
    assert resumen["unidos_correctos_revision"] == 1
    assert resumen["pct_identificacion_revisada"] == 0.5
    assert {d["productos"]: d["gtin_valido"] for d in detalle} == {"07705191046334": "S", "07705191046335": "N"}


def test_consistente_tolera_atributo_ausente_y_sufijo_regional():
    """La consistencia tolera un atributo ausente y un sufijo regional, pero no otro tamaño."""
    assert reglas.consistente([oferta("A", "Éxito", "HYLED4326"), oferta("A", "Jumbo", "HYLED4326QG")])
    assert reglas.consistente([oferta("A", "Éxito"), oferta("A", "Jumbo", None)])
    assert not reglas.consistente([oferta("A", "Éxito"), oferta("A", "Jumbo", pulgadas=65)])
    assert not reglas.consistente([oferta("A", "Éxito"), oferta("A", "Jumbo", marca="LG")])


def test_resumen_metas_identificacion():
    """El resumen informa la identificación automática y la revisada."""
    r = {"completitud": [], "cobertura": [], "capturas": [], "medallon": [],
         "emparejamiento": [{"en_2_o_mas_cadenas": 10, "no_unidos": 0, "ofertas_emparejadas": 1, "ofertas_con_stock": 1,
                             "unidos": 10, "unidos_consistentes": 9, "no_unidos_candidatos": 2}],
         "hechos": {"duplicados": 0, "pct_trazables": None}}
    filas = {f["metrica"]: f for f in resumen_metas(r)}
    assert filas["Identificación correcta (H1)"]["valor"] == 0.75
    assert filas["Identificación correcta (H1)"]["cumple"] == "No"
    assert filas["Precisión del emparejamiento"]["valor"] == 0.9
    r["emparejamiento"][0]["unidos_correctos_revision"] = 10
    filas = {f["metrica"]: f for f in resumen_metas(r)}
    assert filas["Identificación correcta (H1), tras la revisión"]["valor"] == round(10 / 12, 4)
    assert filas["Precisión del emparejamiento, tras la revisión"]["valor"] == 1.0


def test_marcar_cambio_brusco_persiste_mientras_no_cambie_el_precio():
    # Un Caixun de Olímpica sube de 1.299.900 a 3.699.900 y se queda ahí varios días.
    """La marca de cambio brusco se mantiene mientras el precio anómalo siga publicado."""
    serie = [precio(1, "olimpica", "O", 1_299_900), precio(2, "olimpica", "O", 3_699_900),
             precio(3, "olimpica", "O", 3_699_900), precio(4, "olimpica", "O", 3_699_900, disponible=False),
             precio(5, "olimpica", "O", 3_699_900), precio(6, "olimpica", "O", 1_399_900)]
    motivos = {f["fecha"]: f["motivos_atipico"] for f in atipicos.marcar(serie)}
    assert motivos[2] == motivos[3] == motivos[5] == "CAMBIO_BRUSCO"
    assert motivos[4] is None              # sin existencias no se evalúa
    assert motivos[6] is None              # el regreso al precio habitual no se marca


def test_marcar_lista_publicada_como_venta():
    """Se marca el precio de lista publicado como precio de venta."""
    serie = [precio(1, "olimpica", "O", 1_299_900, lista=3_699_900),
             precio(20, "olimpica", "O", 3_699_900),                 # sin lista y vende al precio tachado
             precio(20, "jumbo", "J", 1_299_900, lista=1_999_900),   # otra cadena a menos de la mitad
             precio(25, "olimpica", "O", 3_699_900),                 # sin otra cadena: fin de promoción
             precio(45, "olimpica", "O", 3_699_900, producto="Q"),   # otro producto: no cuenta
             precio(60, "olimpica", "O", 3_699_900)]                 # la lista tiene más de 30 días
    motivos = {(f["producto_key"], f["sitio"], f["fecha"]): f["motivos_atipico"] for f in atipicos.marcar(serie)}
    motivos = {(p, d): m for (p, s, d), m in motivos.items() if s == "olimpica"}
    assert "LISTA_COMO_VENTA" in motivos[("P", 20)]
    assert "LISTA_COMO_VENTA" not in (motivos[("P", 25)] or "")
    assert motivos[("Q", 45)] is None
    assert "LISTA_COMO_VENTA" not in (motivos[("P", 60)] or "")
