"use strict";
// Multi-language FOMOD editor: translation JSON export/import, AI prompt copy, per-language text & voice overrides.
const L10N_LANGUAGES = [
  { code: "ja", label: "日本語 (Japanese)", short: "日本語" },
  { code: "en", label: "English", short: "English" },
  { code: "zh-CN", label: "简体中文 (Simplified Chinese)", short: "简体中文" },
  { code: "zh-TW", label: "繁體中文 (Traditional Chinese)", short: "繁體中文" },
];

const l10nState = {
  enabled: new Set(),  // additional language codes (excluding mod_language)
  activeLang: "",
  data: {},            // lang -> { npc_name, garments: {gid: name}, weapons: {idx: name}, voice_lines: {sid: [{id, text, audio?}]} }
  audioIds: {},        // lang -> Map(filenameLower -> server audio_id)
};

function l10nLangInfo(code) {
  return L10N_LANGUAGES.find(item => item.code === code) || { code, label: code, short: code };
}

function l10nPrimaryLang() {
  return $("mod_language")?.value || "ja";
}

function l10nEnsureLang(lang) {
  if (!l10nState.data[lang]) {
    l10nState.data[lang] = { npc_name: "", garments: {}, weapons: {}, voice_lines: {} };
  }
  if (!l10nState.audioIds[lang]) {
    l10nState.audioIds[lang] = new Map();
  }
  return l10nState.data[lang];
}

function l10nOrderedEnabled() {
  const primary = l10nPrimaryLang();
  return L10N_LANGUAGES.map(l => l.code).filter(c => c !== primary && l10nState.enabled.has(c));
}

function l10nMatchedAudio(lang, sceneId, lineEntry, fallbackLineId) {
  const map = l10nState.audioIds[lang];
  if (!map || !map.size) return null;
  const candidates = [];
  if (lineEntry?.audio) candidates.push(String(lineEntry.audio).toLowerCase());
  const base = `${sceneId}_${fallbackLineId}`.toLowerCase();
  for (const ext of [".wav", ".ogg", ".mp3", ".flac", ".m4a"]) candidates.push(base + ext);
  return candidates.find(c => map.has(c)) || null;
}

function l10nFindVoiceLine(lang, sceneId, lineId) {
  const list = l10nState.data[lang]?.voice_lines?.[sceneId] || [];
  return list.find(item => String(item.id) === String(lineId)) || null;
}

function l10nSetVoiceLine(lang, sceneId, lineId, patch) {
  const entry = l10nEnsureLang(lang);
  const list = entry.voice_lines[sceneId] || (entry.voice_lines[sceneId] = []);
  let item = list.find(x => String(x.id) === String(lineId));
  if (!item) {
    item = { id: String(lineId), text: "" };
    list.push(item);
  }
  Object.assign(item, patch);
  if (item.audio === undefined || item.audio === "") delete item.audio;
}

function collectLocalizations() {
  const out = {};
  const primary = l10nPrimaryLang();
  const baseVoice = $("voice_mode")?.value === "custom" ? collectCustomVoiceLines() : {};
  for (const lang of l10nOrderedEnabled()) {
    if (lang === primary) continue;
    const raw = l10nState.data[lang] || {};
    const cleaned = {};
    if (raw.npc_name && String(raw.npc_name).trim()) {
      cleaned.npc_name = String(raw.npc_name).trim();
    }
    if ($("armor_support")?.value === "true" && raw.garments) {
      const gOut = {};
      for (const [gid, gname] of Object.entries(raw.garments)) {
        if (gname && String(gname).trim()) gOut[gid] = String(gname).trim();
      }
      if (Object.keys(gOut).length) cleaned.garments = gOut;
    }
    if ($("weapon_mode")?.value === "original" && raw.weapons) {
      const wOut = {};
      for (const [idx, wname] of Object.entries(raw.weapons)) {
        if (wname && String(wname).trim()) wOut[String(idx)] = String(wname).trim();
      }
      if (Object.keys(wOut).length) cleaned.weapons = wOut;
    }
    if ($("voice_mode")?.value === "custom" && raw.voice_lines) {
      const vOut = {};
      for (const [sid, list] of Object.entries(raw.voice_lines)) {
        const baseIds = new Set((baseVoice[sid] || []).map(x => String(x.id)));
        const kept = [];
        for (const item of list || []) {
          if (!item || !item.id) continue;
          const id = String(item.id);
          if (baseIds.size && !baseIds.has(id)) continue;
          const baseText = (baseVoice[sid] || []).find(x => String(x.id) === id)?.text || "";
          const txt = String(item.text || "").trim();
          const aud = item.audio ? String(item.audio).trim() : "";
          if (!txt && !aud) continue;
          const rec = { id, text: txt || baseText };
          if (aud) rec.audio = aud;
          kept.push(rec);
        }
        if (kept.length) vOut[sid] = kept;
      }
      if (Object.keys(vOut).length) cleaned.voice_lines = vOut;
    }
    out[lang] = cleaned;
  }
  return out;
}

