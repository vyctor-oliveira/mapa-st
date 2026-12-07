#!/usr/bin/env python3
"""Baixa um mapa KML/KMZ do Google My Maps e exporta cada camada em GeoJSON."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

DEFAULT_MAP_URL = (
    "https://www.google.com/maps/d/kml?mid=1c2ju_HcCjBugKl4mwtXQ9lET2bHofd1O"
)
DEFAULT_OUTPUT_DIR = Path("data")
USER_AGENT = "mapa-st-git-scraper/1.0 (+https://github.com/simonw/git-scraper-template)"

_SCI_OR_ZERO_DEC_RE = re.compile(
    r"^-?\d+(?:\.\d+)?[eE][+-]?\d+$|^-?\d+\.0+$"
)


def local_tag(tag: str) -> str:
    """Retorna o nome local de uma tag XML removendo o namespace."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def find_child(element: ET.Element, name: str) -> ET.Element | None:
    for child in element:
        if local_tag(child.tag) == name:
            return child
    return None


def find_children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if local_tag(child.tag) == name]


def child_text(element: ET.Element, name: str) -> str:
    child = find_child(element, name)
    if child is None or child.text is None:
        return ""
    return child.text


def slugify(text: str) -> str:
    """Converte o nome da camada em um nome de arquivo seguro em ASCII."""
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug or "camada"


def normalize_value(raw: str) -> str:
    """Normaliza valores de ExtendedData exportados pelo Google My Maps.

    O Google My Maps costuma serializar inteiros como float ('5.0') ou em
    notação científica ('5.69034E7' para CEPs). Convertemos esses casos de volta
    para strings inteiras limpas, preservando decimais reais e textos comuns.
    """
    value = raw.strip()
    if not value:
        return ""
    if _SCI_OR_ZERO_DEC_RE.match(value):
        try:
            dec = Decimal(value)
            if dec == dec.to_integral_value():
                return format(dec.to_integral_value(), "f")
            return format(dec.normalize(), "f")
        except InvalidOperation:
            return value
    return value


def download_bytes(url: str, timeout: int = 60, retries: int = 3) -> bytes:
    """Baixa o conteúdo binário (KMZ ou KML) com retentativas para falhas transitórias."""
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"HTTP inesperado ao baixar mapa: {status}")
                return resp.read()
        except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Falha ao baixar {url} após {retries} tentativas: {last_error}")


def extract_kml_bytes(raw: bytes) -> bytes:
    """Extrai o XML KML de um arquivo KMZ (zip) ou retorna o KML diretamente."""
    if not raw:
        raise ValueError("Conteúdo baixado está vazio.")

    if zipfile.is_zipfile(io.BytesIO(raw)):
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            kml_names = [n for n in zf.namelist() if n.lower().endswith(".kml")]
            if not kml_names:
                raise ValueError("Arquivo KMZ não contém nenhum arquivo .kml.")
            preferred = "doc.kml" if "doc.kml" in kml_names else kml_names[0]
            return zf.read(preferred)

    return raw


def parse_coordinates(text: str) -> list[list[float]]:
    """Converte o bloco <coordinates> de KML em lista de posições GeoJSON."""
    coords: list[list[float]] = []
    for token in text.strip().split():
        parts = token.split(",")
        if len(parts) < 2:
            continue
        lon = float(parts[0])
        lat = float(parts[1])
        if len(parts) >= 3:
            alt = float(parts[2])
            if alt != 0.0:
                coords.append([lon, lat, alt])
                continue
        coords.append([lon, lat])
    return coords


def parse_linear_ring(boundary_el: ET.Element) -> list[list[float]]:
    ring_el = find_child(boundary_el, "LinearRing")
    if ring_el is None:
        return []
    coords = parse_coordinates(child_text(ring_el, "coordinates"))
    if coords and coords[0] != coords[-1]:
        coords.append(list(coords[0]))
    return coords


