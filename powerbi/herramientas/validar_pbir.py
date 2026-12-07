"""Valida los archivos del proyecto Power BI (PBIP) contra los esquemas JSON de Microsoft.

Cada archivo JSON del informe (PBIR) y de la definición del proyecto declara su esquema en "$schema".
El script descarga ese esquema y los que referencia, los guarda en `.cache_esquemas/` y muestra hasta
tres errores por archivo. Los archivos cuyo esquema Microsoft aún no publica se informan y se omiten.
Sirve para revisar el PBIP antes de publicarlo con `infra/fabric.py`.

Uso (desde la raíz del proyecto; requiere `pip install jsonschema`):
    python powerbi/herramientas/validar_pbir.py powerbi
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from jsonschema import Draft7Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT7

CACHE = Path(__file__).parent / ".cache_esquemas"
MICROSOFT = "https://developer.microsoft.com/json-schemas/"


def a_raw(url: str) -> str:
    """URL del esquema en el repositorio público de Microsoft en GitHub, de donde se descarga."""
    return url.replace(MICROSOFT, "https://raw.githubusercontent.com/microsoft/json-schemas/main/")


def bajar(url: str) -> dict:
    """Esquema de la URL, desde la caché local o descargado la primera vez."""
    CACHE.mkdir(parents=True, exist_ok=True)
    archivo = CACHE / (a_raw(url).split("/main/")[1].replace("/", "_"))
    if not archivo.exists():
        with urllib.request.urlopen(a_raw(url), timeout=60) as r:
            archivo.write_bytes(r.read())
    return json.loads(archivo.read_text(encoding="utf-8-sig"))


def recuperar(uri: str) -> Resource:
    """Resuelve las referencias ($ref) de un esquema a otros esquemas remotos."""
    return Resource.from_contents(bajar(uri), default_specification=DRAFT7)


def validar(carpeta: Path) -> tuple[int, int]:
    """Valida cada archivo con un esquema de Microsoft bajo la carpeta. Devuelve (archivos revisados, errores)."""
    registro = Registry(retrieve=recuperar)
    archivos = sorted(carpeta.rglob("*.json")) + sorted(carpeta.rglob("*.pbi[rp]")) + sorted(carpeta.rglob("*.pbism"))
    errores = revisados = 0
    sin_publicar: set[str] = set()
    for f in archivos:
        datos = json.loads(f.read_text(encoding="utf-8"))
        url = datos.get("$schema") or ""
        if not url.startswith(MICROSOFT):   # sin esquema, o los esquemas guardados en la caché
            continue
        try:
            esquema = bajar(url)
        except urllib.error.HTTPError as e:   # versiones que Microsoft aún no publica en GitHub
            sin_publicar.add(f"{url} (HTTP {e.code})")
            continue
        revisados += 1
        esquema.setdefault("$id", url)
        lista = sorted(Draft7Validator(esquema, registry=registro).iter_errors(datos), key=lambda e: list(e.path))
        for e in lista[:3]:
            print(f"ERROR {f.relative_to(carpeta)}: {'/'.join(map(str, e.path))}: {e.message[:200]}")
        errores += len(lista)
    for url in sorted(sin_publicar):
        print(f"Sin esquema publicado, no se valida: {url}")
    return revisados, errores


def main() -> int:
    """Punto de entrada por consola. Devuelve 1 si hay errores."""
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    n, errores = validar(Path(sys.argv[1]))
    print(f"{n} archivos, {errores} errores")
    return 1 if errores else 0


if __name__ == "__main__":
    sys.exit(main())
