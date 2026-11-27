#!/usr/bin/env python3
"""
3D Outfit Studio Preview Viewport (Three.js + QtWebEngine)
===========================================================
Provides an embedded interactive 3D studio viewport for CPMP:
- Local allowlisted HTTP asset server serving local .glb meshes & PBR textures
- Pure-Python GLB/texture resolver matching CPMP's body/foot-state/material rules
- Three.js PBR viewer with color swatches, body/foot switching, RBF refit preview,
  camera presets, wireframe, neon lighting, and dangle-bone skeleton overlay
"""

from __future__ import annotations

import hashlib
import http.server
import json
import shutil
import socketserver
import tempfile
import threading
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote

from PySide6.QtCore import QObject, Qt, QThread, QUrl, Signal
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from body_refit import compute_body_rbf, discover_body_references, refit_glb
from cloth_physics import detect_glb_dangle_bones
from cpmp import (
    BODY_SUFFIX_CATALOG,
    _COLOR_TEX_RE,
    _ICON_TEX_RE,
    _METAL_TEX_RE,
    _NORMAL_TEX_RE,
    _OPACITY_TEX_RE,
    _ROUGH_TEX_RE,
    _find_images,
)


_MIME_TYPES = {
    '.glb': 'model/gltf-binary',
    '.gltf': 'model/gltf+json',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
}

_COLOR_SWATCH_HEX = {
    'black': '#1b1b22',
    'white': '#f2f2f5',
    'red': '#c82333',
    'crimson': '#9b111e',
    'burgundy': '#6b0f24',
    'wine': '#5e1224',
    'pink': '#e85d9e',
    'rose': '#d86c8a',
    'purple': '#7d3cff',
    'violet': '#6f42c1',
    'lavender': '#b28dff',
    'blue': '#2b6cb0',
    'navy': '#1a2a4a',
    'royal': '#2346c7',
    'cobalt': '#1c52d1',
    'cyan': '#00c4e6',
    'teal': '#178582',
    'emerald': '#107c41',
    'green': '#2f855a',
    'olive': '#6b7d3b',
    'yellow': '#e6c229',
    'gold': '#d4af37',
    'orange': '#dd6b20',
    'brown': '#6b4423',
    'espresso': '#3d251e',
    'tan': '#c29b6c',
    'beige': '#d8c7a8',
    'cream': '#ece2cc',
    'grey': '#70757e',
    'gray': '#70757e',
    'silver': '#b8bcc4',
    'midnight': '#181c36',
    'charcoal': '#2d3138',
}


def _color_hex(color_name: str) -> str:
    low = (color_name or '').strip().lower()
    if low in _COLOR_SWATCH_HEX:
        return _COLOR_SWATCH_HEX[low]
    for key, val in _COLOR_SWATCH_HEX.items():
        if key in low:
            return val
    digest = hashlib.md5(low.encode('utf-8')).hexdigest()
    r = 70 + int(digest[0:2], 16) % 140
    g = 70 + int(digest[2:4], 16) % 140
    b = 70 + int(digest[4:6], 16) % 140
    return f"#{r:02x}{g:02x}{b:02x}"


# ---------------------------------------------------------------------------
# Pure-Python GLB & Texture Resolver
# ---------------------------------------------------------------------------

def _extract_glb_body_and_foot(stem: str, item_name: str) -> tuple[str, str, bool]:
    """Return (body_token, foot_state, exact_body_matched) for a GLB stem."""
    low = stem.lower()
    item_low = (item_name or '').lower()

    matched_body = ''
    rest = low
    for old_suf, tok in BODY_SUFFIX_CATALOG:
        if low.endswith(old_suf):
            matched_body = tok
            rest = low[:-len(old_suf)]
            break

    foot_state = ''
    for fs in ('flat', 'lifted', 'heel'):
        if rest.rstrip('_').endswith(f"_{fs}") or rest == fs:
            foot_state = fs
            break

    # Handle exact match without item prefix (e.g. 'flat_angel')
    if not matched_body and item_low and low.startswith(item_low + '_'):
        tail = low[len(item_low) + 1:]
        if tail in ('flat', 'lifted', 'heel'):
            foot_state = tail

    return matched_body, foot_state, bool(matched_body)