function collectLocalizedVoiceAudioIds() {
  const out = {};
  for (const lang of l10nOrderedEnabled()) {
    const map = l10nState.audioIds[lang];
    if (map && map.size) out[lang] = Object.fromEntries(map);
  }
  return out;
}

function loadLocalizationSettings(settings) {
  if ($("mod_language")) {
    $("mod_language").value = settings.mod_language || "ja";
  }
  l10nState.enabled = new Set();
  l10nState.data = {};
  const primary = l10nPrimaryLang();
  for (const [lang, entry] of Object.entries(settings.localizations || {})) {
    if (lang === primary || !L10N_LANGUAGES.some(l => l.code === lang)) continue;
    l10nState.enabled.add(lang);
    l10nState.data[lang] = {
      npc_name: entry.npc_name || "",
      garments: structuredClone(entry.garments || {}),
      weapons: structuredClone(entry.weapons || {}),
      voice_lines: structuredClone(entry.voice_lines || {}),
    };
    if (!l10nState.audioIds[lang]) l10nState.audioIds[lang] = new Map();
  }
  const ordered = l10nOrderedEnabled();
  l10nState.activeLang = ordered[0] || "";
  renderLocalization();
}

function resetLocalization() {
  const toRelease = [];
  for (const map of Object.values(l10nState.audioIds)) {
    if (map) toRelease.push(...map.values());
  }
  l10nState.enabled = new Set();
  l10nState.activeLang = "";
  l10nState.data = {};
  l10nState.audioIds = {};
  if ($("mod_language")) $("mod_language").value = "ja";
  if ($("l10n-paste-json")) $("l10n-paste-json").value = "";
  if ($("l10n-prompt-preview")) $("l10n-prompt-preview").value = "";
  if ($("l10n-status")) $("l10n-status").textContent = "";
  if ($("l10n-prompt-box")) $("l10n-prompt-box").open = false;
  if ($("l10n-import-json")) $("l10n-import-json").value = "";
  renderLocalization();
  if (toRelease.length) {
    api("/api/voice-release", { audio_ids: toRelease }).catch(() => {});
  }
}

function buildSourceTranslationTemplate() {
  const payload = { npc_name: $("npc_name")?.value?.trim() || "" };
  if ($("armor_support")?.value === "true") {
    const garments = {};
    for (const g of wardrobeCollect().appearance_parts?.garments || []) {
      if (g.id && g.name) garments[g.id] = g.name;
    }
    if (Object.keys(garments).length) payload.garments = garments;
  }
  if ($("weapon_mode")?.value === "original") {
    const weapons = {};
    const list = originalWeaponSettings(true);
    list.forEach((w, i) => { if (w.name) weapons[String(i)] = w.name; });
    if (Object.keys(weapons).length) payload.weapons = weapons;
  }
  if ($("voice_mode")?.value === "custom") {
    const lines = {};
    for (const [sid, list] of Object.entries(collectCustomVoiceLines())) {
      const cleaned = list.map(item => ({ id: item.id, text: item.text }));
      if (cleaned.length) lines[sid] = cleaned;
    }
    if (Object.keys(lines).length) payload.voice_lines = lines;
  }
  return payload;
}

