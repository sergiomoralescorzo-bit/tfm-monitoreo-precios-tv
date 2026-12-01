# -*- coding: utf-8 -*-
"""Mejoras del tablero (30-nov-2026), según docs/Propuesta_mejora_tablero_30nov.md, aplicadas sobre el PBIP.

Modelo: medidas nuevas para separar el precio vigente del mínimo del periodo, rotular la unidad de la brecha,
contar empates, conciliar las ejecuciones, medir la cobertura de capturas programadas, mostrar el embudo del
detector y dar evidencia a cada evento. Informe: navegador de páginas y línea de filtros activos en las siete
páginas, nombres únicos, portada con seis secciones y última captura válida por tienda, y los cambios de cada
página. Solo usa columnas que ya existen en oro; las que dependen de columnas nuevas van en la segunda parte.

Es idempotente. Uso:  .venv/Scripts/python powerbi/herramientas/mejorar_tablero_30nov.py
Después: infra/fabric.py --area <id> --pasos modelo,informe (nunca publicar desde Desktop).
"""
import copy
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generar_pbip import tag  # noqa: E402

RAIZ = Path(__file__).resolve().parents[1]
TABLAS = RAIZ / "TFM_Precios.SemanticModel" / "definition" / "tables"
PAGINAS = RAIZ / "TFM_Precios.Report" / "definition" / "pages"
ESQUEMA_VISUAL = "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.7.0/schema.json"
DESPLAZAMIENTO = 40          # espacio para el navegador y la línea de filtros
ALTO_PAGINA = 760

F, E, B, J, K = "fact_precio_diario", "fact_ejecucion", "kpi_brecha_precio", "fact_evento_comercial", "kpi_calidad_captura"


def fecha(k):
    """Expresión DAX que convierte una clave yyyymmdd en fecha."""
    return f"DATE ( INT ( {k} / 10000 ), MOD ( INT ( {k} / 100 ), 100 ), MOD ( {k}, 100 ) )"


RANGO = (f"VAR _ini = CALCULATE ( MIN ( {F}[fecha_key] ), REMOVEFILTERS ( dim_tienda ), REMOVEFILTERS ( dim_producto ) )\n"
         f"VAR _fin = CALCULATE ( MAX ( {F}[fecha_key] ), REMOVEFILTERS ( dim_tienda ), REMOVEFILTERS ( dim_producto ) )\n")


def lista(columna):
    return (f"IF ( ISFILTERED ( {columna} ), CONCATENATEX ( VALUES ( {columna} ), {columna}, \", \", {columna}, ASC ), "
            "\"todas\" )")


DIAS_CON_EJECUCION = (f"FILTER ( VALUES ( dim_calendario[fecha_key] ), "
                      f"CALCULATE ( COUNTROWS ( {E} ), REMOVEFILTERS ( dim_tienda ) ) > 0 )")