def parse_geometry_element(geom_el: ET.Element) -> dict[str, Any] | None:
    tag = local_tag(geom_el.tag)

    if tag == "Point":
        coords = parse_coordinates(child_text(geom_el, "coordinates"))
        if not coords:
            return None
        return {"type": "Point", "coordinates": coords[0]}

    if tag == "LineString":
        coords = parse_coordinates(child_text(geom_el, "coordinates"))
        if not coords:
            return None
        return {"type": "LineString", "coordinates": coords}

    if tag == "Polygon":
        outer_el = find_child(geom_el, "outerBoundaryIs")
        if outer_el is None:
            return None
        outer_ring = parse_linear_ring(outer_el)
        if not outer_ring:
            return None
        rings = [outer_ring]
        for inner_el in find_children(geom_el, "innerBoundaryIs"):
            inner_ring = parse_linear_ring(inner_el)
            if inner_ring:
                rings.append(inner_ring)
        return {"type": "Polygon", "coordinates": rings}

    if tag == "MultiGeometry":
        geometries: list[dict[str, Any]] = []
        for child in geom_el:
            if local_tag(child.tag) in ("Point", "LineString", "Polygon", "MultiGeometry"):
                parsed = parse_geometry_element(child)
                if parsed is not None:
                    geometries.append(parsed)
        if not geometries:
            return None
        if len(geometries) == 1:
            return geometries[0]
        types = {g["type"] for g in geometries}
        if types == {"Point"}:
            return {
                "type": "MultiPoint",
                "coordinates": [g["coordinates"] for g in geometries],
            }
        if types == {"LineString"}:
            return {
                "type": "MultiLineString",
                "coordinates": [g["coordinates"] for g in geometries],
            }
        if types == {"Polygon"}:
            return {
                "type": "MultiPolygon",
                "coordinates": [g["coordinates"] for g in geometries],
            }
        return {"type": "GeometryCollection", "geometries": geometries}

    return None


def parse_placemark_geometry(placemark: ET.Element) -> dict[str, Any] | None:
    for child in placemark:
        if local_tag(child.tag) in ("Point", "LineString", "Polygon", "MultiGeometry"):
            return parse_geometry_element(child)
    return None


def _is_redundant_description(description: str, extended_keys: list[str]) -> bool:
    """Verifica se <description> apenas repete os campos de <ExtendedData>."""
    if not description.strip():
        return True
    if not extended_keys:
        return False
    parts = [p.strip() for p in re.split(r"<br\s*/?>", description, flags=re.IGNORECASE)]
    non_empty = [p for p in parts if p]
    if not non_empty:
        return True
    return all(any(part.startswith(f"{key}:") for key in extended_keys) for part in non_empty)


def parse_placemark_properties(placemark: ET.Element) -> dict[str, Any]:
    props: dict[str, Any] = {"name": child_text(placemark, "name").strip()}

    ext_keys: list[str] = []
    ext_el = find_child(placemark, "ExtendedData")
    if ext_el is not None:
        for data_el in find_children(ext_el, "Data"):
            key = (data_el.attrib.get("name") or "").strip()
            if not key:
                continue
            ext_keys.append(key)
            props[key] = normalize_value(child_text(data_el, "value"))
        for schema_el in find_children(ext_el, "SchemaData"):
            for simple_el in find_children(schema_el, "SimpleData"):
                key = (simple_el.attrib.get("name") or "").strip()
                if not key:
                    continue
                ext_keys.append(key)
                props[key] = normalize_value(simple_el.text or "")

    description = child_text(placemark, "description").strip()
    if description and not _is_redundant_description(description, ext_keys):
        props["description"] = description

    return props


def parse_placemark(placemark: ET.Element) -> dict[str, Any]:
    return {
        "type": "Feature",
        "properties": parse_placemark_properties(placemark),
        "geometry": parse_placemark_geometry(placemark),
    }


