#!/usr/bin/env python3
"""Gera uma mensagem de commit detalhando o que mudou nas camadas GeoJSON."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_ITEMS_PER_SECTION = 25
CODE_KEYS = ("CÓDIGO", "CD_GEOCODD", "CD_MUN", "CÓDIGO IBGE")
CONTEXT_KEYS = ("BAIRRO", "CEP", "CÓDIGO", "Observação", "Data de Aprovação")


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _truncate(text: str, limit: int = 60) -> str:
    text = text.replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _iter_coords(geometry: dict[str, Any] | None) -> list[tuple[float, float]]:
    if not geometry:
        return []
    gtype = geometry.get("type")
    if gtype == "GeometryCollection":
        pts: list[tuple[float, float]] = []
        for g in geometry.get("geometries") or []:
            pts.extend(_iter_coords(g))
        return pts

    coords = geometry.get("coordinates")
    out: list[tuple[float, float]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list) and node:
            if isinstance(node[0], (int, float)):
                if len(node) >= 2:
                    out.append((float(node[0]), float(node[1])))
            else:
                for item in node:
                    walk(item)

    walk(coords)
    return out


def _centroid(geometry: dict[str, Any] | None) -> tuple[float, float] | None:
    pts = _iter_coords(geometry)
    if not pts:
        return None
    return (
        sum(p[0] for p in pts) / len(pts),
        sum(p[1] for p in pts) / len(pts),
    )


def _feature_name(feature: dict[str, Any]) -> str:
    props = feature.get("properties") or {}
    return str(props.get("name") or "").strip()


def _feature_code(feature: dict[str, Any]) -> str:
    props = feature.get("properties") or {}
    for key in CODE_KEYS:
        val = str(props.get(key) or "").strip()
        if val:
            return f"{key}={val}"
    return ""


def _feature_label(feature: dict[str, Any], include_context: bool = False) -> str:
    name = _feature_name(feature) or "(sem nome)"
    if not include_context:
        return name
    props = feature.get("properties") or {}
    extras = []
    for key in CONTEXT_KEYS:
        val = str(props.get(key) or "").strip()
        if val:
            extras.append(f"{key}: {_truncate(val, 30)}")
        if len(extras) >= 2:
            break
    if extras:
        return f"{name} ({', '.join(extras)})"
    return name


@dataclass
class ModifiedFeature:
    old: dict[str, Any]
    new: dict[str, Any]
    changed_props: list[tuple[str, str, str]] = field(default_factory=list)
    geometry_changed: bool = False
    renamed: bool = False

    def describe(self) -> str:
        old_name = _feature_name(self.old) or "(sem nome)"
        new_name = _feature_name(self.new) or "(sem nome)"
        details: list[str] = []

        if self.renamed:
            header = f'"{old_name}" → "{new_name}"'
            details.append("renomeada")
        else:
            header = new_name

        prop_parts: list[str] = []
        for key, old_val, new_val in self.changed_props:
            if self.renamed and key == "name":
                continue
            prop_parts.append(
                f'{key}: "{_truncate(old_val, 35)}" → "{_truncate(new_val, 35)}"'
            )
        if prop_parts:
            details.append("; ".join(prop_parts))

        if self.geometry_changed:
            details.append("geometria alterada")

        suffix = f": {'; '.join(details)}" if details else ""
        return f"{header}{suffix}"


@dataclass
class LayerDiff:
    slug: str
    name: str
    status: str  # "added", "removed", "modified", "unchanged"
    old_count: int
    new_count: int
    added: list[dict[str, Any]] = field(default_factory=list)
    removed: list[dict[str, Any]] = field(default_factory=list)
    modified: list[ModifiedFeature] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return self.status != "unchanged"


def _compare_pair(old_f: dict[str, Any], new_f: dict[str, Any]) -> ModifiedFeature:
    old_props = old_f.get("properties") or {}
    new_props = new_f.get("properties") or {}
    all_keys = sorted(set(old_props.keys()) | set(new_props.keys()))
    changed_props: list[tuple[str, str, str]] = []
    for key in all_keys:
        ov = str(old_props.get(key) or "")
        nv = str(new_props.get(key) or "")
        if ov != nv:
            changed_props.append((key, ov, nv))

    geom_changed = _canonical(old_f.get("geometry")) != _canonical(new_f.get("geometry"))
    old_name = _feature_name(old_f)
    new_name = _feature_name(new_f)
    renamed = bool(old_name != new_name)

    return ModifiedFeature(
        old=old_f,
        new=new_f,
        changed_props=changed_props,
        geometry_changed=geom_changed,
        renamed=renamed,
    )


def _pair_similarity(old_f: dict[str, Any], new_f: dict[str, Any]) -> tuple[int, int, float]:
    """Calcula pontuação de similaridade para parear feições homônimas."""
    same_geom = 1 if _canonical(old_f.get("geometry")) == _canonical(new_f.get("geometry")) else 0
    old_props = old_f.get("properties") or {}
    new_props = new_f.get("properties") or {}
    shared_props = sum(
        1
        for k in set(old_props) & set(new_props)
        if str(old_props.get(k) or "") == str(new_props.get(k) or "")
        and str(old_props.get(k) or "") != ""
    )
    c1 = _centroid(old_f.get("geometry"))
    c2 = _centroid(new_f.get("geometry"))
    neg_dist = -math.hypot(c1[0] - c2[0], c1[1] - c2[1]) if (c1 and c2) else -1e9
    return (same_geom, shared_props, neg_dist)


def diff_features(
    old_features: list[dict[str, Any]],
    new_features: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[ModifiedFeature]]:
    """Calcula feições adicionadas, removidas e modificadas entre duas versões."""
    # 1. Remove correspondências exatas (multiconjunto)
    new_buckets: dict[str, list[int]] = defaultdict(list)
    for idx, feat in enumerate(new_features):
        new_buckets[_canonical(feat)].append(idx)

    unmatched_old_idx: list[int] = []
    matched_new_idx: set[int] = set()

    for idx, feat in enumerate(old_features):
        key = _canonical(feat)
        bucket = new_buckets.get(key)
        if bucket:
            matched_new_idx.add(bucket.pop())
        else:
            unmatched_old_idx.append(idx)

    unmatched_new_idx = [i for i in range(len(new_features)) if i not in matched_new_idx]

    modified: list[ModifiedFeature] = []
    used_old: set[int] = set()
    used_new: set[int] = set()

    # 2. Pareia por geometria idêntica (pega edições de atributos e renomeações)
    new_by_geom: dict[str, list[int]] = defaultdict(list)
    for ni in unmatched_new_idx:
        geom = new_features[ni].get("geometry")
        if geom is not None:
            new_by_geom[_canonical(geom)].append(ni)

    for oi in unmatched_old_idx:
        geom = old_features[oi].get("geometry")
        if geom is None:
            continue
        candidates = [ni for ni in new_by_geom.get(_canonical(geom), []) if ni not in used_new]
        if not candidates:
            continue
        best_ni = max(
            candidates,
            key=lambda ni: (
                1 if _feature_name(old_features[oi]) == _feature_name(new_features[ni]) else 0,
                _pair_similarity(old_features[oi], new_features[ni]),
            ),
        )
        used_old.add(oi)
        used_new.add(best_ni)
        modified.append(_compare_pair(old_features[oi], new_features[best_ni]))

    # 3. Pareia por (nome, código) quando ambos existirem
    rem_old = [oi for oi in unmatched_old_idx if oi not in used_old]
    rem_new = [ni for ni in unmatched_new_idx if ni not in used_new]

    new_by_name_code: dict[tuple[str, str], list[int]] = defaultdict(list)
    for ni in rem_new:
        name = _feature_name(new_features[ni])
        code = _feature_code(new_features[ni])
        if name and code:
            new_by_name_code[(name.casefold(), code)].append(ni)

    for oi in rem_old:
        name = _feature_name(old_features[oi])
        code = _feature_code(old_features[oi])
        if not (name and code):
            continue
        candidates = [
            ni for ni in new_by_name_code.get((name.casefold(), code), []) if ni not in used_new
        ]
        if not candidates:
            continue
        best_ni = max(
            candidates, key=lambda ni: _pair_similarity(old_features[oi], new_features[ni])
        )
        used_old.add(oi)
        used_new.add(best_ni)
        modified.append(_compare_pair(old_features[oi], new_features[best_ni]))

    # 4. Pareia por nome exato (desempatando por similaridade/proximidade)
    rem_old = [oi for oi in unmatched_old_idx if oi not in used_old]
    rem_new = [ni for ni in unmatched_new_idx if ni not in used_new]

    new_by_name: dict[str, list[int]] = defaultdict(list)
    for ni in rem_new:
        name = _feature_name(new_features[ni])
        if name:
            new_by_name[name.casefold()].append(ni)

    for oi in rem_old:
        name = _feature_name(old_features[oi])
        if not name:
            continue
        candidates = [ni for ni in new_by_name.get(name.casefold(), []) if ni not in used_new]
        if not candidates:
            continue
        best_ni = max(
            candidates, key=lambda ni: _pair_similarity(old_features[oi], new_features[ni])
        )
        used_old.add(oi)
        used_new.add(best_ni)
        modified.append(_compare_pair(old_features[oi], new_features[best_ni]))

    removed = [old_features[oi] for oi in unmatched_old_idx if oi not in used_old]
    added = [new_features[ni] for ni in unmatched_new_idx if ni not in used_new]

    added.sort(key=lambda f: _feature_name(f).casefold())
    removed.sort(key=lambda f: _feature_name(f).casefold())
    modified.sort(key=lambda m: _feature_name(m.new).casefold())

    return added, removed, modified


def diff_state(
    old_layers: dict[str, dict[str, Any]],
    new_layers: dict[str, dict[str, Any]],
    old_meta: dict[str, Any] | None = None,
    new_meta: dict[str, Any] | None = None,
) -> tuple[list[LayerDiff], list[str]]:
    """Compara o conjunto completo de camadas e metadados entre duas versões."""
    all_slugs = sorted(set(old_layers.keys()) | set(new_layers.keys()))
    diffs: list[LayerDiff] = []

    for slug in all_slugs:
        old_fc = old_layers.get(slug)
        new_fc = new_layers.get(slug)

        if old_fc is None and new_fc is not None:
            feats = new_fc.get("features") or []
            diffs.append(
                LayerDiff(
                    slug=slug,
                    name=str(new_fc.get("name") or slug),
                    status="added",
                    old_count=0,
                    new_count=len(feats),
                    added=list(feats),
                )
            )
        elif old_fc is not None and new_fc is None:
            feats = old_fc.get("features") or []
            diffs.append(
                LayerDiff(
                    slug=slug,
                    name=str(old_fc.get("name") or slug),
                    status="removed",
                    old_count=len(feats),
                    new_count=0,
                    removed=list(feats),
                )
            )
        elif old_fc is not None and new_fc is not None:
            old_feats = old_fc.get("features") or []
            new_feats = new_fc.get("features") or []
            added, removed, modified = diff_features(old_feats, new_feats)
            layer_name = str(new_fc.get("name") or slug)
            old_name = str(old_fc.get("name") or slug)
            changed = bool(added or removed or modified or old_name != layer_name)
            diffs.append(
                LayerDiff(
                    slug=slug,
                    name=layer_name,
                    status="modified" if changed else "unchanged",
                    old_count=len(old_feats),
                    new_count=len(new_feats),
                    added=added,
                    removed=removed,
                    modified=modified,
                )
            )

    meta_changes: list[str] = []
    if old_meta is not None and new_meta is not None:
        for field_name, label in (("name", "título"), ("description", "descrição")):
            ov = str(old_meta.get(field_name) or "")
            nv = str(new_meta.get(field_name) or "")
            if ov != nv:
                meta_changes.append(
                    f'{label}: "{_truncate(ov, 40)}" → "{_truncate(nv, 40)}"'
                )

    return diffs, meta_changes


def format_commit_message(
    old_layers: dict[str, dict[str, Any]],
    new_layers: dict[str, dict[str, Any]],
    old_meta: dict[str, Any] | None = None,
    new_meta: dict[str, Any] | None = None,
    max_items: int = MAX_ITEMS_PER_SECTION,
) -> str:
    """Formata assunto + corpo da mensagem de commit em português."""
    # Caso 1: Captura inicial (nenhuma camada anterior)
    if not old_layers and new_layers:
        total_features = sum(len(fc.get("features") or []) for fc in new_layers.values())
        subject = (
            f"Captura inicial: {_plural(len(new_layers), 'camada', 'camadas')}, "
            f"{_plural(total_features, 'feição', 'feições')}"
        )
        lines = [subject, "", "Camadas capturadas:"]
        for slug, fc in sorted(new_layers.items(), key=lambda kv: str(kv[1].get("name") or kv[0])):
            lname = str(fc.get("name") or slug)
            count = len(fc.get("features") or [])
            lines.append(f"- {lname}: {_plural(count, 'feição', 'feições')}")
        return "\n".join(lines) + "\n"

    diffs, meta_changes = diff_state(old_layers, new_layers, old_meta, new_meta)
    changed_layers = [d for d in diffs if d.has_changes]

    if not changed_layers and not meta_changes:
        return "Sem alterações nas camadas do mapa\n"

    added_layers = [d for d in changed_layers if d.status == "added"]
    removed_layers = [d for d in changed_layers if d.status == "removed"]
    total_added = sum(len(d.added) for d in changed_layers)
    total_removed = sum(len(d.removed) for d in changed_layers)
    total_modified = sum(len(d.modified) for d in changed_layers)

    summary_parts: list[str] = []
    if added_layers:
        summary_parts.append(f"+{_plural(len(added_layers), 'camada', 'camadas')}")
    if removed_layers:
        summary_parts.append(f"-{_plural(len(removed_layers), 'camada', 'camadas')}")

    feat_counters: list[str] = []
    if total_added:
        feat_counters.append(f"+{total_added}")
    if total_removed:
        feat_counters.append(f"-{total_removed}")
    if total_modified:
        feat_counters.append(f"~{total_modified}")
    if feat_counters:
        total_ops = total_added + total_removed + total_modified
        feat_word = "feição" if total_ops == 1 else "feições"
        summary_parts.append(f"{' '.join(feat_counters)} {feat_word}")

    if not summary_parts and meta_changes:
        summary_parts.append("metadados atualizados")

    layer_names = [d.name for d in changed_layers]
    if len(layer_names) <= 3:
        layers_tag = f" ({', '.join(layer_names)})" if layer_names else ""
    else:
        layers_tag = f" ({', '.join(layer_names[:3])} +{len(layer_names) - 3})"

    subject = f"Atualização do mapa: {', '.join(summary_parts)}{layers_tag}"

    lines = [subject]

    if meta_changes:
        lines.append("")
        lines.append("Metadados do mapa:")
        for mc in meta_changes:
            lines.append(f"  ~ {mc}")

    for diff in changed_layers:
        lines.append("")
        if diff.status == "added":
            lines.append(
                f"Camada adicionada: {diff.name} ({_plural(diff.new_count, 'feição', 'feições')})"
            )
            for feat in diff.added[:max_items]:
                lines.append(f"  + {_feature_label(feat, include_context=True)}")
            if len(diff.added) > max_items:
                lines.append(f"  ... e mais {len(diff.added) - max_items}")
        elif diff.status == "removed":
            lines.append(
                f"Camada removida: {diff.name} ({_plural(diff.old_count, 'feição', 'feições')})"
            )
            for feat in diff.removed[:max_items]:
                lines.append(f"  - {_feature_label(feat)}")
            if len(diff.removed) > max_items:
                lines.append(f"  ... e mais {len(diff.removed) - max_items}")
        else:
            parts: list[str] = []
            if diff.added:
                parts.append(f"+{len(diff.added)}")
            if diff.removed:
                parts.append(f"-{len(diff.removed)}")
            if diff.modified:
                parts.append(f"~{len(diff.modified)}")
            header_stats = " ".join(parts) if parts else "atualizada"
            lines.append(f"{diff.name} ({header_stats}):")

            for feat in diff.added[:max_items]:
                lines.append(f"  + {_feature_label(feat, include_context=True)}")
            if len(diff.added) > max_items:
                lines.append(f"  ... e mais {len(diff.added) - max_items} adicionadas")

            for feat in diff.removed[:max_items]:
                lines.append(f"  - {_feature_label(feat, include_context=True)}")
            if len(diff.removed) > max_items:
                lines.append(f"  ... e mais {len(diff.removed) - max_items} removidas")

            for mod in diff.modified[:max_items]:
                lines.append(f"  ~ {mod.describe()}")
            if len(diff.modified) > max_items:
                lines.append(f"  ... e mais {len(diff.modified) - max_items} alteradas")

    return "\n".join(lines) + "\n"


def load_from_dir(data_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    layers: dict[str, dict[str, Any]] = {}
    layers_dir = data_dir / "layers"
    if layers_dir.exists():
        for path in sorted(layers_dir.glob("*.geojson")):
            layers[path.stem] = json.loads(path.read_text(encoding="utf-8"))

    meta_path = data_dir / "metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else None
    return layers, meta


def _git_output(args: list[str], cwd: Path) -> str | None:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def load_from_git_ref(
    ref: str, data_rel: str = "data", repo_root: Path = Path(".")
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Lê camadas GeoJSON e metadata.json diretamente de um commit Git (ex.: HEAD)."""
    if _git_output(["rev-parse", "--verify", ref], repo_root) is None:
        return {}, None

    layers: dict[str, dict[str, Any]] = {}
    tree_path = f"{data_rel}/layers"
    listing = _git_output(["ls-tree", "--name-only", ref, f"{tree_path}/"], repo_root)
    if listing:
        for line in listing.splitlines():
            rel_file = line.strip()
            if not rel_file.endswith(".geojson"):
                continue
            raw = _git_output(["show", f"{ref}:{rel_file}"], repo_root)
            if raw:
                slug = Path(rel_file).stem
                layers[slug] = json.loads(raw)

    meta_raw = _git_output(["show", f"{ref}:{data_rel}/metadata.json"], repo_root)
    meta = json.loads(meta_raw) if meta_raw else None
    return layers, meta


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Gera a mensagem de commit resumindo as mudanças no mapa GeoJSON."
    )
    parser.add_argument(
        "--ref",
        default="HEAD",
        help="Referência Git anterior para comparação (padrão: HEAD).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help="Diretório atual com os arquivos GeoJSON (padrão: data).",
    )
    parser.add_argument(
        "--old-dir",
        type=Path,
        default=None,
        help="Diretório anterior opcional (substitui a leitura via git).",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=MAX_ITEMS_PER_SECTION,
        help="Máximo de itens listados por categoria em cada camada.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.old_dir is not None:
        old_layers, old_meta = load_from_dir(args.old_dir)
    else:
        old_layers, old_meta = load_from_git_ref(args.ref, data_rel=args.data_dir.as_posix())

    new_layers, new_meta = load_from_dir(args.data_dir)
    msg = format_commit_message(
        old_layers, new_layers, old_meta, new_meta, max_items=args.max_items
    )
    sys.stdout.write(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
