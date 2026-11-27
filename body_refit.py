#!/usr/bin/env python3
"""
RBF / Surface-Delta Body Refit Engine
=====================================
Deforms clothing GLB meshes from one Cyberpunk 2077 body shape (e.g., Vanilla
`wb`) to another (e.g., `angel`, `eve`, `ebb`, `ebbp`, `rb`) using 3D
Thin-Plate-Spline Radial Basis Function interpolation computed from pairs of
reference body GLB meshes.

Preserves all skinning weights (JOINTS_0 / WEIGHTS_0), UVs (TEXCOORD_0), vertex
colors (COLOR_0), tangents, and morph targets (such as GarmentSupport) while
updating POSITION and recomputing smooth vertex normals.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pygltflib
from scipy.interpolate import RBFInterpolator
from scipy.spatial import cKDTree


_COMPONENT_DTYPE = {
    pygltflib.BYTE: np.int8,
    pygltflib.UNSIGNED_BYTE: np.uint8,
    pygltflib.SHORT: np.int16,
    pygltflib.UNSIGNED_SHORT: np.uint16,
    pygltflib.UNSIGNED_INT: np.uint32,
    pygltflib.FLOAT: np.float32,
}

_TYPE_COUNT = {
    'SCALAR': 1,
    'VEC2': 2,
    'VEC3': 3,
    'VEC4': 4,
    'MAT2': 4,
    'MAT3': 9,
    'MAT4': 16,
}


def _log(msg: str, logger: Optional[Callable[[str, str], None]] = None, level: str = 'info') -> None:
    if logger is not None:
        logger(msg, level)
    else:
        print(msg)


def _read_accessor(gltf: pygltflib.GLTF2, accessor_idx: int) -> np.ndarray:
    """Decode a GLTF accessor into a numpy array of shape (count, components)."""
    acc = gltf.accessors[accessor_idx]
    bv = gltf.bufferViews[acc.bufferView]
    blob = gltf.binary_blob()

    dtype = np.dtype(_COMPONENT_DTYPE[acc.componentType]).newbyteorder('<')
    n_comp = _TYPE_COUNT[acc.type]
    elem_bytes = dtype.itemsize * n_comp
    stride = bv.byteStride or elem_bytes
    base = (bv.byteOffset or 0) + (acc.byteOffset or 0)

    if stride == elem_bytes:
        arr = np.frombuffer(blob, dtype=dtype, count=acc.count * n_comp, offset=base)
        arr = arr.reshape((acc.count, n_comp)).copy()
    else:
        arr = np.empty((acc.count, n_comp), dtype=dtype)
        for i in range(acc.count):
            off = base + i * stride
            arr[i] = np.frombuffer(blob, dtype=dtype, count=n_comp, offset=off)

    if n_comp == 1:
        return arr.reshape((acc.count,))
    return arr


def _write_accessor_in_place(gltf: pygltflib.GLTF2, accessor_idx: int, data: np.ndarray) -> None:
    """Write float32/compatible accessor data back into the GLB binary blob and update min/max."""
    acc = gltf.accessors[accessor_idx]
    bv = gltf.bufferViews[acc.bufferView]
    dtype = np.dtype(_COMPONENT_DTYPE[acc.componentType]).newbyteorder('<')
    n_comp = _TYPE_COUNT[acc.type]
    elem_bytes = dtype.itemsize * n_comp
    stride = bv.byteStride or elem_bytes
    base = (bv.byteOffset or 0) + (acc.byteOffset or 0)

    arr = np.asarray(data, dtype=dtype)
    if n_comp == 1:
        arr = arr.reshape((acc.count,))
    else:
        arr = arr.reshape((acc.count, n_comp))

    raw = bytearray(gltf.binary_blob())
    if stride == elem_bytes:
        encoded = arr.tobytes()
        end = base + len(encoded)
        if end > len(raw):
            raw.extend(b'\x00' * (end - len(raw)))
        raw[base:end] = encoded
    else:
        for i in range(acc.count):
            off = base + i * stride
            row_bytes = arr[i].tobytes()
            raw[off:off + elem_bytes] = row_bytes

    # Keep GLB binary chunk 4-byte aligned
    pad = (-len(raw)) % 4
    if pad:
        raw.extend(b'\x00' * pad)
    gltf.set_binary_blob(bytes(raw))
    if gltf.buffers:
        gltf.buffers[0].byteLength = len(raw)

    if acc.type in ('VEC2', 'VEC3', 'VEC4'):
        acc.min = [float(x) for x in arr.min(axis=0)]
        acc.max = [float(x) for x in arr.max(axis=0)]
    elif acc.type == 'SCALAR':
        acc.min = [float(arr.min())]
        acc.max = [float(arr.max())]


def extract_glb_positions(glb_path: str | Path) -> np.ndarray:
    """Extract concatenated float32 POSITION vertices across all primitives in a GLB."""
    gltf = pygltflib.GLTF2().load(str(glb_path))
    chunks: List[np.ndarray] = []
    for mesh in gltf.meshes or []:
        for prim in mesh.primitives or []:
            pos_idx = getattr(prim.attributes, 'POSITION', None)
            if pos_idx is not None:
                chunks.append(_read_accessor(gltf, pos_idx).astype(np.float64))
    if not chunks:
        raise ValueError(f"No POSITION vertices found in GLB: {glb_path}")
    return np.vstack(chunks)


def _deduplicate_points(pts: np.ndarray, deltas: np.ndarray, decimals: int = 5) -> Tuple[np.ndarray, np.ndarray]:
    """Merge coincident vertices (e.g. UV seam splits) by averaging their deltas."""
    rounded = np.round(pts, decimals=decimals)
    _, inverse = np.unique(rounded, axis=0, return_inverse=True)
    n_unique = int(inverse.max()) + 1 if len(inverse) else 0
    if n_unique == len(pts):
        return pts, deltas

    sums_pts = np.zeros((n_unique, 3), dtype=np.float64)
    sums_del = np.zeros((n_unique, 3), dtype=np.float64)
    counts = np.zeros((n_unique, 1), dtype=np.float64)
    np.add.at(sums_pts, inverse, pts)
    np.add.at(sums_del, inverse, deltas)
    np.add.at(counts, inverse, 1.0)
    return sums_pts / counts, sums_del / counts


def compute_body_rbf(
    src_body_path: str | Path,
    dst_body_path: str | Path,
    *,
    kernel: str = 'thin_plate_spline',
    smoothing: float = 0.0005,
    max_control_points: int = 2500,
    logger: Optional[Callable[[str, str], None]] = None,
) -> RBFInterpolator:
    """Fit a 3D RBF displacement field mapping src_body_path -> dst_body_path."""
    src_verts = extract_glb_positions(src_body_path)
    dst_verts = extract_glb_positions(dst_body_path)

    if src_verts.shape == dst_verts.shape:
        deltas = dst_verts - src_verts
    else:
        _log(
            f"  ⚠  Body topology differs ({len(src_verts)} vs {len(dst_verts)} verts) for "
            f"{Path(src_body_path).name} -> {Path(dst_body_path).name}; using kNN surface projection.",
            logger, 'warn',
        )
        tree = cKDTree(dst_verts)
        dists, idxs = tree.query(src_verts, k=min(4, len(dst_verts)))
        if dists.ndim == 1:
            dists = dists[:, None]
            idxs = idxs[:, None]
        weights = 1.0 / np.maximum(dists, 1e-6)
        weights /= weights.sum(axis=1, keepdims=True)
        projected = (dst_verts[idxs] * weights[:, :, None]).sum(axis=1)
        deltas = projected - src_verts

    pts, deltas = _deduplicate_points(src_verts, deltas)

    if len(pts) > max_control_points:
        rng = np.random.default_rng(42)
        half = max_control_points // 2
        mags = np.linalg.norm(deltas, axis=1)
        high_pool = np.argsort(mags)[-min(len(pts), max_control_points * 2):]
        top_idx = rng.choice(high_pool, size=min(half, len(high_pool)), replace=False)
        remaining = np.setdiff1d(np.arange(len(pts)), top_idx, assume_unique=True)
        need = min(max_control_points - len(top_idx), len(remaining))
        rest_idx = rng.choice(remaining, size=need, replace=False) if need > 0 else np.empty(0, dtype=int)
        sel = np.concatenate([top_idx, rest_idx])
        pts = pts[sel]
        deltas = deltas[sel]

    return RBFInterpolator(pts, deltas, kernel=kernel, smoothing=smoothing)


def _recompute_smooth_normals(positions: np.ndarray, indices: np.ndarray) -> np.ndarray:
    """Compute area-weighted smooth vertex normals from triangle indices."""
    tris = indices.reshape(-1, 3)
    p0 = positions[tris[:, 0]]
    p1 = positions[tris[:, 1]]
    p2 = positions[tris[:, 2]]
    face_normals = np.cross(p1 - p0, p2 - p0)

    v_normals = np.zeros_like(positions, dtype=np.float64)
    np.add.at(v_normals, tris[:, 0], face_normals)
    np.add.at(v_normals, tris[:, 1], face_normals)
    np.add.at(v_normals, tris[:, 2], face_normals)

    norms = np.linalg.norm(v_normals, axis=1, keepdims=True)
    safe = norms > 1e-8
    v_normals[safe[:, 0]] /= norms[safe[:, 0]]
    v_normals[~safe[:, 0]] = np.array([0.0, 0.0, 1.0])
    return v_normals.astype(np.float32)


def refit_glb(
    source_glb: str | Path,
    src_body_glb: str | Path,
    dst_body_glb: str | Path,
    output_glb: str | Path,
    *,
    rbf: Optional[RBFInterpolator] = None,
    kernel: str = 'thin_plate_spline',
    smoothing: float = 0.0005,
    max_control_points: int = 2500,
    recompute_normals: bool = True,
    logger: Optional[Callable[[str, str], None]] = None,
) -> bool:
    """Deform source_glb using src_body_glb -> dst_body_glb RBF and write output_glb."""
    if rbf is None:
        rbf = compute_body_rbf(
            src_body_glb, dst_body_glb,
            kernel=kernel, smoothing=smoothing,
            max_control_points=max_control_points, logger=logger,
        )

    gltf = pygltflib.GLTF2().load(str(source_glb))
    if not gltf.meshes:
        raise ValueError(f"No meshes in GLB: {source_glb}")

    for mesh in gltf.meshes:
        for prim in mesh.primitives or []:
            pos_idx = getattr(prim.attributes, 'POSITION', None)
            if pos_idx is None:
                continue
            pos = _read_accessor(gltf, pos_idx).astype(np.float64)
            new_pos = (pos + rbf(pos)).astype(np.float32)
            _write_accessor_in_place(gltf, pos_idx, new_pos)

            if recompute_normals:
                norm_idx = getattr(prim.attributes, 'NORMAL', None)
                if norm_idx is not None and prim.indices is not None:
                    indices = _read_accessor(gltf, prim.indices).astype(np.int64)
                    if len(indices) >= 3 and len(indices) % 3 == 0:
                        new_normals = _recompute_smooth_normals(new_pos.astype(np.float64), indices)
                        _write_accessor_in_place(gltf, norm_idx, new_normals)

    out_path = Path(output_glb)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    gltf.save_binary(str(out_path))
    return True


def discover_body_references(
    ref_dir: str | Path,
    catalog: Iterable[Tuple[str, str]],
) -> Dict[str, Path]:
    """Discover reference body GLBs in ref_dir matching BODY_SUFFIX_CATALOG order."""
    ref_path = Path(ref_dir)
    if not ref_path.is_dir():
        return {}

    catalog_list = list(catalog)
    found: Dict[str, Path] = {}
    for glb in sorted(ref_path.glob('*.glb')):
        stem_l = glb.stem.lower()
        for old_suf, token in catalog_list:
            if token in found:
                continue
            if stem_l == token or stem_l == old_suf.lstrip('_') or stem_l.endswith(old_suf):
                found[token] = glb
                break
    return found


def auto_refit_missing_bodies(
    raw_mesh_dir: Path,
    item_name: str,
    active_body_tokens: Iterable[str],
    ref_bodies: Dict[str, Path],
    source_body: str = 'wb',
    foot_states: Optional[List[str]] = None,
    rbf_cache: Optional[Dict[Tuple[str, str], RBFInterpolator]] = None,
    logger: Optional[Callable[[str, str], None]] = None,
) -> List[Path]:
    """Generate missing {item_name}(_{fs})?_{body}.glb files in raw_mesh_dir via RBF refit."""
    if not raw_mesh_dir.is_dir() or not ref_bodies:
        return []

    tokens = list(dict.fromkeys(active_body_tokens))
    if rbf_cache is None:
        rbf_cache = {}
    generated: List[Path] = []

    prefixes = [f"{item_name}_{fs}" for fs in foot_states] if foot_states else [item_name]

    for prefix in prefixes:
        # Pick source body GLB: prefer requested source_body, else any active body with a ref
        src_tok = None
        src_glb = None
        candidates = [source_body] + [t for t in tokens if t != source_body]
        for tok in candidates:
            candidate_glb = raw_mesh_dir / f"{prefix}_{tok}.glb"
            if candidate_glb.is_file() and tok in ref_bodies:
                src_tok = tok
                src_glb = candidate_glb
                break

        if src_tok is None or src_glb is None:
            continue

        for dst_tok in tokens:
            if dst_tok == src_tok:
                continue
            dst_glb = raw_mesh_dir / f"{prefix}_{dst_tok}.glb"
            if dst_glb.exists():
                continue
            if dst_tok not in ref_bodies:
                continue

            cache_key = (src_tok, dst_tok)
            if cache_key not in rbf_cache:
                _log(f"  🧬 Fitting RBF body transform: {src_tok} -> {dst_tok}...", logger, 'info')
                rbf_cache[cache_key] = compute_body_rbf(
                    ref_bodies[src_tok], ref_bodies[dst_tok], logger=logger,
                )

            refit_glb(
                src_glb, ref_bodies[src_tok], ref_bodies[dst_tok], dst_glb,
                rbf=rbf_cache[cache_key], logger=logger,
            )
            generated.append(dst_glb)
            _log(f"  🧬 Refit {src_glb.name} -> {dst_glb.name}", logger, 'ok')

    return generated
