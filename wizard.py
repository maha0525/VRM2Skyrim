"""A local browser wizard; VRM data and game assets remain on this computer."""
import argparse
import errno
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hashlib
import logging
import mimetypes
import socket
import struct
import sys
from pathlib import Path
import threading
from urllib.parse import parse_qs, unquote, urlparse
import uuid
import webbrowser

from converter import ROOT, convert, doctor, run_blender, validate_physics
from environment import find_blender, find_game
from game_catalog import GameCatalog
from inspect_vrm import inspect
from settings import FollowerSettings, VERSION
from toon import BOTTLED_SHADERS_RELEASE, SHIPPED_SHADER, SUPPORTED_COMPOSITE, SUPPORTED_LIGHTING, shipped_adapter
from wardrobe import validate_source


def source_fingerprint():
    paths = sorted(ROOT.glob('*.py')) + sorted((ROOT/'web').glob('*'))
    digest = hashlib.sha256()
    for path in paths:
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


BOOT_FINGERPRINT = source_fingerprint()


class WizardHTTPServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR can report success while requests reach an old
    # listener. SO_EXCLUSIVEADDRUSE excludes reusable same-address listeners.
    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(app, port):
    handler = handler_for(app)
    try:
        # Windows permits a specific-address bind beside some legacy wildcard
        # SO_REUSEADDR listeners even with SO_EXCLUSIVEADDRUSE. Detect those
        # before binding; do not issue an HTTP request to the other app.
        if port and port_is_listening(port):
            raise OSError(errno.EADDRINUSE, 'A listener already responds on this port')
        return WizardHTTPServer(('127.0.0.1', port), handler)
    except OSError as error:
        # Windows reports an exclusive-address collision as either of these.
        if port == 0 or (error.errno not in (errno.EADDRINUSE, errno.EACCES)
                         and getattr(error, 'winerror', None) not in (10048, 10013)):
            raise
        server = WizardHTTPServer(('127.0.0.1', 0), handler)
        logging.warning('Port %s is occupied or unavailable (%s). '
                        'Opening this wizard at http://127.0.0.1:%s; existing processes are unchanged.',
                        port, error, server.server_address[1])
        return server


def port_is_listening(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.25):
            return True
    except ConnectionRefusedError:
        return False
    except TimeoutError:
        # Windows can delay connection-refused notifications past this probe.
        # A timeout is not evidence of a listener; exclusive bind decides next.
        return False


def armor_environment(game):
    from skypatcher import installation_status
    return installation_status(Path(game)/'Data') if game else None


def toon_shader_status(game):
    """The shipped shader ZIP and the Community Shaders shaders in the game folder.

    Compares <game>/Data/Shaders/Lighting.hlsl and DeferredCompositeCS.hlsl:
    `state` is 'original' (Bottled Shaders 2.0.7, ZIP not installed yet),
    'installed' (the shipped ZIP's patched files), 'unchecked' (neither file is
    there; MO2 keeps them in its own mods folder) or 'other'. The wizard only
    warns; toon shading stays selectable.
    """
    adapter = shipped_adapter()
    names = ('Lighting.hlsl', 'DeferredCompositeCS.hlsl')
    paths = [Path(game)/'Data/Shaders'/name for name in names] if game else []
    if not paths or not any(path.is_file() for path in paths):
        state = 'unchecked'
    else:
        hashes = tuple(hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None for path in paths)
        patched = adapter and (adapter['patched_lighting_sha256'], adapter['patched_composite_sha256'])
        state = ('original' if hashes == (SUPPORTED_LIGHTING, SUPPORTED_COMPOSITE) else
                 'installed' if hashes == patched else 'other')
    return {'archive': SHIPPED_SHADER.name, 'available': adapter is not None,
            'release': BOTTLED_SHADERS_RELEASE, 'state': state}


