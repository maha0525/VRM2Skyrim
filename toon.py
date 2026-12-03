"""Source MToon materials and a version-checked Community Shaders adapter.

The metadata uses a zero-emission glow texture: the native Glowmap material
binds it at t6. The unmodified renderer therefore retains ordinary lighting.
"""
import argparse
import hashlib
import json
import logging
from pathlib import Path
import shutil
import struct
import zipfile

from dds import validate_dds
from settings import VERSION, load_settings

ROOT = Path(__file__).resolve().parent
SIGNATURE = bytes((255, 0, 255, 255, 0, 255, 0, 255))
# Original Shaders/Lighting.hlsl and Shaders/DeferredCompositeCS.hlsl of the
# Community Shaders build shipped in the Nexus release Bottled Shaders 2.0.7.
SUPPORTED_LIGHTING = 'd6ceda842f12d2e52b2fa6f646d8d48e73856347b297652c4b808b410d14122a'
SUPPORTED_COMPOSITE = '2f4b75757717e0ac9d603d5ebfa553afdabf31aeab1efa790af17938faa385de'
BOTTLED_SHADERS_RELEASE = '2.0.7'
# CommunityShaders.dll FileVersion of that release. Other Bottled Shaders 2.0.x
# releases can share this version with different shaders, so the wizard compares shader hashes.
COMMUNITY_SHADERS_DLL_VERSION = '2.0.0.0'
# Committed for users; rebuild with --shader-root on every VERSION bump.
SHIPPED_SHADER = ROOT/'toon-shader'/f'VRM2Skyrim-Toon-Shader-{VERSION}.zip'
# Community Shaders licence files, relative to the folder that holds Shaders/.
LICENSE_FOLDER = Path('SKSE/Plugins/CommunityShaders/Licenses')
LICENSE_FILES = ('COPYING.txt', 'EXCEPTIONS.md', 'THIRD_PARTY.md', 'LICENSE-Perapechka-MIT.txt')
MODIFIED_NOTICE = f'''// Modified by VRM2Skyrim on 2026-12-04 for VRM toon shading: marked VRM
// materials use VRM2Skyrim/*.hlsli; other materials keep the original code.
// Original file: Community Shaders as shipped in Bottled Shaders {BOTTLED_SHADERS_RELEASE}.
// This modified file is distributed under GPL-3.0 with the Community Shaders
// Modding Exception and GPL-3.0 Linking Exception; see VRM2Skyrim/Licenses/
// (COPYING.txt, EXCEPTIONS.md, THIRD_PARTY.md, LICENSE-Perapechka-MIT.txt).
'''


def shipped_adapter():
    """adapter.json of the committed shader ZIP, or None when the ZIP is missing."""
    if not SHIPPED_SHADER.is_file():
        return None
    with zipfile.ZipFile(SHIPPED_SHADER) as package:
        return json.loads(package.read('Shaders/VRM2Skyrim/adapter.json'))


def control_bytes(parameters):
    """One-mip DX10 RGBA8 8x4; alpha stores color-space-independent parameters."""
    pixels = bytearray(8*4*4)
    pixels[:8] = SIGNATURE
    values = [*parameters['shade'], parameters['toony'], (parameters['shift']+1)/2,
              parameters['gi_equalization']]
    if any(not 0 <= v <= 1 for v in values):
        raise ValueError('Invalid toon parameter range')
    for index, value in enumerate(values, 2):
        pixels[index*4+3] = round(value*255)
    header = bytearray(148)
    header[:4] = b'DDS '
    struct.pack_into('<7I', header, 4, 124, 0x100F, 4, 8, 8*4, 0, 1)
    struct.pack_into('<II4s', header, 76, 32, 4, b'DX10')
    struct.pack_into('<I', header, 108, 0x1000)
    struct.pack_into('<5I', header, 128, 28, 3, 0, 1, 0)
    return bytes(header+pixels)