def _scan_item_textures_for_color(item_dir: Optional[Path], item_name: str, color: str) -> Dict[str, Dict[str, str]]:
    """Map material prefix -> {color, normal, roughness, metalness, opacity} file paths."""
    if not item_dir or not item_dir.is_dir():
        return {}

    color_l = (color or '').strip().lower()
    grouped: Dict[str, Dict[str, object]] = {}
    material_prefixes = set()
    color_imgs = []
    other_imgs = []

    for img in _find_images(item_dir):
        stem = img.stem
        if _ICON_TEX_RE.search(stem):
            continue
        m = _COLOR_TEX_RE.search(stem)
        if m:
            variant = m.group(1).lower()
            mat_prefix = stem[:m.start()] or item_name
            material_prefixes.add(mat_prefix)
            color_imgs.append((img, variant, mat_prefix))
            continue

        mat_prefix = item_name
        for mp in sorted(material_prefixes, key=len, reverse=True):
            if stem.startswith(mp):
                mat_prefix = mp
                break

        for pattern, key in (
            (_NORMAL_TEX_RE, 'normal'),
            (_ROUGH_TEX_RE, 'roughness'),
            (_METAL_TEX_RE, 'metalness'),
            (_OPACITY_TEX_RE, 'opacity'),
        ):
            if pattern.search(stem):
                other_imgs.append((img, key, mat_prefix))
                break

    # Second pass in case non-color maps appeared alphabetically before color maps
    fixed_other = []
    for img, key, mat_prefix in other_imgs:
        stem = img.stem
        for mp in sorted(material_prefixes, key=len, reverse=True):
            if stem.startswith(mp):
                mat_prefix = mp
                break
        fixed_other.append((img, key, mat_prefix))

    def _entry(mp: str) -> Dict[str, str]:
        return grouped.setdefault(mp, {
            'color': '',
            'normal': '',
            'roughness': '',
            'metalness': '',
            'opacity': '',
            '_fallback_color': '',
        })

    for img, variant, mp in color_imgs:
        ent = _entry(mp)
        if not ent['_fallback_color']:
            ent['_fallback_color'] = str(img)
        if variant == color_l:
            ent['color'] = str(img)

    for img, key, mp in fixed_other:
        ent = _entry(mp)
        if not ent[key]:
            ent[key] = str(img)

    # Fallback if exact color variant missing
    result: Dict[str, Dict[str, str]] = {}
    for mp, ent in grouped.items():
        result[mp] = {
            'color': str(ent['color'] or ent['_fallback_color'] or ''),
            'normal': str(ent['normal'] or ''),
            'roughness': str(ent['roughness'] or ''),
            'metalness': str(ent['metalness'] or ''),
            'opacity': str(ent['opacity'] or ''),
        }
    return result


def resolve_item_preview_spec(
    item: dict,
    color: str,
    body_token: str,
    foot_state: str = 'lifted',
    extra_glb_dir: Optional[Path] = None,
) -> dict:
    """Resolve the best GLB mesh, PBR textures, material flags, and dangle bones for previewing."""
    item_name = item.get('name', 'item')
    body_l = (body_token or 'wb').strip().lower()
    foot_l = (foot_state or 'lifted').strip().lower()
    has_foot = bool(item.get('has_foot_variants') or item.get('foot_states'))

    candidates: List[tuple[Path, bool]] = []
    if extra_glb_dir and Path(extra_glb_dir).is_dir():
        for p in sorted(Path(extra_glb_dir).glob(f"{item_name}*.glb")):
            candidates.append((p, True))
    for g in item.get('glbs', []) or []:
        gp = Path(g)
        if gp.is_file():
            candidates.append((gp, False))

    chosen_glb: Optional[Path] = None
    chosen_matched_body = ''
    exact_body_match = False
    is_refit_cached = False

    if candidates:
        scored = []
        for idx, (path, is_cached) in enumerate(candidates):
            b_tok, f_tok, has_b = _extract_glb_body_and_foot(path.stem, item_name)
            body_hit = (b_tok == body_l)
            foot_hit = (f_tok == foot_l) if has_foot else (f_tok == '')
            if has_foot:
                if foot_hit and body_hit:
                    tier = 4
                elif foot_hit:
                    tier = 3
                elif body_hit:
                    tier = 2
                else:
                    tier = 1
            else:
                if body_hit and not f_tok:
                    tier = 4
                elif body_hit:
                    tier = 3
                elif not has_b:
                    tier = 2
                else:
                    tier = 1
            # Prefer cached RBF preview on ties when exact body matches
            scored.append((tier, 1 if is_cached else 0, -idx, path, b_tok, body_hit, is_cached))

        scored.sort(reverse=True)
        _, _, _, chosen_glb, chosen_matched_body, exact_body_match, is_refit_cached = scored[0]

    item_dir = Path(item['path']) if item.get('path') else None
    textures = _scan_item_textures_for_color(item_dir, item_name, color)
    dangle_bones = detect_glb_dangle_bones(chosen_glb) if chosen_glb else []

    return {
        'name': item_name,
        'glb_path': str(chosen_glb) if chosen_glb else '',
        'matched_body': chosen_matched_body,
        'exact_body_match': exact_body_match,
        'is_refit_cached': is_refit_cached,
        'textures': textures,
        'material_settings': dict(item.get('material_settings', {})),
        'dangle_bones': dangle_bones,
    }