# (tabla, nombre, expresión, formato, carpeta, descripción)
MEDIDAS = [
    # ---------------------------------------------------------------- navegación y filtros (P1-03, P1-04)
    (F, "Texto filtros activos",
     RANGO + f"VAR _t = {lista('dim_tienda[tienda]')}\nVAR _m = {lista('dim_producto[marca]')}\n"
     f"VAR _p = {lista('dim_producto[pulgadas]')}\nVAR _te = {lista('dim_producto[tecnologia]')}\n"
     "RETURN\n    IF ( NOT ISBLANK ( _ini ),\n"
     f"        \"Periodo: \" & FORMAT ( {fecha('_ini')}, \"dd/mm/yyyy\" ) & \" a \" & FORMAT ( {fecha('_fin')}, \"dd/mm/yyyy\" )\n"
     "            & \"  ·  Tiendas: \" & _t & \"  ·  Marcas: \" & _m & \"  ·  Pulgadas: \" & _p & \"  ·  Tecnología: \" & _te,\n"
     "        \"Sin datos para los filtros elegidos\" )",
     None, "Navegación", "Periodo y filtros activos de la página, en una línea."),
    # ---------------------------------------------------------------- vista general (P0-02, P0-03, P1-09)
    (F, "Fecha última captura tienda",
     f"CALCULATE ( MAX ( {F}[fecha_key] ), ALLSELECTED ( dim_calendario ), REMOVEFILTERS ( dim_producto ) )",
     "0", "Vista general", "Fecha (aaaammdd) de la última captura con datos de la tienda dentro del periodo elegido."),
    (F, "Menor precio vigente",
     "MINX (\n    DISTINCT ( dim_tienda[tienda_key] ),\n    VAR _u = [Fecha última captura tienda]\n"
     "    RETURN CALCULATE ( [Precio mínimo], REMOVEFILTERS ( dim_calendario ), dim_calendario[fecha_key] = _u )\n)",
     "\\$ #,0", "Vista general",
     "Menor precio con existencias en la última captura de cada tienda dentro del periodo (precio que se puede comprar hoy)."),
    (F, "Tiendas precio vigente",
     "VAR _p = [Menor precio vigente]\nRETURN\n    IF ( NOT ISBLANK ( _p ),\n        CONCATENATEX (\n"
     "            FILTER ( DISTINCT ( dim_tienda[tienda] ),\n                VAR _u = [Fecha última captura tienda]\n"
     f"                RETURN CALCULATE ( COUNTROWS ( {F} ), REMOVEFILTERS ( dim_calendario ), dim_calendario[fecha_key] = _u,\n"
     f"                    {F}[precio_venta] = _p, {F}[disponible] = TRUE () ) > 0 ),\n"
     "            dim_tienda[tienda], \", \", dim_tienda[tienda], ASC ) )",
     None, "Vista general", "Tiendas que ofrecen el precio vigente; si hay empate se listan todas."),
    (F, "Estado de la oferta",
     "VAR _vig = [Menor precio vigente]\nVAR _ult = [Última fecha con precio]\n"
     "VAR _obs = SUMX ( DISTINCT ( dim_tienda[tienda_key] ), VAR _u = [Fecha última captura tienda] RETURN\n"
     f"    CALCULATE ( COUNTROWS ( {F} ), REMOVEFILTERS ( dim_calendario ), dim_calendario[fecha_key] = _u ) )\n"
     f"VAR _txt = IF ( NOT ISBLANK ( _ult ), \" (último precio: \" & FORMAT ( {fecha('_ult')}, \"dd/mm/yyyy\" ) & \")\" )\n"
     "RETURN\n    SWITCH ( TRUE (),\n        NOT ISBLANK ( _vig ), \"Con existencias\",\n"
     "        _obs > 0, \"Sin existencias en la última captura\" & _txt,\n"
     "        NOT ISBLANK ( _ult ), \"No observado en la última captura\" & _txt,\n"
     "        \"Sin precio en el periodo\" )",
     None, "Vista general", "Con existencias, sin existencias o no observado en la última captura de su tienda."),
    (F, "Fecha último precio",
     f"VAR _k = [Última fecha con precio]\nRETURN IF ( NOT ISBLANK ( _k ), FORMAT ( {fecha('_k')}, \"dd/mm/yyyy\" ) )",
     None, "Vista general", "Fecha del último precio con existencias dentro del periodo."),
    (F, "Productos con existencias",
     f"CALCULATE ( [Productos], {F}[disponible] = TRUE () )", "#,0", "Vista general",
     "Productos distintos con al menos una oferta con existencias en el periodo."),
    (F, "Productos con existencias vigentes",
     f"COUNTROWS ( FILTER ( VALUES ( {F}[producto_key] ), NOT ISBLANK ( [Menor precio vigente] ) ) )",
     "#,0", "Vista general", "Productos con existencias en la última captura de alguna tienda dentro del periodo."),
    (F, "Embudo de cobertura",
     "FORMAT ( [Productos], \"#,0\" ) & \" · \" & FORMAT ( [Productos con existencias], \"#,0\" ) & \" · \"\n"
     "    & FORMAT ( [Productos comparados], \"#,0\" )",
     None, "Vista general", "Productos con precio · con existencias · comparados entre dos o más cadenas."),
    (F, "Mínimo del periodo (detalle)",
     "VAR _p = [Precio mínimo]\n"
     f"VAR _filas = CALCULATETABLE ( SUMMARIZE ( {F}, dim_producto[marca], dim_producto[referencia], dim_tienda[tienda], {F}[fecha_key] ),\n"
     f"    {F}[disponible] = TRUE (), {F}[precio_venta] = _p )\n"
     f"VAR _f = TOPN ( 1, _filas, {F}[fecha_key], ASC, dim_tienda[tienda], ASC )\n"
     f"VAR _k = MAXX ( _f, {F}[fecha_key] )\n"
     "RETURN\n    IF ( NOT ISBLANK ( _p ),\n"
     "        FORMAT ( _p, \"$ #,0\" ) & \" · \" & MAXX ( _f, dim_producto[marca] ) & \" \" & MAXX ( _f, dim_producto[referencia] )\n"
     f"            & \" · \" & MAXX ( _f, dim_tienda[tienda] ) & \" · \" & FORMAT ( {fecha('_k')}, \"dd/mm/yyyy\" ) )",
     None, "Vista general", "Precio más bajo con existencias de todo el periodo, con el producto, la tienda y la fecha."),
    # ---------------------------------------------------------------- detector (P0-10)
    (F, "Con existencias", f"CALCULATE ( COUNTROWS ( {F} ), {F}[disponible] = TRUE () )", "#,0", "Detector",
     "Producto-tienda-días con existencias."),
    (F, "Con descuento anunciado",
     f"CALCULATE ( COUNTROWS ( {F} ), {F}[disponible] = TRUE (), NOT ISBLANK ( {F}[descuento_pct] ) )", "#,0", "Detector",
     "Con existencias y precio de lista mayor que el de venta."),
    (F, "Sin descuento anunciado", "[Con existencias] - [Con descuento anunciado]", "#,0", "Detector",
     "Con existencias y sin precio de lista mayor que el de venta."),
    (F, "Historial insuficiente",
     f"CALCULATE ( COUNTROWS ( {F} ), {F}[disponible] = TRUE (), NOT ISBLANK ( {F}[descuento_pct] ),\n"
     f"    ISBLANK ( {F}[descuento_sin_respaldo] ) )", "#,0", "Detector",
     "Con descuento anunciado pero con menos de 20 días observados con existencias en los 30 días anteriores."),
    (F, "Respaldados", f"CALCULATE ( COUNTROWS ( {F} ), {F}[descuento_sin_respaldo] == FALSE () )", "#,0", "Detector",
     "Ofertas evaluables cuyo descuento anunciado no supera al respaldado en más de 5 puntos."),
    (F, "Sin respaldo (texto)",
     "IF ( [Ofertas evaluables] > 0,\n    FORMAT ( [Descuentos sin respaldo], \"#,0\" ) & \" (\" "
     "& FORMAT ( [% sin respaldo] * 100, \"0.0\" ) & \" %)\" )",
     None, "Detector", "Descuentos sin respaldo y su proporción sobre las ofertas evaluables."),
    (F, "Embudo del detector",
     "FORMAT ( [Con existencias], \"#,0\" ) & \" → \" & FORMAT ( [Con descuento anunciado], \"#,0\" ) & \" → \"\n"
     "    & FORMAT ( [Ofertas evaluables], \"#,0\" ) & \" → \" & FORMAT ( [Descuentos sin respaldo], \"#,0\" )",
     None, "Detector", "Con existencias → con descuento anunciado → evaluables → sin respaldo."),
    (F, "Título estado del detector",
     "\"Estado del detector por tienda · con existencias → con descuento → evaluables → sin respaldo: \" "
     "& [Embudo del detector]", None, "Detector", "Título dinámico del gráfico por tienda."),
    (F, "Diferencia (pp)",
     f"VAR _r = AVERAGE ( {F}[descuento_respaldado] )\n"
     f"RETURN IF ( NOT ISBLANK ( _r ), ( AVERAGE ( {F}[descuento_pct] ) - _r ) * 100 )",
     "0.0\" pp\"", "Detector", "Descuento anunciado menos descuento frente al mínimo de 30 días, en puntos porcentuales."),
    (F, "Estado del detector",
     f"IF ( COUNTROWS ( {F} ) = 1,\n"
     f"    VAR _d = SELECTEDVALUE ( {F}[disponible] )\n    VAR _a = SELECTEDVALUE ( {F}[descuento_pct] )\n"
     f"    VAR _s = SELECTEDVALUE ( {F}[descuento_sin_respaldo] )\n"
     "    RETURN SWITCH ( TRUE (), _d = FALSE (), \"Sin existencias\", ISBLANK ( _a ), \"Sin descuento anunciado\",\n"
     "        ISBLANK ( _s ), \"Historial insuficiente\", _s = TRUE (), \"Sin respaldo\", \"Respaldado\" ) )",
     None, "Detector", "Categoría de la oferta en el detector."),
    # ---------------------------------------------------------------- ejecuciones y calidad (P0-08, P0-09, P1-04, P1-05)
    (E, "Captura válida",
     f"IF ( CALCULATE ( COUNTROWS ( {E} ), {E}[estado] IN {{ \"EXITOSA\", \"PARCIAL\" }} ) > 0, 1, 0 )", "0", "Calidad",
     "1 si la tienda tuvo una ejecución exitosa o parcial ese día."),
    (E, "Última captura válida",
     f"VAR _fin = CALCULATE ( MAX ( {E}[fin] ), {E}[estado] IN {{ \"EXITOSA\", \"PARCIAL\" }}, REMOVEFILTERS ( dim_calendario ) )\n"
     "RETURN IF ( NOT ISBLANK ( _fin ), FORMAT ( _fin - 5 / 24, \"dd/mm/yyyy h:nn AM/PM\" ) )",
     None, "Calidad", "Fin de la última ejecución exitosa o parcial de la tienda, en hora de Colombia (UTC−5)."),
    (E, "Estado última captura",
     f"VAR _i = CALCULATE ( MAX ( {E}[inicio] ), REMOVEFILTERS ( dim_calendario ) )\n"
     f"RETURN CALCULATE ( MAX ( {E}[estado] ), REMOVEFILTERS ( dim_calendario ), {E}[inicio] = _i )",
     None, "Calidad", "Estado del último intento de captura de la tienda."),
    (E, "Fichas última captura",
     f"VAR _i = CALCULATE ( MAX ( {E}[inicio] ), {E}[estado] IN {{ \"EXITOSA\", \"PARCIAL\" }}, REMOVEFILTERS ( dim_calendario ) )\n"
     f"VAR _c = CALCULATE ( SUM ( {E}[consultados] ), REMOVEFILTERS ( dim_calendario ), {E}[inicio] = _i )\n"
     f"VAR _d = CALCULATE ( SUM ( {E}[descubiertos] ), REMOVEFILTERS ( dim_calendario ), {E}[inicio] = _i )\n"
     "RETURN IF ( NOT ISBLANK ( _i ), FORMAT ( _c, \"#,0\" ) & \" de \" & FORMAT ( _d, \"#,0\" ) )",
     None, "Calidad", "Fichas consultadas de las descubiertas en la última captura válida."),
    (E, "Tienda-días esperados",
     f"COUNTROWS ( CROSSJOIN ( {DIAS_CON_EJECUCION}, DISTINCT ( dim_tienda[tienda_key] ) ) )", "#,0", "Calidad",
     "Días con ejecución programada en el periodo por tiendas elegidas."),
    (E, "Tienda-días con captura válida",
     f"COUNTROWS ( FILTER ( CROSSJOIN ( {DIAS_CON_EJECUCION}, DISTINCT ( dim_tienda[tienda_key] ) ), [Captura válida] = 1 ) )",
     "#,0", "Calidad", "Tienda-días con una ejecución exitosa o parcial."),
    (E, "Cobertura de capturas programadas", "DIVIDE ( [Tienda-días con captura válida], [Tienda-días esperados] )",
     "0.0%", "Calidad", "Tienda-días con captura válida sobre tienda-días esperados. Los reintentos no suman."),
    (E, "Cobertura de capturas (texto)",
     "IF ( [Tienda-días esperados] > 0,\n    FORMAT ( [Cobertura de capturas programadas] * 100, \"0.0\" ) & \" % (\" "
     "& [Tienda-días con captura válida] & \" de \" & [Tienda-días esperados] & \" tienda-días)\" )",
     None, "Calidad", "Cobertura de capturas programadas con numerador y denominador."),
    (E, "Ejecuciones exitosas", f"CALCULATE ( COUNTROWS ( {E} ), {E}[estado] = \"EXITOSA\" ) + 0", "#,0", "Calidad",
     "Intentos de captura con estado exitoso."),
    (E, "Tasa de éxito (texto)",
     "IF ( [Ejecuciones] > 0,\n    FORMAT ( [Tasa de éxito] * 100, \"0.0\" ) & \" % (\" & [Ejecuciones exitosas] "
     "& \" de \" & [Ejecuciones] & \" intentos)\" )",
     None, "Calidad", "Intentos exitosos sobre todos los intentos, incluidos los reintentos."),
    (E, "Cobertura de fichas",
     f"CALCULATE ( DIVIDE ( SUM ( {E}[consultados] ), SUM ( {E}[descubiertos] ) ), {E}[estado] IN {{ \"EXITOSA\", \"PARCIAL\" }} )",
     "0.0%", "Calidad", "Fichas consultadas sobre fichas descubiertas en las capturas válidas."),
    (E, "Fichas consultadas (texto)",
     f"VAR _c = CALCULATE ( SUM ( {E}[consultados] ), {E}[estado] IN {{ \"EXITOSA\", \"PARCIAL\" }} )\n"
     f"VAR _d = CALCULATE ( SUM ( {E}[descubiertos] ), {E}[estado] IN {{ \"EXITOSA\", \"PARCIAL\" }} )\n"
     "RETURN IF ( _d > 0, FORMAT ( _c, \"#,0\" ) & \" de \" & FORMAT ( _d, \"#,0\" ) & \" (\" "
     "& FORMAT ( DIVIDE ( _c, _d ) * 100, \"0.0\" ) & \" %)\" )",
     None, "Calidad", "Fichas consultadas de las descubiertas, en las capturas válidas."),
    (E, "Diferencia de conciliación",
     f"SUMX ( {E}, {E}[registros] - ( {E}[ok] + {E}[sin_stock] + {E}[no_encontrados] + {E}[errores] + {E}[bloqueados] ) )",
     "#,0", "Calidad", "Registros menos la suma de sus estados. Debe ser 0."),
    (E, "Color diferencia", "IF ( [Diferencia de conciliación] <> 0, \"#FDE2E2\" )", None, "Calidad",
     "Rojo suave si la ejecución no concilia."),
    (E, "Estado captura día",
     f"IF ( CALCULATE ( COUNTROWS ( {E} ), REMOVEFILTERS ( dim_tienda ) ) > 0,\n"
     f"    VAR _ok = CALCULATE ( COUNTROWS ( {E} ), {E}[estado] = \"EXITOSA\" )\n"
     f"    VAR _par = CALCULATE ( COUNTROWS ( {E} ), {E}[estado] = \"PARCIAL\" )\n"
     "    RETURN SWITCH ( TRUE (),\n        _ok > 0, \"Exitosa\",\n"
     "        _par > 0, \"Parcial \" & FORMAT ( [Cobertura de fichas] * 100, \"0\" ) & \" %\",\n"
     f"        CALCULATE ( COUNTROWS ( {E} ) ) > 0, \"Fallida\",\n        \"Sin corrida\" ) )",
     None, "Calidad", "Estado de la captura de la tienda en el día."),
    (E, "Color estado captura",
     "VAR _e = [Estado captura día]\nRETURN SWITCH ( TRUE (), _e = \"Exitosa\", \"#DDF2E3\", LEFT ( _e, 7 ) = \"Parcial\", "
     "\"#FFF1CC\", NOT ISBLANK ( _e ), \"#FDE2E2\" )",
     None, "Calidad", "Verde exitosa, ámbar parcial, rojo fallida o sin corrida."),
    # ---------------------------------------------------------------- brecha (P0-04, P0-05)
    (B, "Producto-días comparados", f"COUNTROWS ( {B} )", "#,0", "Brecha entre cadenas",
     "Filas producto × día con dos o más cadenas con existencias. Es la unidad de los promedios de esta página."),
    (B, "Producto-días con empate",
     f"IF ( NOT ISBLANK ( COUNTROWS ( {B} ) ), CALCULATE ( COUNTROWS ( {B} ), {B}[brecha_abs] = 0 ) + 0 )",
     "#,0", "Brecha entre cadenas", "Producto-días en que todas las cadenas tenían el mismo precio."),
    (B, "Empates (texto)",
     "VAR _n = [Producto-días con empate]\nVAR _d = [Producto-días comparados]\n"
     "RETURN IF ( _d > 0, FORMAT ( _n, \"#,0\" ) & \" (\" & FORMAT ( DIVIDE ( _n, _d ) * 100, \"0.0\" ) & \" %)\" )",
     None, "Brecha entre cadenas", "Producto-días con empate y su proporción."),
    (B, "Brecha promedio por producto %",
     f"AVERAGEX ( VALUES ( {B}[producto_key] ), CALCULATE ( AVERAGE ( {B}[brecha_pct] ) ) )", "0.0%",
     "Brecha entre cadenas", "Promedio de la brecha de cada producto, cada producto con el mismo peso."),
    (B, "Diferencia promedio por producto",
     f"AVERAGEX ( VALUES ( {B}[producto_key] ), CALCULATE ( AVERAGE ( {B}[brecha_abs] ) ) )", "\\$ #,0",
     "Brecha entre cadenas", "Promedio de la diferencia en pesos de cada producto, cada producto con el mismo peso."),
    (B, "Veces más barata sola", f"CALCULATE ( [Veces más barata], {B}[brecha_abs] > 0 )", "#,0",
     "Brecha entre cadenas", "Producto-días en que la cadena tuvo el menor precio sin empate."),
    # ---------------------------------------------------------------- eventos (P0-12, P1-07)
    (J, "Título eventos",
     RANGO + f"VAR _di = {fecha('_ini')}\nVAR _df = {fecha('_fin')}\n"
     "RETURN\n    IF ( _ini = _fin, \"Eventos comerciales del \" & FORMAT ( _df, \"dd/mm/yyyy\" ),\n"
     "        \"Eventos comerciales del \" & FORMAT ( _di, \"dd/mm/yyyy\" ) & \" al \" & FORMAT ( _df, \"dd/mm/yyyy\" )\n"
     "            & \" (\" & ( DATEDIFF ( _di, _df, DAY ) + 1 ) & \" días)\" )",
     None, "Eventos", "Título según las fechas elegidas."),
    (J, "Cambios en la oferta",
     f"CALCULATE ( [Eventos], NOT {J}[tipo_evento] IN {{ \"DESCUENTO_SIN_RESPALDO\", \"ENTRA_A_EVALUACION\" }} )",
     "#,0", "Eventos", "Cambios de precio, agotados, desaparecidos, fin de promoción y productos vistos por primera vez."),
    (J, "Desaparecidos", f"CALCULATE ( [Eventos], {J}[tipo_evento] = \"DESAPARECIDO\" )", "#,0", "Eventos",
     "Ofertas con existencias que no aparecen en la captura válida siguiente de su tienda."),
    (J, "Entradas a evaluación", f"CALCULATE ( [Eventos], {J}[tipo_evento] = \"ENTRA_A_EVALUACION\" )", "#,0", "Eventos",
     "Ofertas que pasan a tener historial suficiente y quedan marcadas. Informativo, no es una alerta."),
    (J, "Evidencia de disponibilidad",
     "IF ( NOT ISBLANK ( [Eventos] ),\n"
     f"    SWITCH ( SELECTEDVALUE ( {J}[tipo_evento] ),\n"
     "        \"AGOTADO\", \"Con existencias → Sin existencias\",\n"
     "        \"DESAPARECIDO\", \"Con existencias → No aparece\",\n"
     "        \"PRODUCTO_NUEVO\", \"Primera vez con existencias\",\n"
     "        \"Con existencias en ambas\" ) )",
     None, "Eventos", "Disponibilidad antes y ahora según el tipo de evento."),
    (J, "Fecha anterior",
     f"VAR _k = MAX ( {J}[fecha_anterior_key] )\nRETURN IF ( NOT ISBLANK ( _k ), FORMAT ( {fecha('_k')}, \"dd/mm/yyyy\" ) )",
     None, "Eventos", "Fecha de la observación anterior con la que se comparó."),
    (J, "Hueco en la serie",
     f"VAR _d = MAX ( {J}[dias_desde_anterior] )\n"
     "RETURN IF ( NOT ISBLANK ( [Eventos] ), IF ( _d > 3, \"Sí, \" & _d & \" días\", \"No\" ) )",
     None, "Eventos", "Sí cuando la observación anterior tiene más de 3 días."),
]