def parameters_for(material, strength=.15, authored=False):
    mtoon = material.get('extensions', {}).get('VRMC_materials_mtoon', {})
    # Legacy markers keep their prototype palette. Authored MToon surfaces use
    # the original shade RGB texture/factor instead of this multiplier.
    shade = mtoon.get('shadeColorFactor', [.75, .77, .85])
    lit = material.get('pbrMetallicRoughness', {}).get('baseColorFactor', [1, 1, 1, 1])
    return {'shade': [max(0., min(1., shade[i]/lit[i]))*(1-strength) if lit[i] > 1e-6 else 1-strength
                      for i in range(3)],
            'toony': max(0., min(1. if authored else .98, mtoon.get('shadingToonyFactor', .9))),
            'shift': max(-1., min(1., mtoon.get('shadingShiftFactor', 0.))),
            'gi_equalization': max(0., min(1., mtoon.get('giEqualizationFactor', .9)))}


def patch_lighting(source, diagnostic=False):
    if hashlib.sha256(source).hexdigest() != SUPPORTED_LIGHTING:
        raise ValueError('Unsupported Community Shaders Lighting.hlsl; generate an explicitly verified adapter first')
    text = source.decode('utf-8-sig').replace('\r\n', '\n')
    include = '#\tinclude "Common/LightingEval.hlsli"'
    replacement = '''#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
#define EvaluateLighting V2SOriginalEvaluateLighting
#endif
'''+include+'''
#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
#undef EvaluateLighting
#define V2S_TOON_DIAGNOSTIC '''+str(int(diagnostic))+'''
#include "VRM2Skyrim/ToonBridge.hlsli"
#endif'''
    initializer = '\tPS_OUTPUT psout;'
    replace_ambient = '#\tif defined(DEFERRED)\n\tif (SharedData::ssgiSettings.ReplaceAmbient != 0 && !inReflection)'
    ambient = '\tfloat4 color = 0;'
    # Scene-to-linear step that starts the forward-only block.
    forward = '#\tif !defined(DEFERRED)\n\tcolor.xyz = ColorManagement::SceneToLinear(color.xyz);'
    # The diagnostic colour precedes PreExposure::EncodeScene (new in 2.0.x) and
    # the fur-shell depth clear, so pre-exposure and depth clearing both apply.
    finish = '\tpsout.Diffuse.rgb = PreExposure::EncodeScene(psout.Diffuse.rgb);'
    for token in (include, initializer, replace_ambient, ambient, forward, finish):
        if text.count(token) != 1:
            raise ValueError('Shader integration anchor changed: '+token)
    text = text.replace(include, replacement)
    text = text.replace(initializer, initializer+'''
#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
    V2SInitializeToon();
#endif''')
    text = text.replace(replace_ambient, '''#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
    float3 v2sDirectionalAmbient = directionalAmbientColor;
#endif
'''+replace_ambient)
    text = text.replace(ambient, '''#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
    float3 v2sAmbient = 0;
    if (V2SToonEnabled) {
        directionalAmbientColor = v2sDirectionalAmbient + ShadowSampling::GetCloudScatterLighting(cloudScatterColor, cloudScatter, ambientNormal);
        float3 flatAmbient = float3(DirectionalAmbient[0].w, DirectionalAmbient[1].w, DirectionalAmbient[2].w);
        v2sAmbient = V2SToonAmbient(directionalAmbientColor, Color::Ambient(flatAmbient), V2SToon.giEqualization);
    }
#endif
'''+ambient)
    # Resolve after all lights/skylighting, before forward fog and deferred
    # output. Clear deferred reflection/GI inputs as well as local specular.
    text = text.replace(forward, '''#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
    if (V2SToonEnabled) {
        color.xyz = V2SToonAuthored ? V2SToonResolveAuthored(
            V2SToonDirectSum, V2SToonUnshadedSum, v2sAmbient, saturate(material.BaseColor)) :
            saturate(material.BaseColor) * V2SToonResolve(
                V2SToonDirectSum, V2SToonUnshadedSum, v2sAmbient, V2SToon.shade);
        color.xyz = V2SFinishEffects(color.xyz, worldNormal, viewDirection, uv, directionalAmbientColor, v2sAmbient);
        specularColor = 0;
        indirectLobeWeights.specular = 0;
        indirectLobeWeights.diffuse = 0;
        outputAlbedo = 0;
        directionalAmbientColor = 0;
        material.Roughness = 1;
#if defined(WETNESS_EFFECTS)
        wetnessReflectance = 0;
        waterRoughnessSpecular = 1;
#endif
    }
#endif
'''+forward)
    normal_anchor = '\tfloat3 worldNormal = normalize(mul(tbn, normal.xyz));'
    if text.count(normal_anchor) != 1:
        raise ValueError('Shader normal integration anchor changed')
    text = text.replace(normal_anchor, normal_anchor+'''
#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
    worldNormal = V2SApplySourceNormal(worldNormal, input.WorldPosition.xyz, uv);
#endif''')
    text = text.replace(finish, '''#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR) && V2S_TOON_DIAGNOSTIC
    if (V2SToonEnabled)
        psout.Diffuse.xyz = float3(1, 0, 1);
#endif
'''+finish)
    # A reserved non-SSS mask value carries ownership into the later CS
    # composite pass. Ordinary masks use y=0/1; x=z=0 excludes normal skin.
    masks = '\t// Stored as 1 - vertexAO so the cleared default (0) means no occlusion'
    if text.count(masks) != 1:
        raise ValueError('Shader deferred marker anchor changed')
    text = text.replace(masks, '''#if !defined(LANDSCAPE) && !defined(LODLANDSCAPE) && !defined(TRUE_PBR)
    if (V2SToonEnabled)
        psout.Masks.xyz = float3(0, 0.5, 0);
#endif

'''+masks)
    return (MODIFIED_NOTICE+text).encode('utf8')


