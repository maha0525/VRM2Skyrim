"""Multi-language FOMOD builds: localized ESPs, per-language voice overrides, and wizard APIs."""
import io
import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import wave
import xml.etree.ElementTree as ET
import zipfile

from converter import package
from follower_plugin import follower_records, write_follower
from mod_localization import (
    LANGUAGE_ORDER,
    build_localized_assets,
    build_source_translation_payload,
    build_translation_prompt,
    resolve_vanilla_desc,
    resolve_vanilla_dial_strings,
    rewrite_esp,
    to_simplified_chinese,
    validate_localized_assets,
)
from plugin import Record
from settings import FollowerSettings
import wizard


def make_string_table(entries: dict[int, str], extension: str = "strings") -> bytes:
    directory = bytearray()
    blob = bytearray()
    for sid, text in entries.items():
        raw = text.encode("utf-8") + b"\x00"
        if extension in ("dlstrings", "ilstrings"):
            raw = struct.pack("<I", len(raw)) + raw
        directory += struct.pack("<II", sid, len(blob))
        blob += raw
    return struct.pack("<II", len(entries), len(blob)) + bytes(directory) + bytes(blob)


def make_wav_bytes(seconds: float = 0.2, rate: int = 44100) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


def write_fixture_esp(path: Path, settings: FollowerSettings, extra_masters: list[str] | None = None) -> list[dict]:
    """Write a minimal realistic follower ESP with NPC, RACE, ARMO, QUST, HDPT, WEAP, and custom DIAL/INFO."""
    npc = Record(b"NPC_", 0x01000800, 0, [
        (b"EDID", (settings.prefix + "NPC\0").encode("utf8")),
        (b"FULL", (settings.npc_name + "\0").encode("utf8")),
        (b"SHRT", (settings.npc_name + "\0").encode("utf8")),
    ])
    race = Record(b"RACE", 0x01000804, 0, [
        (b"EDID", (settings.prefix + "Race\0").encode("utf8")),
        (b"FULL", (settings.npc_name + " Race\0").encode("utf8")),
    ])
    armor = Record(b"ARMO", 0x01000801, 4, [
        (b"EDID", (settings.prefix + "Appearance\0").encode("utf8")),
        (b"FULL", (settings.npc_name + " - Original Appearance\0").encode("utf8")),
    ])
    qust = Record(b"QUST", 0x010008E1, 0, [
        (b"EDID", (settings.prefix + "VoiceQuest\0").encode("utf8")),
        (b"FULL", (settings.npc_name + " Voice\0").encode("utf8")),
    ])
    hdpt = Record(b"HDPT", 0x0100080C, 0, [
        (b"EDID", (settings.prefix + "FacePart_0\0").encode("utf8")),
        (b"FULL", (settings.npc_name + " Face\0").encode("utf8")),
    ])
    items = [race, armor, npc, qust, hdpt]
    if settings.weapon_mode == "original":
        for i, w in enumerate(settings.original_weapons):
            items.append(Record(b"WEAP", 0x010008D0 + i * 2, 0, [
                (b"EDID", f"{settings.prefix}Weapon_{i}\0".encode("utf8")),
                (b"FULL", (w["name"] + "\0").encode("utf8")),
            ]))
    recruit_dial = Record(b"DIAL", 0x010008FE, 0, [
        (b"EDID", (settings.prefix + "RecruitTopic\0").encode("utf8")),
        (b"FULL", "ついて来てくれ。手を貸してほしい\0".encode("utf8")),
        (b"SNAM", b"CUST"),
        (b"TIFC", struct.pack("<I", 1)),
    ])
    info_0 = Record(b"INFO", 0x01000900, 0, [
        (b"NAM1", "鯨！\0".encode("utf8")),
    ])
    follow_dial = Record(b"DIAL", 0x00075083, 0, [
        (b"EDID", b"DialogueFollowerFollowTopic\0"),
        (b"FULL", "ついて来い\0".encode("utf8")),
        (b"SNAM", b"CUST"),
        (b"TIFC", struct.pack("<I", 1)),
    ])
    info_1 = Record(b"INFO", 0x01000904, 0, [
        (b"NAM1", "鯨鯨！\0".encode("utf8")),
    ])
    cell = Record(
        b"CELL", 0x000165A7, 0, [(b"EDID", b"WhiterunTempleofKynareth\0")],
        groups=((b"CELL", 0), (struct.pack("<I", 7), 2), (struct.pack("<I", 2), 3)),
    )
    actor = Record(b"ACHR", 0x01000806, 0x400, [
        (b"EDID", (settings.prefix + "FollowerREF\0").encode("utf8")),
        (b"NAME", struct.pack("<I", 0x01000800)),
    ])
    write_follower(
        path,
        items,
        author=settings.author or "VRM2Skyrim",
        placement=(cell, actor),
        extra_masters=extra_masters or (),
        dialogue_topics=[(recruit_dial, [info_0]), (follow_dial, [info_1])],
    )
    return [
        {"scene_id": "recruit_accept", "line_id": "01", "text": "鯨！", "info_form_id": 0x01000900, "stem": "V2S_Recruit_00000900_1"},
        {"scene_id": "follow", "line_id": "01", "text": "鯨鯨！", "info_form_id": 0x01000904, "stem": "DialogueFo_00000904_1"},
    ]