function applySingleLangTranslation(lang, obj) {
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
    throw new Error(tr("翻訳JSONの形式が不正です"));
  }
  const target = l10nEnsureLang(lang);
  if (typeof obj.npc_name === "string") target.npc_name = obj.npc_name.trim();
  if (obj.garments && typeof obj.garments === "object" && !Array.isArray(obj.garments)) {
    target.garments = { ...target.garments };
    for (const [gid, gname] of Object.entries(obj.garments)) {
      if (typeof gname === "string" && gname.trim()) target.garments[gid] = gname.trim();
    }
  }
  if (obj.weapons && typeof obj.weapons === "object" && !Array.isArray(obj.weapons)) {
    target.weapons = { ...target.weapons };
    for (const [idx, wname] of Object.entries(obj.weapons)) {
      if (typeof wname === "string" && wname.trim()) target.weapons[String(idx)] = wname.trim();
    }
  }
  if (obj.voice_lines && typeof obj.voice_lines === "object" && !Array.isArray(obj.voice_lines)) {
    for (const [sid, entries] of Object.entries(obj.voice_lines)) {
      if (!Array.isArray(entries)) continue;
      for (const item of entries) {
        if (!item || typeof item !== "object" || !item.id) continue;
        const patch = {};
        if (typeof item.text === "string") patch.text = item.text.trim();
        if (typeof item.audio === "string" && item.audio.trim()) patch.audio = item.audio.trim();
        l10nSetVoiceLine(lang, sid, String(item.id), patch);
      }
    }
  }
}

function applyTranslationJsonText(rawText) {
  const stripped = rawText.trim().replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "").trim();
  const parsed = JSON.parse(stripped);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(tr("JSONはオブジェクト形式で指定してください"));
  }
  const primary = l10nPrimaryLang();
  const validCodes = new Set(L10N_LANGUAGES.map(l => l.code));
  const topLangs = Object.keys(parsed).filter(k => validCodes.has(k) && k !== primary);
  if (topLangs.length) {
    for (const lang of topLangs) {
      l10nState.enabled.add(lang);
      applySingleLangTranslation(lang, parsed[lang]);
    }
    if (!l10nState.activeLang || !l10nState.enabled.has(l10nState.activeLang)) {
      l10nState.activeLang = topLangs[0];
    }
    renderLocalization();
    refreshReviewSummary();
    return topLangs;
  }
  // Single-language JSON object: apply to active tab
  const targetLang = l10nState.activeLang || l10nOrderedEnabled()[0];
  if (!targetLang) {
    throw new Error(tr("先に追加する言語を1つ以上選んでください"));
  }
  applySingleLangTranslation(targetLang, parsed);
  renderLocalization();
  refreshReviewSummary();
  return [targetLang];
}

async function refreshL10nPromptPreview() {
  const targets = l10nOrderedEnabled();
  if (!targets.length || !$("l10n-prompt-preview")) return null;
  const scope = $("l10n-prompt-scope")?.value === "active" && l10nState.activeLang ? [l10nState.activeLang] : targets;
  const res = await api("/api/localization-prompt", {
    settings: collect(),
    source_lang: l10nPrimaryLang(),
    target_langs: scope,
    ui_lang: i18n.language === "en" ? "en" : "ja",
  });
  $("l10n-prompt-preview").value = res.prompt;
  return res.prompt;
}

async function copyL10nPrompt() {
  try {
    const prompt = await refreshL10nPromptPreview();
    $("l10n-prompt-box").open = true;
    if (prompt && navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(prompt);
      $("l10n-status").textContent = tr("AI翻訳用プロンプトをクリップボードにコピーしました");
    } else {
      $("l10n-status").textContent = tr("下の欄からAI翻訳用プロンプトをコピーしてください");
    }
  } catch (e) {
    error(e.message);
  }
}

