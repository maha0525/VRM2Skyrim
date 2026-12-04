"""Multi-language follower MOD support: localized ESPs, per-language voice overrides, FOMOD packaging, and AI translation helpers."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
import zipfile

from localized_strings import load_table
from settings import VERSION

LOG = logging.getLogger(__name__)

LANGUAGE_ORDER = ("ja", "en", "zh-CN", "zh-TW")
SUPPORTED_LANGUAGES: dict[str, dict[str, str]] = {
    "ja": {
        "code": "ja",
        "bsa_lang": "japanese",
        "label": "日本語 (Japanese)",
        "native": "日本語",
        "name_en": "Japanese",
    },
    "en": {
        "code": "en",
        "bsa_lang": "english",
        "label": "English",
        "native": "English",
        "name_en": "English",
    },
    "zh-CN": {
        "code": "zh-CN",
        "bsa_lang": "chinese",
        "label": "简体中文 (Simplified Chinese)",
        "native": "简体中文",
        "name_en": "Simplified Chinese",
    },
    "zh-TW": {
        "code": "zh-TW",
        "bsa_lang": "chinese",
        "label": "繁體中文 (Traditional Chinese)",
        "native": "繁體中文",
        "name_en": "Traditional Chinese",
    },
}

DEFAULT_RECRUIT_PROMPTS: dict[str, str] = {
    "ja": "ついて来てくれ。手を貸してほしい",
    "en": "Follow me. I need your help.",
    "zh-CN": "跟着我。我需要你的帮助。",
    "zh-TW": "跟著我。我需要你的幫助。",
}

# Verified vanilla DialogueFollower prompts (Skyrim.esm + Skyrim - Interface.bsa)
# for Simplified Chinese conversion from official Traditional Chinese strings.
_ZH_TW_TO_CN_EXACT: dict[str, str] = {
    "跟著我。我需要你的幫助。": "跟着我。我需要你的帮助。",
    "跟著我。": "跟着我。",
    "在這裡等著。": "在这里等着。",
    "我要和你交換物品。": "我要和你交换物品。",
    "是時候分道揚鑣了。": "是时候分道扬镳了。",
    "我需要你做些事。": "我需要你做些事。",
    "不，沒事。": "不，没事。",
    "對，我來告訴你。": "对，我来告诉你。",
}

_ZH_TW_TO_CN_CHARS = str.maketrans(
    "著幫這裡換時揚鑣沒對來訴點擊目標體裝備傷害點數額外恢復魔法耐力生命值攻擊防禦雙單劍斧錘弓箭盾鎧頭靴手護腕戒鏈術火冰電毒靈魂吸取減緩敵時間機率額",
    "着帮这里换时扬镳没对来诉点击目标体装备伤害点数额外恢复魔法耐力生命值攻击防御双单剑斧锤弓箭盾铠头靴手护腕戒链术火冰电毒灵魂吸取减缓敌时间机率额",
)


def to_simplified_chinese(text: str) -> str:
    if text in _ZH_TW_TO_CN_EXACT:
        return _ZH_TW_TO_CN_EXACT[text]
    return text.translate(_ZH_TW_TO_CN_CHARS)


def validate_mod_language(lang: str) -> str:
    if not isinstance(lang, str) or lang not in SUPPORTED_LANGUAGES:
        raise ValueError(f"Unsupported mod_language: {lang!r} (expected one of {', '.join(LANGUAGE_ORDER)})")
    return lang


def normalize_localization_entry(entry: dict, lang: str) -> dict:
    if not isinstance(entry, dict):
        raise ValueError(f"Localization entry for {lang} must be an object")
    unknown = set(entry) - {"npc_name", "garments", "weapons", "voice_lines"}
    if unknown:
        raise ValueError(f"Unknown keys in localization[{lang}]: {sorted(unknown)}")
    out: dict = {}

    npc_name = entry.get("npc_name", "")
    if npc_name is not None:
        if not isinstance(npc_name, str) or len(npc_name) > 128 or any(ord(c) < 32 for c in npc_name):
            raise ValueError(f"Invalid npc_name in localization[{lang}]")
        npc_name = npc_name.strip()
        if npc_name:
            out["npc_name"] = npc_name

    garments = entry.get("garments")
    if garments is not None:
        if not isinstance(garments, dict):
            raise ValueError(f"garments in localization[{lang}] must be an object")
        cleaned_garments = {}
        for gid, gname in garments.items():
            if not isinstance(gid, str) or not isinstance(gname, str):
                raise ValueError(f"Invalid garment translation in localization[{lang}]")
            gname = gname.strip()
            if gname:
                if len(gname) > 128 or any(ord(c) < 32 for c in gname):
                    raise ValueError(f"Invalid garment name in localization[{lang}]: {gid}")
                cleaned_garments[gid] = gname
        if cleaned_garments:
            out["garments"] = cleaned_garments

    weapons = entry.get("weapons")
    if weapons is not None:
        if not isinstance(weapons, dict):
            raise ValueError(f"weapons in localization[{lang}] must be an object")
        cleaned_weapons = {}
        for idx_key, wname in weapons.items():
            if not isinstance(idx_key, str) or not idx_key.isdigit() or not isinstance(wname, str):
                raise ValueError(f"Invalid weapon translation in localization[{lang}]")
            wname = wname.strip()
            if wname:
                if len(wname) > 128 or any(ord(c) < 32 for c in wname):
                    raise ValueError(f"Invalid weapon name in localization[{lang}]: {idx_key}")
                cleaned_weapons[idx_key] = wname
        if cleaned_weapons:
            out["weapons"] = cleaned_weapons

    voice_lines = entry.get("voice_lines")
    if voice_lines is not None:
        if not isinstance(voice_lines, dict):
            raise ValueError(f"voice_lines in localization[{lang}] must be an object")
        from custom_voice import normalize_voice_lines
        cleaned_voice = normalize_voice_lines(voice_lines)
        if cleaned_voice:
            out["voice_lines"] = cleaned_voice

    return out


def validate_localizations(localizations: dict, mod_language: str) -> dict:
    if not isinstance(localizations, dict):
        raise ValueError("localizations must be an object")
    out: dict = {}
    for lang, entry in localizations.items():
        if not isinstance(lang, str) or lang not in SUPPORTED_LANGUAGES:
            raise ValueError(f"Unsupported localization language: {lang!r}")
        if lang == mod_language:
            continue
        out[lang] = normalize_localization_entry(entry, lang)
    return out


def resolve_vanilla_dial_strings(game_data: Path, lang: str) -> dict[int, str]:
    """Load official Skyrim.esm .STRINGS table for the requested language."""
    info = SUPPORTED_LANGUAGES.get(lang, SUPPORTED_LANGUAGES["en"])
    bsa_lang = info["bsa_lang"]
    table = load_table(Path(game_data), "Skyrim.esm", "strings", (bsa_lang,))
    if not table and bsa_lang != "english":
        table = load_table(Path(game_data), "Skyrim.esm", "strings", ("english",))
    if lang == "zh-CN" and table:
        return {sid: to_simplified_chinese(text) for sid, text in table.items()}
    return table


def resolve_vanilla_desc(game_data: Path, base_record, lang: str) -> str:
    """Resolve a localized Skyrim.esm DESC subrecord for a specific language."""
    values = base_record.values(b"DESC")
    if not values:
        return ""
    raw = values[0]
    if len(raw) != 4:
        return raw.rstrip(b"\x00").decode("utf8", errors="replace")
    sid = struct.unpack("<I", raw)[0]
    info = SUPPORTED_LANGUAGES.get(lang, SUPPORTED_LANGUAGES["en"])
    bsa_lang = info["bsa_lang"]
    table = load_table(Path(game_data), "Skyrim.esm", "dlstrings", (bsa_lang,))
    if sid not in table and bsa_lang != "english":
        table = load_table(Path(game_data), "Skyrim.esm", "dlstrings", ("english",))
    text = table.get(sid, "")
    return to_simplified_chinese(text) if lang == "zh-CN" else text


def count_esp_masters(raw: bytes) -> int:
    """Count MAST subrecords in the TES4 header of a Skyrim ESP."""
    if len(raw) < 24 or raw[:4] != b"TES4":
        raise ValueError("Invalid ESP header")
    dsize = struct.unpack_from("<I", raw, 4)[0]
    body = raw[24 : 24 + dsize]
    pos = 0
    count = 0
    while pos + 6 <= len(body):
        stype = body[pos : pos + 4]
        slen = struct.unpack_from("<H", body, pos + 4)[0]
        pos += 6 + slen
        if stype == b"MAST":
            count += 1
    return count


def rewrite_esp(raw: bytes, replacements: dict[tuple[bytes, int, bytes], str]) -> bytes:
    """Rewrite targeted UTF-8 string subrecords and recompute record/GRUP sizes.

    Keys in `replacements` use canonical FormIDs: 0x00xxxxxx for Skyrim.esm records
    and 0x01xxxxxx for this plugin's own records (mapped transparently when extra
    masters shift this plugin's high byte above 1).
    """
    own_index = count_esp_masters(raw)
    applied: set[tuple[bytes, int, bytes]] = set()

    def canonical_fid(fid: int) -> int:
        high = fid >> 24
        if high == own_index:
            return 0x01000000 | (fid & 0xFFFFFF)
        return fid

    def rewrite_range(start: int, end: int) -> bytes:
        pos = start
        chunks: list[bytes] = []
        while pos < end:
            if pos + 24 > end:
                raise ValueError(f"Truncated header at offset {pos}")
            rtype = raw[pos : pos + 4]
            if rtype == b"GRUP":
                gsize = struct.unpack_from("<I", raw, pos + 4)[0]
                if gsize < 24 or pos + gsize > end:
                    raise ValueError(f"Invalid GRUP size {gsize} at offset {pos}")
                inner = rewrite_range(pos + 24, pos + gsize)
                header = bytearray(raw[pos : pos + 24])
                struct.pack_into("<I", header, 4, 24 + len(inner))
                chunks.append(bytes(header) + inner)
                pos += gsize
            else:
                dsize, flags, fid = struct.unpack_from("<III", raw, pos + 4)
                if pos + 24 + dsize > end:
                    raise ValueError(f"Invalid record size {dsize} at offset {pos}")
                if flags & 0x00040000:
                    raise ValueError(f"Compressed record {rtype!r} 0x{fid:08X} is not supported")
                body = raw[pos + 24 : pos + 24 + dsize]
                new_body = rewrite_subrecords(rtype, canonical_fid(fid), body)
                header = bytearray(raw[pos : pos + 24])
                struct.pack_into("<I", header, 4, len(new_body))
                chunks.append(bytes(header) + new_body)
                pos += 24 + dsize
        return b"".join(chunks)

    def rewrite_subrecords(rtype: bytes, cfid: int, body: bytes) -> bytes:
        pos = 0
        out: list[bytes] = []
        while pos < len(body):
            if pos + 6 > len(body):
                raise ValueError(f"Truncated subrecord in {rtype!r} 0x{cfid:08X}")
            stype = body[pos : pos + 4]
            slen = struct.unpack_from("<H", body, pos + 4)[0]
            pos += 6
            if stype == b"XXXX":
                if slen != 4:
                    raise ValueError("Invalid XXXX subrecord")
                big_len = struct.unpack_from("<I", body, pos)[0]
                pos += 4
                stype2 = body[pos : pos + 4]
                pos += 6
                sdata = body[pos : pos + big_len]
                pos += big_len
                out.append(b"XXXX" + struct.pack("<HI", 4, big_len) + stype2 + struct.pack("<H", 0) + sdata)
                continue
            sdata = body[pos : pos + slen]
            pos += slen
            key = (rtype, cfid, stype)
            if key in replacements:
                encoded = replacements[key].encode("utf-8") + b"\x00"
                if len(encoded) > 0xFFFF:
                    raise ValueError(f"Replacement string too long for {key}")
                out.append(stype + struct.pack("<H", len(encoded)) + encoded)
                applied.add(key)
            else:
                out.append(stype + struct.pack("<H", slen) + sdata)
        return b"".join(out)

    result = rewrite_range(0, len(raw))
    missing = set(replacements) - applied
    if missing:
        LOG.debug("Localization keys not present in ESP (skipped): %s", sorted(missing))
    return result


def _collect_esp_replacements(
    base_esp: bytes,
    settings,
    lang: str,
    game_data: Path,
    catalog=None,
    audio_manifest: list[dict] | None = None,
) -> dict[tuple[bytes, int, bytes], str]:
    loc = settings.localizations.get(lang, {})
    npc_name = loc.get("npc_name") or settings.npc_name
    replacements: dict[tuple[bytes, int, bytes], str] = {
        (b"NPC_", 0x01000800, b"FULL"): npc_name,
        (b"NPC_", 0x01000800, b"SHRT"): npc_name,
        (b"RACE", 0x01000804, b"FULL"): f"{npc_name} Race",
        (b"ARMO", 0x01000801, b"FULL"): f"{npc_name} - {'Base Appearance' if settings.armor_support else 'Original Appearance'}",
        (b"ARMO", 0x01000808, b"FULL"): f"{npc_name} - Head Cover",
        (b"HDPT", 0x0100080C, b"FULL"): f"{npc_name} Face",
    }

    if settings.armor_support:
        garment_names = loc.get("garments", {})
        for index, garment in enumerate(settings.appearance_parts.get("garments", [])):
            translated = garment_names.get(garment["id"])
            if translated:
                armor_id = 0x01000811 + garment.get("record_index", index) * 2
                replacements[(b"ARMO", armor_id, b"FULL")] = translated

    if settings.weapon_mode == "original":
        weapon_names = loc.get("weapons", {})
        for index, original in enumerate(settings.original_weapons):
            weap_id = 0x010008D0 + index * 2
            translated = weapon_names.get(str(index))
            if translated:
                replacements[(b"WEAP", weap_id, b"FULL")] = translated
            if catalog is not None and original.get("base"):
                try:
                    base_rec = catalog.require(original["base"], b"WEAP")
                    desc = resolve_vanilla_desc(game_data, base_rec, lang)
                    if desc:
                        replacements[(b"WEAP", weap_id, b"DESC")] = desc
                except Exception:
                    pass

    if settings.voice_mode == "custom":
        from custom_voice import (
            RECRUIT_VANILLA_DIAL_ID,
            VOICE_QUEST_ID,
            VOICE_RECRUIT_DIAL_ID,
            VOICE_SCENES,
        )
        from plugin import records as plugin_records
        replacements[(b"QUST", VOICE_QUEST_ID, b"FULL")] = f"{npc_name} Voice"
        strings_table = resolve_vanilla_dial_strings(game_data, lang)
        vanilla_ids = {RECRUIT_VANILLA_DIAL_ID} | {
            s["vanilla_dial_id"] for s in VOICE_SCENES if s.get("vanilla_dial_id")
        }
        skyrim_esm = Path(game_data) / "Skyrim.esm"
        vanilla_dials = (
            {rec.form_id: rec for rec in plugin_records(skyrim_esm, {b"DIAL"}) if rec.form_id in vanilla_ids}
            if skyrim_esm.is_file()
            else {}
        )

        recruit_prompt = DEFAULT_RECRUIT_PROMPTS.get(lang, DEFAULT_RECRUIT_PROMPTS["en"])
        if RECRUIT_VANILLA_DIAL_ID in vanilla_dials:
            fvals = vanilla_dials[RECRUIT_VANILLA_DIAL_ID].values(b"FULL")
            if fvals and len(fvals[0]) == 4:
                sid = struct.unpack("<I", fvals[0])[0]
                if sid in strings_table:
                    recruit_prompt = strings_table[sid]
        replacements[(b"DIAL", VOICE_RECRUIT_DIAL_ID, b"FULL")] = recruit_prompt

        for vdial_id, vdial in vanilla_dials.items():
            if vdial_id == RECRUIT_VANILLA_DIAL_ID:
                continue
            fvals = vdial.values(b"FULL")
            if fvals and len(fvals[0]) == 4:
                sid = struct.unpack("<I", fvals[0])[0]
                if sid in strings_table:
                    replacements[(b"DIAL", vdial_id, b"FULL")] = strings_table[sid]

        # Build scene_id -> {line_id -> translated text}
        loc_voice = loc.get("voice_lines", {})
        translated_by_key: dict[tuple[str, str], str] = {}
        for sid, entries in loc_voice.items():
            for entry in entries or []:
                if entry.get("id") and entry.get("text"):
                    translated_by_key[(sid, str(entry["id"]))] = str(entry["text"])

        for item in audio_manifest or []:
            key = (item["scene_id"], str(item["line_id"]))
            if key in translated_by_key:
                replacements[(b"INFO", int(item["info_form_id"]), b"NAM1")] = translated_by_key[key]

    return replacements


def _build_localized_voice_overrides(
    output: Path,
    game_dir: Path,
    settings,
    lang: str,
    audio_manifest: list[dict],
    lang_audio_files: dict[str, Path],
) -> dict:
    """Build .fuz/.wav overrides ONLY for lines that have an uploaded audio file for `lang`.

    Lines without a language-specific audio file are omitted so FOMOD falls back to
    the primary language voice files stored in `common/sound/voice/...`.
    """
    from custom_voice import (
        convert_to_pcm_wav,
        pack_fuz,
        text_to_lip_phonetics,
        voice_edid,
        voice_tools_status,
    )

    audio_map = {k.lower(): Path(v) for k, v in (lang_audio_files or {}).items()}
    if not audio_map or not audio_manifest:
        return {"matched_audio": 0, "fuz": 0, "wav": 0, "lip": 0, "files": []}

    loc_voice = settings.localizations.get(lang, {}).get("voice_lines", {})
    loc_entry_by_key: dict[tuple[str, str], dict] = {}
    for sid, entries in loc_voice.items():
        for entry in entries or []:
            if entry.get("id"):
                loc_entry_by_key[(sid, str(entry["id"]))] = entry

    tools = voice_tools_status(game_dir)
    lang_root = output / "mod-l10n" / lang
    voice_dir = lang_root / "sound/voice" / settings.plugin_name / voice_edid(settings)
    stats: dict = {"matched_audio": 0, "fuz": 0, "wav": 0, "lip": 0, "files": []}

    with tempfile.TemporaryDirectory(prefix=f"v2s-voice-{lang}-") as tmp_str:
        tmp = Path(tmp_str)
        for item in audio_manifest:
            loc_entry = loc_entry_by_key.get((item["scene_id"], str(item["line_id"])), {})
            candidates = []
            if loc_entry.get("audio"):
                candidates.append(str(loc_entry["audio"]).lower())
            base = f"{item['scene_id']}_{item['line_id']}".lower()
            for ext in (".wav", ".ogg", ".mp3", ".flac", ".m4a"):
                candidates.append(base + ext)
            src_audio = next((audio_map[c] for c in candidates if c in audio_map and audio_map[c].is_file()), None)
            if src_audio is None:
                continue

            voice_dir.mkdir(parents=True, exist_ok=True)
            pcm_wav = tmp / f"{item['stem']}.wav"
            convert_to_pcm_wav(src_audio, pcm_wav, tools["ffmpeg"])
            stats["matched_audio"] += 1

            line_text = loc_entry.get("text") or item["text"]
            lip_bytes = b""
            if tools["can_lip"]:
                resamp = tmp / f"{item['stem']}_resamp.wav"
                lip_path = tmp / f"{item['stem']}.lip"
                phonetics = text_to_lip_phonetics(line_text)
                r = subprocess.run(
                    [tools["facefx"], "Skyrim", "USEnglish", tools["fonix"], str(pcm_wav), str(resamp), str(lip_path), phonetics],
                    capture_output=True,
                    text=True,
                )
                if r.returncode == 0 and lip_path.is_file() and lip_path.stat().st_size > 0:
                    lip_bytes = lip_path.read_bytes()
                    stats["lip"] += 1

            if tools["can_fuz"]:
                xwm_path = tmp / f"{item['stem']}.xwm"
                r = subprocess.run([tools["xwmaencode"], str(pcm_wav), str(xwm_path)], capture_output=True, text=True)
                if r.returncode != 0 or not xwm_path.is_file():
                    raise RuntimeError(f"xwmaencode failed for {lang}/{item['stem']}: {r.stderr.strip()}")
                fuz_path = voice_dir / f"{item['stem']}.fuz"
                fuz_path.write_bytes(pack_fuz(xwm_path.read_bytes(), lip_bytes))
                stats["files"].append(fuz_path.relative_to(lang_root).as_posix())
                stats["fuz"] += 1
            else:
                wav_out = voice_dir / f"{item['stem']}.wav"
                shutil.copy2(pcm_wav, wav_out)
                stats["files"].append(wav_out.relative_to(lang_root).as_posix())
                if lip_bytes:
                    lip_out = voice_dir / f"{item['stem']}.lip"
                    lip_out.write_bytes(lip_bytes)
                    stats["files"].append(lip_out.relative_to(lang_root).as_posix())
                stats["wav"] += 1

    return stats


def build_localized_assets(
    output: Path,
    game_data: Path,
    settings,
    catalog=None,
    audio_manifest: list[dict] | None = None,
    localized_voice_audio: dict[str, dict[str, Path]] | None = None,
) -> dict | None:
    """Generate localized ESPs and optional per-language voice overrides under output/mod-l10n/<lang>/."""
    if not settings.localizations:
        return None
    output = Path(output)
    game_data = Path(game_data)
    base_esp = (output / "mod" / settings.plugin_name).read_bytes()
    l10n_root = output / "mod-l10n"
    if l10n_root.exists():
        shutil.rmtree(l10n_root)
    l10n_root.mkdir(parents=True, exist_ok=True)

    languages_report: dict[str, dict] = {}
    for lang in [code for code in LANGUAGE_ORDER if code in settings.localizations]:
        replacements = _collect_esp_replacements(base_esp, settings, lang, game_data, catalog, audio_manifest)
        localized_esp = rewrite_esp(base_esp, replacements)
        lang_dir = l10n_root / lang
        lang_dir.mkdir(parents=True, exist_ok=True)
        esp_path = lang_dir / settings.plugin_name
        esp_path.write_bytes(localized_esp)

        voice_stats = None
        if settings.voice_mode == "custom" and audio_manifest and localized_voice_audio and localized_voice_audio.get(lang):
            voice_stats = _build_localized_voice_overrides(
                output, game_data.parent, settings, lang, audio_manifest, localized_voice_audio[lang]
            )

        languages_report[lang] = {
            "esp": esp_path.relative_to(output).as_posix(),
            "esp_sha256": hashlib.sha256(localized_esp).hexdigest(),
            "npc_name": settings.localizations[lang].get("npc_name") or settings.npc_name,
            "voice_overrides": voice_stats or {"matched_audio": 0, "fuz": 0, "wav": 0, "lip": 0, "files": []},
        }

    report = {
        "mod_language": settings.mod_language,
        "languages": [settings.mod_language, *languages_report.keys()],
        "entries": languages_report,
    }
    (output / "localization.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    LOG.info("Localized follower assets ready: primary=%s, additional=%s", settings.mod_language, list(languages_report))
    return report


def _fomod_plugin_description(settings, lang: str, is_primary: bool, voice_override_count: int) -> str:
    npc_name = settings.npc_name if is_primary else (settings.localizations.get(lang, {}).get("npc_name") or settings.npc_name)
    primary_label = SUPPORTED_LANGUAGES[settings.mod_language]["native"]
    if lang == "ja":
        voice_note = (
            f"・ボイス：日本語専用音声（{voice_override_count}件上書き）"
            if (not is_primary and voice_override_count)
            else (f"・ボイス：{primary_label}版と共通" if (not is_primary and settings.voice_mode == "custom") else "")
        )
        lines = ["日本語版 Skyrim SE / AE 向けプラグインをインストールします。", f"・フォロワー名：{npc_name}"]
        if voice_note:
            lines.append(voice_note)
        return "\n".join(lines)
    if lang == "en":
        voice_note = (
            f"- Voice: English audio ({voice_override_count} line(s) overridden)"
            if (not is_primary and voice_override_count)
            else (f"- Voice: Shared with {SUPPORTED_LANGUAGES[settings.mod_language]['name_en']}" if (not is_primary and settings.voice_mode == "custom") else "")
        )
        lines = ["Installs the English plugin for Skyrim SE / AE.", f"- Follower Name: {npc_name}"]
        if voice_note:
            lines.append(voice_note)
        return "\n".join(lines)
    if lang == "zh-CN":
        voice_note = (
            f"・语音：简体中文语音（覆盖 {voice_override_count} 条）"
            if (not is_primary and voice_override_count)
            else (f"・语音：与{primary_label}版共用" if (not is_primary and settings.voice_mode == "custom") else "")
        )
        lines = ["安装适用于简体中文 Skyrim SE / AE 的插件。", f"・随从名称：{npc_name}"]
        if voice_note:
            lines.append(voice_note)
        return "\n".join(lines)
    voice_note = (
        f"・語音：繁體中文語音（覆蓋 {voice_override_count} 條）"
        if (not is_primary and voice_override_count)
        else (f"・語音：與{primary_label}版共用" if (not is_primary and settings.voice_mode == "custom") else "")
    )
    lines = ["安裝適用於繁體中文 Skyrim SE / AE 的外掛程式。", f"・隨從名稱：{npc_name}"]
    if voice_note:
        lines.append(voice_note)
    return "\n".join(lines)


def build_fomod_xml(settings, has_preview: bool, voice_override_counts: dict[str, int] | None = None) -> tuple[str, str]:
    """Generate UTF-8 fomod/info.xml and fomod/ModuleConfig.xml."""
    voice_override_counts = voice_override_counts or {}
    ordered_langs = [settings.mod_language, *[code for code in LANGUAGE_ORDER if code in settings.localizations]]
    lang_names = ", ".join(SUPPORTED_LANGUAGES[c]["name_en"] for c in ordered_langs)
    info_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<fomod>\n"
        f"  <Name>{xml_escape(settings.mod_name)}</Name>\n"
        f"  <Author>{xml_escape(settings.author or 'VRM2Skyrim')}</Author>\n"
        f"  <Version>{xml_escape(VERSION)}</Version>\n"
        f"  <Description>{xml_escape(f'VRM2Skyrim follower MOD ({lang_names})')}</Description>\n"
        "</fomod>\n"
    )

    preview_tag = '  <moduleImage path="fomod/preview.png" />\n' if has_preview else ""
    plugin_image_tag = '              <image path="fomod/preview.png" />\n' if has_preview else ""
    plugins_xml = []
    for code in ordered_langs:
        is_primary = code == settings.mod_language
        label = SUPPORTED_LANGUAGES[code]["label"]
        desc = _fomod_plugin_description(settings, code, is_primary, voice_override_counts.get(code, 0))
        desc_escaped = xml_escape(desc).replace("\n", "&#10;")
        plugins_xml.append(
            f'            <plugin name="{xml_escape(label)}">\n'
            f"              <description>{desc_escaped}</description>\n"
            f"{plugin_image_tag}"
            "              <files>\n"
            f'                <folder source="lang/{code}" destination="" priority="1" />\n'
            "              </files>\n"
            "              <typeDescriptor>\n"
            '                <type name="Optional" />\n'
            "              </typeDescriptor>\n"
            "            </plugin>"
        )

    module_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<config xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"\n'
        '        xsi:noNamespaceSchemaLocation="http://qconsulting.ca/fo3/ModConfig5.0.xsd">\n'
        f"  <moduleName>{xml_escape(settings.mod_name)}</moduleName>\n"
        f"{preview_tag}"
        "  <requiredInstallFiles>\n"
        '    <folder source="common" destination="" priority="0" />\n'
        "  </requiredInstallFiles>\n"
        '  <installSteps order="Explicit">\n'
        '    <installStep name="Language / 言語 / 语言">\n'
        '      <optionalFileGroups order="Explicit">\n'
        '        <group name="Select Language / 言語を選択 / 选择语言" type="SelectExactlyOne">\n'
        '          <plugins order="Explicit">\n'
        + "\n".join(plugins_xml)
        + "\n          </plugins>\n"
        "        </group>\n"
        "      </optionalFileGroups>\n"
        "    </installStep>\n"
        "  </installSteps>\n"
        "</config>\n"
    )
    return info_xml, module_xml


def package_fomod(output: Path, settings, archive: Path, fitted_files: set[str] | None = None) -> Path:
    """Package a multi-language follower MOD as a FOMOD installer ZIP."""
    output = Path(output)
    mod = output / "mod"
    l10n_root = output / "mod-l10n"
    report_path = output / "localization.json"
    if not report_path.is_file():
        raise RuntimeError("Missing localization.json for multi-language FOMOD build")
    report = json.loads(report_path.read_text(encoding="utf8"))

    preview_src = next(
        (p for p in (output / "previews/rest-01.png", output / "previews/original-01.png") if p.is_file()),
        None,
    )
    voice_counts = {
        lang: entry.get("voice_overrides", {}).get("matched_audio", 0)
        for lang, entry in report.get("entries", {}).items()
    }
    info_xml, module_xml = build_fomod_xml(settings, has_preview=preview_src is not None, voice_override_counts=voice_counts)
    ET.fromstring(info_xml.encode("utf-8"))
    module_root = ET.fromstring(module_xml.encode("utf-8"))

    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as target:
        target.writestr("fomod/info.xml", info_xml.encode("utf-8"))
        target.writestr("fomod/ModuleConfig.xml", module_xml.encode("utf-8"))
        if preview_src is not None:
            target.write(preview_src, "fomod/preview.png")

        # Shared assets under common/ (excluding the primary ESP, which lives under lang/<mod_language>/)
        for path in sorted(mod.rglob("*")):
            if fitted_files is not None and path.name.startswith("fitted_") and path.suffix.lower() == ".nif" and path.name not in fitted_files:
                continue
            if not path.is_file():
                continue
            rel = path.relative_to(mod).as_posix()
            if rel == settings.plugin_name:
                target.write(path, f"lang/{settings.mod_language}/{settings.plugin_name}")
            else:
                target.write(path, f"common/{rel}")

        # Additional language ESPs and optional voice overrides under lang/<lang>/
        for lang in [code for code in LANGUAGE_ORDER if code in settings.localizations]:
            lang_dir = l10n_root / lang
            if not (lang_dir / settings.plugin_name).is_file():
                raise RuntimeError(f"Missing localized ESP for {lang}")
            for path in sorted(lang_dir.rglob("*")):
                if path.is_file():
                    rel = path.relative_to(lang_dir).as_posix()
                    target.write(path, f"lang/{lang}/{rel}")

    # Verify ZIP integrity and every FOMOD path reference
    with zipfile.ZipFile(archive, "r") as source:
        if source.testzip() is not None:
            raise RuntimeError("FOMOD ZIP CRC validation failed")
        names = set(source.namelist())
        for elem in module_root.iter():
            if elem.tag == "folder":
                prefix = elem.attrib["source"].replace("\\", "/").rstrip("/") + "/"
                if not any(n.startswith(prefix) for n in names):
                    raise RuntimeError(f"FOMOD folder missing in archive: {prefix}")
            elif elem.tag == "file":
                src = elem.attrib["source"].replace("\\", "/")
                if src not in names:
                    raise RuntimeError(f"FOMOD file missing in archive: {src}")
            elif elem.tag in ("image", "moduleImage"):
                img = elem.attrib["path"].replace("\\", "/")
                if img not in names:
                    raise RuntimeError(f"FOMOD image missing in archive: {img}")
    return archive


def validate_localized_assets(output: Path, settings) -> dict | None:
    """Validate localized ESPs and voice overrides generated for multi-language builds."""
    if not settings.localizations:
        return None
    output = Path(output)
    report_path = output / "localization.json"
    if not report_path.is_file():
        raise ValueError("Missing localization report: localization.json")
    report = json.loads(report_path.read_text(encoding="utf8"))
    from follower_plugin import follower_records
    base_records = follower_records(output / "mod" / settings.plugin_name)
    base_ids = [(r.kind, r.form_id) for r in base_records]

    for lang in [code for code in LANGUAGE_ORDER if code in settings.localizations]:
        esp_path = output / "mod-l10n" / lang / settings.plugin_name
        if not esp_path.is_file():
            raise ValueError(f"Missing localized ESP for {lang}: {esp_path.name}")
        loc_records = follower_records(esp_path)
        if [(r.kind, r.form_id) for r in loc_records] != base_ids:
            raise ValueError(f"Localized ESP for {lang} changed record structure or FormIDs")
        npc = next(r for r in loc_records if r.kind == b"NPC_" and r.form_id == 0x01000800)
        expected_name = settings.localizations[lang].get("npc_name") or settings.npc_name
        if npc.values(b"FULL") != [expected_name.encode("utf8") + b"\0"]:
            raise ValueError(f"Localized NPC name mismatch for {lang}")
        entry = report.get("entries", {}).get(lang, {})
        for rel in entry.get("voice_overrides", {}).get("files", []):
            vpath = output / "mod-l10n" / lang / rel
            if not vpath.is_file() or vpath.stat().st_size == 0:
                raise ValueError(f"Missing localized voice file for {lang}: {rel}")
            if vpath.suffix.lower() == ".fuz" and vpath.read_bytes()[:4] != b"FUZE":
                raise ValueError(f"Invalid FUZ header in localized voice file: {lang}/{rel}")
    LOG.info("Validated localized ESPs/assets for languages: %s", list(settings.localizations))
    return report


def build_source_translation_payload(settings_dict: dict) -> dict:
    """Build the clean source-language JSON object representing all translatable fields."""
    payload: dict = {"npc_name": str(settings_dict.get("npc_name") or "")}
    if settings_dict.get("armor_support"):
        garments = {
            g["id"]: g["name"]
            for g in (settings_dict.get("appearance_parts") or {}).get("garments", [])
            if g.get("id") and g.get("name")
        }
        if garments:
            payload["garments"] = garments
    if settings_dict.get("weapon_mode") == "original":
        weapons = {
            str(i): w["name"]
            for i, w in enumerate(settings_dict.get("original_weapons") or [])
            if w.get("name")
        }
        if weapons:
            payload["weapons"] = weapons
    if settings_dict.get("voice_mode") == "custom":
        lines_out = {}
        for sid, entries in (settings_dict.get("custom_voice_lines") or {}).items():
            cleaned = [
                {"id": str(item["id"]), "text": str(item["text"])}
                for item in (entries or [])
                if isinstance(item, dict) and item.get("id") and str(item.get("text", "")).strip()
            ]
            if cleaned:
                lines_out[sid] = cleaned
        if lines_out:
            payload["voice_lines"] = lines_out
    return payload


def build_translation_prompt(
    settings_dict: dict,
    source_lang: str,
    target_langs: list[str],
    ui_lang: str = "ja",
) -> str:
    """Generate a ready-to-paste LLM prompt to translate follower text fields into JSON."""
    source_lang = validate_mod_language(source_lang)
    targets = [validate_mod_language(code) for code in target_langs if code != source_lang]
    if not targets:
        targets = [code for code in LANGUAGE_ORDER if code != source_lang]
    payload = build_source_translation_payload(settings_dict)
    source_json = json.dumps(payload, ensure_ascii=False, indent=2)
    single = len(targets) == 1
    src_info = SUPPORTED_LANGUAGES[source_lang]
    target_desc = ", ".join(f"{SUPPORTED_LANGUAGES[t]['label']} ({t})" for t in targets)

    if ui_lang == "en":
        format_note = (
            f"Return a single JSON object with the exact same keys as the source JSON, translated into {SUPPORTED_LANGUAGES[targets[0]]['label']}."
            if single
            else f"Return a single JSON object keyed by language code ({', '.join(targets)}), where each value has the exact same structure as the source JSON."
        )
        rules = [
            "Output ONLY valid JSON (no commentary or explanation outside the JSON).",
            "Keep all keys (npc_name, garments, weapons, voice_lines, scene IDs, garment IDs, weapon indices, and line 'id' values) unchanged.",
            "Translate natural dialogue tone and character personality faithfully.",
            "For English ('en'), use ASCII characters only (avoid CJK characters, full-width punctuation, or '♪' that are missing in standard Skyrim English fonts).",
            "For Simplified Chinese ('zh-CN'), use Simplified Chinese characters; for Traditional Chinese ('zh-TW'), use Traditional Chinese characters.",
            "Note: Standard Skyrim follower dialogue choices (Follow me, Wait here, Trade, Dismiss, etc.) are localized automatically by VRM2Skyrim — you do not need to add them.",
        ]
        return (
            f"Translate the following Skyrim SE follower MOD text from {src_info['label']} ({source_lang}) into: {target_desc}.\n\n"
            f"Format:\n{format_note}\n\n"
            "Rules:\n"
            + "\n".join(f"- {r}" for r in rules)
            + f"\n\nSource JSON ({source_lang}):\n```json\n{source_json}\n```"
        )

    format_note = (
        f"出力は、翻訳元JSONとまったく同じキー構造を持つ単一のJSONオブジェクト（{SUPPORTED_LANGUAGES[targets[0]]['label']}訳）にしてください。"
        if single
        else f"出力は言語コード（{', '.join(targets)}）をトップレベルのキーとし、それぞれの値に翻訳元JSONとまったく同じキー構造を入れた単一のJSONオブジェクトにしてください。"
    )
    rules = [
        "有効なJSONのみを出力してください（前置きや解説文は不要です）。",
        "キー名（npc_name / garments / weapons / voice_lines / 場面ID / 衣服ID / 武器番号 / 各セリフの id）は一切変更しないでください。",
        "キャラクターの口調やニュアンスを保って自然に翻訳してください。",
        "英語（en）では Skyrim 標準英語フォントで文字化け（豆腐文字）しないよう、ASCII文字のみを使ってください（全角記号や ♪ は避け、... や ~ を使ってください）。",
        "簡体字中国語（zh-CN）は簡体字、繁体字中国語（zh-TW）は繁体字で統一してください。",
        "※バニラのフォロワー会話選択肢（ついて来い／ここで待て／持ち物交換など）は VRM2Skyrim が自動で各言語の公式テキストへ差し替えるため、このJSONに含める必要はありません。",
    ]
    return (
        f"以下の Skyrim SE フォロワーMODのテキストを、{src_info['label']}（{source_lang}）から {target_desc} に翻訳してください。\n\n"
        f"出力形式：\n{format_note}\n\n"
        "ルール：\n"
        + "\n".join(f"- {r}" for r in rules)
        + f"\n\n翻訳元JSON（{source_lang}）：\n```json\n{source_json}\n```"
    )