# ==================================================================================================== modelo

def _bloque(tabla, nombre, expr, formato, carpeta, descripcion):
    cuerpo = expr.split("\n")
    if len(cuerpo) == 1:
        texto = f"\t/// {descripcion}\n\tmeasure '{nombre}' = {expr}\n"
    else:
        texto = f"\t/// {descripcion}\n\tmeasure '{nombre}' =\n" + "".join(f"\t\t\t{x}\n" for x in cuerpo)
    if formato:
        texto += f"\t\tformatString: {formato}\n"
    return texto + f"\t\tdisplayFolder: {carpeta}\n\t\tlineageTag: {tag(tabla, 'medida', nombre)}\n\n"


def _quitar(texto, nombre):
    patron = re.compile(r"(\t/// [^\n]*\n)?\tmeasure '" + re.escape(nombre) + r"' =.*?(?=\n\t(?:measure|column|partition|///|hierarchy|annotation)\b|\Z)",
                        re.S)
    return patron.sub("", texto).replace("\n\n\n", "\n\n")


def modelo(medidas=MEDIDAS):
    hechas = []
    for tabla in sorted({m[0] for m in medidas}):
        ruta = TABLAS / f"{tabla}.tmdl"
        antes = ruta.read_text(encoding="utf-8")
        texto = antes
        bloque = ""
        for t, nombre, expr, formato, carpeta, desc in medidas:
            if t != tabla:
                continue
            texto = _quitar(texto, nombre)
            bloque += _bloque(t, nombre, expr, formato, carpeta, desc)
        marca = f"\tpartition {tabla} = m"
        assert texto.count(marca) == 1, f"sin partición en {tabla}"
        texto = texto.replace(marca, bloque + marca)
        if texto != antes:
            ruta.write_text(texto, encoding="utf-8")
            hechas.append(tabla)
    return hechas