function collectLangTtsItems(lang) {
  const baseVoice = collectCustomVoiceLines();
  const items = [];
  const orderedIds = voiceState.scenes.length
    ? voiceState.scenes.map(s => s.id)
    : Object.keys(baseVoice);
  for (const sid of orderedIds) {
    for (const line of baseVoice[sid] || []) {
      const loc = l10nFindVoiceLine(lang, sid, line.id);
      const text = String(loc?.text || line.text || "").trim();
      if (!text) continue;
      const rawAudio = loc?.audio ? String(loc.audio).trim() : "";
      const stem = rawAudio
        ? rawAudio.replace(/^.*[\\/]/, "").replace(/\.(?:wav|ogg|mp3|flac|m4a)$/i, "")
        : `${sid}_${line.id}`;
      items.push({ filename: stem || `${sid}_${line.id}`, text });
    }
  }
  return items;
}

function refreshReviewSummary() {
  if (state.step === 4 && state.choices && state.source) {
    try { summarize(collect()); } catch (_) {}
  }
}

function initLocalization() {
  if ($("mod_language")) {
    $("mod_language").onchange = () => {
      const primary = l10nPrimaryLang();
      l10nState.enabled.delete(primary);
      if (l10nState.activeLang === primary) {
        l10nState.activeLang = l10nOrderedEnabled()[0] || "";
      }
      renderLocalization();
      refreshReviewSummary();
    };
  }
  if ($("l10n-copy-prompt")) $("l10n-copy-prompt").onclick = copyL10nPrompt;
  if ($("l10n-prompt-scope")) $("l10n-prompt-scope").onchange = () => {
    if ($("l10n-prompt-box")?.open) refreshL10nPromptPreview();
  };
  if ($("l10n-prompt-box")) $("l10n-prompt-box").ontoggle = () => {
    if ($("l10n-prompt-box").open) refreshL10nPromptPreview();
  };
  if ($("l10n-export-source")) {
    $("l10n-export-source").onclick = () => {
      const modId = $("mod_id").value || "follower";
      download(`${modId}-translation-source-${l10nPrimaryLang()}.json`, buildSourceTranslationTemplate());
      $("l10n-status").textContent = tr("翻訳元JSONを書き出しました");
    };
  }
  if ($("l10n-export-all")) {
    $("l10n-export-all").onclick = () => {
      const modId = $("mod_id").value || "follower";
      download(`${modId}-localizations.json`, collectLocalizations());
      $("l10n-status").textContent = tr("多言語設定JSONを書き出しました");
    };
  }
  async function importL10nFile(file) {
    if (!file) return;
    try {
      const applied = applyTranslationJsonText(await file.text());
      $("l10n-status").textContent = tr("翻訳JSONを読み込みました（{0}）", applied.join(", "));
    } catch (e) {
      error(e.message);
    } finally {
      $("l10n-import-json").value = "";
    }
  }
  if ($("l10n-import-json")) {
    $("l10n-import-json").onchange = () => importL10nFile($("l10n-import-json").files[0]);
    bindFileDrop($("l10n-import-json").closest("label"), importL10nFile);
  }
  if ($("l10n-paste-json")) bindFileDrop($("l10n-paste-json"), importL10nFile);
  if ($("l10n-paste-apply")) {
    $("l10n-paste-apply").onclick = () => {
      const text = $("l10n-paste-json").value.trim();
      if (!text) return;
      try {
        const applied = applyTranslationJsonText(text);
        $("l10n-paste-json").value = "";
        $("l10n-status").textContent = tr("貼り付けた翻訳JSONを反映しました（{0}）", applied.join(", "));
      } catch (e) {
        error(e.message);
      }
    };
  }
}