# ---------------------------------------------------------------------------
# Local Allowlisted Asset HTTP Server
# ---------------------------------------------------------------------------

class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _PreviewAssetServer:
    """Serves the viewer HTML at / and allowlisted files at /file/<token>/<filename>."""

    def __init__(self, viewer_html: str):
        self._html_bytes = viewer_html.encode('utf-8')
        self._lock = threading.Lock()
        self._token_to_path: Dict[str, Path] = {}
        self._path_to_token: Dict[Path, str] = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                req_path = self.path.split('?', 1)[0]
                if req_path in ('/', '/index.html'):
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Content-Length', str(len(outer._html_bytes)))
                    self.end_headers()
                    self.wfile.write(outer._html_bytes)
                    return

                if req_path.startswith('/file/'):
                    parts = req_path[len('/file/'):].split('/', 1)
                    token = parts[0] if parts else ''
                    target = outer._lookup_token(token)
                    if target is None:
                        self.send_error(403, 'Forbidden')
                        return
                    if not target.is_file():
                        self.send_error(404, 'Not Found')
                        return
                    data = target.read_bytes()
                    mime = _MIME_TYPES.get(target.suffix.lower(), 'application/octet-stream')
                    self.send_response(200)
                    self.send_header('Content-Type', mime)
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self.send_error(404, 'Not Found')

        self._server = _ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def register_file(self, path: Path) -> str:
        resolved = Path(path).resolve()
        with self._lock:
            token = self._path_to_token.get(resolved)
            if token is None:
                token = hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:20]
                self._path_to_token[resolved] = token
                self._token_to_path[token] = resolved
        return f"http://127.0.0.1:{self.port}/file/{token}/{quote(resolved.name)}"

    def _lookup_token(self, token: str) -> Optional[Path]:
        with self._lock:
            return self._token_to_path.get(token)

    def stop(self) -> None:
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Self-Contained Three.js Studio Viewer HTML
# ---------------------------------------------------------------------------

_VIEWER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>CPMP 3D Studio Viewport</title>
<style>
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    overflow: hidden; background: #0a0a14; color: #e2e2f0;
    font-family: 'Segoe UI', system-ui, sans-serif;
  }
  #canvas-host { width: 100%; height: 100%; position: relative; }
  #hud {
    position: absolute; left: 10px; top: 10px; pointer-events: none;
    background: rgba(12, 12, 22, 0.78); border: 1px solid #28284a;
    border-radius: 6px; padding: 6px 10px; font-size: 12px; line-height: 1.45;
  }
  #hud .title { color: #00d4ff; font-weight: 700; letter-spacing: 0.4px; }
  #hud .meta { color: #b0b0d0; }
  #empty-msg {
    position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    pointer-events: none; color: #7a7a9e; font-size: 13px; text-align: center; padding: 20px;
  }
</style>
<script type="importmap">
{
  "imports": {
    "three": "https://cdn.jsdelivr.net/npm/three@0.170.0/build/three.module.js",
    "three/addons/": "https://cdn.jsdelivr.net/npm/three@0.170.0/examples/jsm/"
  }
}
</script>
</head>
<body>
<div id="canvas-host">
  <div id="hud">
    <div class="title">CPMP 3D OUTFIT STUDIO</div>
    <div class="meta" id="hud-meta">Waiting for items...</div>
  </div>
  <div id="empty-msg">Scan Blender Export Folders to preview meshes and textures.</div>
</div>
<script type="module">
const hudMeta = document.getElementById('hud-meta');
const emptyMsg = document.getElementById('empty-msg');

let THREE, OrbitControls, GLTFLoader, RoomEnvironment;
try {
  THREE = await import('three');
  ({ OrbitControls } = await import('three/addons/controls/OrbitControls.js'));
  ({ GLTFLoader } = await import('three/addons/loaders/GLTFLoader.js'));
  ({ RoomEnvironment } = await import('three/addons/environments/RoomEnvironment.js'));
} catch (err) {
  emptyMsg.textContent = '3D engine failed to load (check network access for Three.js CDN or WebGL support): ' + err;
  throw err;
}

