# -*- coding: utf-8 -*-
"""Segunda parte de las mejoras del tablero (30-nov-2026): lo que usa las columnas nuevas de oro (medallón 0.9).

Modelo: observación anterior y estado del detector en fact_precio_diario, cadenas y tiendas de los extremos en
kpi_brecha_precio, tabla kpi_brecha_cadena (empates sin desempate por nombre), evidencia y nombre legible de los
eventos y marca del último día en el calendario. Informe: variación de precios para los mismos modelos, barras
por cadena con empates, detalle de la brecha con tiendas y fichas de los extremos, tarjeta de desaparecidos y
tipos de evento legibles.

Requiere que oro ya tenga esas columnas (Direct Lake falla si el modelo pide una columna que no existe).
Es idempotente. Uso: .venv/Scripts/python powerbi/herramientas/mejorar_tablero_30nov_oro.py
Después: infra/fabric.py --area <id> --pasos modelo,informe
"""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agregar_paginas_detector import columna  # noqa: E402
from generar_pbip import tag  # noqa: E402
import mejorar_tablero_30nov as m  # noqa: E402

DEF = m.RAIZ / "TFM_Precios.SemanticModel" / "definition"
F, B, J, KC = m.F, m.B, m.J, "kpi_brecha_cadena"

COLUMNAS = {
    F: [("fecha_anterior_key", "int64", "0", True), ("precio_anterior", "int64", "\\$ #,0", False),
        ("disponible_anterior", "boolean", None, False), ("dias_desde_anterior", "int64", "0", False),
        ("estado_detector", "string", None, False), ("fecha_precio_referencia", "dateTime", "dd/mm/yyyy", False)],
    B: [("n_cadenas_en_minimo", "int64", "0", False), ("cadenas_en_minimo", "string", None, False),
        ("cadena_mas_barata_unica", "string", None, False), ("cadena_mas_cara", "string", None, False),
        ("tiendas_min", "string", None, False), ("url_min", "string", None, False),
        ("tiendas_max", "string", None, False), ("url_max", "string", None, False), ("es_empate", "boolean", None, False)],
    J: [("tipo_evento_texto", "string", None, False), ("orden_tipo", "int64", "0", True),
        ("lista_anterior", "int64", "\\$ #,0", False), ("disponible_anterior", "boolean", None, False),
        ("disponible_actual", "boolean", None, False), ("hueco_observacion", "boolean", None, False)],
    "dim_calendario": [("es_ultimo_dia", "boolean", None, False)],
}
URLS = {(B, "url_min"), (B, "url_max")}

MEDIDAS = [
    (F, "Variación mismos modelos %",
     f"VAR _pares = FILTER ( {F}, {F}[disponible] == TRUE () && {F}[disponible_anterior] == TRUE ()\n"
     f"    && {F}[dias_desde_anterior] <= 3 && ISBLANK ( {F}[motivos_atipico] ) )\n"
     f"RETURN DIVIDE ( SUMX ( _pares, {F}[precio_venta] ), SUMX ( _pares, {F}[precio_anterior] ) ) - 1",
     "0.0%", "Evolución",
     "Variación del precio de los mismos modelos frente a su observación anterior (con existencias en ambas, "
     "a 3 días o menos y sin precios atípicos)."),
    (F, "Pares comparados",
     f"COUNTROWS ( FILTER ( {F}, {F}[disponible] == TRUE () && {F}[disponible_anterior] == TRUE ()\n"
     f"    && {F}[dias_desde_anterior] <= 3 && ISBLANK ( {F}[motivos_atipico] ) ) )",
     "#,0", "Evolución", "Ofertas que entran en la variación de los mismos modelos."),
    (KC, "Más barata sola", f"CALCULATE ( COUNTROWS ( {KC} ), {KC}[es_minimo_unico] == TRUE () )", "#,0",
     "Brecha entre cadenas", "Producto-días en que la cadena tuvo el menor precio sin empate."),
    (KC, "Empata en el mínimo",
     f"CALCULATE ( COUNTROWS ( {KC} ), {KC}[es_minimo] == TRUE (), {KC}[es_minimo_unico] == FALSE () )", "#,0",
     "Brecha entre cadenas", "Producto-días en que la cadena comparte el menor precio con otra."),
    (KC, "No es la más barata", f"CALCULATE ( COUNTROWS ( {KC} ), {KC}[es_minimo] == FALSE () )", "#,0",
     "Brecha entre cadenas", "Producto-días en que la cadena tuvo un precio mayor que el mínimo."),
    (KC, "Participación", f"COUNTROWS ( {KC} )", "#,0", "Brecha entre cadenas",
     "Producto-días en que la cadena tuvo precio comparable."),
]