# ==================================================================================================== informe

def lit(v):
    return {"expr": {"Literal": {"Value": v}}}


def txt(s):
    return lit("'" + s.replace("'", "''") + "'")


def solido(color):
    return {"solid": {"color": lit(f"'{color}'")}}


def nombre(*partes):
    return hashlib.sha1("/".join(partes).encode()).hexdigest()[:20]


def ruta_visual(pagina, visual):
    return PAGINAS / pagina / "visuals" / visual / "visual.json"


def leer(pagina, visual):
    return json.loads(ruta_visual(pagina, visual).read_text(encoding="utf-8"))


def guardar(pagina, v):
    r = ruta_visual(pagina, v["name"])
    r.parent.mkdir(parents=True, exist_ok=True)
    r.write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")


def quitar_visual(pagina, visual):
    r = ruta_visual(pagina, visual)
    if r.exists():
        r.unlink()
        try:
            r.parent.rmdir()
        except OSError:          # OneDrive puede retener la carpeta vacía; no afecta la publicación
            pass


def proy(entidad, prop, titulo=None, medida=True):
    tipo = "Measure" if medida else "Column"
    p = {"field": {tipo: {"Expression": {"SourceRef": {"Entity": entidad}}, "Property": prop}},
         "queryRef": f"{entidad}.{prop}", "nativeQueryRef": prop}
    if titulo:
        p["displayName"] = titulo
    return p


def col(entidad, prop, titulo=None):
    return proy(entidad, prop, titulo, medida=False)


def titulo(v, texto=None, medida=None):
    t = v["visual"].setdefault("visualContainerObjects", {}).setdefault("title", [{"properties": {}}])[0]["properties"]
    if medida:
        t["text"] = {"expr": {"Measure": {"Expression": {"SourceRef": {"Entity": medida[0]}}, "Property": medida[1]}}}
    else:
        t["text"] = txt(texto)
    t["show"] = lit("true")


def ayuda(v, texto):
    o = v["visual"].setdefault("visualContainerObjects", {})
    o["visualHeader"] = [{"properties": {"show": lit("true"), "showTooltipButton": lit("true")}}]
    o["visualHeaderTooltip"] = [{"properties": {"type": txt("Text"), "text": txt(texto)}}]


def mover(v, x=None, y=None, w=None, h=None):
    p = v["position"]
    for k, val in (("x", x), ("y", y), ("width", w), ("height", h)):
        if val is not None:
            p[k] = val


def fuente_tarjeta(v, puntos):
    v["visual"].setdefault("objects", {})["labels"] = [{"properties": {"fontSize": lit(f"{puntos}D")}}]


def tarjeta(pagina, visual, entidad, medida, etiqueta, texto_ayuda, fuente=None, **pos):
    """Reutiliza una tarjeta existente (o crea una copia de la plantilla de Resumen) con otra medida."""
    if ruta_visual(pagina, visual).exists():
        v = leer(pagina, visual)
    else:
        v = copy.deepcopy(leer("resumen", "9a1a9aa701fa5627921e"))
        v["name"] = visual
        v["position"]["z"] = 15000
    v["visual"]["query"]["queryState"]["Values"]["projections"] = [proy(entidad, medida, etiqueta)]
    v["visual"]["visualContainerObjects"]["title"] = [{"properties": {"show": lit("false"), "text": txt(etiqueta)}}]
    ayuda(v, texto_ayuda)
    if fuente:
        fuente_tarjeta(v, fuente)
    mover(v, **pos)
    guardar(pagina, v)