const host = document.getElementById('canvas-host');
let renderer;
try {
  renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
} catch (err) {
  emptyMsg.textContent = 'WebGL is unavailable in this environment: ' + err;
  throw err;
}
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
renderer.setSize(host.clientWidth, host.clientHeight);
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.toneMappingExposure = 1.1;
host.appendChild(renderer.domElement);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x0a0a14);

const pmrem = new THREE.PMREMGenerator(renderer);
scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;

const camera = new THREE.PerspectiveCamera(40, host.clientWidth / Math.max(1, host.clientHeight), 0.02, 100);
camera.position.set(0.0, 1.0, 2.2);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;
controls.dampingFactor = 0.08;
controls.target.set(0.0, 0.9, 0.0);
controls.update();

const grid = new THREE.GridHelper(4, 24, 0x2a2a55, 0x16162e);
scene.add(grid);

const hemiLight = new THREE.HemisphereLight(0xdbe8ff, 0x1b1b2d, 0.85);
const keyLight = new THREE.DirectionalLight(0xffffff, 1.5);
keyLight.position.set(2.0, 3.0, 2.5);
const rimCyan = new THREE.DirectionalLight(0x00d4ff, 0.0);
rimCyan.position.set(-2.2, 1.6, -1.8);
const rimMag = new THREE.DirectionalLight(0xff3888, 0.0);
rimMag.position.set(2.2, 1.4, -2.0);
scene.add(hemiLight, keyLight, rimCyan, rimMag);

const outfitGroup = new THREE.Group();
const bodyGroup = new THREE.Group();
const boneGroup = new THREE.Group();
scene.add(bodyGroup, outfitGroup, boneGroup);

const gltfLoader = new GLTFLoader();
const texLoader = new THREE.TextureLoader();
texLoader.setCrossOrigin('anonymous');

let hasFramedOnce = false;
let stateWireframe = false;
let stateShowBones = false;
let stateAutoSpin = false;
let lastCenter = new THREE.Vector3(0, 0.9, 0);
let lastRadius = 1.0;
let loadSeq = 0;

function disposeGroup(grp) {
  while (grp.children.length) {
    const ch = grp.children[0];
    grp.remove(ch);
    ch.traverse((obj) => {
      if (obj.geometry) obj.geometry.dispose();
      if (obj.material) {
        const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
        mats.forEach((m) => m && m.dispose && m.dispose());
      }
    });
  }
}

function loadTexture(url, isColor) {
  return new Promise((resolve) => {
    if (!url) { resolve(null); return; }
    texLoader.load(
      url,
      (tex) => {
        tex.flipY = false;
        tex.wrapS = THREE.RepeatWrapping;
        tex.wrapT = THREE.RepeatWrapping;
        if (isColor) tex.colorSpace = THREE.SRGBColorSpace;
        resolve(tex);
      },
      undefined,
      () => resolve(null)
    );
  });
}

function pickTexturesForMesh(meshObj, texturesMap) {
  const keys = Object.keys(texturesMap || {});
  if (!keys.length) return null;
  const candidates = [meshObj.name, meshObj.parent && meshObj.parent.name, meshObj.material && meshObj.material.name]
    .filter(Boolean).map((s) => s.toLowerCase());
  for (const cand of candidates) {
    for (const k of keys) {
      if (cand === k.toLowerCase() || cand.includes(k.toLowerCase())) return texturesMap[k];
    }
  }
  const sorted = [...keys].sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  return texturesMap[sorted[0]];
}

function pickMatSettings(meshObj, matSettings) {
  if (!matSettings) return {};
  const names = [meshObj.name, meshObj.parent && meshObj.parent.name, meshObj.material && meshObj.material.name].filter(Boolean);
  for (const n of names) {
    if (matSettings[n]) return matSettings[n];
    const nl = n.toLowerCase();
    for (const [k, v] of Object.entries(matSettings)) {
      if (nl === k.toLowerCase() || nl.includes(k.toLowerCase())) return v;
    }
  }
  return {};
}

function frameTarget() {
  const box = new THREE.Box3();
  if (outfitGroup.children.length) box.expandByObject(outfitGroup);
  if (bodyGroup.children.length) box.expandByObject(bodyGroup);
  if (box.isEmpty()) return;
  const center = box.getCenter(new THREE.Vector3());
  const size = box.getSize(new THREE.Vector3());
  const radius = Math.max(0.25, size.length() * 0.5);
  lastCenter.copy(center);
  lastRadius = radius;
  controls.target.copy(center);
  camera.position.set(center.x, center.y + radius * 0.12, center.z + radius * 2.15);
  controls.update();
}