class WizardApplication:
    def __init__(self, workspace=None):
        self.workspace = Path(workspace or ROOT / "build/wizard").resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.sources = {}
        self.source_reports = {}
        self.weapons = {}  # weapon_id -> {'path', 'report'}; the path never enters settings
        self.weapon_bases = {}
        self.voice_audio = {}  # audio_id -> {'filename', 'path'}; never shared or restored across sessions
        self.jobs = {}
        self.catalogs = {}
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=1)
        for path in self.workspace.glob('*/wizard-job.json'):
            try:
                job = json.loads(path.read_text(encoding='utf8'))
                uuid.UUID(hex=job['id'])
                if (job['status'] == 'complete' and Path(job['output']).resolve() == path.parent and
                        Path(job['archive']).name == job['archive'] and (path.parent/job['archive']).is_file()):
                    self.jobs[job['id']] = job
            except (ValueError, OSError, KeyError, TypeError):
                logging.warning('Could not restore completed wizard result: %s', path)

    def remember_job(self, job):
        output = Path(job['output']).resolve()
        if output.parent != self.workspace:
            raise ValueError('Completed output is outside the wizard workspace')
        (output/'wizard-job.json').write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf8')

    @staticmethod
    def master(game):
        path = Path(game).resolve() / 'Data/Skyrim.esm'
        if not path.is_file():
            raise ValueError('Skyrim.esmが見つかりません。Skyrim Special Editionのフォルダを確認してください: ' + str(path.parent))
        return path

    def catalog(self, game):
        path = Path(game).resolve() / "Data"
        key = (str(path), self.master(game).stat().st_mtime_ns)
        if key not in self.catalogs:
            self.catalogs[key] = GameCatalog(path)
        return self.catalogs[key]

    def upload(self, name, blob):
        if Path(name).suffix.lower() != ".vrm":
            raise ValueError("VRMファイルを選んでください")
        source_id = uuid.uuid4().hex
        path = self.workspace / "inputs" / (source_id + ".vrm")
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(blob)
        report = inspect(path)
        self.sources[source_id] = path
        self.source_reports[source_id] = report
        return {"source_id": source_id, "filename": Path(name).name,
                "triangles": report["total_triangles"], "mesh_count": len(report["parts"]),
                "parts": report["parts"], "sha256": report["sha256"],
                "suggested_name": report.get("vrm_meta", {}).get("name") or report.get("vrm_meta", {}).get("title") or Path(name).stem,
                "has_morphs": any(mesh["morphs"] for mesh in report["meshes"])}

    def upload_weapon(self, name, blob):
        if Path(name).suffix.lower() != '.glb':
            raise ValueError('GLBファイルを選んでください')
        from weapon import inspect_glb
        weapon_id = uuid.uuid4().hex
        path = self.workspace / 'inputs' / (weapon_id + '.glb')
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(blob)
        try:
            report = inspect_glb(path)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, struct.error) as error:
            path.unlink(missing_ok=True)
            raise ValueError('GLBを読み込めませんでした: ' + str(error)) from error
        self.weapons[weapon_id] = {'path': path, 'report': report}
        return {'weapon_id': weapon_id, 'filename': Path(name).name, **{k: report[k] for k in (
            'sha256', 'triangles', 'vertices', 'materials', 'extensions')}}

    def weapon_sources(self, request, settings):
        """Uploaded GLBs of original-weapon settings: request weapon_ids, one per original_weapons
        entry in its order; None in official mode."""
        if settings.weapon_mode != 'original':
            return None
        ids = request.get('weapon_ids')
        if not isinstance(ids, list):
            ids = []
        paths = []
        for index, original in enumerate(settings.original_weapons):
            weapon = self.weapons.get(ids[index]) if index < len(ids) and isinstance(ids[index], str) else None
            if weapon is None:
                raise ValueError(f'オリジナル武器 {index + 1} のGLBを選んでください')
            if weapon['report']['sha256'] != original['sha256']:
                raise ValueError(f'オリジナル武器 {index + 1} に選んだGLBは、設定に保存したものと別のファイルです。'
                                 '設定したときと同じGLBを選んでください')
            paths.append(weapon['path'])
        if len(ids) != len(paths):
            raise ValueError('Send one weapon_ids entry per original weapon')
        return paths

    def weapon_base(self, game, base):
        data = Path(game).resolve() / 'Data'
        key = (str(data), self.master(game).stat().st_mtime_ns, base)
        if key not in self.weapon_bases:
            from weapon_preview import base_dimensions
            self.weapon_bases[key] = base_dimensions(self.workspace, data, self.catalog(game), base)
        return self.weapon_bases[key]

    def upload_voice_audio(self, name, blob):
        fname = Path(name).name
        if Path(fname).suffix.lower() not in {".wav", ".ogg", ".mp3", ".flac", ".m4a"}:
            raise ValueError("音声ファイル（.wav / .ogg / .mp3 / .flac / .m4a）を選んでください")
        dest_dir = self.workspace / "voice-inputs"
        dest_dir.mkdir(exist_ok=True)
        audio_id = uuid.uuid4().hex
        path = dest_dir / f"{audio_id[:12]}_{fname}"
        path.write_bytes(blob)
        with self.lock:
            self.voice_audio[audio_id] = {"filename": fname, "path": path}
        return {"audio_id": audio_id, "filename": fname, "size": len(blob)}

    def upload_voice_zip(self, blob):
        import io
        import zipfile
        allowed = {".wav", ".ogg", ".mp3", ".flac", ".m4a"}
        dest_dir = self.workspace / "voice-inputs"
        dest_dir.mkdir(exist_ok=True)
        added = []
        audio_ids = {}
        replaced_paths = []
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                fname = Path(info.filename).name
                if not fname or fname.startswith(".") or Path(fname).suffix.lower() not in allowed:
                    continue
                data = zf.read(info)
                audio_id = uuid.uuid4().hex
                path = dest_dir / f"{audio_id[:12]}_{fname}"
                path.write_bytes(data)
                key = fname.lower()
                with self.lock:
                    prev_id = audio_ids.get(key)
                    if prev_id:
                        prev = self.voice_audio.pop(prev_id, None)
                        if prev is not None:
                            replaced_paths.append(prev["path"])
                    self.voice_audio[audio_id] = {"filename": fname, "path": path}
                    audio_ids[key] = audio_id
                added.append(fname)
        for old_path in replaced_paths:
            old_path.unlink(missing_ok=True)
        if not added:
            raise ValueError("ZIP内に音声ファイル（.wav / .ogg / .mp3）が見つかりませんでした")
        return {"added": sorted(added), "count": len(added), "audio_ids": audio_ids}

    def release_voice_audio(self, audio_ids):
        if not isinstance(audio_ids, list) or any(not isinstance(aid, str) for aid in audio_ids):
            raise ValueError("Invalid audio_ids")
        paths = []
        with self.lock:
            busy = any(job["status"] in ("queued", "running") for job in self.jobs.values())
            for aid in audio_ids:
                entry = self.voice_audio.pop(aid, None)
                if entry is not None:
                    paths.append(entry["path"])
        if not busy:
            for path in paths:
                path.unlink(missing_ok=True)
        return {"released": len(paths)}

    def voice_sources(self, request, settings):
        """Uploaded voice audio files explicitly selected by this wizard session."""
        if settings.voice_mode != "custom":
            return None
        raw = request.get("voice_audio_ids")
        if not raw:
            return {}
        if not isinstance(raw, dict):
            raise ValueError("Invalid voice_audio_ids")
        resolved = {}
        with self.lock:
            for key, audio_id in raw.items():
                if not isinstance(key, str) or not isinstance(audio_id, str):
                    raise ValueError("Invalid voice_audio_ids entry")
                entry = self.voice_audio.get(audio_id)
                if entry is None or not entry["path"].is_file():
                    raise ValueError(f"アップロード済みの音声が見つかりません（{key}）。音声ファイルを読み込み直してください。")
                resolved[key.lower()] = entry["path"]
        return resolved

    def localized_voice_sources(self, request, settings):
        """Per-language uploaded voice audio overrides ({lang: {filename_lower: Path}})."""
        if settings.voice_mode != "custom" or not settings.localizations:
            return {}
        raw = request.get("localized_voice_audio_ids")
        if not raw:
            return {}
        if not isinstance(raw, dict):
            raise ValueError("Invalid localized_voice_audio_ids")
        resolved = {}
        with self.lock:
            for lang, mapping in raw.items():
                if lang not in settings.localizations:
                    continue
                if not isinstance(mapping, dict):
                    raise ValueError(f"Invalid localized_voice_audio_ids entry for {lang}")
                lang_map = {}
                for key, audio_id in mapping.items():
                    if not isinstance(key, str) or not isinstance(audio_id, str):
                        raise ValueError(f"Invalid localized_voice_audio_ids item for {lang}")
                    entry = self.voice_audio.get(audio_id)
                    if entry is None or not entry["path"].is_file():
                        raise ValueError(f"アップロード済みの音声が見つかりません（{lang}/{key}）。音声ファイルを読み込み直してください。")
                    lang_map[key.lower()] = entry["path"]
                if lang_map:
                    resolved[lang] = lang_map
        return resolved

    def voice_scenes(self, game, base_voice="FemaleEvenToned"):
        from custom_voice import VOICE_SCENES, extract_sample_lines, voice_tools_status
        game_path = Path(game) if game else None
        samples = extract_sample_lines(game_path / "Data", base_voice) if game_path and (game_path / "Data/Skyrim.esm").is_file() else {}
        scenes = [{
            "id": s["id"],
            "tier": s["tier"],
            "group": s["group"],
            "label_ja": s["label_ja"],
            "label_en": s["label_en"],
            "context_ja": s["context_ja"],
            "context_en": s["context_en"],
            "samples": samples.get(s["id"], {"ja": s.get("default_lines_ja", []), "en": []}),
        } for s in VOICE_SCENES]
        defaults = {}
        for s in VOICE_SCENES:
            if s["tier"] == "optional":
                continue
            sample_ja = samples.get(s["id"], {}).get("ja") or s.get("default_lines_ja") or []
            if sample_ja:
                defaults[s["id"]] = [{"id": f"{i + 1:02d}", "text": txt} for i, txt in enumerate(sample_ja[:2])]
        return {
            "scenes": scenes,
            "defaults": defaults,
            "tools": voice_tools_status(game_path),
        }

    def start(self, request):
        source = self.sources.get(request.get("source_id"))
        if source is None:
            raise ValueError("先にVRMを選択してください")
        settings = FollowerSettings.from_dict(request["settings"])
        validate_source(settings, self.source_reports[request["source_id"]])
        validate_physics(settings, self.source_reports[request["source_id"]])
        game, blender = Path(request["game"]), Path(request["blender"])
        self.catalog(game).validate_settings(settings)
        if settings.voice_mode == "custom":
            from custom_voice import validate_custom_voice_settings
            validate_custom_voice_settings(settings)
        weapon_glbs = self.weapon_sources(request, settings)
        voice_audio = self.voice_sources(request, settings)
        localized_voice_audio = self.localized_voice_sources(request, settings)
        checks = doctor(game, blender)
        if not all(checks.values()):
            raise ValueError("必要な環境が未設定です: " + ", ".join(key for key, value in checks.items() if not value))
        with self.lock:
            running = [job for job in self.jobs.values() if job["status"] in ("queued", "running")]
            # Previews and edits run the same Blender steps over shared caches; one job at a time.
            if running and running[0].get('kind'):
                raise ValueError('プレビューまたは装備の編集を処理中です。完了してから変換してください')
            if running:
                raise ValueError("変換中です。完了してから次のモデルを変換してください")
            job_id = uuid.uuid4().hex
            output = self.workspace / f"{settings.mod_id}_{datetime.now():%Y%m%d_%H%M%S}_{job_id[:8]}"
            job = {"id": job_id, "status": "queued", "stage": "準備中", "output": str(output),
                   "npc_name": settings.npc_name, "plugin_name": settings.plugin_name, "events": []}
            job["armor_support"] = settings.armor_support
            job["garments"] = [{"id": g["id"], "name": g["name"]} for g in settings.appearance_parts.get("garments", [])] if settings.armor_support else []
            job["weapon_mode"] = settings.weapon_mode
            job["toon_enabled"] = settings.toon_enabled
            job["languages"] = [settings.mod_language, *settings.localizations.keys()]
            self.jobs[job_id] = job
        self.executor.submit(self._run, job, source, game, blender, output, settings, weapon_glbs, voice_audio, localized_voice_audio)
        return {"job_id": job_id}

    def start_weapon_preview(self, request):
        source_id = request.get('source_id')
        if source_id not in self.sources:
            raise ValueError('先にVRMを選択してください')
        settings = FollowerSettings.from_dict(request['settings'])
        if settings.weapon_mode != 'original':
            raise ValueError('オリジナル武器を選んでください')
        # The wizard previews one weapon card at a time: settings carry that weapon alone.
        if len(settings.original_weapons) != 1:
            raise ValueError('Preview one original weapon at a time')
        validate_source(settings, self.source_reports[source_id])
        glb = self.weapon_sources(request, settings)[0]
        game, blender = Path(request['game']), Path(request['blender'])
        catalog = self.catalog(game)
        weapon = settings.original_weapons[0]
        if catalog.original_weapon_kind(catalog.require(weapon['base'], b'WEAP')) != weapon['kind']:
            raise ValueError(f"Original weapon base {weapon['base']} is not a playable Skyrim.esm {weapon['kind']}")
        with self.lock:
            if any(j['status'] in ('queued', 'running') for j in self.jobs.values()):
                raise ValueError('変換・プレビューの完了を待ってください')
            job_id = uuid.uuid4().hex
            job = dict(id=job_id, kind='weapon_preview', status='queued', output=str(self.workspace/'weapon-preview-cache'),
                       stage='武器のプレビューを準備しています…', events=[])
            self.jobs[job_id] = job
        self.executor.submit(self._run_weapon_preview, job, self.sources[source_id], glb, game, blender, settings, catalog)
        return {'job_id': job_id}

    def _run_weapon_preview(self, job, source, glb, game, blender, settings, catalog):
        job['status'] = 'running'
        try:
            from weapon_preview import preview

            def progress(stage):
                with self.lock:
                    job['stage'] = stage
                logging.info('Weapon preview stage: %s', stage)

            result = preview(self.workspace, source, glb, game, blender, settings, catalog, progress)
            with self.lock:
                job.update(result, status='complete', stage='武器のプレビューを更新しました')
        except Exception as error:
            logging.exception('Weapon preview failed')
            with self.lock:
                job.update(status='failed', error=str(error))

    def start_preview(self, request):
        source_id = request.get("source_id")
        source = self.sources.get(source_id)
        if source is None:
            raise ValueError("先にVRMを選択してください")
        settings = FollowerSettings.from_dict(request["settings"])
        if not settings.armor_support:
            raise ValueError("衣服の分離を有効にしてください")
        validate_source(settings, self.source_reports[source_id])
        blender = Path(request["blender"])
        if not blender.is_file():
            raise ValueError("Blenderの実行ファイルを確認してください")
        wardrobe = request.get("wardrobe", "all")
        valid = {"all", "underwear"} | {"without:" + g["id"] for g in settings.appearance_parts["garments"]}
        if wardrobe not in valid:
            raise ValueError("Unknown preview wardrobe")
        with self.lock:
            if any(job["status"] in ("queued", "running") for job in self.jobs.values()):
                raise ValueError("変換・プレビューの完了を待ってください")
            job_id = uuid.uuid4().hex
            output = self.workspace / "classification" / job_id
            job = {"id": job_id, "kind": "source_preview", "status": "queued", "output": str(output),
                   "stage": "分類を描画中", "events": []}
            self.jobs[job_id] = job
        self.executor.submit(self._run_preview, job, source, blender, output, settings, wardrobe)
        return {"job_id": job_id}

    def start_edit(self, job_id, mesh_key, blob, blender):
        original = self.snapshot(job_id)
        if original.get('armor_patch') and original.get('armor_registration') != 'skypatcher':
            raise ValueError('これは旧式パッチを使う変換結果です。SkyPatcher方式へ移行するには、このフォロワーを再出力してください。')
        if original['status'] != 'complete' or mesh_key not in {i['key'] for i in original.get('edit_meshes', [])}:
            raise ValueError('変換済みの装備を選んでください')
        with self.lock:
            if any(job['status'] in ('queued', 'running') for job in self.jobs.values()):
                raise ValueError('変換・編集の完了を待ってください')
            handle = uuid.uuid4().hex
            path = self.workspace/'edits'/(handle+'.nif')
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(blob)
            job = {**original, 'id': handle, 'kind': 'equipment_edit', 'status': 'queued', 'stage': '仕上げた装備を取り込み中', 'events': []}
            self.jobs[handle] = job
        self.executor.submit(self._run_edit, job, mesh_key, path, Path(blender))
        return {'job_id': handle}

    def start_head_preview(self, request):
        source_id = request.get('source_id')
        if source_id not in self.sources:
            raise ValueError('先にVRMを選択してください')
        settings = FollowerSettings.from_dict(request['settings'])
        if not settings.armor_support:
            raise ValueError('衣服・防具の対応を有効にしてください')
        validate_source(settings, self.source_reports[source_id])
        from official_catalog import OfficialCatalog
        catalog = OfficialCatalog(Path(request['game'])/'Data')
        armor = catalog.require(request['armor'], b'ARMO')
        addons = catalog.addon_records(armor, settings.sex)
        from armor_catalog import slot_mask
        if not any(slot_mask(a) & 0x3803 for a in addons):
            raise ValueError('プレビューする頭装備を選んでください')
        policy = request.get('policy', {})
        if set(policy) != {'hide_face', 'hide_hair'} or any(type(v) is not bool for v in policy.values()):
            raise ValueError('Invalid preview visibility')
        settings.fit_mode = 'selected'
        settings.fit_armors = [catalog.key(armor)]
        key = uuid.uuid4().hex
        output = self.workspace/'head-previews'/key
        with self.lock:
            if any(j['status'] in ('queued', 'running') for j in self.jobs.values()):
                raise ValueError('変換・プレビューの完了を待ってください')
            job_id = uuid.uuid4().hex
            job = dict(id=job_id, kind='head_preview', status='queued', output=str(output),
                       stage='頭装備を体型へ合わせています', events=[])
            self.jobs[job_id] = job
        self.executor.submit(self._run_head_preview, job, self.sources[source_id], Path(request['game']),
                             Path(request['blender']), settings, policy)
        return {'job_id': job_id}

    def _run_head_preview(self, job, source, game, blender, settings, policy):
        job['status'] = 'running'
        try:
            from head_preview import preview

            def progress(stage):
                with self.lock:
                    job['stage'] = stage
                logging.info('Head preview stage: %s', stage)

            result = preview(self.workspace, source, game, blender, settings, settings.fit_armors[0], policy, progress)
            with self.lock:
                job.update(result, status='complete', stage='頭装備のプレビューを更新しました')
        except Exception as error:
            logging.exception('Headgear preview failed')
            with self.lock:
                job.update(status='failed', error=str(error))

    def _run_edit(self, job, mesh_key, path, blender):
        job['status'] = 'running'
        try:
            from outfit_edits import apply_edit
            output = Path(job['output'])
            archive = apply_edit(output, mesh_key, path, blender)
            with self.lock:
                job.update(status='complete', archive=archive.name, stage='仕上げた装備をMODへ反映しました')
            self.remember_job(job)
        except Exception as error:
            logging.exception('Equipment finishing import failed')
            with self.lock:
                job.update(status='failed', error=str(error))

    def _run_preview(self, job, source, blender, output, settings, wardrobe):
        job["status"] = "running"
        try:
            output.mkdir(parents=True)
            settings.save(output / "settings.json")
            run_blender(blender, "render_source.py", ["--source", source, "--output", output, "--wardrobe", wardrobe], output, "Source classification")
            with self.lock:
                job.update(status="complete", previews=["front.png", "back.png"])
        except Exception as error:
            logging.exception("Classification preview failed")
            with self.lock:
                job.update(status="failed", error=str(error))

    def _run(self, job, source, game, blender, output, settings, weapon_glbs=None, voice_audio=None, localized_voice_audio=None):
        job["status"] = "running"

        def progress(name):
            with self.lock:
                job["stage"] = name
                job["events"].append(name)

        try:
            kwargs = {"weapon_glbs": weapon_glbs}
            if settings.voice_mode == "custom":
                kwargs["voice_audio"] = voice_audio
                if localized_voice_audio:
                    kwargs["localized_voice_audio"] = localized_voice_audio
            archive = convert(source, game, blender, output, settings, progress, **kwargs)
            with self.lock:
                job.update(status="complete", archive=archive.name,
                           previews=sorted(path.relative_to(output).as_posix() for path in (output / "previews").glob("*.png")),
                           game_verified=False)
                if settings.fitting_enabled:
                    job["armor_registration"] = "skypatcher"
                    fitting = json.loads((output/'armor-fitting.json').read_text(encoding='utf8'))
                    job['fit_armors'] = list(dict.fromkeys(i['editor_id'] for i in fitting['equipment']))
                    job['edit_kit'] = 'OutfitStudio-EditKit.zip'
                    job['edit_meshes'] = list({i['source_key']: {'key': i['source_key'], 'name': i['editor_id']}
                                              for i in fitting['equipment']}.values())
            self.remember_job(job)
        except Exception as error:
            logging.exception("Wizard conversion failed")
            with self.lock:
                job.update(status="failed", error=str(error))

    def snapshot(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise ValueError("変換ジョブが見つかりません")
            return dict(self.jobs[job_id])

    def close(self):
        self.executor.shutdown(wait=True)
        with self.lock:
            entries = list(self.voice_audio.values())
            self.voice_audio.clear()
        for entry in entries:
            entry["path"].unlink(missing_ok=True)


def handler_for(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, message, *args):
            logging.debug(message, *args)

        def trusted(self):
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if self.headers.get("Host") not in hosts:
                raise ValueError("Invalid Host")
            origin = self.headers.get("Origin")
            if origin and origin not in {"http://" + host for host in hosts}:
                raise ValueError("Invalid Origin")

        def reply(self, value, status=200):
            blob = json.dumps(value, ensure_ascii=False).encode("utf8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(blob)

        def file(self, path, attachment=False):
            blob = path.read_bytes()
            if path.resolve() == (ROOT / 'web/index.html').resolve():
                # One version source for the startup banner, API and page.
                # Source fingerprints still reject a server left alive during
                # an update; the HTML must not need a second manual version bump.
                blob = blob.replace(b'__CONVERTER_VERSION__', VERSION.encode('utf8'))
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if attachment:
                self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
            self.end_headers()
            self.wfile.write(blob)

        def do_GET(self):
            try:
                self.trusted()
                url = urlparse(self.path)
                if url.path == "/api/environment":
                    return self.reply({"game": str(find_game() or ""), "blender": str(find_blender() or ""),
                                       "defaults": asdict(FollowerSettings()), "version": VERSION,
                                       "restart_required": source_fingerprint() != BOOT_FINGERPRINT,
                                        "armor_registration": armor_environment(find_game())})
                if url.path == '/api/jobs':
                    with app.lock:
                        return self.reply({'jobs': [dict(job) for job in app.jobs.values()
                                                   if job['status'] == 'complete' and job.get('plugin_name')]})
                if url.path == '/api/patch-status':
                    query = parse_qs(url.query)
                    job = app.snapshot(query.get('job', [''])[0])
                    from skypatcher import installation_status
                    return self.reply(installation_status(Path(query.get('game', [''])[0])/'Data', job.get('plugin_name'), job['output']))
                if url.path == '/api/toon-shader-status':
                    return self.reply(toon_shader_status(parse_qs(url.query).get('game', [''])[0]))
                if url.path == '/api/voice-scenes':
                    query = parse_qs(url.query)
                    return self.reply(app.voice_scenes(query.get('game', [''])[0], query.get('voice', ['FemaleEvenToned'])[0]))
                if url.path == '/api/toon-shader':
                    if not SHIPPED_SHADER.is_file():
                        return self.reply({'error': f'Toon shader ZIP not found: {SHIPPED_SHADER}'}, 404)
                    return self.file(SHIPPED_SHADER, attachment=True)
                if url.path.startswith("/api/jobs/"):
                    job_id = url.path.split("/")[3]
                    job = app.snapshot(job_id)
                    if url.path.endswith("/file"):
                        name = parse_qs(url.query).get("name", [""])[0]
                        output = Path(job["output"]).resolve()
                        path = (output / name).resolve()
                        if not path.is_relative_to(output) or path.suffix.lower() not in {".png", ".zip", ".json", ".log", ".txt"}:
                            raise ValueError("Invalid output file")
                        return self.file(path, attachment=path.suffix == ".zip")
                    return self.reply(job)
                relative = "index.html" if url.path == "/" else url.path.lstrip("/")
                root = (ROOT / "web").resolve()
                path = (root / unquote(relative)).resolve()
                if not path.is_relative_to(root):
                    raise ValueError("Invalid path")
                return self.file(path)
            except (ValueError, OSError, KeyError) as error:
                self.reply({"error": str(error)}, 400)

        def do_POST(self):
            try:
                self.trusted()
                if source_fingerprint() != BOOT_FINGERPRINT:
                    logging.warning('Wizard sources changed after startup; refusing mixed-version request')
                    return self.reply({'error': '更新を反映するため、ウィザードのターミナルで Ctrl+C を押し、Launch.cmd を開き直してください。',
                                       'restart_required': True}, 409)
                size = int(self.headers.get("Content-Length", "0"))
                limit = 512 * 1024 * 1024 if self.path in ('/api/source', '/api/equipment-edit', '/api/weapon-glb', '/api/voice-audio', '/api/voice-zip') else 1024 * 1024
                if not 0 < size <= limit:
                    raise ValueError("File/request exceeds size limit")
                blob = self.rfile.read(size)
                if len(blob) != size:
                    raise ValueError("Incomplete upload")
                if self.path == '/api/equipment-edit':
                    return self.reply(app.start_edit(self.headers.get('X-Job-Id'), self.headers.get('X-Mesh-Key'), blob,
                                                     unquote(self.headers.get('X-Blender', ''))), 202)
                if self.path == "/api/source":
                    return self.reply(app.upload(unquote(self.headers.get("X-Filename", "avatar.vrm")), blob))
                if self.path == '/api/weapon-glb':
                    return self.reply(app.upload_weapon(unquote(self.headers.get('X-Filename', 'weapon.glb')), blob))
                if self.path == '/api/voice-audio':
                    return self.reply(app.upload_voice_audio(unquote(self.headers.get('X-Filename', 'line.wav')), blob))
                if self.path == '/api/voice-zip':
                    return self.reply(app.upload_voice_zip(blob))
                request = json.loads(blob)
                if self.path == '/api/voice-release':
                    return self.reply(app.release_voice_audio(request.get('audio_ids', [])))
                if self.path == '/api/localization-prompt':
                    from mod_localization import build_source_translation_payload, build_translation_prompt
                    settings_dict = request.get('settings') or {}
                    source_lang = request.get('source_lang') or settings_dict.get('mod_language') or 'ja'
                    target_langs = request.get('target_langs') or []
                    ui_lang = request.get('ui_lang', 'ja')
                    return self.reply({
                        'prompt': build_translation_prompt(settings_dict, source_lang, target_langs, ui_lang=ui_lang),
                        'template': build_source_translation_payload(settings_dict),
                    })
                if self.path == '/api/voice-prompt':
                    from custom_voice import build_ai_prompt, extract_sample_lines
                    game_path = Path(request.get('game', '')) if request.get('game') else None
                    samples = extract_sample_lines(game_path / 'Data', request.get('voice', 'FemaleEvenToned')) if game_path and (game_path / 'Data/Skyrim.esm').is_file() else {}
                    prompt = build_ai_prompt(
                        request.get('npc_name', ''),
                        samples,
                        lang=request.get('lang', 'ja'),
                        sex=request.get('sex', 'female'),
                        style=request.get('style', ''),
                        pronouns=request.get('pronouns', ''),
                    )
                    return self.reply({'prompt': prompt})
                if self.path == "/api/catalog":
                    catalog = app.catalog(request["game"])
                    return self.reply({"choices": catalog.json_choices(request.get('sex', 'female')), "checks": doctor(request["game"], request["blender"])})
                if self.path == "/api/validate":
                    # Shouts are chosen (and removable) in STEP 04; earlier steps skip them (check_shouts).
                    values = request["settings"]
                    if not request.get('check_shouts', True):
                        values = {**values, 'shouts': []}
                    settings = FollowerSettings.from_dict(values)
                    if settings.armor_support or settings.physics_nodes:
                        source_id = request.get("source_id")
                        if source_id not in app.source_reports:
                            raise ValueError("先にVRMを選択してください")
                        if settings.armor_support:
                            validate_source(settings, app.source_reports[source_id])
                        validate_physics(settings, app.source_reports[source_id])
                    app.catalog(request["game"]).validate_settings(settings)
                    if request.get('check_voice', False) and settings.voice_mode == 'custom':
                        from custom_voice import validate_custom_voice_settings
                        validate_custom_voice_settings(settings)
                        app.voice_sources(request, settings)
                        app.localized_voice_sources(request, settings)
                    if request.get('check_weapon', True):  # the GLBs are chosen in STEP 03
                        app.weapon_sources(request, settings)
                    return self.reply({"settings": asdict(settings)})
                if self.path == '/api/weapon-base':
                    return self.reply(app.weapon_base(request['game'], request['base']))
                if self.path == '/api/weapon-preview':
                    return self.reply(app.start_weapon_preview(request), 202)
                if self.path == "/api/jobs":
                    return self.reply(app.start(request), 202)
                if self.path == "/api/appearance-preview":
                    return self.reply(app.start_preview(request), 202)
                if self.path == '/api/head-preview':
                    return self.reply(app.start_head_preview(request), 202)
                if self.path == "/api/armor-patch":
                    raise ValueError("共有防具パッチは廃止されました。体型合わせを使うフォロワーを再出力してください。")
                raise ValueError("Unknown API")
            except (ValueError, OSError, KeyError, TypeError, IndexError) as error:
                logging.info("Wizard request rejected: %s", error)
                self.reply({"error": str(error)}, 400)
    return Handler


def main():
    parser = argparse.ArgumentParser(description="VRM2Skyrim guided follower creation")
    parser.add_argument("--port", type=int, default=8768)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.info('Python runtime: %s (%s)', sys.executable, sys.version.split()[0])
    app = WizardApplication()
    server = None
    try:
        server = make_server(app, args.port)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        print(f"VRM2Skyrim {VERSION}: {url}\nCtrl+C to stop", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            server.server_close()
        app.close()


if __name__ == "__main__":
    main()
