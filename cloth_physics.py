#!/usr/bin/env python3
"""
Dangle-Bone Cloth Physics Module
================================
Provides Cyberpunk 2077 secondary-motion cloth/dangle physics via
entAnimatedComponent + rig + animgraph injection into mesh entities, with
simulation parameter presets and automatic dangle-bone detection from GLBs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pygltflib


CLOTH_PHYSICS_PRESETS: Dict[str, Dict[str, Any]] = {
    'skirt_flow': {
        'label': 'Skirt / Dress Flow',
        'damping': 0.15,
        'stiffness': 0.25,
        'gravity': -9.81,
        'drag': 0.08,
        'alpha': 1.0,
    },
    'coat_tail': {
        'label': 'Coat Tail / Cape',
        'damping': 0.30,
        'stiffness': 0.40,
        'gravity': -9.81,
        'drag': 0.15,
        'alpha': 1.0,
    },
    'straps_ribbons': {
        'label': 'Straps / Ribbons / Ruffles',
        'damping': 0.08,
        'stiffness': 0.15,
        'gravity': -9.81,
        'drag': 0.05,
        'alpha': 1.0,
    },
    'custom': {
        'label': 'Custom Donor (no parameter override)',
        'damping': None,
        'stiffness': None,
        'gravity': None,
        'drag': None,
        'alpha': None,
    },
}

_DANGLE_KEYWORDS = (
    'dangle', 'cloth', 'skirt', 'cape', 'strap', 'ribbon',
    'ruffle', 'coat', 'chain', 'phys', 'jiggle', 'sim_',
    'dyn_', 'hem', 'fringe', 'tassel',
)


def _log(msg: str, logger: Optional[Callable[[str, str], None]] = None, level: str = 'info') -> None:
    if logger is not None:
        logger(msg, level)
    else:
        print(msg)


def detect_glb_dangle_bones(glb_path: str | Path) -> List[str]:
    """Inspect skins/nodes in a GLB and return joint names matching dangle/cloth keywords."""
    try:
        gltf = pygltflib.GLTF2().load(str(glb_path))
    except Exception:
        return []

    nodes = gltf.nodes or []
    candidate_indices: List[int] = []
    if gltf.skins:
        seen = set()
        for skin in gltf.skins:
            for j in skin.joints or []:
                if j not in seen:
                    seen.add(j)
                    candidate_indices.append(j)
    else:
        candidate_indices = list(range(len(nodes)))

    found: List[str] = []
    seen_names = set()
    for idx in candidate_indices:
        if 0 <= idx < len(nodes):
            name = (nodes[idx].name or '').strip()
            if not name or name in seen_names:
                continue
            low = name.lower()
            if any(kw in low for kw in _DANGLE_KEYWORDS):
                seen_names.add(name)
                found.append(name)
    return found


def tune_animgraph_json(
    animgraph_json_path: Path,
    preset_key: str,
    logger: Optional[Callable[[str, str], None]] = None,
) -> int:
    """Tune animDangleConstraint_Simulation / animAnimNode_Dangle nodes in an .animgraph.json."""
    preset = CLOTH_PHYSICS_PRESETS.get(preset_key)
    if not preset or preset_key == 'custom':
        return 0

    with open(animgraph_json_path, 'r', encoding='utf-8') as f:
        data = json.load(f)

    param_keys = ('damping', 'stiffness', 'drag', 'alpha')
    target_types = (
        'animDangleConstraint_Simulation',
        'animDangleConstraint_SimulationDyng',
        'animDangleConstraint_SimulationPositionProjection',
        'animDangleConstraint_SimulationSpring',
        'animAnimNode_Dangle',
    )
    tuned = 0

    def _walk(obj: Any) -> None:
        nonlocal tuned
        if isinstance(obj, dict):
            obj_type = obj.get('$type', '')
            if obj_type in target_types or 'DangleConstraint_Simulation' in obj_type:
                changed = False
                for key in param_keys:
                    val = preset.get(key)
                    if val is not None and key in obj and isinstance(obj[key], (int, float)):
                        obj[key] = float(val)
                        changed = True
                if changed:
                    tuned += 1
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(data)
    if tuned > 0:
        with open(animgraph_json_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
        _log(
            f"  🎀 Tuned {tuned} dangle node(s) in {animgraph_json_path.name} (preset={preset_key})",
            logger, 'info',
        )
    return tuned


def _resolve_asset_ref(
    raw_value: str,
    item_dir: Path,
    physics_dir: Path,
    mod_base: str,
    item_name: str,
    exts: Tuple[str, ...],
    preset_key: str,
    is_animgraph: bool,
    logger: Optional[Callable[[str, str], None]] = None,
) -> str:
    """Resolve a user-supplied file path, auto-detected local file, or depot path."""
    val = (raw_value or '').strip()

    local_file: Optional[Path] = None
    if val:
        p = Path(val)
        if p.is_file():
            local_file = p
        elif ('\\' in val or '/' in val) and not p.drive:
            return val.replace('/', '\\')
        elif ':' in val and not p.exists():
            return ''
    else:
        if item_dir.is_dir():
            for ext in exts:
                matches = sorted(item_dir.glob(f'*{ext}'))
                if matches:
                    local_file = matches[0]
                    break

    if local_file is None:
        return ''

    physics_dir.mkdir(parents=True, exist_ok=True)
    dst = physics_dir / local_file.name
    if local_file.resolve() != dst.resolve():
        shutil.copy2(str(local_file), str(dst))

    if is_animgraph and dst.name.lower().endswith('.animgraph.json') and preset_key != 'custom':
        tune_animgraph_json(dst, preset_key, logger=logger)

    compiled_name = dst.name[:-5] if dst.name.lower().endswith('.json') else dst.name
    return f"{mod_base}\\{item_name}\\physics\\{compiled_name}"


def stage_cloth_physics_assets(
    item: dict,
    out_dir: Path,
    mod_base: str,
    logger: Optional[Callable[[str, str], None]] = None,
) -> Tuple[str, str]:
    """Stage local rig/animgraph files into out_dir/physics and return (rig_depot, animgraph_depot)."""
    item_name = item['name']
    item_dir = Path(item.get('path', '')) if item.get('path') else Path()
    physics_dir = out_dir / 'physics'
    preset_key = item.get('cloth_physics_preset', 'skirt_flow')

    rig_depot = _resolve_asset_ref(
        item.get('cloth_physics_rig', ''),
        item_dir, physics_dir, mod_base, item_name,
        ('.rig.json', '.rig'), preset_key, False, logger=logger,
    )
    animgraph_depot = _resolve_asset_ref(
        item.get('cloth_physics_animgraph', ''),
        item_dir, physics_dir, mod_base, item_name,
        ('.animgraph.json', '.animgraph'), preset_key, True, logger=logger,
    )
    return rig_depot, animgraph_depot


def _deterministic_cruid(seed_str: str, used_cruids: set) -> str:
    """Compute a deterministic 63-bit positive CRUID string avoiding existing IDs."""
    digest = hashlib.sha256(seed_str.encode('utf-8')).digest()
    val = int.from_bytes(digest[:8], 'little') & ((1 << 63) - 1)
    if val == 0:
        val = 1
    while str(val) in used_cruids:
        val += 1
    return str(val)


def inject_dangle_physics_into_entity(
    ent_data: dict,
    mod_base: str,
    item_name: str,
    rig_depot_path: str,
    animgraph_depot_path: str,
    mesh_comp_name: str,
    anim_comp_name: str = '',
) -> bool:
    """Inject an entAnimatedComponent (rig + animgraph) and bind mesh component skinning to it."""
    if not rig_depot_path or not animgraph_depot_path:
        return False

    root_chunk = ent_data.get('Data', {}).get('RootChunk', {})
    components = root_chunk.setdefault('components', [])
    compiled_data = root_chunk.setdefault('compiledData', {}).setdefault('Data', {})
    cd_chunks = compiled_data.setdefault('Chunks', [])
    cruid_dict = compiled_data.setdefault('CruidDict', {})

    anim_name = anim_comp_name or f"{item_name}_physics"

    # Idempotency guard: update existing entAnimatedComponent if already injected
    for comp in components:
        if comp.get('$type') == 'entAnimatedComponent' and comp.get('name', {}).get('$value') == anim_name:
            return False

    used_cruids = set(str(v) for v in cruid_dict.values())
    for c in components:
        if 'id' in c:
            used_cruids.add(str(c['id']))
    for c in cd_chunks:
        if 'id' in c:
            used_cruids.add(str(c['id']))

    cruid = _deterministic_cruid(f"{mod_base}:{item_name}:{anim_name}", used_cruids)

    anim_component = {
        '$type': 'entAnimatedComponent',
        'calculateNodeVisibility': 1,
        'graph': {
            'DepotPath': {
                '$type': 'ResourcePath',
                '$storage': 'string',
                '$value': animgraph_depot_path,
            },
            'Flags': 'Default',
        },
        'id': cruid,
        'isEnabled': 1,
        'isReplicable': 0,
        'name': {
            '$type': 'CName',
            '$storage': 'string',
            '$value': anim_name,
        },
        'parentTransform': {
            'Data': {
                '$type': 'entHardTransformBinding',
                'bindName': {
                    '$type': 'CName',
                    '$storage': 'string',
                    '$value': 'root',
                },
                'enableAbsolute': 0,
                'slotName': {
                    '$type': 'CName',
                    '$storage': 'string',
                    '$value': 'None',
                },
            },
            'HandleId': '0',
        },
        'rig': {
            'DepotPath': {
                '$type': 'ResourcePath',
                '$storage': 'string',
                '$value': rig_depot_path,
            },
            'Flags': 'Default',
        },
        'useLongRangeVisibility': 0,
    }

    components.append(copy.deepcopy(anim_component))
    cd_chunks.append(copy.deepcopy(anim_component))
    cruid_dict[str(len(cd_chunks) - 1)] = cruid

    # Bind matching mesh components' skinning to the injected entAnimatedComponent
    GARMENT_TYPES = ('entGarmentSkinnedMeshComponent', 'entSkinnedMeshComponent')

    def _bind_skinning(entry: dict) -> None:
        if entry.get('$type') not in GARMENT_TYPES:
            return
        if mesh_comp_name and entry.get('name', {}).get('$value') != mesh_comp_name:
            return
        skinning = entry.get('skinning')
        if isinstance(skinning, dict) and isinstance(skinning.get('Data'), dict):
            skinning['Data']['bindName'] = {'$type': 'CName', '$storage': 'string', '$value': anim_name}
        else:
            entry['skinning'] = {
                'HandleId': '1',
                'Data': {
                    '$type': 'entSkinningBinding',
                    'bindName': {
                        '$type': 'CName',
                        '$storage': 'string',
                        '$value': anim_name,
                    },
                    'enabled': 1,
                },
            }

    for comp in components:
        _bind_skinning(comp)
    for chunk in cd_chunks:
        _bind_skinning(chunk)

    return True
