"""Testes unitários para o scraper KML/KMZ -> GeoJSON e gerador de commit."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import commit_message  # noqa: E402
import scrape  # noqa: E402

SAMPLE_KML = b"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <name>Mapa Teste</name>
    <description>Linha 1&lt;br&gt;Linha 2</description>
    <Folder>
      <name>LOGRADOUROS</name>
      <Placemark>
        <name>Rua Alfa </name>
        <description>descri\xc3\xa7\xc3\xa3o: Lei 1&lt;br&gt;C\xc3\x93DIGO: 5&lt;br&gt;CEP: 56903400</description>
        <ExtendedData>
          <Data name="descri\xc3\xa7\xc3\xa3o"><value>Lei 1</value></Data>
          <Data name="C\xc3\x93DIGO"><value>5.0</value></Data>
          <Data name="CEP"><value>5.69034E7</value></Data>
        </ExtendedData>
        <LineString>
          <coordinates>-38.29,-7.99,0 -38.30,-7.98,0</coordinates>
        </LineString>
      </Placemark>
      <Placemark>
        <name />
        <ExtendedData>
          <Data name="CEP"><value /></Data>
        </ExtendedData>
      </Placemark>
    </Folder>
    <Folder>
      <name>PER\xc3\x8dMETRO URBANO</name>
      <Placemark>
        <name>Per\xc3\xadmetro</name>
        <description>Lei Complementar 326</description>
        <Polygon>
          <outerBoundaryIs>
            <LinearRing>
              <coordinates>0,0,0 10,0,0 10,10,0 0,10,0 0,0,0</coordinates>
            </LinearRing>
          </outerBoundaryIs>
          <innerBoundaryIs>
            <LinearRing>
              <coordinates>2,2,0 4,2,0 4,4,0 2,4,0 2,2,0</coordinates>
            </LinearRing>
          </innerBoundaryIs>
        </Polygon>
      </Placemark>
    </Folder>
    <Folder>
      <name>PONTOS E MULTI</name>
      <Placemark>
        <name>Marco Zero</name>
        <Point><coordinates>-38.295,-7.991,425.5</coordinates></Point>
      </Placemark>
      <Placemark>
        <name>Multi Linha</name>
        <MultiGeometry>
          <LineString><coordinates>0,0,0 1,1,0</coordinates></LineString>
          <LineString><coordinates>2,2,0 3,3,0</coordinates></LineString>
        </MultiGeometry>
      </Placemark>
    </Folder>
  </Document>
</kml>
"""