def tabla_proyecciones(pagina, visual, nuevas):
    """Reemplaza las columnas de una tabla; conserva el formato de las que ya estaban (mismo queryRef)."""
    v = leer(pagina, visual)
    actuales = {p["queryRef"]: p for p in v["visual"]["query"]["queryState"]["Values"]["projections"]}
    salida = []
    for p in nuevas:
        anterior = actuales.get(p["queryRef"])
        if anterior is not None:
            anterior = copy.deepcopy(anterior)
            if "displayName" in p:
                anterior["displayName"] = p["displayName"]
            salida.append(anterior)
        else:
            salida.append(p)
    v["visual"]["query"]["queryState"]["Values"]["projections"] = salida
    return v


# ---------------------------------------------------------------------------------------- comunes

NOMBRES = {"inicio": "Inicio", "resumen": "Vista general", "brecha": "Brecha entre cadenas",
           "evolucion": "Evolución diaria", "calidad": "Calidad de la captura",
           "descuentos": "Descuentos sin respaldo (30 días)", "eventos": "Eventos comerciales"}
BANDA = {"inicio": "0b5bd2f7e408429ca5d8", "resumen": "b2e878b1ffe8520abfc7", "brecha": "cdc190d54fcb523eadf7",
         "evolucion": "96f7de7f28f35c879fe3", "calidad": "a59332c617d757c2ba96", "descuentos": "66341dd909b18c9a0e5a",
         "eventos": "1fe3d1f1d336f1960a7b"}
LEYENDA = {"evolucion": "f9430d9904fa8e6eab60", "calidad": "c1f8442e0fb0c546cf01", "descuentos": "493cb06fb7774506f9c5",
           "eventos": "c7913f399812e25d50d8"}


def visuales(pagina):
    for r in sorted((PAGINAS / pagina / "visuals").glob("*/visual.json")):
        yield json.loads(r.read_text(encoding="utf-8"))


def espacio_y_nombres(pagina):
    """Página de 760 px de alto: todo lo que estaba debajo de la banda baja 40 px (una sola vez)."""
    rp = PAGINAS / pagina / "page.json"
    p = json.loads(rp.read_text(encoding="utf-8"))
    p["displayName"] = NOMBRES[pagina]
    if p.get("height") != ALTO_PAGINA:
        p["height"] = ALTO_PAGINA
        for v in visuales(pagina):
            if v["position"]["y"] >= 64:
                v["position"]["y"] += DESPLAZAMIENTO
                guardar(pagina, v)
    rp.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
    if pagina != "inicio":
        banda = leer(pagina, BANDA[pagina])
        banda["visual"]["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"][0]["value"] = NOMBRES[pagina]
        guardar(pagina, banda)


def navegador(pagina):
    v = {"$schema": ESQUEMA_VISUAL, "name": nombre(pagina, "navegador"),
         "position": {"x": 24, "y": 68, "z": 1200, "height": 28, "width": 1232, "tabOrder": 1200},
         "visual": {"visualType": "pageNavigator",
                    "objects": {
                        "fill": [{"properties": {"show": lit("true"), "fillColor": solido("#E8EEF6")},
                                  "selector": {"id": "default"}},
                                 {"properties": {"show": lit("true"), "fillColor": solido("#14365D")},
                                  "selector": {"id": "selected"}}],
                        "text": [{"properties": {"fontColor": solido("#14365D"), "fontSize": lit("9D")},
                                  "selector": {"id": "default"}},
                                 {"properties": {"fontColor": solido("#FFFFFF"), "bold": lit("true")},
                                  "selector": {"id": "selected"}}],
                        "outline": [{"properties": {"show": lit("false")}, "selector": {"id": "default"}}]},
                    "visualContainerObjects": {
                        "title": [{"properties": {"show": lit("false")}}],
                        "general": [{"properties": {"altText": txt("Navegador entre las siete páginas del tablero")}}]},
                    "drillFilterOtherVisuals": True}}
    guardar(pagina, v)


def linea_filtros(pagina):
    v = copy.deepcopy(leer("inicio", "7dd7ad1005bdd498cd84"))
    v["name"] = nombre(pagina, "filtros-activos")
    v["position"] = {"x": 24, "y": 98, "z": 1150, "height": 18, "width": 800, "tabOrder": 1150}
    v["visual"]["query"]["queryState"]["Values"]["projections"] = [proy(F, "Texto filtros activos", "Filtros activos")]
    v["visual"]["objects"] = {"labels": [{"properties": {"color": solido("#3B4B5C"), "fontSize": lit("8D"),
                                                         "fontFamily": txt("Segoe UI")}}],
                              "categoryLabels": [{"properties": {"show": lit("false")}}]}
    v["visual"]["visualContainerObjects"]["general"] = [{"properties": {"altText": txt("Periodo y filtros activos")}}]
    guardar(pagina, v)
    if pagina in LEYENDA:
        ley = leer(pagina, LEYENDA[pagina])
        mover(ley, x=836, y=96, w=420, h=22)
        guardar(pagina, ley)


def datos_hasta(pagina):
    for v in visuales(pagina):
        q = v["visual"].get("query", {}).get("queryState", {}).get("Values", {}).get("projections", [])
        if len(q) == 1 and q[0]["queryRef"] == f"{F}.Última actualización":
            q[0]["displayName"] = "Datos hasta"
            guardar(pagina, v)


ETIQUETAS = {"tienda": "Tienda", "fecha": "Fecha", "marca": "Marca", "pulgadas": "Pulgadas", "tecnologia": "Tecnología",
             "descripcion": "Producto", "cadena_mas_barata": "Cadena", "tipo_evento": "Tipo de evento",
             "referencia": "Referencia"}


def nombres_legibles_y_alt(pagina):
    """P2-02 y P2-03: ninguna columna con nombre técnico en ejes o leyendas, y texto alternativo en cada visual."""
    for v in visuales(pagina):
        vis = v["visual"]
        cambio = False
        for rol in vis.get("query", {}).get("queryState", {}).values():
            for p in rol.get("projections", []):
                prop = p["queryRef"].split(".", 1)[1]
                if "displayName" not in p and prop in ETIQUETAS:
                    p["displayName"] = ETIQUETAS[prop]
                    cambio = True
        if vis.get("query") and vis.get("visualType") != "slicer":
            t = vis.get("visualContainerObjects", {}).get("title", [{}])[0].get("properties", {}).get("text", {})
            texto = t.get("expr", {}).get("Literal", {}).get("Value", "").strip("'")
            if not texto:
                texto = ", ".join(p.get("displayName", p["nativeQueryRef"]) for rol in vis["query"]["queryState"].values()
                                  for p in rol.get("projections", []))
            gen = vis.setdefault("visualContainerObjects", {}).setdefault("general", [{"properties": {}}])
            gen[0]["properties"]["altText"] = txt(texto[:250])
            cambio = True
        if cambio:
            guardar(pagina, v)


# ---------------------------------------------------------------------------------------- inicio (P1-01, P1-02, P1-04)

MOSAICOS = [  # (texto, botón, página, emoji, título, descripción, x, y)
    ("fd512d3545f77d05d320", "5ce769557a299dd286cc", "resumen", "📊", "Vista general",
     "Qué oferta está disponible hoy, a qué precio y en qué tienda.", 24, 200),
    ("16ee3c051ac01301e8b7", "a1c27a8237c9550fc96d", "brecha", "⚖️", "Brecha entre cadenas",
     "Cuánto cambia el precio del mismo televisor entre cadenas y qué cadena gana.", 440, 200),
    ("8ae878701d4983de1af4", "98ae88415421eccaccda", "evolucion", "📈", "Evolución diaria",
     "Qué cambió desde la captura anterior, por tienda y por modelo.", 856, 200),
    ("7b9f6d06153a0266bdba", "6d01f199c619ee656f45", "calidad", "✅", "Calidad de la captura",
     "Qué cobertura respalda la comparación: capturas, fichas y precios atípicos.", 24, 388),
    (None, None, "descuentos", "🏷️", "Descuentos sin respaldo (30 días)",
     "Si el descuento anunciado tiene respaldo en los precios de los 30 días anteriores.", 440, 388),
    (None, None, "eventos", "🔔", "Eventos comerciales",
     "Cambios de precio, agotados, fin de promociones y alertas del detector.", 856, 388),
]