def tabla_cadena():
    ruta = DEF / "tables" / f"{KC}.tmdl"
    if ruta.exists():
        return False
    cols = [("fecha_key", "int64", None, True), ("producto_key", "string", None, True), ("cadena", "string", None, False),
            ("precio", "int64", "\\$ #,0", False), ("tiendas", "string", None, False), ("url", "string", None, False),
            ("n_cadenas", "int64", "0", False), ("es_minimo", "boolean", None, False),
            ("n_cadenas_en_minimo", "int64", "0", False), ("es_minimo_unico", "boolean", None, False),
            ("es_maximo", "boolean", None, False)]
    texto = (f"/// Producto × día × cadena de los productos comparados: precio de la cadena y si es el mínimo (solo o "
             f"empatado) o el máximo.\ntable {KC}\n\tlineageTag: {tag(KC)}\n\n"
             + "".join(columna(KC, n, t, f, o, "WebUrl" if n == "url" else None) for n, t, f, o in cols)
             + f"\tpartition {KC} = m\n\t\tmode: import\n\t\tsource =\n\t\t\t\tlet\n"
               f"\t\t\t\t    Origen = Sql.Database(Servidor, BaseDatos),\n"
               f"\t\t\t\t    Vista = Origen{{[Schema = \"oro\", Item = \"{KC}\"]}}[Data]\n"
               f"\t\t\t\tin\n\t\t\t\t    Vista\n\n\tannotation PBI_ResultType = Table\n\n")
    ruta.write_text(texto, encoding="utf-8")
    rel = DEF / "relationships.tmdl"
    r = rel.read_text(encoding="utf-8")
    for col, dest in (("fecha_key", "dim_calendario.fecha_key"), ("producto_key", "dim_producto.producto_key")):
        r = r.rstrip("\n") + f"\n\nrelationship {tag(KC, 'rel', col)}\n\tfromColumn: {KC}.{col}\n\ttoColumn: {dest}\n"
    rel.write_text(r, encoding="utf-8")
    mod = DEF / "model.tmdl"
    t = mod.read_text(encoding="utf-8")
    t = t.replace("ref table kpi_brecha_precio\n", f"ref table kpi_brecha_precio\nref table {KC}\n", 1)
    t = t.replace('"kpi_brecha_precio",', f'"kpi_brecha_precio", "{KC}",', 1)
    mod.write_text(t, encoding="utf-8")
    return True


def columnas():
    hechas = []
    for tabla, cols in COLUMNAS.items():
        ruta = DEF / "tables" / f"{tabla}.tmdl"
        t = ruta.read_text(encoding="utf-8")
        bloque = "".join(columna(tabla, n, tipo, f, o, "WebUrl" if (tabla, n) in URLS else None)
                         for n, tipo, f, o in cols if f"\tcolumn {n}\n" not in t)
        if bloque:
            marca = f"\tpartition {tabla} = m"
            t = t.replace(marca, bloque + marca, 1)
            hechas.append(tabla)
        if tabla == J and "sortByColumn: orden_tipo" not in t:          # tipos en orden fijo (P2-05)
            t = t.replace("\tcolumn tipo_evento_texto\n\t\tdataType: string\n",
                          "\tcolumn tipo_evento_texto\n\t\tdataType: string\n\t\tsortByColumn: orden_tipo\n", 1)
        ruta.write_text(t, encoding="utf-8")
    return hechas