def feature_sort_key(feature: dict[str, Any]) -> tuple[str, str, str, str]:
    props = feature.get("properties") or {}
    name = str(props.get("name") or "")
    props_json = json.dumps(props, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    geom_json = json.dumps(
        feature.get("geometry"), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return (name.casefold(), name, props_json, geom_json)


def _collect_folders(
    container: ET.Element, prefix: str = ""
) -> list[tuple[str, list[ET.Element]]]:
    layers: list[tuple[str, list[ET.Element]]] = []
    direct_placemarks = find_children(container, "Placemark")
    subfolders = find_children(container, "Folder")

    if direct_placemarks and prefix:
        layers.append((prefix, direct_placemarks))

    for folder in subfolders:
        folder_name = child_text(folder, "name").strip() or "Camada sem nome"
        full_name = f"{prefix} / {folder_name}" if prefix else folder_name
        nested = find_children(folder, "Folder")
        if nested:
            layers.extend(_collect_folders(folder, prefix=full_name))
        else:
            layers.append((full_name, find_children(folder, "Placemark")))

    return layers


def parse_kml(kml_bytes: bytes) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Faz o parse do KML e retorna metadados do documento e camadas GeoJSON."""
    try:
        root = ET.fromstring(kml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"XML KML inválido: {exc}") from exc

    if local_tag(root.tag) != "kml":
        raise ValueError(f"Raiz XML inesperada: <{local_tag(root.tag)}> (esperado <kml>).")

    doc = find_child(root, "Document")
    container = doc if doc is not None else root

    raw_desc = child_text(container, "description").strip()
    clean_desc = re.sub(r"<br\s*/?>", "\n", raw_desc, flags=re.IGNORECASE).strip()

    doc_meta = {
        "name": child_text(container, "name").strip(),
        "description": clean_desc,
    }

    folder_entries = _collect_folders(container)
    if not folder_entries:
        top_placemarks = find_children(container, "Placemark")
        if top_placemarks:
            folder_entries = [(doc_meta["name"] or "Mapa", top_placemarks)]

    layers: list[dict[str, Any]] = []
    used_slugs: dict[str, int] = {}

    for layer_name, placemarks in folder_entries:
        base_slug = slugify(layer_name)
        count = used_slugs.get(base_slug, 0) + 1
        used_slugs[base_slug] = count
        slug = base_slug if count == 1 else f"{base_slug}-{count}"

        features = [parse_placemark(pm) for pm in placemarks]
        features.sort(key=feature_sort_key)

        geojson = {
            "type": "FeatureCollection",
            "name": layer_name,
            "features": features,
        }
        layers.append(
            {
                "name": layer_name,
                "slug": slug,
                "geojson": geojson,
            }
        )

    return doc_meta, layers


def _is_coord_pair(value: Any) -> bool:
    return (
        isinstance(value, list)
        and 2 <= len(value) <= 3
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
    )


def _format_json(value: Any, indent: int = 0) -> str:
    """Serializa JSON indentado mantendo cada par de coordenadas em uma linha.

    Isso gera arquivos GeoJSON válidos, compactos e fáceis de ler no git diff.
    """
    if _is_coord_pair(value):
        return "[" + ", ".join(json.dumps(v, ensure_ascii=False) for v in value) + "]"

    pad = " " * indent
    child_pad = " " * (indent + 2)

    if isinstance(value, dict):
        if not value:
            return "{}"
        items = [
            f"{child_pad}{json.dumps(k, ensure_ascii=False)}: {_format_json(v, indent + 2)}"
            for k, v in value.items()
        ]
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"

    if isinstance(value, list):
        if not value:
            return "[]"
        items = [f"{child_pad}{_format_json(item, indent + 2)}" for item in value]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"

    return json.dumps(value, ensure_ascii=False)


def format_geojson(geojson: dict[str, Any]) -> str:
    return _format_json(geojson) + "\n"


def write_outputs(
    doc_meta: dict[str, str],
    layers: list[dict[str, Any]],
    output_dir: Path,
    source_url: str,
) -> dict[str, Any]:
    """Escreve os GeoJSONs de cada camada e o arquivo metadata.json."""
    layers_dir = output_dir / "layers"
    layers_dir.mkdir(parents=True, exist_ok=True)

    written_files: set[str] = set()
    layer_manifest: list[dict[str, Any]] = []

    for layer in layers:
        filename = f"{layer['slug']}.geojson"
        written_files.add(filename)
        target = layers_dir / filename
        target.write_text(format_geojson(layer["geojson"]), encoding="utf-8")
        layer_manifest.append(
            {
                "name": layer["name"],
                "file": f"layers/{filename}",
                "feature_count": len(layer["geojson"]["features"]),
            }
        )

    # Remove camadas obsoletas caso alguma tenha sido removida do mapa
    for existing in layers_dir.glob("*.geojson"):
        if existing.name not in written_files:
            existing.unlink()

    metadata = {
        "name": doc_meta["name"],
        "description": doc_meta["description"],
        "source_url": source_url,
        "layers": layer_manifest,
    }
    (output_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return metadata


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Baixa o mapa KML/KMZ do Google My Maps e converte suas camadas para GeoJSON."
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("MAP_URL", DEFAULT_MAP_URL),
        help="URL do KML/KMZ do Google My Maps.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Arquivo KML ou KMZ local (opcional, para execução offline/testes).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Diretório de saída (padrão: data).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.input is not None:
        raw = args.input.read_bytes()
    else:
        raw = download_bytes(args.url)

    kml_bytes = extract_kml_bytes(raw)
    doc_meta, layers = parse_kml(kml_bytes)
    if not layers:
        raise ValueError("Nenhuma camada encontrada no KML.")

    metadata = write_outputs(
        doc_meta=doc_meta,
        layers=layers,
        output_dir=args.output_dir,
        source_url=args.url,
    )
    total_features = sum(item["feature_count"] for item in metadata["layers"])
    print(
        f"Exportadas {len(metadata['layers'])} camadas ({total_features} feições) "
        f"para {args.output_dir}/"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