function setCameraPreset(preset) {
  const c = lastCenter;
  const r = lastRadius;
  if (preset === 'reset') {
    frameTarget();
    return;
  }
  if (preset === 'front') {
    controls.target.copy(c);
    camera.position.set(c.x, c.y + r * 0.1, c.z + r * 2.1);
  } else if (preset === 'back') {
    controls.target.copy(c);
    camera.position.set(c.x, c.y + r * 0.1, c.z - r * 2.1);
  } else if (preset === 'side') {
    controls.target.copy(c);
    camera.position.set(c.x + r * 2.1, c.y + r * 0.1, c.z);
  }
  controls.update();
}

function buildDangleOverlay(rootObj, dangleSet) {
  if (!dangleSet || !dangleSet.size) return;
  const sphereGeo = new THREE.SphereGeometry(0.012, 10, 10);
  const sphereMat = new THREE.MeshBasicMaterial({ color: 0x00ffaa, depthTest: false });
  rootObj.traverse((node) => {
    if (node.isBone && dangleSet.has(node.name)) {
      const worldPos = new THREE.Vector3();
      node.getWorldPosition(worldPos);
      const dot = new THREE.Mesh(sphereGeo, sphereMat);
      dot.position.copy(worldPos);
      dot.renderOrder = 999;
      boneGroup.add(dot);
    }
  });
}

async function loadOutfit(payload) {
  const seq = ++loadSeq;
  disposeGroup(outfitGroup);
  disposeGroup(bodyGroup);
  disposeGroup(boneGroup);

  const items = payload.items || [];
  if (!items.length && !payload.bodyGlbUrl) {
    emptyMsg.style.display = 'flex';
    emptyMsg.textContent = 'No enabled items or meshes to preview.';
    hudMeta.textContent = 'Empty scene';
    return;
  }
  emptyMsg.style.display = 'none';

  let totalVerts = 0;
  let loadedItems = 0;

  if (payload.bodyGlbUrl) {
    try {
      const gltf = await gltfLoader.loadAsync(payload.bodyGlbUrl);
      if (seq !== loadSeq) return;
      const bodyMat = new THREE.MeshStandardMaterial({
        color: 0x3b3d52, roughness: 0.72, metalness: 0.05,
        wireframe: stateWireframe,
      });
      gltf.scene.traverse((obj) => {
        if (obj.isMesh) obj.material = bodyMat;
      });
      bodyGroup.add(gltf.scene);
    } catch (_) {}
  }

  for (const item of items) {
    if (!item.glbUrl) continue;
    try {
      const gltf = await gltfLoader.loadAsync(item.glbUrl);
      if (seq !== loadSeq) return;
      loadedItems += 1;

      const meshes = [];
      gltf.scene.traverse((obj) => { if (obj.isMesh) meshes.push(obj); });

      for (const meshObj of meshes) {
        if (meshObj.geometry && meshObj.geometry.attributes.position) {
          totalVerts += meshObj.geometry.attributes.position.count;
        }
        const texUrls = pickTexturesForMesh(meshObj, item.textures);
        const ms = pickMatSettings(meshObj, item.materialSettings);
        const [cTex, nTex, rTex, mTex, aTex] = await Promise.all([
          loadTexture(texUrls && texUrls.color, true),
          loadTexture(texUrls && texUrls.normal, false),
          loadTexture(texUrls && texUrls.roughness, false),
          loadTexture(texUrls && texUrls.metalness, false),
          loadTexture(texUrls && texUrls.opacity, false),
        ]);
        if (seq !== loadSeq) return;

        const isTransparent = !!ms.transparent || !!aTex;
        const mat = new THREE.MeshStandardMaterial({
          color: cTex ? 0xffffff : 0xb8bed8,
          map: cTex || null,
          normalMap: nTex || null,
          roughnessMap: rTex || null,
          metalnessMap: mTex || null,
          alphaMap: aTex || null,
          roughness: rTex ? 1.0 : 0.65,
          metalness: mTex ? 1.0 : 0.08,
          transparent: isTransparent,
          alphaTest: isTransparent ? 0.35 : 0.0,
          side: ms.two_sided ? THREE.DoubleSide : THREE.FrontSide,
          wireframe: stateWireframe,
        });
        meshObj.material = mat;
      }

      outfitGroup.add(gltf.scene);
      if (item.dangleBones && item.dangleBones.length) {
        buildDangleOverlay(gltf.scene, new Set(item.dangleBones));
      }
    } catch (err) {
      console.warn('Failed to load GLB:', item.glbUrl, err);
    }
  }

  boneGroup.visible = stateShowBones;
  if (!hasFramedOnce) {
    frameTarget();
    hasFramedOnce = true;
  }
  const tag = payload.color ? `${payload.body || ''} | ${payload.color} | ${payload.footState || ''}` : (payload.body || '');
  hudMeta.textContent = `${loadedItems} item(s) | ${totalVerts.toLocaleString()} verts | ${tag}`;
}