def inicio():
    for i, (vt, vb, destino, emoji, tit, desc, x, y) in enumerate(MOSAICOS):
        t = leer("inicio", vt) if vt else copy.deepcopy(leer("inicio", MOSAICOS[0][0]))
        b = leer("inicio", vb) if vb else copy.deepcopy(leer("inicio", MOSAICOS[0][1]))
        if not vt:
            t["name"], b["name"] = nombre("inicio", "mosaico", destino), nombre("inicio", "boton", destino)
            t["position"]["z"], b["position"]["z"] = 2000 + i * 10, 3000 + i * 10
        par = t["visual"]["objects"]["general"][0]["properties"]["paragraphs"]
        par[0]["textRuns"][0]["value"] = emoji
        par[1]["textRuns"][0]["value"] = tit
        par[1]["textRuns"][0]["textStyle"]["fontSize"] = "16pt"
        par[2]["textRuns"][0]["value"] = desc
        b["visual"]["visualContainerObjects"]["visualLink"][0]["properties"]["navigationSection"] = txt(destino)
        for v in (t, b):
            mover(v, x=x, y=y, w=400, h=176)
            guardar("inicio", v)
    v = copy.deepcopy(leer("calidad", "2960e41323e85a13ac12"))
    v["name"] = nombre("inicio", "ultima-captura")
    v["position"] = {"x": 24, "y": 576, "z": 4000, "height": 112, "width": 1232, "tabOrder": 4000}
    v["visual"]["query"]["queryState"] = {"Values": {"projections": [
        col("dim_tienda", "tienda", "Tienda"), proy(E, "Última captura válida", "Última captura válida"),
        proy(E, "Estado última captura", "Estado del último intento"),
        proy(E, "Fichas última captura", "Fichas consultadas de las descubiertas")]}}
    v["visual"].pop("objects", None)
    titulo(v, "Estado de la captura por tienda · «Datos hasta» es la última captura cargada; aquí, la última válida de cada tienda")
    guardar("inicio", v)


# ---------------------------------------------------------------------------------------- vista general (P0-02, P0-03, P1-09)

def resumen():
    tarjeta("resumen", "9a1a9aa701fa5627921e", F, "Productos con existencias vigentes",
            "Con existencias en la última captura",
            "Productos con existencias en la última captura válida de alguna tienda dentro del periodo.")
    tarjeta("resumen", "5536dbca65815379ad37", F, "Embudo de cobertura", "Productos · con existencias · comparados",
            "Productos con precio en el periodo · con existencias en algún día · comparados entre dos o más cadenas.",
            fuente=16)
    tarjeta("resumen", "abe8b627557d515898cb", F, "Menor precio vigente", "Menor precio vigente",
            "Menor precio con existencias en la última captura de cada tienda dentro del periodo: se puede comprar hoy.")
    tarjeta("resumen", "3f2414e7fc9958e895f8", F, "Mínimo del periodo (detalle)", "Mínimo del periodo",
            "Precio más bajo con existencias de todo el periodo, con el producto, la tienda y la fecha. Puede no estar vigente.",
            fuente=10)
    tarjeta("resumen", "663fcac21c8e51ca98ec", B, "Brecha promedio %", "Brecha promedio por producto-día",
            "Promedio de (precio más alto − más bajo) / más bajo entre cadenas, por producto y día comparado.")
    v = tabla_proyecciones("resumen", "ac9a8ec9c91d5177922e", [
        col("dim_producto", "descripcion", "Producto"), col("dim_producto", "marca", "Marca"),
        col("dim_producto", "pulgadas", "Pulgadas"), col("dim_producto", "tecnologia", "Tecnología"),
        proy(F, "Menor precio vigente", "Precio vigente"), proy(F, "Tiendas precio vigente", "Tiendas con el precio vigente"),
        proy(F, "Estado de la oferta", "Estado"), proy(F, "Precio mínimo último día", "Último precio visto"),
        proy(F, "Fecha último precio", "Fecha del último precio"), proy(B, "Brecha último día %", "Brecha entre cadenas"),
        proy(F, "Enlace tienda más barata", "Enlace")])
    guardar("resumen", v)
    import ajustar_existencias_21nov as rojo     # vuelve a poner el fondo rojo en todas las columnas actuales
    rojo.tabla()


# ---------------------------------------------------------------------------------------- brecha (P0-04, P0-05)

def brecha():
    xs = [24, 271, 518, 765, 1012]
    tarjeta("brecha", "306afc7541115ff3ac54", B, "Productos comparados", "Productos comparados",
            "Productos distintos con precio en dos o más cadenas el mismo día.", x=xs[0], w=232)
    tarjeta("brecha", "f0f70399eb4a53f78f25", B, "Producto-días comparados", "Producto-días comparados",
            "Unidad de los promedios de esta página: cada producto cuenta una vez por cada día comparado.", x=xs[1], w=232)
    tarjeta("brecha", "1f881af854865b6dbfb2", B, "Brecha promedio %", "Brecha promedio por producto-día",
            "(precio más alto − más bajo) / más bajo, promedio por producto-día. El denominador es el precio más bajo.",
            x=xs[2], w=232)
    tarjeta("brecha", "c4041106477551179dd3", B, "Brecha promedio $", "Diferencia promedio por producto-día (COP)",
            "Precio más alto − más bajo entre cadenas, promedio por producto-día.", x=xs[3], w=232)
    tarjeta("brecha", nombre("brecha", "empates"), B, "Empates (texto)", "Producto-días con empate",
            "Producto-días en que todas las cadenas tenían el mismo precio. No se asignan a ninguna cadena.",
            fuente=16, x=xs[4], y=192, w=232, h=84)
    v = tabla_proyecciones("brecha", "c0ada46ba92f539cb1d5", [
        col("dim_producto", "pulgadas", "Pulgadas"), proy(B, "Productos comparados", "Productos"),
        proy(B, "Producto-días comparados", "Producto-días"),
        proy(B, "Brecha promedio %", "Brecha promedio por producto-día"),
        proy(B, "Brecha promedio $", "Diferencia promedio por producto-día")])
    titulo(v, "Brecha por tamaño · ponderar por «Producto-días» reproduce las tarjetas")
    guardar("brecha", v)
    v = leer("brecha", "7f6f622cbabc5875a7fc")
    v["visual"]["visualType"] = "clusteredBarChart"
    v["visual"]["query"]["queryState"] = {
        "Category": {"projections": [dict(col(B, "cadena_mas_barata", "Cadena"), active=True)]},
        "Y": {"projections": [proy(B, "Veces más barata sola", "Producto-días con el menor precio, sin empate")]}}
    puntos = v["visual"].get("objects", {}).get("dataPoint", [])
    v["visual"]["objects"] = {"dataPoint": puntos, "labels": [{"properties": {"show": lit("true")}}]}
    titulo(v, "Cadena con el menor precio, sin contar empates (ver tarjeta de empates)")
    guardar("brecha", v)
    v = leer("brecha", "f0398d793e845d91be34")
    for p in v["visual"]["query"]["queryState"]["Values"]["projections"]:
        if p["nativeQueryRef"] == "Brecha máxima %":
            p["displayName"] = "Brecha máxima (un día)"
        if p["nativeQueryRef"] == "Brecha promedio $":
            p["displayName"] = "Diferencia promedio por producto-día"
    guardar("brecha", v)
    v = leer("brecha", "b99758730668588ba0a7")
    for p in v["visual"]["query"]["queryState"].get("Y", {}).get("projections", []):
        p["displayName"] = "Brecha promedio por producto-día"
    titulo(v, "Brecha promedio por producto-día, por marca")
    guardar("brecha", v)


