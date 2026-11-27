#!/usr/bin/env python3
"""Tests for body_refit.py (RBF surface-delta body refitting)."""

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pygltflib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from body_refit import (
    _read_accessor,
    auto_refit_missing_bodies,
    compute_body_rbf,
    discover_body_references,
    extract_glb_positions,
    refit_glb,
)


def _make_cylinder_mesh(radius_fn, n_theta: int = 16, n_z: int = 10):
    """Build an indexed cylinder-like mesh (positions, normals, uvs, indices)."""
    thetas = np.linspace(0, 2 * np.pi, n_theta, endpoint=False)
    zs = np.linspace(0.0, 1.0, n_z)
    positions = []
    uvs = []
    for zi, z in enumerate(zs):
        for ti, th in enumerate(thetas):
            r = radius_fn(th, z)
            positions.append([r * np.cos(th), r * np.sin(th), z])
            uvs.append([ti / n_theta, zi / max(1, n_z - 1)])
    pos = np.array(positions, dtype=np.float32)
    uv = np.array(uvs, dtype=np.float32)

    tris = []
    for zi in range(n_z - 1):
        for ti in range(n_theta):
            t_next = (ti + 1) % n_theta
            a = zi * n_theta + ti
            b = zi * n_theta + t_next
            c = (zi + 1) * n_theta + ti
            d = (zi + 1) * n_theta + t_next
            tris.append([a, b, c])
            tris.append([b, d, c])
    indices = np.array(tris, dtype=np.uint16).reshape(-1)
    # Approximate radial normals
    normals = pos.copy()
    normals[:, 2] = 0.0
    norms = np.linalg.norm(normals, axis=1, keepdims=True)
    normals = np.divide(normals, np.maximum(norms, 1e-6)).astype(np.float32)
    return pos, normals, uv, indices


def _write_test_glb(
    path: Path,
    positions: np.ndarray,
    normals: np.ndarray,
    uvs: np.ndarray,
    indices: np.ndarray,
    with_skin_and_morph: bool = False,
) -> None:
    """Create a valid binary GLB file with optional skinning and morph target."""
    pos = np.asarray(positions, dtype=np.float32)
    nrm = np.asarray(normals, dtype=np.float32)
    uv = np.asarray(uvs, dtype=np.float32)
    idx = np.asarray(indices, dtype=np.uint16)
    n_verts = len(pos)

    blob = bytearray()
    buffer_views = []
    accessors = []

    def _append(arr: np.ndarray, target: int, acc_type: str, comp_type: int, with_minmax: bool = False):
        while len(blob) % 4 != 0:
            blob.append(0)
        offset = len(blob)
        raw = arr.tobytes()
        blob.extend(raw)
        bv_idx = len(buffer_views)
        buffer_views.append(pygltflib.BufferView(buffer=0, byteOffset=offset, byteLength=len(raw), target=target))
        acc_idx = len(accessors)
        kwargs = {}
        if with_minmax:
            if acc_type == 'SCALAR':
                kwargs['min'] = [float(arr.min())]
                kwargs['max'] = [float(arr.max())]
            else:
                kwargs['min'] = [float(x) for x in arr.min(axis=0)]
                kwargs['max'] = [float(x) for x in arr.max(axis=0)]
        accessors.append(pygltflib.Accessor(
            bufferView=bv_idx,
            componentType=comp_type,
            count=len(arr),
            type=acc_type,
            **kwargs,
        ))
        return acc_idx

    pos_idx = _append(pos, pygltflib.ARRAY_BUFFER, 'VEC3', pygltflib.FLOAT, True)
    nrm_idx = _append(nrm, pygltflib.ARRAY_BUFFER, 'VEC3', pygltflib.FLOAT)
    uv_idx = _append(uv, pygltflib.ARRAY_BUFFER, 'VEC2', pygltflib.FLOAT)
    idx_idx = _append(idx, pygltflib.ELEMENT_ARRAY_BUFFER, 'SCALAR', pygltflib.UNSIGNED_SHORT, True)

    attrs = pygltflib.Attributes(POSITION=pos_idx, NORMAL=nrm_idx, TEXCOORD_0=uv_idx)
    targets = []
    if with_skin_and_morph:
        joints = np.zeros((n_verts, 4), dtype=np.uint16)
        joints[:, 0] = 1
        weights = np.zeros((n_verts, 4), dtype=np.float32)
        weights[:, 0] = 0.75
        weights[:, 1] = 0.25
        morph = np.full((n_verts, 3), 0.02, dtype=np.float32)

        attrs.JOINTS_0 = _append(joints, pygltflib.ARRAY_BUFFER, 'VEC4', pygltflib.UNSIGNED_SHORT)
        attrs.WEIGHTS_0 = _append(weights, pygltflib.ARRAY_BUFFER, 'VEC4', pygltflib.FLOAT)
        morph_idx = _append(morph, pygltflib.ARRAY_BUFFER, 'VEC3', pygltflib.FLOAT, True)
        targets.append({'POSITION': morph_idx})

    while len(blob) % 4 != 0:
        blob.append(0)

    prim = pygltflib.Primitive(attributes=attrs, indices=idx_idx, targets=targets)
    mesh = pygltflib.Mesh(name='garment', primitives=[prim], extras={'targetNames': ['GarmentSupport']} if targets else {})
    gltf = pygltflib.GLTF2(
        scene=0,
        scenes=[pygltflib.Scene(nodes=[0])],
        nodes=[pygltflib.Node(mesh=0, name='garment')],
        meshes=[mesh],
        buffers=[pygltflib.Buffer(byteLength=len(blob))],
        bufferViews=buffer_views,
        accessors=accessors,
    )
    gltf.set_binary_blob(bytes(blob))
    gltf.save_binary(str(path))