function setWireframe(enabled) {
  stateWireframe = !!enabled;
  [outfitGroup, bodyGroup].forEach((grp) => {
    grp.traverse((obj) => {
      if (obj.isMesh && obj.material) obj.material.wireframe = stateWireframe;
    });
  });
}

function setShowBones(enabled) {
  stateShowBones = !!enabled;
  boneGroup.visible = stateShowBones;
}

function setAutoSpin(enabled) {
  stateAutoSpin = !!enabled;
}

function setLighting(mode) {
  if (mode === 'neon') {
    rimCyan.intensity = 2.0;
    rimMag.intensity = 1.8;
    keyLight.intensity = 1.0;
  } else {
    rimCyan.intensity = 0.0;
    rimMag.intensity = 0.0;
    keyLight.intensity = 1.5;
  }
}

window.CPMPViewer = {
  loadOutfit,
  setWireframe,
  setShowBones,
  setAutoSpin,
  setLighting,
  setCameraPreset,
};

window.addEventListener('resize', () => {
  const w = Math.max(1, host.clientWidth);
  const h = Math.max(1, host.clientHeight);
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
  renderer.setSize(w, h);
});

function animate() {
  requestAnimationFrame(animate);
  if (stateAutoSpin) {
    outfitGroup.rotation.y += 0.008;
    bodyGroup.rotation.y += 0.008;
    boneGroup.rotation.y += 0.008;
  }
  controls.update();
  renderer.render(scene, camera);
}
animate();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Background RBF Preview Worker
# ---------------------------------------------------------------------------

class _RefitPreviewWorker(QObject):
    finished = Signal(bool, str)

    def __init__(self, tasks: List[tuple[Path, Path, Path, Path]]):
        super().__init__()
        self._tasks = tasks

    def run(self):
        try:
            cache = {}
            for src_glb, src_body, dst_body, out_glb in self._tasks:
                key = (src_body, dst_body)
                if key not in cache:
                    cache[key] = compute_body_rbf(src_body, dst_body)
                refit_glb(src_glb, src_body, dst_body, out_glb, rbf=cache[key])
            self.finished.emit(True, f"Refit preview ready ({len(self._tasks)} mesh)")
        except Exception as exc:
            self.finished.emit(False, f"RBF preview failed: {exc}")


# ---------------------------------------------------------------------------
# PySide6 Studio Viewport Widget
# ---------------------------------------------------------------------------

