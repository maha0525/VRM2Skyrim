"""VRM2Skyrim: shared local follower pipeline for the CLI and wizard."""
import argparse
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import sys
import traceback
import zipfile
from datetime import datetime

from bsa import BSA
from build_npc import build_npc
from environment import find_blender, find_game
from game_catalog import GameCatalog
from inspect_vrm import inspect
from physics_rig import unswayable_nodes
from runtime_dependencies import dependency_checks
from settings import FollowerSettings, VERSION, load_settings
from textures import convert_textures

ROOT = Path(__file__).resolve().parent


def doctor(game, blender):
    data = Path(game) / "Data" if game else Path("__missing_game__")
    return {"blender": bool(blender and Path(blender).is_file()), "skyrim_master": (data / "Skyrim.esm").is_file(),
            "game_meshes": all((data / name).is_file() for name in ("Skyrim - Meshes0.bsa", "Skyrim - Meshes1.bsa")),
            "game_animations": (data / "Skyrim - Animations.bsa").is_file(),
            "pynifly": (ROOT / "dependencies/io_scene_nifly/NiflyDLL.dll").is_file(),
            "texconv": (ROOT / "dependencies/texconv.exe").is_file(),
            **dependency_checks()}


def references(game_data, sex="female"):
    fingerprint = str(Path(game_data).resolve())
    for name in ("Skyrim - Meshes0.bsa", "Skyrim - Meshes1.bsa", "Skyrim - Animations.bsa"):
        stat = (game_data / name).stat()
        fingerprint += f"|{name}:{stat.st_size}:{stat.st_mtime_ns}"
    root = ROOT / "reference" / hashlib.sha256(fingerprint.encode()).hexdigest()[:16]
    skeleton_name = ("meshes/actors/character/character assets female/skeleton_female.nif" if sex == "female"
                     else "meshes/actors/character/character assets/skeleton.nif")
    mesh_names = (skeleton_name, "meshes/weapons/steel/steelsword.nif")
    for name in mesh_names:
        if (root / name).exists():
            continue
        for archive in ("Skyrim - Meshes0.bsa", "Skyrim - Meshes1.bsa"):
            bsa = BSA(game_data / archive)
            if name in bsa.entries:
                bsa.extract(name, root / name)
                break
        else:
            raise FileNotFoundError(f"Reference mesh not found: {name}")
    animations = ("meshes/actors/character/character assets/skeleton.hkx",
                  f"meshes/actors/character/animations/{sex}/mt_walkforward.hkx",
                  "meshes/actors/character/animations/1hm_attackright.hkx")
    if any(not (root / name).exists() for name in animations):
        archive = BSA(game_data / "Skyrim - Animations.bsa")
        for name in animations:
            if not (root / name).exists():
                archive.extract(name, root / name)
    return root / skeleton_name


def run_blender(blender, script, arguments, output, label):
    command = [str(blender), "--background", "--factory-startup", "--python-exit-code", "1",
               "--python", str(ROOT / script), "--", *map(str, arguments)]
    logging.info("%s ...", label)
    log_path = output / (label.replace(" ", "-").lower() + ".log")
    with log_path.open("w", encoding="utf8") as log:
        result = subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        tail = "\n".join(log_path.read_text(encoding="utf8", errors="replace").splitlines()[-24:])
        raise RuntimeError(f"{label} failed. Log: {log_path}\n{tail}")
    logging.info("%s finished", label)