class ScrapeTests(unittest.TestCase):
    def test_slugify_portuguese(self) -> None:
        self.assertEqual(scrape.slugify("PERÍMETRO URBANO"), "perimetro-urbano")
        self.assertEqual(scrape.slugify("MUNICÍPIOS LIMÍTROFES"), "municipios-limitrofes")
        self.assertEqual(scrape.slugify("  "), "camada")

    def test_normalize_value(self) -> None:
        self.assertEqual(scrape.normalize_value("5.69034E7"), "56903400")
        self.assertEqual(scrape.normalize_value("5.0"), "5")
        self.assertEqual(scrape.normalize_value("2980.007"), "2980.007")
        self.assertEqual(scrape.normalize_value("05690"), "05690")
        self.assertEqual(scrape.normalize_value("  Lei 10  "), "Lei 10")

    def test_extract_kmz_and_parse(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("doc.kml", SAMPLE_KML)

        extracted = scrape.extract_kml_bytes(buf.getvalue())
        doc_meta, layers = scrape.parse_kml(extracted)

        self.assertEqual(doc_meta["name"], "Mapa Teste")
        self.assertEqual(doc_meta["description"], "Linha 1\nLinha 2")
        self.assertEqual([l["slug"] for l in layers], ["logradouros", "perimetro-urbano", "pontos-e-multi"])

        # LOGRADOUROS: normalização + feição sem geometria + descrição redundante removida
        log_feats = layers[0]["geojson"]["features"]
        self.assertEqual(len(log_feats), 2)
        rua = next(f for f in log_feats if f["properties"]["name"] == "Rua Alfa")
        self.assertEqual(rua["properties"]["CÓDIGO"], "5")
        self.assertEqual(rua["properties"]["CEP"], "56903400")
        self.assertNotIn("description", rua["properties"])
        self.assertEqual(rua["geometry"], {"type": "LineString", "coordinates": [[-38.29, -7.99], [-38.3, -7.98]]})

        vazia = next(f for f in log_feats if f["properties"]["name"] == "")
        self.assertIsNone(vazia["geometry"])

        # PERÍMETRO URBANO: descrição preservada + polígono com buraco
        perim = layers[1]["geojson"]["features"][0]
        self.assertEqual(perim["properties"]["description"], "Lei Complementar 326")
        self.assertEqual(perim["geometry"]["type"], "Polygon")
        self.assertEqual(len(perim["geometry"]["coordinates"]), 2)

        # PONTOS E MULTI: altitude não-zero preservada + MultiLineString
        pts_feats = layers[2]["geojson"]["features"]
        marco = next(f for f in pts_feats if f["properties"]["name"] == "Marco Zero")
        self.assertEqual(marco["geometry"], {"type": "Point", "coordinates": [-38.295, -7.991, 425.5]})
        multi = next(f for f in pts_feats if f["properties"]["name"] == "Multi Linha")
        self.assertEqual(multi["geometry"]["type"], "MultiLineString")
        self.assertEqual(len(multi["geometry"]["coordinates"]), 2)

    def test_format_geojson_is_valid_json_with_single_line_coords(self) -> None:
        _, layers = scrape.parse_kml(SAMPLE_KML)
        text = scrape.format_geojson(layers[0]["geojson"])
        parsed = json.loads(text)
        self.assertEqual(parsed, layers[0]["geojson"])
        self.assertIn("[-38.29, -7.99]", text)

    def test_write_outputs_removes_stale_layers(self) -> None:
        _, layers = scrape.parse_kml(SAMPLE_KML)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            stale = out / "layers" / "antiga.geojson"
            stale.parent.mkdir(parents=True)
            stale.write_text("{}", encoding="utf-8")

            scrape.write_outputs({"name": "Mapa", "description": ""}, layers, out, "https://example.com")
            self.assertFalse(stale.exists())
            self.assertTrue((out / "layers" / "logradouros.geojson").exists())
            self.assertTrue((out / "metadata.json").exists())


class CommitMessageTests(unittest.TestCase):
    def _fc(self, name: str, features: list[dict]) -> dict:
        return {"type": "FeatureCollection", "name": name, "features": features}

    def test_initial_capture_message(self) -> None:
        new_layers = {
            "bairros": self._fc("BAIRROS", [{"type": "Feature", "properties": {"name": "Centro"}, "geometry": None}]),
            "logradouros": self._fc(
                "LOGRADOUROS",
                [
                    {"type": "Feature", "properties": {"name": "Rua A"}, "geometry": None},
                    {"type": "Feature", "properties": {"name": "Rua B"}, "geometry": None},
                ],
            ),
        }
        msg = commit_message.format_commit_message({}, new_layers)
        self.assertTrue(msg.startswith("Captura inicial: 2 camadas, 3 feições\n"))
        self.assertIn("- BAIRROS: 1 feição", msg)
        self.assertIn("- LOGRADOUROS: 2 feições", msg)

    def test_added_removed_modified_and_renamed_features(self) -> None:
        old_layers = {
            "logradouros": self._fc(
                "LOGRADOUROS",
                [
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Igual", "CEP": "56903400"},
                        "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua CEP Alterado", "CEP": "56903400"},
                        "geometry": {"type": "LineString", "coordinates": [[1, 0], [2, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Sem Nome", "CEP": "56903410"},
                        "geometry": {"type": "LineString", "coordinates": [[2, 0], [3, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Traçado", "CEP": "56903420"},
                        "geometry": {"type": "LineString", "coordinates": [[3, 0], [4, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Removida", "CEP": "56903430"},
                        "geometry": {"type": "LineString", "coordinates": [[4, 0], [5, 1]]},
                    },
                ],
            )
        }
        new_layers = {
            "logradouros": self._fc(
                "LOGRADOUROS",
                [
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Igual", "CEP": "56903400"},
                        "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua CEP Alterado", "CEP": "56903999"},
                        "geometry": {"type": "LineString", "coordinates": [[1, 0], [2, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Oficial Nova", "CEP": "56903410"},
                        "geometry": {"type": "LineString", "coordinates": [[2, 0], [3, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Traçado", "CEP": "56903420"},
                        "geometry": {"type": "LineString", "coordinates": [[3, 0], [4, 1], [4.5, 1.5]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Nova", "BAIRRO": "CENTRO", "CEP": "56903450"},
                        "geometry": {"type": "LineString", "coordinates": [[9, 0], [10, 1]]},
                    },
                ],
            )
        }

        msg = commit_message.format_commit_message(old_layers, new_layers)
        self.assertIn("Atualização do mapa: +1 -1 ~3 feições (LOGRADOUROS)", msg)
        self.assertIn("+ Rua Nova (BAIRRO: CENTRO, CEP: 56903450)", msg)
        self.assertIn("- Rua Removida (CEP: 56903430)", msg)
        self.assertIn('~ Rua CEP Alterado: CEP: "56903400" → "56903999"', msg)
        self.assertIn('~ "Rua Sem Nome" → "Rua Oficial Nova": renomeada', msg)
        self.assertIn("~ Rua Traçado: geometria alterada", msg)

    def test_duplicate_street_names_pair_accurately(self) -> None:
        old_layers = {
            "logradouros": self._fc(
                "LOGRADOUROS",
                [
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Duplicada", "CÓDIGO": "10", "CEP": "56900001"},
                        "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Duplicada", "CÓDIGO": "20", "CEP": "56900002"},
                        "geometry": {"type": "LineString", "coordinates": [[5, 5], [6, 6]]},
                    },
                ],
            )
        }
        new_layers = {
            "logradouros": self._fc(
                "LOGRADOUROS",
                [
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Duplicada", "CÓDIGO": "10", "CEP": "56900001"},
                        "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"name": "Rua Duplicada", "CÓDIGO": "20", "CEP": "56900099"},
                        "geometry": {"type": "LineString", "coordinates": [[5, 5], [6, 6.2]]},
                    },
                ],
            )
        }
        msg = commit_message.format_commit_message(old_layers, new_layers)
        self.assertIn("Atualização do mapa: ~1 feição (LOGRADOUROS)", msg)
        self.assertIn('~ Rua Duplicada: CEP: "56900002" → "56900099"; geometria alterada', msg)

    def test_added_and_removed_layers(self) -> None:
        old_layers = {"antiga": self._fc("ANTIGA", [{"type": "Feature", "properties": {"name": "A"}, "geometry": None}])}
        new_layers = {"nova": self._fc("NOVA", [{"type": "Feature", "properties": {"name": "B"}, "geometry": None}])}
        msg = commit_message.format_commit_message(old_layers, new_layers)
        self.assertIn("+1 camada, -1 camada", msg)
        self.assertIn("Camada adicionada: NOVA (1 feição)", msg)
        self.assertIn("Camada removida: ANTIGA (1 feição)", msg)


if __name__ == "__main__":
    unittest.main()