# ---------------------------------------------------------------------------------------- evolución (títulos)

def evolucion():
    v = leer("evolucion", "fbce8102f259504dae03")
    titulo(v, "Precio promedio del catálogo observado, por tienda (cambia si cambia el surtido capturado)")
    guardar("evolucion", v)
    v = leer("evolucion", "ba67f1ce5f8b5c729475")
    titulo(v, "Brecha promedio por producto-día")
    guardar("evolucion", v)


# ---------------------------------------------------------------------------------------- calidad (P0-08, P0-09, P1-05, P1-06)

def calidad():
    tarjeta("calidad", "746b2fddcedf58a9bf64", K, "Completitud %", "Completitud de campos",
            "Fichas con datos que tienen identificador, precio, título y fecha, sobre las fichas con datos.")
    tarjeta("calidad", "8aca174125ce5cdeaaa8", K, "Emparejamiento %", "Emparejamiento (fichas con existencias)",
            "Fichas con existencias cuyo producto está en el maestro o en dos o más cadenas, sobre fichas con existencias.")
    tarjeta("calidad", "15558cb0660c5616a3b2", E, "Tasa de éxito (texto)", "Ejecuciones exitosas (de los intentos)",
            "Intentos con estado exitoso sobre todos los intentos, incluidos los reintentos del mismo día.", fuente=13)
    tarjeta("calidad", "e531d5c158835bdc9a15", E, "Cobertura de capturas (texto)", "Cobertura de capturas programadas",
            "Tienda-días con una captura exitosa o parcial, sobre tienda-días con ejecución programada.", fuente=13)
    tarjeta("calidad", "7a7fc270841a582fbcf2", E, "Fichas consultadas (texto)", "Fichas consultadas / descubiertas",
            "Fichas consultadas sobre fichas descubiertas en las capturas exitosas o parciales.", fuente=13)
    tarjeta("calidad", "78dd74e77578596db2d7", F, "Precios atípicos", "Precios atípicos (clic: detalle)",
            "Producto-tienda-días con un precio marcado como atípico. Clic para ver el detalle por motivo.")
    b = copy.deepcopy(leer("inicio", "5ce769557a299dd286cc"))
    b["name"] = nombre("calidad", "ir-atipicos")
    b["position"] = {"x": 1059, "y": 192, "z": 16000, "height": 84, "width": 197, "tabOrder": 16000}
    b["visual"]["visualContainerObjects"]["visualLink"][0]["properties"]["navigationSection"] = txt("atipicos")
    guardar("calidad", b)
    v = tabla_proyecciones("calidad", "2960e41323e85a13ac12", [
        col("dim_calendario", "fecha", "Fecha"), col("dim_tienda", "tienda", "Tienda"), col(E, "id_ejecucion", "Ejecución"),
        col(E, "modo", "Modo"), col(E, "estado", "Estado"), col(E, "duracion_s", "Duración (s)"),
        col(E, "descubiertos", "Descubiertas"), col(E, "consultados", "Consultadas"), col(E, "registros", "Registros"),
        col(E, "ok", "OK"), col(E, "sin_stock", "Sin existencias"), col(E, "no_encontrados", "No encontradas"),
        col(E, "errores", "Errores"), col(E, "bloqueados", "Bloqueos"),
        proy(E, "Diferencia de conciliación", "Diferencia"), col(E, "mensaje", "Mensaje")])
    regla = {"properties": {"backColor": {"solid": {"color": {"expr": {"Measure": {
        "Expression": {"SourceRef": {"Entity": E}}, "Property": "Color diferencia"}}}}}},
        "selector": {"data": [{"dataViewWildcard": {"matchingOption": 1}}], "metadata": f"{E}.Diferencia de conciliación"}}
    v["visual"]["objects"] = {"values": [regla]}
    titulo(v, "Detalle de ejecuciones · Diferencia = registros − (OK + sin existencias + no encontradas + errores + bloqueos)")
    guardar("calidad", v)
    quitar_visual("calidad", "80c9e248b9685411bbf9")
    m = {"$schema": ESQUEMA_VISUAL, "name": nombre("calidad", "matriz-estado"),
         "position": {"x": 640, "y": 288, "z": 21000, "height": 214, "width": 616, "tabOrder": 21000},
         "visual": {"visualType": "pivotTable",
                    "query": {"queryState": {
                        "Rows": {"projections": [col("dim_tienda", "tienda", "Tienda")]},
                        "Columns": {"projections": [col("dim_calendario", "fecha", "Fecha")]},
                        "Values": {"projections": [proy(E, "Estado captura día", "Estado")]}}},
                    "objects": {"values": [{"properties": {"backColor": {"solid": {"color": {"expr": {"Measure": {
                        "Expression": {"SourceRef": {"Entity": E}}, "Property": "Color estado captura"}}}}}},
                        "selector": {"data": [{"dataViewWildcard": {"matchingOption": 1}}],
                                     "metadata": f"{E}.Estado captura día"}}],
                        "subTotals": [{"properties": {"rowSubtotals": lit("false"), "columnSubtotals": lit("false")}}]},
                    "visualContainerObjects": {
                        "title": [{"properties": {"show": lit("true"),
                                                  "text": txt("Estado de la captura por tienda y día")}}]},
                    "drillFilterOtherVisuals": True}}
    guardar("calidad", m)
    pagina_atipicos()


def pagina_atipicos():
    carpeta = PAGINAS / "atipicos"
    (carpeta / "visuals").mkdir(parents=True, exist_ok=True)
    (carpeta / "page.json").write_text(json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/page/2.1.0/schema.json",
        "name": "atipicos", "displayName": "Detalle de precios atípicos", "displayOption": "FitToPage",
        "height": ALTO_PAGINA, "width": 1280, "visibility": "HiddenInViewMode"}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    banda = copy.deepcopy(leer("calidad", BANDA["calidad"]))
    banda["visual"]["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"][0]["value"] = \
        "Detalle de precios atípicos"
    guardar("atipicos", banda)
    for vid in ("1b1cb5c5644c5ab2a673", "b7039802602d55679cde"):          # segmentadores de fecha y tienda
        guardar("atipicos", copy.deepcopy(leer("calidad", vid)))
    volver = copy.deepcopy(leer("calidad", "2efa5dc84e12b9f60a86"))
    obj = volver["visual"]["objects"]
    obj["icon"][0]["properties"]["shapeType"] = txt("back")
    obj["text"][0]["properties"]["text"] = txt("Volver a Calidad")
    volver["visual"].setdefault("visualContainerObjects", {})["visualLink"] = [{"properties": {
        "show": lit("true"), "type": txt("PageNavigation"), "navigationSection": txt("calidad")}}]
    guardar("atipicos", volver)
    t = copy.deepcopy(leer("calidad", "2960e41323e85a13ac12"))
    t["position"] = {"x": 24, "y": 192, "z": 5000, "height": 544, "width": 1232, "tabOrder": 5000}
    t["visual"]["query"]["queryState"] = {"Values": {"projections": [
        col("dim_calendario", "fecha", "Fecha"), col("dim_tienda", "tienda", "Tienda"),
        col("dim_producto", "marca", "Marca"), col("dim_producto", "referencia", "Referencia"),
        col(F, "motivos_atipico", "Motivo"), col(F, "precio_lista", "Precio de lista"),
        col(F, "precio_venta", "Precio de venta"), col(F, "url", "Página"), col(F, "ruta_bronze", "Respuesta original (bronce)"),
        proy(F, "Precios atípicos", "Filas")]}}
    t["visual"].pop("objects", None)
    titulo(t, "Precios marcados como atípicos (se conservan en los datos y no entran en la brecha)")
    guardar("atipicos", t)
    rp = PAGINAS / "pages.json"
    p = json.loads(rp.read_text(encoding="utf-8"))
    if "atipicos" not in p["pageOrder"]:
        p["pageOrder"].append("atipicos")
    p["activePageName"] = "inicio"
    rp.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------------------- descuentos (P0-10)