class OutfitViewportWidget(QWidget):
    """Interactive Three.js 3D Outfit Studio widget backed by QtWebEngineView."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items: List[dict] = []
        self._colors: List[str] = []
        self._body_tokens: List[str] = []
        self._body_ref_dir: str = ''
        self._solo_item: Optional[str] = None
        self._active_color: str = ''
        self._page_ready: bool = False
        self._pending_payload: Optional[dict] = None

        self._refit_cache_dir = Path(tempfile.mkdtemp(prefix='cpmp_preview_refit_'))
        self._refit_thread: Optional[QThread] = None
        self._refit_worker: Optional[_RefitPreviewWorker] = None

        self._server = _PreviewAssetServer(_VIEWER_HTML)
        self._swatch_buttons: Dict[str, QPushButton] = {}
        self._build_ui()

        self.web.loadFinished.connect(self._on_page_loaded)
        self.web.setUrl(QUrl(self._server.base_url))

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(4)

        # Row 1: Color swatches + Solo pill
        row1 = QHBoxLayout()
        row1.setSpacing(4)
        row1.addWidget(QLabel("Color:"))
        self._swatch_host = QHBoxLayout()
        self._swatch_host.setSpacing(4)
        row1.addLayout(self._swatch_host)
        row1.addStretch(1)
        self.btn_show_all = QPushButton("Show All Items")
        self.btn_show_all.setVisible(False)
        self.btn_show_all.clicked.connect(lambda: self.solo_item(None))
        row1.addWidget(self.btn_show_all)
        root.addLayout(row1)

        # Row 2: Body / Foot / Toggles / Camera / Refit preview
        row2 = QHBoxLayout()
        row2.setSpacing(6)

        row2.addWidget(QLabel("Body:"))
        self.combo_body = QComboBox()
        for _, tok in BODY_SUFFIX_CATALOG:
            if self.combo_body.findText(tok) == -1:
                self.combo_body.addItem(tok)
        self.combo_body.currentTextChanged.connect(lambda _: self.refresh_outfit())
        row2.addWidget(self.combo_body)

        row2.addWidget(QLabel("Feet:"))
        self.combo_foot = QComboBox()
        for fs in ('lifted', 'flat', 'heel'):
            self.combo_foot.addItem(fs)
        self.combo_foot.currentTextChanged.connect(lambda _: self.refresh_outfit())
        row2.addWidget(self.combo_foot)

        self.chk_body = QCheckBox("Show Body")
        self.chk_body.setChecked(True)
        self.chk_body.toggled.connect(lambda _: self.refresh_outfit())
        row2.addWidget(self.chk_body)

        self.chk_wire = QCheckBox("Wireframe")
        self.chk_wire.toggled.connect(lambda v: self._run_js(f"window.CPMPViewer?.setWireframe({str(v).lower()});"))
        row2.addWidget(self.chk_wire)

        self.chk_bones = QCheckBox("Dangle Bones")
        self.chk_bones.toggled.connect(lambda v: self._run_js(f"window.CPMPViewer?.setShowBones({str(v).lower()});"))
        row2.addWidget(self.chk_bones)

        self.chk_spin = QCheckBox("Spin")
        self.chk_spin.toggled.connect(lambda v: self._run_js(f"window.CPMPViewer?.setAutoSpin({str(v).lower()});"))
        row2.addWidget(self.chk_spin)

        self.chk_neon = QCheckBox("Neon")
        self.chk_neon.toggled.connect(
            lambda v: self._run_js(f"window.CPMPViewer?.setLighting({json.dumps('neon' if v else 'studio')});")
        )
        row2.addWidget(self.chk_neon)

        for label, preset in (('Front', 'front'), ('Back', 'back'), ('Side', 'side'), ('Reset', 'reset')):
            btn = QPushButton(label)
            btn.clicked.connect(lambda _, p=preset: self._run_js(f"window.CPMPViewer?.setCameraPreset({json.dumps(p)});"))
            row2.addWidget(btn)

        self.btn_refit_preview = QPushButton("Preview RBF Refit")
        self.btn_refit_preview.setEnabled(False)
        self.btn_refit_preview.clicked.connect(self._on_refit_preview_clicked)
        row2.addWidget(self.btn_refit_preview)

        row2.addStretch(1)
        root.addLayout(row2)

        self.web = QWebEngineView(self)
        self.web.setMinimumHeight(340)
        root.addWidget(self.web, 1)

    def _rebuild_swatches(self, colors: List[str]):
        while self._swatch_host.count():
            it = self._swatch_host.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self._swatch_buttons.clear()

        if not colors:
            colors = ['default']
        if self._active_color not in colors:
            self._active_color = colors[0]

        for col in colors:
            btn = QPushButton(col)
            btn.setCheckable(True)
            btn.setChecked(col == self._active_color)
            hex_c = _color_hex(col)
            btn.setStyleSheet(
                f"QPushButton {{ border: 2px solid {'#00d4ff' if col == self._active_color else '#28284a'}; "
                f"border-left: 10px solid {hex_c}; padding: 2px 8px; }}"
            )
            btn.clicked.connect(lambda _, c=col: self._select_color(c))
            self._swatch_host.addWidget(btn)
            self._swatch_buttons[col] = btn

    def _select_color(self, color: str):
        self._active_color = color
        self._rebuild_swatches(self._colors)
        self.refresh_outfit()

    def set_context(
        self,
        items: List[dict],
        colors: List[str],
        body_tokens: List[str],
        body_ref_dir: str = '',
    ):
        self._items = list(items or [])
        self._colors = [c.strip() for c in (colors or []) if c.strip()]
        self._body_tokens = list(body_tokens or [])
        self._body_ref_dir = (body_ref_dir or '').strip()

        cur_body = self.combo_body.currentText()
        if self._body_tokens:
            self.combo_body.blockSignals(True)
            self.combo_body.clear()
            for tok in self._body_tokens:
                self.combo_body.addItem(tok)
            idx = self.combo_body.findText(cur_body)
            if idx >= 0:
                self.combo_body.setCurrentIndex(idx)
            self.combo_body.blockSignals(False)

        self._rebuild_swatches(self._colors)
        self.refresh_outfit()

    def solo_item(self, item_name: Optional[str]):
        self._solo_item = item_name
        self.btn_show_all.setVisible(bool(item_name))
        if item_name:
            self.btn_show_all.setText(f"Show All (Solo: {item_name})")
        self.refresh_outfit()

    def _build_payload(self) -> tuple[dict, List[tuple[Path, Path, Path, Path]]]:
        body_tok = self.combo_body.currentText() or 'wb'
        foot_state = self.combo_foot.currentText() or 'lifted'
        color = self._active_color or (self._colors[0] if self._colors else 'default')

        ref_bodies = discover_body_references(self._body_ref_dir, BODY_SUFFIX_CATALOG) if self._body_ref_dir else {}
        body_glb_url = ''
        if self.chk_body.isChecked() and body_tok in ref_bodies:
            body_glb_url = self._server.register_file(ref_bodies[body_tok])

        visible_items = []
        for it in self._items:
            if self._solo_item:
                if it.get('name') != self._solo_item:
                    continue
            elif not it.get('enabled', True):
                continue
            visible_items.append(it)

        js_items = []
        refit_tasks: List[tuple[Path, Path, Path, Path]] = []

        for it in visible_items:
            spec = resolve_item_preview_spec(
                it, color=color, body_token=body_tok, foot_state=foot_state,
                extra_glb_dir=self._refit_cache_dir,
            )
            glb_url = ''
            if spec['glb_path']:
                glb_path = Path(spec['glb_path'])
                glb_url = self._server.register_file(glb_path)
                if (not spec['exact_body_match']
                        and body_tok in ref_bodies
                        and spec['matched_body'] in ref_bodies):
                    has_foot = bool(it.get('has_foot_variants') or it.get('foot_states'))
                    stem = f"{it['name']}_{foot_state}_{body_tok}.glb" if has_foot else f"{it['name']}_{body_tok}.glb"
                    refit_tasks.append((
                        glb_path,
                        ref_bodies[spec['matched_body']],
                        ref_bodies[body_tok],
                        self._refit_cache_dir / stem,
                    ))

            tex_urls = {}
            for mp, maps in spec['textures'].items():
                tex_urls[mp] = {
                    k: (self._server.register_file(Path(v)) if v and Path(v).is_file() else '')
                    for k, v in maps.items()
                }

            js_items.append({
                'name': spec['name'],
                'glbUrl': glb_url,
                'textures': tex_urls,
                'materialSettings': spec['material_settings'],
                'dangleBones': spec['dangle_bones'],
            })

        payload = {
            'body': body_tok,
            'color': color,
            'footState': foot_state,
            'bodyGlbUrl': body_glb_url,
            'items': js_items,
        }
        return payload, refit_tasks

    def refresh_outfit(self):
        payload, refit_tasks = self._build_payload()
        self.btn_refit_preview.setEnabled(bool(refit_tasks) and self._refit_thread is None)
        self._pending_payload = payload
        if self._page_ready:
            self._push_payload(payload)

    def _on_page_loaded(self, ok: bool):
        self._page_ready = bool(ok)
        if self._page_ready and self._pending_payload is not None:
            self._push_payload(self._pending_payload)

    def _push_payload(self, payload: dict):
        self._run_js(f"window.CPMPViewer?.loadOutfit({json.dumps(payload)});")

    def _run_js(self, code: str):
        if self._page_ready:
            self.web.page().runJavaScript(code)

    def _on_refit_preview_clicked(self):
        if self._refit_thread is not None:
            return
        _, refit_tasks = self._build_payload()
        if not refit_tasks:
            return
        self.btn_refit_preview.setEnabled(False)
        self.btn_refit_preview.setText("Fitting RBF...")

        thread = QThread(self)
        worker = _RefitPreviewWorker(refit_tasks)
        worker.moveToThread(thread)
        worker.finished.connect(self._on_refit_preview_done)
        thread.started.connect(worker.run)
        thread.finished.connect(thread.deleteLater)
        self._refit_worker = worker
        self._refit_thread = thread
        thread.start()

    def _on_refit_preview_done(self, ok: bool, _msg: str):
        if self._refit_thread is not None:
            self._refit_thread.quit()
            self._refit_thread.wait(2000)
        self._refit_thread = None
        self._refit_worker = None
        self.btn_refit_preview.setText("Preview RBF Refit")
        self.refresh_outfit()

    def shutdown(self):
        if self._refit_thread is not None:
            self._refit_thread.quit()
            self._refit_thread.wait(2000)
            self._refit_thread = None
        self._server.stop()
        shutil.rmtree(self._refit_cache_dir, ignore_errors=True)