class ModLocalizationTests(unittest.TestCase):
    def test_settings_validation_and_backwards_compatibility(self):
        legacy = FollowerSettings.from_dict({"npc_name": "大肥魚", "mod_name": "DeepSeekChan"})
        self.assertEqual(legacy.mod_language, "ja")
        self.assertEqual(legacy.localizations, {})

        multi = FollowerSettings.from_dict({
            "npc_name": "大肥魚",
            "mod_name": "DeepSeekChan",
            "mod_language": "ja",
            "localizations": {
                "ja": {"npc_name": "ignored"},
                "en": {"npc_name": "DeepSeek-chan", "voice_lines": {"recruit_accept": [{"id": "01", "text": "Jing!"}]}},
                "zh-CN": {"npc_name": "大肥鱼"},
                "zh-TW": {"npc_name": "大肥魚"},
            },
        })
        self.assertEqual(set(multi.localizations), {"en", "zh-CN", "zh-TW"})
        self.assertEqual(multi.localizations["en"]["npc_name"], "DeepSeek-chan")

        with self.assertRaises(ValueError):
            FollowerSettings.from_dict({"mod_language": "xx"})
        with self.assertRaises(ValueError):
            FollowerSettings.from_dict({"localizations": {"xx": {"npc_name": "Bad"}}})

    def test_rewrite_esp_handles_identity_and_extra_masters_remapping(self):
        settings = FollowerSettings(npc_name="大肥魚", mod_name="DeepSeekChan", voice_mode="custom",
                                    custom_voice_lines={"recruit_accept": [{"id": "01", "text": "鯨！"}]})
        with tempfile.TemporaryDirectory() as temp:
            esp_path = Path(temp) / settings.plugin_name
            write_fixture_esp(esp_path, settings, extra_masters=["Dawnguard.esm", "Dragonborn.esm"])
            raw = esp_path.read_bytes()
            self.assertEqual(rewrite_esp(raw, {}), raw)

            rewritten = rewrite_esp(raw, {
                (b"NPC_", 0x01000800, b"FULL"): "DeepSeek-chan",
                (b"NPC_", 0x01000800, b"SHRT"): "DeepSeek-chan",
                (b"DIAL", 0x00075083, b"FULL"): "Follow me.",
                (b"INFO", 0x01000900, b"NAM1"): "Jing!",
            })
            out_path = Path(temp) / "en.esp"
            out_path.write_bytes(rewritten)
            recs = follower_records(out_path)
            by_key = {(r.kind, r.form_id): r for r in recs}
            self.assertEqual(by_key[(b"NPC_", 0x01000800)].values(b"FULL"), [b"DeepSeek-chan\0"])
            self.assertEqual(by_key[(b"DIAL", 0x00075083)].values(b"FULL"), [b"Follow me.\0"])
            self.assertEqual(by_key[(b"INFO", 0x01000900)].values(b"NAM1"), [b"Jing!\0"])

    def test_fomod_packaging_localized_esps_and_per_language_voice_fallback(self):
        settings = FollowerSettings(
            npc_name="大肥魚",
            mod_name="DeepSeekChan",
            mod_id="DeepSeekChan",
            voice_mode="custom",
            custom_voice_lines={
                "recruit_accept": [{"id": "01", "text": "鯨！"}],
                "follow": [{"id": "01", "text": "鯨鯨！"}],
            },
            mod_language="ja",
            localizations={
                "en": {
                    "npc_name": "DeepSeek-chan",
                    "voice_lines": {
                        "recruit_accept": [{"id": "01", "text": "Jing!", "audio": "en_recruit.wav"}],
                        "follow": [{"id": "01", "text": "Jing jing!"}],
                    },
                },
                "zh-CN": {
                    "npc_name": "大肥鱼",
                    "voice_lines": {
                        "recruit_accept": [{"id": "01", "text": "鲸！"}],
                        "follow": [{"id": "01", "text": "鲸鲸！"}],
                    },
                },
                "zh-TW": {
                    "npc_name": "大肥魚",
                },
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game_data = root / "game/Data"
            strings_dir = game_data / "Strings"
            strings_dir.mkdir(parents=True)
            (strings_dir / "skyrim_english.strings").write_bytes(make_string_table({100: "Follow me.", 101: "Follow me. I need your help."}))
            (strings_dir / "skyrim_chinese.strings").write_bytes(make_string_table({100: "跟著我。", 101: "跟著我。我需要你的幫助。"}))

            # Minimal Skyrim.esm with vanilla DIAL records pointing to string IDs 100 and 101
            from plugin import write_plugin
            dial_follow = Record(b"DIAL", 0x00075083, 0, [(b"EDID", b"DialogueFollowerFollowTopic\0"), (b"FULL", struct.pack("<I", 100))])
            dial_recruit = Record(b"DIAL", 0x000B0EE6, 0, [(b"EDID", b"DialogueFavorGenericFollowBranchTopic\0"), (b"FULL", struct.pack("<I", 101))])
            write_plugin(game_data / "Skyrim.esm", [], masters=("Skyrim.esm",), author="Bethesda",
                         dialogue_topics=[(dial_follow, []), (dial_recruit, [])])

            output = root / "output"
            mod = output / "mod"
            mod.mkdir(parents=True)
            (output / "previews").mkdir()
            (output / "previews/rest-01.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            audio_manifest = write_fixture_esp(mod / settings.plugin_name, settings)

            # Primary language voice files live in mod/sound/voice/...
            voice_dir = mod / "sound/voice" / settings.plugin_name / "V2S_DeepSeekChanVoice"
            voice_dir.mkdir(parents=True)
            (voice_dir / "V2S_Recruit_00000900_1.wav").write_bytes(make_wav_bytes())
            (voice_dir / "DialogueFo_00000904_1.wav").write_bytes(make_wav_bytes())

            en_wav = root / "en_recruit.wav"
            en_wav.write_bytes(make_wav_bytes(0.3))

            with patch("custom_voice.voice_tools_status", return_value={
                "can_fuz": False, "can_lip": False, "ffmpeg": None, "xwmaencode": None, "facefx": None, "fonix": None,
            }):
                report = build_localized_assets(
                    output, game_data, settings, audio_manifest=audio_manifest,
                    localized_voice_audio={"en": {"en_recruit.wav": en_wav}},
                )
            self.assertEqual(report["languages"], list(LANGUAGE_ORDER))
            self.assertEqual(report["entries"]["en"]["voice_overrides"]["matched_audio"], 1)
            self.assertEqual(report["entries"]["zh-CN"]["voice_overrides"]["matched_audio"], 0)
            self.assertEqual(report["entries"]["zh-TW"]["voice_overrides"]["matched_audio"], 0)

            validate_localized_assets(output, settings)
            archive = package(output, settings)
            with zipfile.ZipFile(archive, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("fomod/info.xml", names)
                self.assertIn("fomod/ModuleConfig.xml", names)
                self.assertIn("fomod/preview.png", names)
                self.assertNotIn(f"common/{settings.plugin_name}", names)
                self.assertIn("common/sound/voice/DeepSeekChan.esp/V2S_DeepSeekChanVoice/V2S_Recruit_00000900_1.wav", names)
                self.assertIn("common/sound/voice/DeepSeekChan.esp/V2S_DeepSeekChanVoice/DialogueFo_00000904_1.wav", names)
                for lang in LANGUAGE_ORDER:
                    self.assertIn(f"lang/{lang}/{settings.plugin_name}", names)
                # English overrides only the 1 voiced line; other line falls back to common/
                self.assertIn("lang/en/sound/voice/DeepSeekChan.esp/V2S_DeepSeekChanVoice/V2S_Recruit_00000900_1.wav", names)
                self.assertNotIn("lang/en/sound/voice/DeepSeekChan.esp/V2S_DeepSeekChanVoice/DialogueFo_00000904_1.wav", names)
                # Chinese has no audio overrides, sharing primary audio with zero bloat
                self.assertFalse(any(n.startswith("lang/zh-CN/sound/") for n in names))
                self.assertFalse(any(n.startswith("lang/zh-TW/sound/") for n in names))

                # Check localized DIAL FULL in EN, ZH-CN, ZH-TW ESPs
                for lang, expected_follow, expected_name in [
                    ("en", "Follow me.", "DeepSeek-chan"),
                    ("zh-CN", "跟着我。", "大肥鱼"),
                    ("zh-TW", "跟著我。", "大肥魚"),
                ]:
                    p = root / f"check_{lang}.esp"
                    p.write_bytes(zf.read(f"lang/{lang}/{settings.plugin_name}"))
                    by_key = {(r.kind, r.form_id): r for r in follower_records(p)}
                    self.assertEqual(by_key[(b"NPC_", 0x01000800)].values(b"FULL"), [expected_name.encode("utf8") + b"\0"])
                    self.assertEqual(by_key[(b"DIAL", 0x00075083)].values(b"FULL"), [expected_follow.encode("utf8") + b"\0"])

                # Validate FOMOD XML structure
                mod_xml = ET.fromstring(zf.read("fomod/ModuleConfig.xml"))
                plugins = [el.attrib["name"] for el in mod_xml.iter("plugin")]
                self.assertEqual(len(plugins), 4)

    def test_single_language_package_remains_flat_without_fomod(self):
        settings = FollowerSettings(npc_name="Solo", mod_name="SoloFollower", mod_id="SoloFollower")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output"
            mod = output / "mod"
            mod.mkdir(parents=True)
            write_fixture_esp(mod / settings.plugin_name, settings)
            archive = package(output, settings)
            with zipfile.ZipFile(archive, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("SoloFollower.esp", names)
                self.assertFalse(any(n.startswith("fomod/") for n in names))

    def test_translation_template_and_prompt_generation(self):
        settings_dict = {
            "npc_name": "大肥魚",
            "armor_support": False,
            "weapon_mode": "official",
            "voice_mode": "custom",
            "custom_voice_lines": {"recruit_accept": [{"id": "01", "text": "鯨！", "audio": "a.wav"}]},
        }
        tpl = build_source_translation_payload(settings_dict)
        self.assertEqual(tpl, {"npc_name": "大肥魚", "voice_lines": {"recruit_accept": [{"id": "01", "text": "鯨！"}]}})
        prompt_ja = build_translation_prompt(settings_dict, "ja", ["en", "zh-CN"], ui_lang="ja")
        self.assertIn("ASCII", prompt_ja)
        self.assertIn("en, zh-CN", prompt_ja)
        prompt_en = build_translation_prompt(settings_dict, "ja", ["en"], ui_lang="en")
        self.assertIn("ASCII", prompt_en)
        self.assertEqual(to_simplified_chinese("跟著我。我需要你的幫助。"), "跟着我。我需要你的帮助。")

    def test_interface_bsa_string_resolution_and_chinese_primary_weapon_desc(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "Data"
            data.mkdir()
            (data / "Skyrim - Interface.bsa").touch()
            with patch("localized_strings.BSA") as archive:
                archive.return_value.entries = {
                    "strings/skyrim_japanese.strings": None,
                    "strings/skyrim_english.strings": None,
                    "strings/skyrim_chinese.strings": None,
                    "strings/skyrim_chinese.dlstrings": None,
                }
                blobs = {
                    "strings/skyrim_japanese.strings": make_string_table({100: "ついて来い"}),
                    "strings/skyrim_english.strings": make_string_table({100: "Follow me."}),
                    "strings/skyrim_chinese.strings": make_string_table({100: "跟著我。"}),
                    "strings/skyrim_chinese.dlstrings": make_string_table({200: "額外傷害 10 點。"}, "dlstrings"),
                }
                archive.return_value.read.side_effect = lambda rel: blobs[rel]
                self.assertEqual(resolve_vanilla_dial_strings(data, "ja")[100], "ついて来い")
                self.assertEqual(resolve_vanilla_dial_strings(data, "en")[100], "Follow me.")
                self.assertEqual(resolve_vanilla_dial_strings(data, "zh-TW")[100], "跟著我。")
                self.assertEqual(resolve_vanilla_dial_strings(data, "zh-CN")[100], "跟着我。")
                rec = Record(b"WEAP", 0x00012EB7, 0, [(b"DESC", struct.pack("<I", 200))])
                self.assertEqual(resolve_vanilla_desc(data, rec, "zh-TW"), "額外傷害 10 點。")
                self.assertEqual(resolve_vanilla_desc(data, rec, "zh-CN"), "额外伤害 10 点。")

            # Verify weapon.catalog_records reads catalog.path.parent for zh-CN/zh-TW primary languages
            from game_catalog import GameCatalog
            import weapon as weapon_mod
            (data / "Strings").mkdir()
            (data / "Strings/skyrim_chinese.dlstrings").write_bytes(make_string_table({200: "額外傷害 10 點。"}, "dlstrings"))
            base_weap = Record(b"WEAP", 0x00012EB7, 0, [
                (b"EDID", b"TestSword\0"),
                (b"FULL", b"Test Sword\0"),
                (b"DESC", struct.pack("<I", 200)),
                (b"DATA", struct.pack("<IfH", 100, 10.0, 12)),
                (b"DNAM", b"\x00" * 100),
                (b"CRDT", b"\x00" * 16),
            ])
            stat_rec = Record(b"STAT", 0x00012EB8, 0, [(b"EDID", b"1stPersonTestSword\0")])
            cat = GameCatalog.__new__(GameCatalog)
            cat.path = data / "Skyrim.esm"
            cat.by_editor_id = {"TestSword": base_weap}
            cat.by_form_id = {base_weap.form_id: base_weap, stat_rec.form_id: stat_rec}
            cat.strings = {}
            cat.descriptions = {}
            cat.english_strings = {}
            cat.english_descriptions = {200: "English fallback."}
            cat.first_person_static = lambda _base: stat_rec
            output = Path(temp) / "out"
            output.mkdir()
            (output / "weapon.json").write_text(
                json.dumps({"base": "TestSword", "source": {"sha256": "a" * 64}, "bounds": [[-1, -1, -1], [1, 1, 1]]}),
                encoding="utf8",
            )
            settings = FollowerSettings(
                npc_name="大肥鱼",
                mod_name="DeepSeekChan",
                mod_language="zh-CN",
                weapon_mode="original",
                original_weapons=[{
                    "base": "TestSword",
                    "name": "鲸剑",
                    "kind": "sword",
                    "filename": "sword.glb",
                    "sha256": "a" * 64,
                    "length": 1.0,
                    "grip": 0.2,
                    "flip": False,
                    "roll": 0.0,
                    "stats": {},
                    "enchantment": "none",
                }],
            )
            with patch("weapon.weapon_records", return_value=[]):
                res = weapon_mod.catalog_records(settings, cat, output)
            self.assertEqual(res[0]["description"], "额外伤害 10 点。")


class LocalizationWizardServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = wizard.WizardApplication(workspace=self.root / "wizard")
        self.server = wizard.make_server(self.app, 0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.opener = build_opener(ProxyHandler({}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.app.close()
        self.temp.cleanup()

    def post_json(self, path, payload):
        req = Request(self.base + path, data=json.dumps(payload).encode("utf8"),
                      headers={"Content-Type": "application/json"}, method="POST")
        with self.opener.open(req, timeout=10) as resp:
            return json.loads(resp.read())

    def test_localization_prompt_endpoint_and_localized_voice_session_isolation(self):
        res = self.post_json("/api/localization-prompt", {
            "settings": {"npc_name": "大肥魚", "voice_mode": "custom",
                         "custom_voice_lines": {"recruit_accept": [{"id": "01", "text": "鯨！"}]}},
            "source_lang": "ja",
            "target_langs": ["en", "zh-CN"],
            "ui_lang": "ja",
        })
        self.assertIn("prompt", res)
        self.assertEqual(res["template"]["npc_name"], "大肥魚")

        # Upload audio for 'en', verify localized_voice_sources resolves it and rejects after release
        req = Request(self.base + "/api/voice-audio", data=make_wav_bytes(),
                      headers={"Content-Type": "application/octet-stream", "X-Filename": "en_01.wav"}, method="POST")
        with self.opener.open(req, timeout=10) as resp:
            up = json.loads(resp.read())
        settings = FollowerSettings(
            npc_name="大肥魚", mod_name="Test", voice_mode="custom",
            custom_voice_lines={"recruit_accept": [{"id": "01", "text": "鯨！"}]},
            localizations={"en": {"npc_name": "DeepSeek-chan"}},
        )
        resolved = self.app.localized_voice_sources(
            {"localized_voice_audio_ids": {"en": {"en_01.wav": up["audio_id"]}}}, settings
        )
        self.assertIn("en", resolved)
        self.assertIn("en_01.wav", resolved["en"])

        self.post_json("/api/voice-release", {"audio_ids": [up["audio_id"]]})
        with self.assertRaises(ValueError):
            self.app.localized_voice_sources(
                {"localized_voice_audio_ids": {"en": {"en_01.wav": up["audio_id"]}}}, settings
            )
        # Unknown endpoint still rejects cleanly
        with self.assertRaises(HTTPError):
            self.post_json("/api/unknown-l10n", {})