def patch_composite(source):
    if hashlib.sha256(source).hexdigest() != SUPPORTED_COMPOSITE:
        raise ValueError('Unsupported Community Shaders DeferredCompositeCS.hlsl')
    text = source.decode('utf-8-sig').replace('\r\n', '\n')
    include = '#include "Common/GBuffer.hlsli"'
    albedo = '\tfloat3 albedo = AlbedoTexture[dispatchID.xy];'
    ssgi_start = '#if defined(SSGI)\n\tif (abs(depth - FrameBuffer::FarPlaneDepth()) > 1e-6 && SharedData::ssgiSettings.Enabled != 0) {'
    ssgi_end = '\tfloat3 color = linDiffuseColor + specularColor;'
    for token in (include, albedo, ssgi_start, ssgi_end):
        if text.count(token) != 1:
            raise ValueError('Shader composite anchor changed: '+token)
    text = text.replace(include, include+'\n#include "VRM2Skyrim/ToonDeferred.hlsli"')
    text = text.replace(albedo, albedo+'\n\tconst bool v2sMarked = V2SIsMarkedMask(MasksTexture[dispatchID.xy]);')
    text = text.replace(ssgi_start, '#if defined(SSGI) || defined(CAPSULE_SHADOWS)\n\tif (!v2sMarked) {\n#endif\n'+ssgi_start)
    text = text.replace(ssgi_end, '#if defined(SSGI) || defined(CAPSULE_SHADOWS)\n\t}\n#endif\n\n'+ssgi_end)
    return (MODIFIED_NOTICE+text).encode('utf8')