function renderLocalization() {
  const picker = $("l10n-languages");
  const body = $("l10n-body");
  if (!picker || !body) return;
  const primary = l10nPrimaryLang();
  picker.replaceChildren();
  for (const lang of L10N_LANGUAGES) {
    const label = document.createElement("label");
    label.className = "checkbox l10n-lang-chip";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.dataset.l10nLang = lang.code;
    if (lang.code === primary) {
      cb.checked = true;
      cb.disabled = true;
      label.append(cb, document.createTextNode(`${lang.label} (${tr("メイン")})`));
    } else {
      cb.checked = l10nState.enabled.has(lang.code);
      cb.onchange = () => {
        if (cb.checked) {
          l10nState.enabled.add(lang.code);
          l10nEnsureLang(lang.code);
          l10nState.activeLang = lang.code;
        } else {
          l10nState.enabled.delete(lang.code);
          if (l10nState.activeLang === lang.code) {
            l10nState.activeLang = l10nOrderedEnabled()[0] || "";
          }
        }
        renderLocalization();
        refreshReviewSummary();
      };
      label.append(cb, document.createTextNode(lang.label));
    }
    picker.append(label);
  }

  const ordered = l10nOrderedEnabled();
  body.hidden = ordered.length === 0;
  if (!ordered.length) return;
  if (!l10nState.activeLang || !l10nState.enabled.has(l10nState.activeLang)) {
    l10nState.activeLang = ordered[0];
  }

  const tabs = $("l10n-tabs");
  tabs.replaceChildren();
  for (const code of ordered) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "secondary" + (code === l10nState.activeLang ? " active" : "");
    btn.dataset.l10nTab = code;
    btn.textContent = l10nLangInfo(code).label;
    btn.onclick = () => {
      l10nState.activeLang = code;
      renderLocalization();
    };
    tabs.append(btn);
  }

  const lang = l10nState.activeLang;
  const entry = l10nEnsureLang(lang);
  const editor = $("l10n-editor");
  editor.replaceChildren();

  // 1. NPC Name
  const npcLabel = document.createElement("label");
  npcLabel.textContent = tr("NPC名（{0}）", l10nLangInfo(lang).short);
  const npcInput = document.createElement("input");
  npcInput.type = "text";
  npcInput.maxLength = 128;
  npcInput.value = entry.npc_name || "";
  npcInput.placeholder = $("npc_name")?.value || "";
  npcInput.oninput = () => {
    entry.npc_name = npcInput.value;
    refreshReviewSummary();
  };
  npcLabel.append(npcInput);
  editor.append(npcLabel);

  // 2. Removable Garments (if armor_support enabled)
  if ($("armor_support")?.value === "true") {
    const garments = wardrobeCollect().appearance_parts?.garments || [];
    if (garments.length) {
      const h = document.createElement("h4");
      h.textContent = tr("衣服の表示名");
      editor.append(h);
      const grid = document.createElement("div");
      grid.className = "grid";
      for (const g of garments) {
        const lbl = document.createElement("label");
        lbl.textContent = `${g.name} (${g.id})`;
        const inp = document.createElement("input");
        inp.type = "text";
        inp.maxLength = 128;
        inp.value = entry.garments?.[g.id] || "";
        inp.placeholder = g.name;
        inp.oninput = () => {
          entry.garments[g.id] = inp.value;
        };
        lbl.append(inp);
        grid.append(lbl);
      }
      editor.append(grid);
    }
  }

  // 3. Original Weapons (if weapon_mode === 'original')
  if ($("weapon_mode")?.value === "original") {
    const weapons = originalWeaponSettings(true);
    if (weapons.length) {
      const h = document.createElement("h4");
      h.textContent = tr("オリジナル武器の表示名");
      editor.append(h);
      const grid = document.createElement("div");
      grid.className = "grid";
      weapons.forEach((w, idx) => {
        const lbl = document.createElement("label");
        lbl.textContent = tr("オリジナル武器 {0}: {1}", idx + 1, w.name);
        const inp = document.createElement("input");
        inp.type = "text";
        inp.maxLength = 128;
        inp.value = entry.weapons?.[String(idx)] || "";
        inp.placeholder = w.name;
        inp.oninput = () => {
          entry.weapons[String(idx)] = inp.value;
        };
        lbl.append(inp);
        grid.append(lbl);
      });
      editor.append(grid);
    }
  }

  // 4. Custom Voice subtitles & per-language voice audio overrides
  if ($("voice_mode")?.value === "custom") {
    const baseVoice = collectCustomVoiceLines();
    const sceneIds = voiceState.scenes.length
      ? voiceState.scenes.map(s => s.id).filter(id => (baseVoice[id] || []).length)
      : Object.keys(baseVoice);
    if (sceneIds.length) {
      const h = document.createElement("h4");
      h.textContent = tr("専用セリフ・言語別ボイス（未設定の音声はメイン言語のボイスを使用）");
      editor.append(h);

      let total = 0, translated = 0, voiced = 0;
      for (const sid of sceneIds) {
        for (const line of baseVoice[sid] || []) {
          total++;
          const loc = l10nFindVoiceLine(lang, sid, line.id);
          if (loc?.text && loc.text.trim()) translated++;
          if (l10nMatchedAudio(lang, sid, loc, line.id)) voiced++;
        }
      }
      const stats = document.createElement("p");
      stats.className = "hint";
      stats.textContent = tr("翻訳済み字幕: {0}/{1}本 · この言語の独自音声: {2}本（残り{3}本はメイン言語の音声を使用）",
        translated, total, voiced, total - voiced);
      editor.append(stats);

      const toolbar = document.createElement("div");
      toolbar.className = "voice-toolbar";
      const copyTts = document.createElement("button");
      copyTts.type = "button";
      copyTts.className = "secondary";
      copyTts.textContent = tr("この言語のTTS用JSONをコピー");
      copyTts.onclick = async () => {
        const items = collectLangTtsItems(lang);
        if (!items.length) return;
        const text = JSON.stringify(items, null, 2);
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
          $("l10n-status").textContent = tr("{0}のTTS用JSON（{1}件）をコピーしました", l10nLangInfo(lang).short, items.length);
        }
      };
      const exportTts = document.createElement("button");
      exportTts.type = "button";
      exportTts.className = "secondary";
      exportTts.textContent = tr("この言語のTTS用JSONを書き出し");
      exportTts.onclick = () => {
        const items = collectLangTtsItems(lang);
        if (!items.length) return;
        download(`${$("mod_id").value || "follower"}-tts-${lang}.json`, items);
        $("l10n-status").textContent = tr("{0}のTTS用JSON（{1}件）を書き出しました", l10nLangInfo(lang).short, items.length);
      };
      const zipLabel = document.createElement("label");
      zipLabel.className = "secondary voice-file-btn file-drop-target";
      zipLabel.textContent = tr("この言語の音声ZIPを一括読み込み");
      const zipIn = document.createElement("input");
      zipIn.type = "file";
      zipIn.accept = ".zip";
      zipIn.hidden = true;
      const uploadLangZip = async (file) => {
        if (!file) return;
        $("l10n-status").textContent = tr("音声ZIPを読み込んでいます…");
        try {
          const resp = await fetch("/api/voice-zip", {
            method: "POST",
            headers: { "Content-Type": "application/octet-stream", "X-Filename": encodeURIComponent(file.name) },
            body: file,
          });
          const res = await resp.json();
          if (!resp.ok) throw new Error(res.error || tr("音声ZIPの読み込みに失敗しました"));
          l10nEnsureLang(lang);
          const map = l10nState.audioIds[lang];
          for (const [k, id] of Object.entries(res.audio_ids || {})) map.set(k.toLowerCase(), id);
          renderLocalization();
          refreshReviewSummary();
          $("l10n-status").textContent = tr("{0}用に {1} 件の音声を読み込みました", l10nLangInfo(lang).short, res.count);
        } catch (e) {
          error(e.message);
        } finally {
          zipIn.value = "";
        }
      };
      zipIn.onchange = () => uploadLangZip(zipIn.files[0]);
      zipLabel.append(zipIn);
      bindFileDrop(zipLabel, uploadLangZip);

      const clearAudio = document.createElement("button");
      clearAudio.type = "button";
      clearAudio.className = "secondary";
      clearAudio.textContent = tr("この言語の音声をすべて解除");
      clearAudio.disabled = !(l10nState.audioIds[lang]?.size);
      clearAudio.onclick = () => {
        const ids = [...(l10nState.audioIds[lang]?.values() || [])];
        l10nState.audioIds[lang] = new Map();
        for (const list of Object.values(entry.voice_lines || {})) {
          for (const item of list || []) delete item.audio;
        }
        renderLocalization();
        refreshReviewSummary();
        if (ids.length) api("/api/voice-release", { audio_ids: ids }).catch(() => {});
        $("l10n-status").textContent = tr("{0}の独自音声を解除しました（メイン言語の音声を使用します）", l10nLangInfo(lang).short);
      };
      toolbar.append(copyTts, exportTts, zipLabel, clearAudio);
      editor.append(toolbar);

      const uiLang = i18n.language === "en" ? "en" : "ja";
      for (const sid of sceneIds) {
        const sceneMeta = voiceState.scenes.find(s => s.id === sid);
        const card = document.createElement("div");
        card.className = "voice-scene-card";
        const head = document.createElement("strong");
        head.textContent = sceneMeta ? `${uiLang === "en" ? sceneMeta.label_en : sceneMeta.label_ja} (${sid})` : sid;
        card.append(head);

        for (const line of baseVoice[sid] || []) {
          const loc = l10nFindVoiceLine(lang, sid, line.id);
          const row = document.createElement("div");
          row.className = "voice-line-row";
          const idBadge = document.createElement("code");
          idBadge.className = "voice-line-id";
          idBadge.textContent = `${sid}_${line.id}`;

          const inp = document.createElement("input");
          inp.type = "text";
          inp.maxLength = 250;
          inp.value = loc?.text || "";
          inp.placeholder = line.text || "";
          inp.oninput = () => {
            l10nSetVoiceLine(lang, sid, line.id, { text: inp.value });
          };

          const matched = l10nMatchedAudio(lang, sid, loc, line.id);
          const audioLabel = document.createElement("label");
          audioLabel.className = "voice-audio-btn secondary small";
          audioLabel.textContent = matched ? `♪ ${matched}` : tr("メイン音声を共有");
          const fileIn = document.createElement("input");
          fileIn.type = "file";
          fileIn.accept = ".wav,.ogg,.mp3,.flac,.m4a";
          fileIn.hidden = true;
          const uploadSingle = async (f) => {
            if (!f) return;
            try {
              const resp = await fetch("/api/voice-audio", {
                method: "POST",
                headers: { "Content-Type": "application/octet-stream", "X-Filename": encodeURIComponent(f.name) },
                body: f,
              });
              const res = await resp.json();
              if (!resp.ok) throw new Error(res.error || tr("音声の読み込みに失敗しました"));
              l10nEnsureLang(lang);
              l10nSetVoiceLine(lang, sid, line.id, { audio: res.filename });
              if (res.audio_id) l10nState.audioIds[lang].set(res.filename.toLowerCase(), res.audio_id);
              renderLocalization();
              refreshReviewSummary();
            } catch (e) {
              error(e.message);
            } finally {
              fileIn.value = "";
            }
          };
          fileIn.onchange = () => uploadSingle(fileIn.files[0]);
          audioLabel.append(fileIn);
          bindFileDrop(audioLabel, uploadSingle);
          bindFileDrop(row, uploadSingle);

          const clearBtn = document.createElement("button");
          clearBtn.type = "button";
          clearBtn.className = "secondary small";
          clearBtn.textContent = "×";
          clearBtn.title = tr("独自音声を解除");
          clearBtn.disabled = !matched;
          clearBtn.onclick = () => {
            const aid = l10nState.audioIds[lang]?.get(matched);
            l10nState.audioIds[lang]?.delete(matched);
            if (loc) delete loc.audio;
            renderLocalization();
            refreshReviewSummary();
            if (aid) api("/api/voice-release", { audio_ids: [aid] }).catch(() => {});
          };

          row.append(idBadge, inp, audioLabel, clearBtn);
          card.append(row);
        }
        editor.append(card);
      }
    }
  }
}
