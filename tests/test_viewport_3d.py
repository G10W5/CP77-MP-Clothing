#!/usr/bin/env python3
"""Tests for viewport_3d.py (_PreviewAssetServer & resolve_item_preview_spec)."""

import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from viewport_3d import _PreviewAssetServer, resolve_item_preview_spec


class Viewport3DTests(unittest.TestCase):
    def test_asset_server_allowlist_and_mime_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            glb = root / 'skirt_angel.glb'
            glb.write_bytes(b'glTFtest')
            png = root / 'skirt_color_crimson.png'
            png.write_bytes(b'\x89PNG\r\n\x1a\nfake')

            srv = _PreviewAssetServer('<html><body>ok</body></html>')
            try:
                with urllib.request.urlopen(srv.base_url) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn('text/html', resp.headers.get('Content-Type', ''))
                    self.assertIn(b'ok', resp.read())

                glb_url = srv.register_file(glb)
                with urllib.request.urlopen(glb_url) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get('Content-Type'), 'model/gltf-binary')
                    self.assertEqual(resp.read(), b'glTFtest')

                png_url = srv.register_file(png)
                with urllib.request.urlopen(png_url) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get('Content-Type'), 'image/png')

                bad_url = f"http://127.0.0.1:{srv.port}/file/not-a-valid-token/secret.txt"
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_url)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                srv.stop()

    def test_resolve_item_preview_spec_body_foot_and_multimat_textures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item_dir = root / 'bottom'
            item_dir.mkdir()

            glb_base = item_dir / 'bottom_base.glb'
            glb_flat_angel = item_dir / 'bottom_flat_angel.glb'
            glb_lifted_eve = item_dir / 'bottom_lifted_eve.glb'
            for g in (glb_base, glb_flat_angel, glb_lifted_eve):
                g.write_bytes(b'glTF')

            for fname in (
                'corset_color_crimson.png',
                'corset_color_royal.png',
                'corset_n.png',
                'corset_r.png',
                'corset_m.png',
                'corset_opacity.png',
                'ruffle_color_crimson.png',
                'ruffle_n.png',
                'bottom_icon_crimson.png',
            ):
                (item_dir / fname).write_bytes(b'img')

            item = {
                'name': 'bottom',
                'path': str(item_dir),
                'glbs': [glb_base, glb_flat_angel, glb_lifted_eve],
                'has_foot_variants': True,
                'foot_states': ['flat', 'lifted'],
                'material_settings': {'corset': {'transparent': True, 'two_sided': True}},
            }

            spec_flat = resolve_item_preview_spec(item, color='crimson', body_token='angel', foot_state='flat')
            self.assertEqual(Path(spec_flat['glb_path']), glb_flat_angel)
            self.assertTrue(spec_flat['exact_body_match'])
            self.assertEqual(spec_flat['matched_body'], 'angel')

            # Missing body 'ebb' should fall back cleanly with exact_body_match=False
            spec_missing = resolve_item_preview_spec(item, color='crimson', body_token='ebb', foot_state='lifted')
            self.assertFalse(spec_missing['exact_body_match'])
            self.assertEqual(Path(spec_missing['glb_path']), glb_lifted_eve)

            # Multi-material texture mapping
            self.assertIn('corset', spec_flat['textures'])
            self.assertIn('ruffle', spec_flat['textures'])
            self.assertTrue(spec_flat['textures']['corset']['color'].endswith('corset_color_crimson.png'))
            self.assertTrue(spec_flat['textures']['corset']['normal'].endswith('corset_n.png'))
            self.assertTrue(spec_flat['textures']['corset']['opacity'].endswith('corset_opacity.png'))
            self.assertTrue(spec_flat['textures']['ruffle']['color'].endswith('ruffle_color_crimson.png'))

            # Base alias matches wb
            non_foot_item = {
                'name': 'bottom',
                'path': str(item_dir),
                'glbs': [glb_base],
                'has_foot_variants': False,
                'foot_states': [],
            }
            spec_wb = resolve_item_preview_spec(non_foot_item, color='royal', body_token='wb')
            self.assertTrue(spec_wb['exact_body_match'])
            self.assertEqual(spec_wb['matched_body'], 'wb')
            self.assertEqual(Path(spec_wb['glb_path']), glb_base)

    def test_cached_refit_glb_takes_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item_dir = root / 'dress'
            cache_dir = root / 'cache'
            item_dir.mkdir()
            cache_dir.mkdir()

            wb_glb = item_dir / 'dress_wb.glb'
            wb_glb.write_bytes(b'orig')
            cached_angel = cache_dir / 'dress_angel.glb'
            cached_angel.write_bytes(b'refit')

            item = {'name': 'dress', 'path': str(item_dir), 'glbs': [wb_glb]}
            spec = resolve_item_preview_spec(item, color='black', body_token='angel', extra_glb_dir=cache_dir)
            self.assertTrue(spec['exact_body_match'])
            self.assertTrue(spec['is_refit_cached'])
            self.assertEqual(Path(spec['glb_path']), cached_angel)


if __name__ == '__main__':
    unittest.main()
