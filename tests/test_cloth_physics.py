#!/usr/bin/env python3
"""Tests for cloth_physics.py (dangle-bone physics injection & tuning)."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pygltflib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cloth_physics import (
    CLOTH_PHYSICS_PRESETS,
    detect_glb_dangle_bones,
    inject_dangle_physics_into_entity,
    stage_cloth_physics_assets,
    tune_animgraph_json,
)


def _write_skinned_glb_with_joints(path: Path, joint_names: list[str]) -> None:
    nodes = [pygltflib.Node(name=n) for n in joint_names]
    skin = pygltflib.Skin(joints=list(range(len(joint_names))))
    pos = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]], dtype=np.float32)
    blob = pos.tobytes()
    bv = pygltflib.BufferView(buffer=0, byteOffset=0, byteLength=len(blob), target=pygltflib.ARRAY_BUFFER)
    acc = pygltflib.Accessor(
        bufferView=0, componentType=pygltflib.FLOAT, count=3, type='VEC3',
        min=[0.0, 0.0, 0.0], max=[1.0, 1.0, 0.0],
    )
    prim = pygltflib.Primitive(attributes=pygltflib.Attributes(POSITION=0))
    mesh = pygltflib.Mesh(primitives=[prim])
    nodes.append(pygltflib.Node(mesh=0, skin=0, name='skirt'))
    gltf = pygltflib.GLTF2(
        scene=0,
        scenes=[pygltflib.Scene(nodes=list(range(len(nodes))))],
        nodes=nodes,
        skins=[skin],
        meshes=[mesh],
        buffers=[pygltflib.Buffer(byteLength=len(blob))],
        bufferViews=[bv],
        accessors=[acc],
    )
    gltf.set_binary_blob(blob)
    gltf.save_binary(str(path))


class ClothPhysicsTests(unittest.TestCase):
    def setUp(self):
        tpl_path = Path(__file__).resolve().parent.parent / 'template_mesh.ent.json'
        with open(tpl_path, 'r', encoding='utf-8') as f:
            self.tpl_ent = json.load(f)

    def test_inject_dangle_physics_lockstep_and_idempotent(self):
        ent = copy.deepcopy(self.tpl_ent)
        # Rename template mesh component to match CPMP's patched component
        for arr in (ent['Data']['RootChunk']['components'], ent['Data']['RootChunk']['compiledData']['Data']['Chunks']):
            for c in arr:
                if c.get('$type') in ('entGarmentSkinnedMeshComponent', 'entSkinnedMeshComponent'):
                    c['$type'] = 'entGarmentSkinnedMeshComponent'
                    c['name']['$value'] = 'l1_skirt_mesh'

        ok1 = inject_dangle_physics_into_entity(
            ent, 'couture_doll', 'skirt',
            'couture_doll\\skirt\\physics\\skirt.rig',
            'couture_doll\\skirt\\physics\\skirt.animgraph',
            'l1_skirt_mesh',
            anim_comp_name='skirt_physics',
        )
        self.assertTrue(ok1)

        rc = ent['Data']['RootChunk']
        comps = rc['components']
        chunks = rc['compiledData']['Data']['Chunks']
        cruids = rc['compiledData']['Data']['CruidDict']

        comp_sig = [(c.get('$type'), c.get('name', {}).get('$value')) for c in comps]
        chunk_sig = [(c.get('$type'), c.get('name', {}).get('$value')) for c in chunks if c.get('$type') != 'entEntity']
        self.assertEqual(comp_sig, chunk_sig)
        self.assertIn(('entAnimatedComponent', 'skirt_physics'), comp_sig)

        # Verify CruidDict contains the new entAnimatedComponent CRUID without duplicates
        anim_comp = [c for c in comps if c.get('$type') == 'entAnimatedComponent'][0]
        self.assertIn(anim_comp['id'], cruids.values())
        self.assertEqual(len(cruids.values()), len(set(cruids.values())))

        # Verify mesh skinning binds to the injected component
        mesh_chunk = [c for c in chunks if c.get('$type') == 'entGarmentSkinnedMeshComponent'][0]
        self.assertEqual(mesh_chunk['skinning']['Data']['bindName']['$value'], 'skirt_physics')

        # Idempotent second call should not duplicate
        ok2 = inject_dangle_physics_into_entity(
            ent, 'couture_doll', 'skirt',
            'couture_doll\\skirt\\physics\\skirt.rig',
            'couture_doll\\skirt\\physics\\skirt.animgraph',
            'l1_skirt_mesh',
            anim_comp_name='skirt_physics',
        )
        self.assertFalse(ok2)
        self.assertEqual(sum(1 for c in comps if c.get('$type') == 'entAnimatedComponent'), 1)

    def test_tune_animgraph_json_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            ag_path = Path(tmp) / 'test.animgraph.json'
            sample = {
                'Data': {
                    'RootChunk': {
                        'nodes': [
                            {
                                '$type': 'animDangleConstraint_Simulation',
                                'damping': 0.99,
                                'stiffness': 0.99,
                                'drag': 0.99,
                                'alpha': 0.5,
                            }
                        ]
                    }
                }
            }
            for preset in ('skirt_flow', 'coat_tail', 'straps_ribbons'):
                ag_path.write_text(json.dumps(sample), encoding='utf-8')
                count = tune_animgraph_json(ag_path, preset)
                self.assertEqual(count, 1)
                updated = json.loads(ag_path.read_text(encoding='utf-8'))
                node = updated['Data']['RootChunk']['nodes'][0]
                self.assertAlmostEqual(node['damping'], CLOTH_PHYSICS_PRESETS[preset]['damping'])
                self.assertAlmostEqual(node['stiffness'], CLOTH_PHYSICS_PRESETS[preset]['stiffness'])
                self.assertAlmostEqual(node['drag'], CLOTH_PHYSICS_PRESETS[preset]['drag'])

            # 'custom' preset leaves parameters untouched
            ag_path.write_text(json.dumps(sample), encoding='utf-8')
            self.assertEqual(tune_animgraph_json(ag_path, 'custom'), 0)
            untouched = json.loads(ag_path.read_text(encoding='utf-8'))
            self.assertAlmostEqual(untouched['Data']['RootChunk']['nodes'][0]['damping'], 0.99)

    def test_stage_cloth_physics_assets_local_and_depot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / 'src'
            out_dir = root / 'out'
            src_dir.mkdir()
            out_dir.mkdir()

            rig_file = src_dir / 'skirt.rig'
            rig_file.write_bytes(b'CR2W')
            ag_json = src_dir / 'skirt.animgraph.json'
            ag_json.write_text(json.dumps({
                'Data': {'RootChunk': {'nodes': [{'$type': 'animDangleConstraint_Simulation', 'damping': 0.5}]}}
            }), encoding='utf-8')

            rig_dep, ag_dep = stage_cloth_physics_assets({
                'name': 'skirt',
                'path': str(src_dir),
                'cloth_physics_preset': 'coat_tail',
                'cloth_physics_rig': str(rig_file),
                'cloth_physics_animgraph': str(ag_json),
            }, out_dir, 'mymod')

            self.assertEqual(rig_dep, r'mymod\skirt\physics\skirt.rig')
            self.assertEqual(ag_dep, r'mymod\skirt\physics\skirt.animgraph')
            self.assertTrue((out_dir / 'physics' / 'skirt.rig').is_file())
            self.assertTrue((out_dir / 'physics' / 'skirt.animgraph.json').is_file())

            # Depot-path pass-through
            rig_dep2, ag_dep2 = stage_cloth_physics_assets({
                'name': 'skirt',
                'path': str(src_dir),
                'cloth_physics_rig': 'base/characters/common/hair/skirt.rig',
                'cloth_physics_animgraph': 'base\\characters\\common\\hair\\skirt.animgraph',
            }, out_dir, 'mymod')
            self.assertEqual(rig_dep2, r'base\characters\common\hair\skirt.rig')
            self.assertEqual(ag_dep2, r'base\characters\common\hair\skirt.animgraph')

    def test_detect_glb_dangle_bones(self):
        with tempfile.TemporaryDirectory() as tmp:
            glb = Path(tmp) / 'skirt.glb'
            _write_skinned_glb_with_joints(
                glb,
                ['Hips', 'Spine', 'LeftUpLeg', 'skirt_front_dangle_01', 'dyn_hem_left', 'cloth_ribbon_02'],
            )
            found = detect_glb_dangle_bones(glb)
            self.assertEqual(found, ['skirt_front_dangle_01', 'dyn_hem_left', 'cloth_ribbon_02'])


if __name__ == '__main__':
    unittest.main()