def shader_package(shader_root, output, diagnostic=False, archive_dir=None, licenses=None):
    """Build the shader ZIP from an original Bottled Shaders `Shaders` folder.

    `licenses` defaults to SKSE/Plugins/CommunityShaders/Licenses beside
    `shader_root` in the same mod folder.
    """
    shader_root, output = Path(shader_root), Path(output)
    licenses = Path(licenses) if licenses else shader_root.parent/LICENSE_FOLDER
    missing = [name for name in LICENSE_FILES if not (licenses/name).is_file()]
    if missing:
        raise ValueError(f'Community Shaders licence files not found in {licenses}: {", ".join(missing)}')
    source = shader_root/'Lighting.hlsl'
    patched = patch_lighting(source.read_bytes(), diagnostic)
    composite = patch_composite((shader_root/'DeferredCompositeCS.hlsl').read_bytes())
    folder = 'shader-diagnostic-mod' if diagnostic else 'shader-mod'
    target = output/folder/'Shaders'
    (target/'VRM2Skyrim/Licenses').mkdir(parents=True, exist_ok=True)
    (target/'Lighting.hlsl').write_bytes(patched)
    (target/'DeferredCompositeCS.hlsl').write_bytes(composite)
    for path in (ROOT/'runtime/toon').glob('*.hlsli'):
        shutil.copy2(path, target/'VRM2Skyrim'/path.name)
    for name in LICENSE_FILES:
        shutil.copy2(licenses/name, target/'VRM2Skyrim/Licenses'/name)
    shutil.copy2(ROOT/'docs/TOON.md', target/'VRM2Skyrim/README.md')
    shutil.copy2(ROOT/'LICENSE', target/'VRM2Skyrim/VRM2Skyrim-LICENSE.txt')
    metadata = {'prototype': 6, 'version': VERSION, 'diagnostic': diagnostic,
                'bottled_shaders_release': BOTTLED_SHADERS_RELEASE,
                'community_shaders_dll_version': COMMUNITY_SHADERS_DLL_VERSION,
                'lighting_sha256': SUPPORTED_LIGHTING,
                'patched_lighting_sha256': hashlib.sha256(patched).hexdigest(),
                'composite_sha256': SUPPORTED_COMPOSITE,
                'patched_composite_sha256': hashlib.sha256(composite).hexdigest(),
                'scope': 'non-landscape non-PBR Glowmap with private legacy or authored-material DDS signature',
                'authored_face_metadata_version': 1,
                'authored_material_metadata_version': 4,
                'original_evaluation_for_unmarked_materials': True}
    (target/'VRM2Skyrim/adapter.json').write_text(json.dumps(metadata, indent=2), encoding='utf8')
    suffix = '-Diagnostic' if diagnostic else ''
    archive = Path(archive_dir or output)/f'VRM2Skyrim-Toon-Shader-{VERSION}{suffix}.zip'
    archive.parent.mkdir(parents=True, exist_ok=True)
    # Package only this build's files: a reused staging folder may still hold
    # files from an older build, and the normal ZIP is shipped to users.
    written = [target/'Lighting.hlsl', target/'DeferredCompositeCS.hlsl',
               *(target/'VRM2Skyrim'/path.name for path in (ROOT/'runtime/toon').glob('*.hlsli')),
               *(target/'VRM2Skyrim/Licenses'/name for name in LICENSE_FILES),
               *(target/'VRM2Skyrim'/name for name in ('README.md', 'VRM2Skyrim-LICENSE.txt', 'adapter.json'))]
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as package:
        for path in sorted(written, key=lambda path: path.relative_to(output/folder).as_posix()):
            package.write(path, path.relative_to(output/folder).as_posix())
    logging.info('Toon shader adapter: %s; original shader SHA256 %s', archive, SUPPORTED_LIGHTING)
    return archive


def avatar_paths(output, settings, manifest):
    from expressions import load_facial_manifest
    mesh_dir = output/'mod/meshes'/settings.asset_dir
    paths = {mesh_dir/c['file'] for c in manifest['components']} | set(mesh_dir.glob('fixed_*.nif'))
    facial = load_facial_manifest(output)
    if facial:
        mod = output/'mod'
        paths.add(mod/facial['facegeom'])
        for part in facial['parts']:
            paths.add(mod/part['nif'])
    return paths