def descuentos():
    xs = [24, 231, 438, 645, 852, 1059]
    tarjeta("descuentos", "c73a31de4ae52300b4fe", F, "Con descuento anunciado", "Con descuento anunciado",
            "Ofertas con existencias y precio de lista mayor que el de venta.", x=xs[0])
    tarjeta("descuentos", "1fb48d14ae16523e3d00", F, "Historial insuficiente", "Historial insuficiente",
            "Con descuento anunciado pero con menos de 20 días observados en los 30 anteriores: no se evalúan.", x=xs[1])
    tarjeta("descuentos", "01649b8b7a82242facde", F, "Ofertas evaluables", "Evaluables",
            "Con existencias, descuento anunciado y al menos 20 días observados. Es el denominador.", x=xs[2])
    tarjeta("descuentos", nombre("descuentos", "sin-respaldo"), F, "Sin respaldo (texto)", "Sin respaldo",
            "Descuento anunciado mayor que el descuento frente al mínimo de 30 días en más de 5 puntos.", fuente=14,
            x=xs[3], y=192, w=195, h=84)
    tarjeta("descuentos", "77776c7073ad50123d54", F, "Descuento anunciado (evaluables)",
            "Anunciado (frente al precio tachado)", "Promedio de 1 − venta / lista. Lo que dice la tienda.", x=xs[4])
    tarjeta("descuentos", "c8cbc4cfb5230d94dcf0", F, "Descuento respaldado promedio",
            "Precio frente al mínimo de 30 días",
            "Promedio de 1 − venta / menor precio con existencias en los 30 días anteriores. Negativo: hoy es más caro.",
            x=xs[5])
    v = leer("descuentos", "9526762d434024dae3d3")
    v["visual"]["visualType"] = "hundredPercentStackedColumnChart"
    series = [("Respaldados", "Respaldado", "#3B8E5A"), ("Descuentos sin respaldo", "Sin respaldo", "#C0392B"),
              ("Historial insuficiente", "Historial insuficiente", "#E0A100"),
              ("Sin descuento anunciado", "Sin descuento anunciado", "#9AA5B1")]
    v["visual"]["query"]["queryState"] = {
        "Category": {"projections": [dict(col("dim_tienda", "tienda", "Tienda"), active=True)]},
        "Y": {"projections": [proy(F, m, t) for m, t, _ in series]}}
    v["visual"]["objects"] = {"dataPoint": [{"properties": {"fill": solido(c)}, "selector": {"metadata": f"{F}.{m}"}}
                                            for m, _, c in series],
                              "legend": [{"properties": {"show": lit("true"), "position": txt("Top")}}]}
    titulo(v, medida=(F, "Título estado del detector"))
    guardar("descuentos", v)
    v = tabla_proyecciones("descuentos", "6147738e5e4bd584ffaf", [
        col("dim_calendario", "fecha", "Fecha"), col("dim_tienda", "tienda", "Tienda"), col("dim_producto", "marca", "Marca"),
        col("dim_producto", "referencia", "Referencia"), col(F, "precio_lista", "Precio de lista"),
        col(F, "precio_venta", "Precio de venta"), col(F, "precio_referencia_30d", "Mínimo de 30 días"),
        col(F, "dias_observados_30d", "Días observados"), col(F, "descuento_pct", "Anunciado (frente a la lista)"),
        col(F, "descuento_respaldado", "Frente al mínimo de 30 días"), proy(F, "Diferencia (pp)", "Diferencia"),
        proy(F, "Estado del detector", "Estado"), col(F, "url", "Página"),
        proy(F, "Descuentos sin respaldo", "Marcas")])
    titulo(v, "Ofertas sin respaldo · cada oferta se compara con su menor precio con existencias en los 30 días "
              "anteriores a su fecha; el periodo elegido no cambia esa ventana")
    guardar("descuentos", v)


# ---------------------------------------------------------------------------------------- eventos (P0-12, P1-07)

def eventos():
    tarjeta("eventos", "625613ba03d66e66d5d2", J, "Cambios en la oferta", "Cambios en la oferta",
            "Cambios de precio, agotados, desaparecidos, fin de promoción y vistos por primera vez. Sin alertas del detector.")
    tarjeta("eventos", "2d628866e9d3cfad8fcc", J, "Productos nuevos", "Vistos por primera vez",
            "Primera observación de la oferta con existencias en la tienda.")
    tarjeta("eventos", "99b2d2608393c9ce3746", J, "Descuentos sin respaldo nuevos", "Alertas de descuento nuevas",
            "Ofertas que el detector empezó a marcar ese día.")
    for vid in ("76667983896294969b07", "1867ca97f2835457dfe4"):
        v = leer("eventos", vid)
        titulo(v, medida=(J, "Título eventos"))
        guardar("eventos", v)
    v = tabla_proyecciones("eventos", "c7d06f995b8c7b4a0fd5", [
        col("dim_calendario", "fecha", "Fecha"), col(J, "tipo_evento", "Tipo de evento"),
        col("dim_tienda", "tienda", "Tienda"), col("dim_producto", "marca", "Marca"),
        col("dim_producto", "referencia", "Referencia"), proy(J, "Evidencia de disponibilidad", "Disponibilidad"),
        proy(J, "Fecha anterior", "Observación anterior"), col(J, "dias_desde_anterior", "Días desde la anterior"),
        proy(J, "Hueco en la serie", "Hueco"), col(J, "precio_anterior", "Antes"), col(J, "precio_actual", "Ahora"),
        col(J, "variacion_pct", "Variación"), col(J, "precio_lista", "Lista"),
        col(J, "revisar_atipico", "Revisar (atípico)"), col(J, "url", "Página"), proy(J, "Eventos", "Eventos")])
    titulo(v, medida=(J, "Título eventos"))
    guardar("eventos", v)


# ==================================================================================================== principal

def informe():
    for pagina in NOMBRES:
        espacio_y_nombres(pagina)
        navegador(pagina)
        linea_filtros(pagina)
        datos_hasta(pagina)
    inicio()
    resumen()
    brecha()
    evolucion()
    calidad()
    descuentos()
    eventos()
    espacio_y_nombres_atipicos()
    for pagina in list(NOMBRES) + ["atipicos"]:
        nombres_legibles_y_alt(pagina)


def espacio_y_nombres_atipicos():
    navegador("atipicos")
    linea_filtros("atipicos")
    for v in visuales("atipicos"):
        if v["visual"].get("visualType") == "slicer":
            mover(v, y=116)
            guardar("atipicos", v)
        if v["visual"].get("visualType") == "actionButton":
            mover(v, y=128)
            guardar("atipicos", v)


if __name__ == "__main__":
    print("Modelo:", ", ".join(modelo()) or "sin cambios")
    informe()
    print("Informe actualizado")