# ==================================================================================================== informe

def brecha():
    v = m.leer("brecha", "7f6f622cbabc5875a7fc")
    v["visual"]["visualType"] = "barChart"
    series = [("Más barata sola", "#1F5AA6"), ("Empata en el mínimo", "#9AA5B1"), ("No es la más barata", "#E3E8EF")]
    v["visual"]["query"]["queryState"] = {
        "Category": {"projections": [dict(m.col(KC, "cadena", "Cadena"), active=True)]},
        "Y": {"projections": [m.proy(KC, s) for s, _ in series]}}
    v["visual"]["objects"] = {"dataPoint": [{"properties": {"fill": m.solido(c)}, "selector": {"metadata": f"{KC}.{s}"}}
                                            for s, c in series],
                              "labels": [{"properties": {"show": m.lit("true")}}],
                              "legend": [{"properties": {"show": m.lit("true"), "position": m.txt("Top")}}]}
    m.titulo(v, "Producto-días por cadena: más barata sola, empatada en el mínimo o con precio mayor")
    m.guardar("brecha", v)
    v = m.leer("brecha", "c0ada46ba92f539cb1d5")
    m.mover(v, h=210)
    m.guardar("brecha", v)
    d = m.leer("brecha", "f0398d793e845d91be34")
    m.mover(d, x=436, y=510, w=820, h=226)
    d["visual"]["query"]["queryState"] = {"Values": {"projections": [
        m.col("dim_calendario", "fecha", "Fecha"), m.col("dim_producto", "descripcion", "Producto"),
        m.col(B, "precio_min", "Precio mínimo"), m.col(B, "cadenas_en_minimo", "Cadena(s) del mínimo"),
        m.col(B, "tiendas_min", "Tienda(s) del mínimo"), m.col(B, "precio_max", "Precio máximo"),
        m.col(B, "cadena_mas_cara", "Cadena del máximo"), m.col(B, "tiendas_max", "Tienda(s) del máximo"),
        m.col(B, "n_cadenas", "Cadenas"), m.col(B, "brecha_pct", "Brecha"), m.col(B, "brecha_abs", "Diferencia (COP)"),
        m.col(B, "url_min", "Ficha del mínimo"), m.col(B, "url_max", "Ficha del máximo")]}}
    d["visual"].pop("objects", None)
    m.titulo(d, "Detalle por producto y día (solo ofertas con existencias, sin precios atípicos)")
    m.guardar("brecha", d)


def evolucion():
    p = m.leer("evolucion", "fbce8102f259504dae03")
    m.mover(p, h=266)
    m.guardar("evolucion", p)
    v = copy.deepcopy(p)
    v["name"] = m.nombre("evolucion", "mismos-modelos")
    m.mover(v, y=p["position"]["y"] + 278, h=266)
    v["position"]["z"] = p["position"]["z"] + 10
    for rol in v["visual"]["query"]["queryState"].values():
        for pr in rol["projections"]:
            if pr["queryRef"] == f"{F}.Precio promedio":
                pr.clear()
                pr.update(m.proy(F, "Variación mismos modelos %", "Variación, mismos modelos"))
    m.titulo(v, "Variación de precios de los mismos modelos frente a su observación anterior, por tienda")
    m.guardar("evolucion", v)