def prepare_materials(output, strength=.15):
    """Mark only source avatar shapes, leaving collisions and existing gear alone."""
    from custom_skeleton import NifFile
    from toon_outlines import reset_originals, remember_prepared, width_for, create_hull, order_hulls
    output = Path(output)
    settings = load_settings(output)
    settings.toon_enabled = True
    settings.save(output/'settings.json')
    manifest = json.loads((output/'appearance.json').read_text(encoding='utf8'))
    originals = {}
    document, binary = None, None
    if (output/'source.glb').exists():
        from inspect_vrm import read_glb
        from nif_materials import normalize_material_colors
        document, binary = read_glb(output/'source.glb')
        normalize_material_colors(document)
        originals = {m['name']: m for m in document.get('materials', [])}
    mod = output/'mod'
    prepared = []
    shapes = {s['name']: s for c in manifest['components'] for s in c.get('shapes', [])}
    by_file = {c['file']: {s['name']: s for s in c.get('shapes', [])} for c in manifest['components']}
    face_files = {c['file'] for c in manifest['components'] if c.get('id') == 'face'}
    face_nodes = {s['source_node'] for c in manifest['components'] if c.get('id') == 'face'
                  for s in c.get('shapes', []) if 'source_node' in s}
    from expressions import load_facial_manifest
    facial = load_facial_manifest(output)
    facial_files = set()
    if facial:
        fg_name = Path(facial['facegeom']).name
        facial_files.add(fg_name)
        face_files.add(fg_name)
        fg_shapes = {}
        for part in facial['parts']:
            entry_info = {'name': part['edid'], 'source_node': part['source_node'],
                          'material_policy': part['material_policy'], 'double_sided': part.get('double_sided', False),
                          'diffuse': part.get('diffuse')}
            shapes[part['edid']] = entry_info
            by_file[part['file']] = {part['edid']: entry_info}
            fg_shapes[part['edid']] = entry_info
            facial_files.add(part['file'])
            face_files.add(part['file'])
            face_nodes.add(part['source_node'])
        by_file[fg_name] = fg_shapes
    authored_cache = {}
    paths = avatar_paths(output, settings, manifest)
    reset_originals(output, paths)
    pending_hulls = []
    for path in sorted(paths):
        with NifFile(str(path.resolve())) as nif:
            infos = []
            for shape in nif.shapes:
                if shape.name.startswith('V2SCollision_'):
                    continue
                info = by_file.get(path.name, shapes).get(shape.name)
                if info is None:
                    raise ValueError('Unregistered source material in toon appearance: '+shape.name)
                infos.append({**info, 'name': shape.name})
        for info in infos:
            material = info.get('material_policy')
            if material is None:
                raise ValueError('Regenerate the appearance to retain source material metadata')
            material = originals.get(material.get('name'), material)
            authored = document is not None and 'VRMC_materials_mtoon' in material.get('extensions', {})
            parameters = parameters_for(material, 0. if authored else strength, authored=authored)
            extra = {}
            if authored:
                from toon_effects import build_material
                cache_key = json.dumps([material, parameters], sort_keys=True)
                if cache_key not in authored_cache:
                    authored_cache[cache_key] = build_material(output, document, binary, material, parameters)
                data, extra = authored_cache[cache_key]
            else:
                data = control_bytes(parameters)
            digest = hashlib.sha256(data).hexdigest()[:16]
            relative = f'textures/{settings.asset_dir}/toon_{digest}.dds'
            texture = mod/relative
            texture.parent.mkdir(parents=True, exist_ok=True)
            texture.write_bytes(data)
            validate_dds(texture, extra.get('size', (8, 4)), extra.get('format', 'R8G8B8A8_UNORM'))
            with NifFile(str(path.resolve())) as nif:
                shape = next(s for s in nif.shapes if s.name == info['name'])
                properties = shape.shader.properties
                properties.Shader_Type = 2  # BSLSPShaderType.Glow_Shader
                properties.Shader_Flags_1 |= 1 << 22  # OWN_EMIT
                properties.Shader_Flags_2 |= 1 << 6   # GLOW_MAP
                properties.Emissive_Color[:] = (0., 0., 0., 1.)
                properties.Emissive_Mult = 0.
                shape.shader.write_properties()
                shape.set_texture('Glow', relative.replace('/', '\\'))
                nif.save()
            with NifFile(str(path.resolve())) as nif:
                shape = next(s for s in nif.shapes if s.name == info['name'])
                if shape.shader.properties.Shader_Type != 2 or shape.shader.textures.get('Glow', '').replace('\\', '/') != relative:
                    raise ValueError('Toon marker did not survive NIF export: '+info['name'])
                if shape.shader.properties.Emissive_Mult != 0:
                    raise ValueError('Toon marker must not illuminate the fallback material')
            prepared.append({'file': path.name, 'relpath': path.relative_to(mod).as_posix(),
                             'shape': info['name'], 'control': relative,
                             'parameters': parameters, 'source_material': material.get('name'),
                             'face': path.name in face_files or info.get('source_node') in face_nodes, **extra})
            if authored and path.name not in facial_files:
                with NifFile(str(path.resolve())) as nif:
                    shape = next(s for s in nif.shapes if s.name == info['name'])
                    widths = width_for(document, binary, material, shape.uvs)
                if widths is not None and max(widths) > 0:
                    pending_hulls.append((path, info['name'], material, parameters, widths, prepared[-1]['face']))
    for path, source, material, parameters, widths, face in pending_hulls:
        from toon_effects import build_material
        cache_key = json.dumps([material, parameters, 'outline'], sort_keys=True)
        if cache_key not in authored_cache:
            authored_cache[cache_key] = build_material(output, document, binary, material, parameters, outline=True)
        data, extra = authored_cache[cache_key]
        relative = f'textures/{settings.asset_dir}/toon_{hashlib.sha256(data).hexdigest()[:16]}.dds'
        (mod/relative).write_bytes(data)
        name = create_hull(path, source, widths, relative)
        with NifFile(str(path.resolve())) as nif:
            import numpy as np
            by_name = {s.name: s for s in nif.shapes}
            delta = np.asarray(by_name[name].verts)-np.asarray(by_name[source].verts)
            offset = hashlib.sha256(np.asarray(delta, dtype='<f4').tobytes()).hexdigest()
        prepared.append({'file': path.name, 'shape': name, 'source_shape': source, 'role': 'outline',
                         'offset_sha256': offset, 'control': relative, 'parameters': parameters,
                         'source_material': material.get('name'), 'face': face, **extra})
    for path in sorted(paths):
        outlines = [e for e in prepared if e['file'] == path.name and e.get('role') == 'outline']
        if outlines:
            order_hulls(path, outlines)
    remember_prepared(output, paths)
    report = {'prototype': 1, 'enabled': True, 'materials': prepared, 'game_verified': False}
    report['authored_shapes'] = sum(e.get('profile') == 'authored_material' and e.get('role') != 'outline' for e in prepared)
    report['outline_shapes'] = len(pending_hulls)
    report['authored_face_shapes'] = sum(e.get('profile') == 'authored_material' and e['face'] and e.get('role') != 'outline' for e in prepared)
    (output/'toon.json').write_text(json.dumps(report, indent=2), encoding='utf8')
    validate_toon(output)
    logging.info('Toon materials: %d shapes; zero emission, original alpha/skin retained', len(prepared))
    logging.info('Authored MToon shading: %d shapes (%d face); source shade RGB and lit-colour ambient',
                 report['authored_shapes'], report['authored_face_shapes'])
    return report