class BodyRefitTests(unittest.TestCase):
    def test_refit_preserves_attributes_and_tracks_target_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb_pos, wb_nrm, wb_uv, idx = _make_cylinder_mesh(lambda th, z: 0.20)
            angel_pos, angel_nrm, angel_uv, _ = _make_cylinder_mesh(
                lambda th, z: 0.20 + 0.08 * np.sin(np.pi * z)
            )
            # Garment slightly offset outward (+0.02 radially) from wb body
            garm_pos, garm_nrm, garm_uv, _ = _make_cylinder_mesh(lambda th, z: 0.22)

            wb_path = root / 'wb.glb'
            angel_path = root / 'angel.glb'
            src_garm = root / 'dress_wb.glb'
            out_garm = root / 'dress_angel.glb'

            _write_test_glb(wb_path, wb_pos, wb_nrm, wb_uv, idx)
            _write_test_glb(angel_path, angel_pos, angel_nrm, angel_uv, idx)
            _write_test_glb(src_garm, garm_pos, garm_nrm, garm_uv, idx, with_skin_and_morph=True)

            ok = refit_glb(src_garm, wb_path, angel_path, out_garm)
            self.assertTrue(ok)
            self.assertTrue(out_garm.is_file())

            orig = pygltflib.GLTF2().load(str(src_garm))
            refit = pygltflib.GLTF2().load(str(out_garm))

            orig_p = orig.meshes[0].primitives[0]
            ref_p = refit.meshes[0].primitives[0]

            # Radial expansion around mid-height (z ~ 0.5) should closely match +0.08
            new_pos = _read_accessor(refit, ref_p.attributes.POSITION)
            mid_mask = (new_pos[:, 2] > 0.4) & (new_pos[:, 2] < 0.6)
            mid_radii = np.hypot(new_pos[mid_mask, 0], new_pos[mid_mask, 1])
            expected_mid_r = 0.22 + 0.08 * np.sin(np.pi * new_pos[mid_mask, 2])
            self.assertLess(np.abs(mid_radii - expected_mid_r).max(), 0.015)

            # All non-POSITION attributes & GarmentSupport morph target remain unchanged
            np.testing.assert_array_equal(
                _read_accessor(orig, orig_p.attributes.TEXCOORD_0),
                _read_accessor(refit, ref_p.attributes.TEXCOORD_0),
            )
            np.testing.assert_array_equal(
                _read_accessor(orig, orig_p.attributes.JOINTS_0),
                _read_accessor(refit, ref_p.attributes.JOINTS_0),
            )
            np.testing.assert_array_equal(
                _read_accessor(orig, orig_p.attributes.WEIGHTS_0),
                _read_accessor(refit, ref_p.attributes.WEIGHTS_0),
            )
            np.testing.assert_array_equal(
                _read_accessor(orig, orig_p.targets[0]['POSITION']),
                _read_accessor(refit, ref_p.targets[0]['POSITION']),
            )

    def test_mismatched_topology_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb_pos, wb_nrm, wb_uv, wb_idx = _make_cylinder_mesh(lambda th, z: 0.20, n_theta=16, n_z=10)
            eve_pos, eve_nrm, eve_uv, eve_idx = _make_cylinder_mesh(lambda th, z: 0.25, n_theta=20, n_z=12)

            wb_path = root / 'wb.glb'
            eve_path = root / 'eve.glb'
            _write_test_glb(wb_path, wb_pos, wb_nrm, wb_uv, wb_idx)
            _write_test_glb(eve_path, eve_pos, eve_nrm, eve_uv, eve_idx)

            rbf = compute_body_rbf(wb_path, eve_path)
            shifted = wb_pos + rbf(wb_pos)
            radii = np.hypot(shifted[:, 0], shifted[:, 1])
            self.assertAlmostEqual(float(radii.mean()), 0.25, delta=0.02)

    def test_discovery_and_auto_refit_respects_existing(self):
        from cpmp import BODY_SUFFIX_CATALOG
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_dir = root / 'refs'
            raw_dir = root / 'raw'
            ref_dir.mkdir()
            raw_dir.mkdir()

            wb_pos, wb_nrm, wb_uv, idx = _make_cylinder_mesh(lambda th, z: 0.20)
            angel_pos, angel_nrm, angel_uv, _ = _make_cylinder_mesh(lambda th, z: 0.26)
            eve_pos, eve_nrm, eve_uv, _ = _make_cylinder_mesh(lambda th, z: 0.23)

            _write_test_glb(ref_dir / 'body_base.glb', wb_pos, wb_nrm, wb_uv, idx)
            _write_test_glb(ref_dir / 'body_angel.glb', angel_pos, angel_nrm, angel_uv, idx)
            _write_test_glb(ref_dir / 'body_ebbprb.glb', eve_pos, eve_nrm, eve_uv, idx)
            _write_test_glb(ref_dir / 'eve.glb', eve_pos, eve_nrm, eve_uv, idx)

            found = discover_body_references(ref_dir, BODY_SUFFIX_CATALOG)
            self.assertEqual(set(found.keys()), {'wb', 'angel', 'ebbprb', 'eve'})
            self.assertNotIn('rb', found)

            # Put a garment for wb and an already hand-sculpted eve variant
            _write_test_glb(raw_dir / 'skirt_wb.glb', wb_pos * 1.05, wb_nrm, wb_uv, idx)
            hand_eve = raw_dir / 'skirt_eve.glb'
            _write_test_glb(hand_eve, eve_pos * 1.5, eve_nrm, eve_uv, idx)
            hand_bytes = hand_eve.read_bytes()

            gen = auto_refit_missing_bodies(
                raw_dir, 'skirt', ['wb', 'angel', 'eve'], found, source_body='wb'
            )
            self.assertEqual([p.name for p in gen], ['skirt_angel.glb'])
            self.assertEqual(hand_eve.read_bytes(), hand_bytes)


if __name__ == '__main__':
    unittest.main()