def eventos():
    tarjetas = [("625613ba03d66e66d5d2", "Cambios en la oferta", "Cambios en la oferta",
                 "Cambios de precio, agotados, desaparecidos, fin de promoción y vistos por primera vez."),
                ("f3996166605f4600a985", "Cambios de precio", "Cambios de precio",
                 "Cambio del precio de venta de 10 % o más, con existencias en las dos observaciones."),
                ("8c9397533f405254595e", "Agotados", "Agotados", "Tenía existencias y dejó de tenerlas."),
                (m.nombre("eventos", "desaparecidos"), "Desaparecidos", "Desaparecidos",
                 "Tenía existencias y no aparece en la captura válida siguiente de su tienda."),
                ("0f90c1607bbd46526375", "Fin de promoción", "Fin de promoción",
                 "El descuento anunciado desapareció y el precio de venta subió."),
                ("2d628866e9d3cfad8fcc", "Productos nuevos", "Vistos por primera vez",
                 "Primera observación de la oferta con existencias en la tienda."),
                ("99b2d2608393c9ce3746", "Descuentos sin respaldo nuevos", "Alertas de descuento nuevas",
                 "Ofertas que el detector empieza a marcar y que antes estaban evaluadas sin marca o sin descuento.")]
    for i, (vid, medida, etiqueta, ayuda) in enumerate(tarjetas):
        m.tarjeta("eventos", vid, J, medida, etiqueta, ayuda, x=24 + i * 176, y=192, w=168, h=84)
    v = m.leer("eventos", "76667983896294969b07")
    for pr in v["visual"]["query"]["queryState"]["Category"]["projections"]:
        if pr["queryRef"] == f"{J}.tipo_evento":
            pr.clear()
            pr.update(dict(m.col(J, "tipo_evento_texto", "Tipo de evento"), active=True))
    m.guardar("eventos", v)
    t = m.tabla_proyecciones("eventos", "c7d06f995b8c7b4a0fd5", [
        m.col("dim_calendario", "fecha", "Fecha"), m.col(J, "tipo_evento_texto", "Tipo de evento"),
        m.col("dim_tienda", "tienda", "Tienda"), m.col("dim_producto", "marca", "Marca"),
        m.col("dim_producto", "referencia", "Referencia"), m.proy(J, "Evidencia de disponibilidad", "Disponibilidad"),
        m.proy(J, "Fecha anterior", "Observación anterior"), m.col(J, "dias_desde_anterior", "Días desde la anterior"),
        m.proy(J, "Hueco en la serie", "Hueco"), m.col(J, "precio_anterior", "Antes"), m.col(J, "precio_actual", "Ahora"),
        m.col(J, "variacion_pct", "Variación"), m.col(J, "lista_anterior", "Lista anterior"),
        m.col(J, "precio_lista", "Lista"), m.col(J, "revisar_atipico", "Revisar (atípico)"), m.col(J, "url", "Página"),
        m.proy(J, "Eventos", "Eventos")])
    m.titulo(t, medida=(J, "Título eventos"))
    m.guardar("eventos", t)


def descuentos():
    t = m.leer("descuentos", "6147738e5e4bd584ffaf")
    pr = t["visual"]["query"]["queryState"]["Values"]["projections"]
    if not any(p["queryRef"] == f"{F}.fecha_precio_referencia" for p in pr):
        i = next(k for k, p in enumerate(pr) if p["queryRef"] == f"{F}.precio_referencia_30d")
        pr.insert(i + 1, m.col(F, "fecha_precio_referencia", "Fecha del mínimo"))
    m.guardar("descuentos", t)


if __name__ == "__main__":
    print("Tabla kpi_brecha_cadena:", "creada" if tabla_cadena() else "ya existía")
    print("Columnas:", ", ".join(columnas()) or "sin cambios")
    print("Medidas:", ", ".join(m.modelo(MEDIDAS)) or "sin cambios")
    brecha()
    evolucion()
    eventos()
    descuentos()
    for pagina in ("brecha", "evolucion", "eventos", "descuentos"):
        m.nombres_legibles_y_alt(pagina)
    print("Informe actualizado")