def validate_toon(output):
    from custom_skeleton import NifFile
    output = Path(output)
    settings = load_settings(output)
    manifest = json.loads((output/'appearance.json').read_text(encoding='utf8'))
    report = json.loads((output/'toon.json').read_text(encoding='utf8'))
    if not settings.toon_enabled or not report['enabled'] or not report['materials']:
        raise ValueError('Toon material report disagrees with settings')
    seen, checked_shades = set(), set()
    for entry in report['materials']:
        from toon_outlines import PREFIX
        if entry['shape'].startswith(PREFIX) != (entry.get('role') == 'outline'):
            raise ValueError('MToon outline role/shape ownership mismatch')
        if entry.get('metadata_version') in {3, 4} and bool(entry['effects']['outline']) != (entry.get('role') == 'outline'):
            raise ValueError('MToon outline role/control mismatch')
        key = (entry['file'], entry['shape'])
        if key in seen:
            raise ValueError('Duplicate toon material declaration')
        seen.add(key)
        path = (output/'mod'/entry['relpath']) if entry.get('relpath') else (output/'mod/meshes'/settings.asset_dir/entry['file'])
        relative = entry['control']
        if not relative.startswith('textures/'+settings.asset_dir+'/toon_') or '..' in relative:
            raise ValueError('Toon control is not private to this follower')
        data = (output/'mod'/relative).read_bytes()
        if entry.get('profile') in {'authored_face', 'authored_material'}:
            expected = {key: entry.get(key) for key in ['parameters', 'size', 'source_size', 'wrap', 'format',
                                                       'metadata_version', 'rectangles', 'effects']}
            shade_key = (relative, json.dumps(expected, sort_keys=True), entry['sha256'])
            if shade_key not in checked_shades:
                if entry.get('metadata_version') in {3, 4}:
                    from toon_effects import validate_material
                    validate_material(output/'mod'/relative, entry['parameters'], entry)
                else:
                    from toon_shade import validate_shade
                    validate_shade(output/'mod'/relative, entry['parameters'], entry['size'], entry['sha256'],
                                   entry.get('source_size') if entry.get('metadata_version') == 2 else None,
                                   entry.get('wrap'), entry.get('format', 'BC7_UNORM'))
                checked_shades.add(shade_key)
        else:
            if data != control_bytes(entry['parameters']):
                raise ValueError('Toon DDS parameters changed: '+entry['shape'])
            validate_dds(output/'mod'/relative, (8, 4), 'R8G8B8A8_UNORM')
        with NifFile(str(path.resolve())) as nif:
            if entry.get('role') == 'outline':
                from toon_outlines import validate_hull
                source_key = (entry['file'], entry['source_shape'])
                owner = next((e for e in report['materials'] if (e['file'], e['shape']) == source_key), None)
                if owner is None or owner.get('role') == 'outline' or owner['source_material'] != entry['source_material']:
                    raise ValueError('MToon outline has no declared source material owner')
                validate_hull(nif, entry)
            shape = next(s for s in nif.shapes if s.name == entry['shape'])
            p = shape.shader.properties
            if (p.Shader_Type != 2 or not p.Shader_Flags_1 & (1 << 22)
                    or not p.Shader_Flags_2 & (1 << 6) or p.Emissive_Mult != 0
                    or any(p.Emissive_Color[i] != 0 for i in range(3))
                    or shape.shader.textures.get('Glow', '').replace('\\', '/') != relative):
                raise ValueError('Invalid native toon material marker: '+entry['shape'])
    expected = set()
    for path in avatar_paths(output, settings, manifest):
        with NifFile(str(path.resolve())) as nif:
            expected.update((path.name, s.name) for s in nif.shapes if not s.name.startswith('V2SCollision_'))
    if seen != expected:
        raise ValueError(f'Toon material coverage differs from avatar: missing={sorted(expected-seen)}, '
                         f'unexpected={sorted(seen-expected)}')
    logging.info('Validated %d zero-emission native toon materials and private DDS controls', len(seen))
    return len(seen)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    parser = argparse.ArgumentParser()
    parser.add_argument('--shader-root', type=Path,
                        help=f'original Shaders folder of the Bottled Shaders {BOTTLED_SHADERS_RELEASE} mod')
    parser.add_argument('--licenses', type=Path,
                        help=f'Community Shaders licence folder; default: {LICENSE_FOLDER.as_posix()} '
                             'in the mod folder that holds --shader-root')
    parser.add_argument('--output', type=Path,
                        help='converted follower folder; with --shader-root, the staging folder and ZIP folder')
    parser.add_argument('--diagnostic', action='store_true', help='mark recognized surfaces magenta for activation checks')
    args = parser.parse_args()
    if args.shader_root:
        # Without --output the normal ZIP replaces the committed SHIPPED_SHADER;
        # the diagnostic ZIP is never shipped and stays in build/.
        archive_dir = None if args.output or args.diagnostic else SHIPPED_SHADER.parent
        shader_package(args.shader_root, args.output or ROOT/'build/toon-shader', args.diagnostic, archive_dir,
                       args.licenses)
    elif args.output:
        prepare_materials(args.output)
    else:
        parser.error('--output is required without --shader-root')