def package(output, settings=None):
    output = Path(output)
    settings = settings or load_settings(output)
    mod = output / "mod"
    if settings.fitting_enabled:
        from skypatcher import validate_registration
        validate_registration(output)
        from equipment_textures import validate_shared
        validate_shared(output)
    weapon_help = ""
    if settings.weapon_mode == 'original':
        from weapon import readme_text
        weapon_help = readme_text(output, settings)
    metadata = mod / settings.asset_dir
    metadata.mkdir(parents=True, exist_ok=True)
    appearance_description = "Original outfit stays together; clothing is not removable."
    wardrobe_help = ""
    if settings.armor_support:
        appearance_description = "Separate body, permanent underwear, fixed face/hair, and removable original garments."
        rows = []
        for index, garment in enumerate(settings.appearance_parts["garments"]):
            rows.append(f"  {garment['name']}: {settings.prefix}Garment_{garment['id']}; local FormID {0x811 + garment.get('record_index', index) * 2:06X}; slot {garment['slot']}")
        wardrobe_help = """Original garments:
""" + "\n".join(rows) + f"""

All original garments are ordinary NPC inventory items. The default outfit is
empty. A private Actor script equips the configured initial garments once;
it never handles later equipment replacement, restores removed items or
changes AFT's outfit assignments. Native ARMO slot masks own replacement.
Native FaceGen head generation is disabled on the private race. Empty private
head/FaceGen assets also avoid human geometry if head data is regenerated.
VRM face/hair remain in Skin slot 60; no head-cover item needs to remain worn.
Base body/underwear are non-playable race Skin, independent of all equipment.
For updates, retain the same follower plugin and deploy, then restart Skyrim.
If old 3D geometry persists, select this NPC in the console and use disable,
then enable on that same selected reference. Do not delete/recycle the NPC.
Clothing replacement uses native equip slots: torso=32, hands=33, feet=37.
Full outfit items occupy 32/33/37. Extended slots mean intentional coexistence.
Underwear=52 and fixed face/hair=60 are reserved within this follower MOD.
There is no script that removes clothes after an equip event.
{'Converted existing equipment is listed below.' if settings.fitting_enabled else 'Existing Skyrim equipment has not been fitted in this build.'}
Inventory/dropped-item previews use Skyrim's generic farm hat for headwear and farm clothing for other items;
the worn appearance uses the actual converted VRM garment meshes.

To verify clothing changes on a test save, select the placed NPC in the console:
  help "{settings.prefix}Garment_" 4
Find each ARMO's actual FormID (the leading load-order digits vary), then:
  unequipitem <FormID>
  equipitem <FormID>
Check one garment at a time, then all original garments removed. The avatar
should retain the base body, underwear, face and hair. Follower inventory,
"""
    fitting_help = ""
    if settings.fitting_enabled:
        wardrobe_help = wardrobe_help.replace("Existing Skyrim armor has\nnot been fitted to this avatar and is not supported by this build.",
                                              "Selected Skyrim equipment is fitted; other equipment is not supported.")
        fitted = json.loads((output / "armor-fitting.json").read_text())
        rows = list(dict.fromkeys(f"  {item['editor_id']}: {item.get('origin_plugin', 'Skyrim.esm')}:{item.get('origin_local_id', item['original_form_id'] & 0xFFFFFF):06X}" for item in fitted['equipment']))
        remove = "\n".join(f"  unequipitem <{settings.prefix}Garment_{g['id']} FormID>" for g in settings.appearance_parts["garments"])
        fitting_help = """Fitted original equipment:
""" + "\n".join(rows) + """

Install SkyPatcher (with matching SKSE64) once. The follower ZIP already includes
its own armor and head-visibility configuration. Enable armor and form-list
patching in SkyPatcher.ini. Add/remove each follower MOD independently and restart
the game; no combined armor-patch ESP needs to be generated or installed.
When migrating, re-export ALL followers using fitted equipment with this version,
replace their MODs, then disable/remove the old VRM2SkyrimArmorPatch.esp.

Fitted equipment and VRM garments switch by their body/hands/feet groups.
Equipping fitted torso armor removes body-group garments; boots remove feet
garments; gloves remove hands garments. Fitted gear has priority even when the
engine re-equips a garment. Remove that gear first to wear original clothes
again. Accessories stay equipped. Items are unequipped,
never deleted or transferred. OnLoad resolves already-overlapping equipment.
If troubleshooting, select the NPC and use the garment FormIDs listed above:
""" + remove + """
Give original equipment through follower inventory. For console commands use
help "<EditorID above>" 4 to find its actual load-order FormID, then additem or
equipitem with that ID. Never add or equip the private ARMA.
Check armor alone, boots alone, both together, walking/combat, then removal to
the original underwear body. Torso uses 32/34/38, hands=33 and feet=37; exposed
skin in fitted armor comes from the original VRM, with unchanged skin vertices.
Both engine weight variants use the same original target body.
Other mods overriding
the same armor items may need a compatibility patch/load-order adjustment.
"""
    if settings.head_switch_enabled:
        fitting_help += "\nHeadgear face/hair visibility requires SKSE64. Install the matching game-runtime version from https://skse.silverlock.org/ and launch Skyrim through skse64_loader.exe.\n"
    if settings.fitting_enabled:
        fitting_help += "\nOutfitStudio-EditKit.zip contains body/skeleton references and equipment for finishing edits. The wizard imports shape-only changes and remembers them for this avatar.\n"
    seating_help = ''
    if settings.sitting_enabled:
        seating_help = ('Chair/bench height correction requires SKSE64. Launch through skse64_loader.exe.\n'
                        'The private skeleton node is shifted only while using recognized Skyrim.esm chairs/benches.\n'
                        'Standing, sleeping, riding and workbenches are excluded. Disable this option when another\n'
                        'furniture-height correction is enabled. sitting_offset is in Skyrim units; positive raises.\n')
        if (output / 'seating.json').exists():
            seat_report = json.loads((output / 'seating.json').read_text(encoding='utf8'))
            seating_help += f"Computed seated correction: {seat_report['offset']:.4f} units.\n"
            (metadata / 'seating.json').write_text(json.dumps(seat_report, indent=2), encoding='utf8')
    from plugin import records
    from shouts import dlc_label, master_names
    # Masters besides the base game files (footstep sounds, shouts) are required DLC/Creations.
    required = [dlc_label(name) for name in master_names(next(records(mod / settings.plugin_name, {b'TES4'})))
                if name not in ('Skyrim.esm', 'Update.esm')]
    dlc_help = ('Requires the official DLC/Creations: ' + ', '.join(required)
                + f'. {settings.plugin_name} does not load without them.') if required else ''
    prerequisites = ('Physics requires Faster HDT-SMP and matching SKSE64; launch through skse64_loader.exe.' if settings.physics_enabled
                     else 'Headgear visibility and seated correction use SKSE64; launch Skyrim through skse64_loader.exe.' if settings.head_switch_enabled or settings.sitting_enabled
                     else 'Launch Skyrim through skse64_loader.exe.' if settings.toon_enabled
                     else dlc_help + ' No other prerequisite MOD is required.' if required
                     else 'No additional prerequisite MOD is required.')
    if required and not prerequisites.startswith(dlc_help):
        prerequisites += '\n' + dlc_help
    shout_help = ''
    if settings.shouts:
        from shouts import entry
        shout_help = ('Shouts: ' + ', '.join(f'{entry(key)[1]} ({key})' for key in settings.shouts)
                      + '\n')
    toon_help = ''
    if settings.toon_enabled:
        from toon import BOTTLED_SHADERS_RELEASE, SHIPPED_SHADER
        toon_help = (f'Toon shading also requires {SHIPPED_SHADER.name} and the Community Shaders of\n'
                     f'Bottled Shaders {BOTTLED_SHADERS_RELEASE} (Nexus).\n'
                     'Save the ZIP with the wizard button "Download the toon shader", or take it from the\n'
                     'toon-shader folder of VRM2Skyrim. Blender previews also render MToon shading and outlines.')
    from expressions import load_facial_manifest
    facial_help = (
        'VRM facial expressions, lip sync, and blinking are included via Skyrim SE HeadPart/FaceGeom .tri morphs.'
        if load_facial_manifest(output)
        else 'Lip sync and blinking are not included.'
    )
    l10n_help = ''
    if settings.localizations:
        from mod_localization import LANGUAGE_ORDER, SUPPORTED_LANGUAGES
        ordered_langs = [settings.mod_language, *[c for c in LANGUAGE_ORDER if c in settings.localizations]]
        lang_labels = ', '.join(SUPPORTED_LANGUAGES[c]['label'] for c in ordered_langs)
        l10n_help = (f'Multi-language FOMOD installer included: {lang_labels}.\n'
                     'Select your language in Vortex or Mod Organizer 2 during installation.\n'
                     f'For manual installation, copy common/ and lang/<language>/{settings.plugin_name} '
                     '(plus any language voice files) into Data/.\n')
    readme = f"""{settings.mod_name} — {settings.npc_name}
Generated by VRM2Skyrim {VERSION}

Install this ZIP with Vortex or Mod Organizer 2. Enable {settings.plugin_name}.
{l10n_help}Restart Skyrim. Meet {settings.npc_name} inside the Temple of Kynareth in Whiterun.
The standard 'Follow me. I need your help.' dialogue recruits this follower.
Standard wait, dismiss and inventory dialogue use Skyrim's follower system.
{prerequisites}

To locate the placed follower using the console:
  help "{settings.prefix}FollowerREF" 4
Use the ACHR FormID shown in that load order, then: player.moveto <FormID>
Do not use player.placeatme for normal recruitment; a persistent reference is
already placed in the temple. Use a test save when checking a newly built MOD.

The original VRM appearance uses a private race/skeleton.
{appearance_description}
{wardrobe_help}
{weapon_help}
{fitting_help}
{seating_help}
{toon_help}
{facial_help} {('Optional FSMP hair/cloth physics is enabled.' if settings.physics_enabled else 'Hair/cloth physics is disabled.')} Equipment supported by
this build is listed above; the all-official option includes installed DLC and Creations.
Ragdoll collision shapes/constraints still require fitting to the avatar.
Combat style: {('private copy of ' + settings.combat_style_custom['source'] if settings.combat_style_mode == 'custom' else settings.combat_style)}.
{shout_help}
Settings are included as {settings.asset_dir}/settings.json for reproducible conversion.
{"The original VRM and weapon GLB are not included. Respect their authors' permissions when sharing." if settings.weapon_mode == 'original' else "The original VRM is not included. Respect its author's permissions when sharing."}
"""
    (metadata / "README.txt").write_text(readme, encoding="utf8")
    settings.save(metadata / "settings.json")
    # These two generated metadata files used shared paths before 0.4.1.
    # Remove them when repackaging an old build so they cannot still collide.
    for name in ("README.txt", "VRM2Skyrim-settings.json"):
        (mod / name).unlink(missing_ok=True)
    archive = output / f"{settings.mod_id}-VRM2Skyrim-{VERSION}.zip"
    fitted_files = None
    if settings.fitting_enabled:
        fitting = json.loads((output/'armor-fitting.json').read_text())
        fitted_files = {i['file'] for i in fitting['equipment']}
        fitted_files |= {name.replace('_1.nif', '_0.nif') for name in list(fitted_files)}
    if settings.localizations:
        from mod_localization import package_fomod
        package_fomod(output, settings, archive, fitted_files=fitted_files)
    else:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as target:
            for path in sorted(mod.rglob("*")):
                if fitted_files is not None and path.name.startswith('fitted_') and path.suffix.lower() == '.nif' and path.name not in fitted_files:
                    continue
                if path.is_file():
                    target.write(path, path.relative_to(mod).as_posix())
    with zipfile.ZipFile(archive) as source:
        if source.testzip() is not None:
            raise RuntimeError("ZIP CRC validation failed")
        manifest = {name: hashlib.sha256(source.read(name)).hexdigest() for name in source.namelist()}
    (output / "package-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
    logging.info("MOD ZIP ready: %s", archive)
    return archive


def validate_physics(settings, report):
    """Refuse a physics mesh selection made on another VRM; node IDs never carry over between files."""
    if not settings.physics_enabled or not settings.physics_nodes:
        return
    # The wizard records the VRM the selection was made on; settings saved before
    # that field existed only carry the wardrobe's fingerprint.
    owner = settings.physics_source_sha256 or settings.appearance_source_sha256
    if owner not in ('', report['sha256']):
        raise ValueError('物理演算のメッシュ選択は別のVRM用です。対象を選び直してください。')
    stuck = unswayable_nodes(settings) & set(settings.physics_nodes)
    if stuck:
        names = ', '.join(p['name'] for p in report['parts'] if p['node'] in stuck)
        raise ValueError(f'{names} は「身体」に分類したままでは揺らせません。分類を変えるか、揺らすメッシュから外してください。')


def prepare_source(source, output, settings):
    """Validate and persist source metadata shared by conversion and previews."""
    report = inspect(source)
    if settings.fitting_enabled and not settings.appearance_heads:
        fixed = set(settings.appearance_parts.get('fixed', []))
        face = [p['node'] for p in report['parts'] if p['node'] in fixed and
                (any(word in p['name'].lower() for word in ('face', 'head', 'eye', 'mouth')) or
                 any(any(word in m.lower() for word in ('face', 'eyelash', 'eyebrow')) for m in p['materials']))
                and 'hair' not in p['name'].lower()]
        hair = [p['node'] for p in report['parts'] if p['node'] in fixed and p['node'] not in face and
                ('hair' in p['name'].lower() or any('hair' in m.lower() for m in p['materials']))]
        settings.appearance_heads = {'face': face, 'hair': hair}
        if not face:
            raise ValueError('頭装備を合わせるため、顔のメッシュを分類してください')
    if settings.physics_enabled:
        validate_physics(settings, report)
        settings.appearance_source_sha256 = report['sha256']
    settings.save(output / 'settings.json')
    from wardrobe import validate_source
    validate_source(settings, report)
    (output / "source.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return report


def convert_appearance(source, game, blender, output, settings, progress):
    """Build the shared avatar geometry/textures without NPC or MOD packaging."""
    progress("骨格・モデルの変換")
    skeleton = references(Path(game) / "Data", settings.sex)
    (output / "references.json").write_text(json.dumps({"root": str(skeleton.parents[4])}), encoding="utf8")
    run_blender(blender, "convert_blender.py", ["--source", source, "--output", output, "--skeleton", skeleton], output, "Convert model")
    progress("テクスチャの変換")
    convert_textures(output)


def convert(source, game, blender, output, settings, progress=None, weapon_glbs=None, voice_audio=None, localized_voice_audio=None):
    """weapon_glbs: one GLB per settings.original_weapons entry, in its order (weapon_mode 'original' only)."""
    def stage(name):
        logging.info("Stage: %s", name)
        run['stage'] = name
        if progress:
            progress(name)

    checks = doctor(game, blender)
    if not all(checks.values()):
        raise FileNotFoundError(f"Missing prerequisites: {[key for key, value in checks.items() if not value]}")
    output, source = Path(output).resolve(), Path(source).resolve()
    if not source.is_file() or source.suffix.lower() != ".vrm":
        raise ValueError("Select a local .vrm file")
    if source.is_relative_to(output):
        raise ValueError("Output cannot contain the original input VRM")
    if output.exists() and any(output.iterdir()):
        raise ValueError("Use an empty output folder; previous builds are retained")
    weapon_glbs = list(weapon_glbs or [])
    if settings.weapon_mode == 'original' and len(weapon_glbs) != len(settings.original_weapons):
        if not weapon_glbs:
            raise ValueError("オリジナル武器のGLBを指定してください")
        raise ValueError(f'オリジナル武器のGLB (--weapon-glb) を、設定の武器の数 ({len(settings.original_weapons)}) と同じ数だけ、'
                         f'同じ順に指定してください (指定は {len(weapon_glbs)} 個)')
    if settings.weapon_mode != 'original' and weapon_glbs:
        raise ValueError('オリジナル武器のGLB (--weapon-glb) は、weapon_mode が "original" の設定でだけ使います')
    output.mkdir(parents=True, exist_ok=True)
    run = {"version": VERSION, "state": "converting", "game_verified": False}
    try:
        stage("入力と設定の検査")
        report = prepare_source(source, output, settings)
        run["source_sha256"] = report["sha256"]
        catalog = GameCatalog(Path(game) / "Data")
        catalog.validate_settings(settings)
        (output / "run.json").write_text(json.dumps(run, indent=2), encoding="utf8")
        convert_appearance(source, game, blender, output, settings, stage)
        if settings.head_switch_enabled:
            stage('顔・髪の表示切替モデル')
            run_blender(blender, 'head_variants_blender.py', ['--output', output], output, 'Head variants')
        if settings.fitting_enabled:
            stage("既存装備の体型合わせと身体部位の分離")
            from armor_fitting import fit
            fit(output, Path(game) / "Data", blender)
        elif settings.skin_partition_enabled:
            from armor_fitting import fit
            stage('標準装備枠用の身体部位の分離')
            fit(output, Path(game)/'Data', blender, skin_only=True)
        if settings.skin_partition_enabled and any(g['slot'] in (32, 33, 34, 37, 38) for g in settings.appearance_parts['garments']):
            stage('衣服に元の身体を保持')
            run_blender(blender, 'standard_clothing_blender.py', ['--output', output], output, 'Standard clothing')
        if settings.physics_enabled:
            stage('FSMPの髪・布物理設定')
            from fsmp import build_physics
            build_physics(output)
        if settings.sitting_enabled:
            stage('着座時の高さ補正')
            from seating import prepare
            prepare(output, Path(game) / 'Data', settings)
        if settings.weapon_mode == 'original':
            from weapon import convert_weapon
            run["weapon_sha256"] = []
            for index, glb in enumerate(weapon_glbs):
                stage("オリジナル武器のモデル" if len(weapon_glbs) == 1 else f"オリジナル武器 {index + 1} のモデル")
                run["weapon_sha256"].append(convert_weapon(glb, Path(game) / "Data", blender, output, settings,
                                                           catalog, index=index)["source"]["sha256"])
        stage("フォロワーと初期配置の作成")
        build_npc(Path(game) / "Data", output, settings, catalog, voice_audio=voice_audio,
                  localized_voice_audio=localized_voice_audio)
        from head_visibility import write_head_assets
        write_head_assets(output, settings)
        if settings.toon_enabled:
            stage('VRM専用トゥーン材質')
            from toon import prepare_materials
            prepare_materials(output)
        if settings.fitting_enabled:
            stage('SkyPatcherの防具登録設定')
            from skypatcher import write_registration
            write_registration(output)
        stage("出力の読み戻し検査")
        from validate import validate
        from verify_animation import verify_animation
        validation = validate(output, game_data=Path(game) / "Data")
        if validation["total_triangles"] != report["total_triangles"]:
            raise RuntimeError("Conversion did not preserve all source triangles")
        verify_animation(output)
        if settings.fitting_enabled:
            from armor_validation import validate_fitting
            validate_fitting(output)
            from outfit_edits import export_kit
            export_kit(output)
        if settings.render_previews:
            for animation in ("original", "rest", "walk", "attack"):
                stage("プレビュー: " + animation)
                run_blender(blender, "render_blender.py", ["--output", output, "--animation", animation], output, "Render " + animation)
            if settings.weapon_mode == 'original':
                stage("プレビュー: sheathed")
                run_blender(blender, "render_blender.py", ["--output", output, "--animation", "sheathed"], output, "Render sheathed")
            if settings.armor_support:
                for animation in ("rest", "walk", "attack"):
                    stage("下着状態のプレビュー: " + animation)
                    run_blender(blender, "render_blender.py", ["--output", output, "--animation", animation, "--wardrobe", "underwear"], output, "Render underwear " + animation)
                if len(settings.appearance_parts["garments"]) > 1:
                    for garment in settings.appearance_parts["garments"]:
                        stage("衣服の分離プレビュー: " + garment["name"])
                        run_blender(blender, "render_blender.py", ["--output", output, "--wardrobe", "without:" + garment["id"]], output, "Render without " + garment["id"])
            if settings.fitting_enabled:
                for animation in ("rest", "walk", "attack"):
                    stage("装備した姿のプレビュー: " + animation)
                    run_blender(blender, "render_blender.py", ["--output", output, "--animation", animation, "--wardrobe", "armor:all"], output, "Render armor " + animation)
        stage("MOD ZIPの作成")
        archive = package(output, settings)
        if hashlib.sha256(source.read_bytes()).hexdigest() != report["sha256"]:
            raise RuntimeError("Original VRM changed")
        if [hashlib.sha256(Path(glb).read_bytes()).hexdigest() for glb in weapon_glbs] != run.get("weapon_sha256", []):
            raise RuntimeError("Original weapon GLB changed")
        run.update(state="offline_verified", zip=str(archive), zip_sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
        stage("変換完了")
        return archive
    except Exception as error:
        run.update(state="failed", error=str(error))
        log = output/'failure.log'
        log.write_text(traceback.format_exc(), encoding='utf8')
        run['failure_log'] = str(log)
        raise
    finally:
        (output / "run.json").write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf8")


def main():
    sys.stdout.reconfigure(encoding="utf8")
    sys.stderr.reconfigure(encoding="utf8")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Create a Skyrim SE follower MOD from a humanoid VRM")
    parser.add_argument("source", nargs="?", type=Path)
    parser.add_argument("--game", type=Path, default=find_game())
    parser.add_argument("--blender", type=Path, default=find_blender())
    parser.add_argument("--output", type=Path)
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--weapon-glb", type=Path, action="append",
                        help="GLB for settings with weapon_mode=original; once per original_weapons entry, in order")
    parser.add_argument("--doctor", action="store_true")
    args = parser.parse_args()
    if args.doctor:
        checks = doctor(args.game, args.blender)
        print(json.dumps(checks, indent=2))
        return 0 if all(checks.values()) else 1
    if not args.source:
        parser.error("A VRM source is required. Launch wizard.py for guided conversion.")
    settings = FollowerSettings.load(args.settings) if args.settings else FollowerSettings(
        npc_name=args.source.stem, mod_name=args.source.stem + "Follower")
    output = args.output or ROOT / "build" / (settings.mod_id + "_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    archive = convert(args.source, args.game, args.blender, output, settings, weapon_glbs=args.weapon_glb)
    print(f"ZIP: {archive}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        logging.exception("Conversion stopped")
        sys.exit(1)
