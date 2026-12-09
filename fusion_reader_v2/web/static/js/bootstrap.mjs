import { renderLaboratoryFocus } from './lab_focus.mjs';
import { api } from './api.mjs';
import { appendPcmChunk, dialoguePcmStats, encodeDialogueWav, friendlyTtsMessage } from './audio.mjs';
import { applyControlState, createBusyControlState } from './busy.mjs';
import { clearDialogueTimers, createDialogueState } from './dialogue.mjs';
import { collectElements } from './ui.mjs';
import { createPreparationController } from './preparation.mjs';
import { createAudioExportController } from './audio_export.mjs';
import { createNotesController, LAB_NOTES_DOC_ID } from './notes.mjs';
import { createMediaController } from './media.mjs';
import { createDictationController } from './dictation.mjs';
import { createPandaDialog } from './panda_dialog.mjs';
import { createReadingHighlight } from './reading_highlight.mjs';
import { startDesktopLifetime } from './desktop_lifetime.mjs';

const SKIN_STORAGE_KEY = 'pandafusion.skin.v1';
const COLLAPSED_PANEL_STORAGE_KEY = 'pandafusion.panel.collapsed.v1';
const LAB_COLLAPSED_STORAGE_KEY = 'pandafusion.lab.collapsed.v1';
const EXTERNAL_RESEARCH_STORAGE_KEY = 'pandafusion.lab.external_research.v1';
const SKINS = new Set(['classic', 'neon']);

function setSkin(value, { persist = true } = {}) {
  const skin = SKINS.has(String(value || '')) ? String(value) : 'classic';
  document.documentElement.dataset.skin = skin;
  for (const button of document.querySelectorAll('[data-skin-choice]')) {
    const selected = button.dataset.skinChoice === skin;
    button.classList.toggle('active', selected);
    button.setAttribute('aria-pressed', String(selected));
  }
  if (persist) {
    try { window.localStorage.setItem(SKIN_STORAGE_KEY, skin); } catch (_) {}
  }
}

function initializeSkin() {
  let saved = 'classic';
  try { saved = window.localStorage.getItem(SKIN_STORAGE_KEY) || 'classic'; } catch (_) {}
  setSkin(saved, { persist: false });
  for (const button of document.querySelectorAll('[data-skin-choice]')) {
    button.addEventListener('click', () => {
      setSkin(button.dataset.skinChoice);
      button.closest('details')?.removeAttribute('open');
    });
  }
}

const els = collectElements();
const externalResearchToggle = document.getElementById('allowExternalResearch');
if (externalResearchToggle) {
  try {
    externalResearchToggle.checked = window.localStorage.getItem(EXTERNAL_RESEARCH_STORAGE_KEY) === 'true';
  } catch (_) {}
  externalResearchToggle.addEventListener('change', () => {
    try {
      window.localStorage.setItem(EXTERNAL_RESEARCH_STORAGE_KEY, String(externalResearchToggle.checked));
    } catch (_) {}
  });
  window.addEventListener('storage', event => {
    if (event.storageArea === window.localStorage && (event.key === EXTERNAL_RESEARCH_STORAGE_KEY || !event.key)) {
      externalResearchToggle.checked = event.newValue === 'true';
    }
  });
}
startDesktopLifetime();
const readingHighlight = createReadingHighlight({
  player: els.player, container: els.chunk, indicator: els.readingHighlightStatus,
  request: (audioURL, signal, retry) => api('/api/read/timings', { audio_url: audioURL, retry }, { signal })
});
const HIGHLIGHT_COLOR_STORAGE_KEY = 'pandafusion.reader.highlight.color.v1';
const HIGHLIGHT_COLORS = new Set(['green', 'cyan', 'blue', 'yellow', 'pink', 'violet', 'off']);
function setHighlightColor(value, { persist = true } = {}) {
  const color = HIGHLIGHT_COLORS.has(value) ? value : 'green';
  els.readingHighlightColor.value = color;
  els.chunk.dataset.highlightColor = color;
  readingHighlight.setEnabled(color !== 'off');
  if (persist) {
    try { window.localStorage.setItem(HIGHLIGHT_COLOR_STORAGE_KEY, color); } catch (_) {}
  }
}
let savedHighlightColor = 'green';
try { savedHighlightColor = window.localStorage.getItem(HIGHLIGHT_COLOR_STORAGE_KEY) || 'green'; } catch (_) {}
setHighlightColor(savedHighlightColor, { persist: false });
els.readingHighlightColor.addEventListener('change', () => setHighlightColor(els.readingHighlightColor.value));
const readerAppearanceFields = [
  [els.readerTextColor, 'color'],
  [els.readerTextFont, 'font'],
  [els.readerTextSize, 'size']
];
for (const [field, preference] of readerAppearanceFields) {
  const storageKey = `pandafusion.reader.text.${preference}.v1`;
  try { field.value = window.localStorage.getItem(storageKey) || 'default'; } catch (_) {}
  if (!field.value) field.value = 'default';

  const apply = () => {
    if (preference === 'size') {
      if (field.value === 'default') els.chunk.style.removeProperty('--reader-text-size');
      else els.chunk.style.setProperty('--reader-text-size', `${field.value}px`);
    } else {
      els.chunk.setAttribute(`data-text-${preference}`, field.value);
    }
  };
  apply();
  field.addEventListener('change', () => {
    apply();
    try { window.localStorage.setItem(storageKey, field.value); } catch (_) {}
  });
}
function setReaderAppearanceOpen(open) {
  els.readerAppearance.hidden = !open;
  els.readerAppearanceToggle.setAttribute('aria-expanded', String(open));
}
els.readerAppearanceToggle.addEventListener('click', () => setReaderAppearanceOpen(els.readerAppearance.hidden));
els.readerAppearance.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  setReaderAppearanceOpen(false);
  els.readerAppearanceToggle.focus();
});
const pandaDialog = createPandaDialog();
initializeSkin();
let status = null;
let lastRenderedDocId = '';
let lastRenderedBlockIndex = 0;
let lastRenderedBlockText = '';
let audioLifecycleSequence = 0;
let activeReadController = null;
let activeReadRequest = 0;
let pendingReaderPlayback = null;
const READER_HIGHLIGHT_START_WAIT_MS = 8_000;
let voiceCatalogRefreshInFlight = false;
let readerSeeking = false;
let readerEdit = null;
let readerEditBusy = false;
let readerEditInput = null;
const READER_RATE_STORAGE_KEY = 'pandafusion.reader.rate.v1';
const busyControls = createBusyControlState(
  (availability, busyLeaseCount) => applyControlState(els, availability, busyLeaseCount),
  null,
  els.noteInput ? els.noteInput.value : ''
);
const dialogue = createDialogueState();
function setCollapsedPanel(panel, { persist = true } = {}) {
  const readerCollapsed = panel === 'reader';
  const labCollapsed = panel === 'lab';
  els.appRoot.classList.toggle('reader-collapsed', readerCollapsed);
  els.appRoot.classList.toggle('lab-collapsed', labCollapsed);
  els.readerToggle.setAttribute('aria-expanded', String(!readerCollapsed));
  els.readerToggle.title = readerCollapsed ? 'Mostrar lector' : 'Plegar lector y ampliar el Laboratorio';
  els.labToggle.setAttribute('aria-expanded', String(!labCollapsed));
  els.labContent.hidden = labCollapsed;
  if (labCollapsed && (dialogue.active || dialogue.starting)) stopDialogue();
  if (persist) {
    try { window.localStorage.setItem(COLLAPSED_PANEL_STORAGE_KEY, panel); } catch (_) {}
  }
}

let collapsedPanel = '';
try {
  collapsedPanel = window.localStorage.getItem(COLLAPSED_PANEL_STORAGE_KEY)
    ?? (window.localStorage.getItem(LAB_COLLAPSED_STORAGE_KEY) === 'true' ? 'lab' : '');
} catch (_) {}
setCollapsedPanel(collapsedPanel, { persist: false });
for (const [panel, toggle] of [['reader', els.readerToggle], ['lab', els.labToggle]]) {
  toggle.addEventListener('click', () => {
    setCollapsedPanel(toggle.getAttribute('aria-expanded') === 'true' ? panel : '');
  });
}

const preparation = createPreparationController({ api, elements: els, beginBusyLease, wait, log });
const renderPrepareStatus = preparation.renderStatus;
const prepareDocument = preparation.start;
const cancelPrepare = preparation.cancel;
const audioExport = createAudioExportController({
  api, elements: els, beginBusyLease, wait, log, getStatus: () => status
});
const syncAudioExportInputs = audioExport.syncInputs;
const renderAudioExportStatus = audioExport.renderStatus;
const startAudioExport = audioExport.start;
const cancelAudioExport = audioExport.cancel;
const notesController = createNotesController({
  api, elements: els, beginBusyLease, busyControls, getStatus: () => status,
  renderMainStatus: data => renderStatus(data), log, dialog: pandaDialog
});
const refreshNotes = notesController.refresh;
const saveCurrentNote = notesController.save;
const mediaController = createMediaController({
  elements: els,
  log,
  refreshMainStatus: () => refresh()
});
const dictationController = createDictationController({
  api,
  elements: els,
  refreshMainStatus: data => renderStatus(data),
  log,
  dialog: pandaDialog
});

function beginBusyLease() {
  return busyControls.beginBusyLease();
}

function setReferenceMode(enabled) {
  if (els.referenceModeToggle) {
    els.referenceModeToggle.checked = Boolean(enabled);
  }
}

function ttsActionAvailable(data) {
  const services = data && data.services && typeof data.services === 'object' ? data.services : {};
  const tts = services.tts && typeof services.tts === 'object' ? services.tts : data && data.tts || {};
  return Boolean(tts && (tts.ready || tts.ok));
}

function renderGracefulResearchFailure(data, traceText='') {
  if (!data || !data.external_research || !data.answer) {
    return false;
  }
  addChatMessage('assistant', data.answer);
  if (traceText) {
    addChatMessage('system', traceText);
  }
  const info = dialogueModeSummary(data);
  setDialogueInfo(`${laboratoryModeSummary()} ${info}${traceText ? ` | ${traceText}` : ''}`);
  log(`Investigación externa incompleta: ${data.detail || data.error || 'external_research_failed'}. ${traceText}`.trim());
  return true;
}

function log(text) {
  els.log.textContent = text;
}

function formatPlaybackTime(seconds) {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${Math.floor(value / 60)}:${String(value % 60).padStart(2, '0')}`;
}

function syncReaderPlayer() {
  const duration = Number(els.player.duration);
  const hasAudio = Boolean(els.player.src) && Number.isFinite(duration) && duration > 0;
  const current = hasAudio ? Math.max(0, Math.min(duration, Number(els.player.currentTime) || 0)) : 0;
  els.readerPlayerToggleBtn.disabled = !hasAudio;
  els.readerPlayerSeek.disabled = !hasAudio;
  els.readerPlayerSeek.max = String(hasAudio ? duration : 0);
  if (!readerSeeking || !hasAudio) {
    els.readerPlayerSeek.value = String(current);
  }
  els.readerPlayerToggleBtn.textContent = els.player.paused ? '▶ Reproducir' : '❚❚ Pausar';
  els.readerPlayerTime.textContent = `${formatPlaybackTime(current)} / ${formatPlaybackTime(duration)}`;
}

function setReaderPlaybackRate(value, { persist = true } = {}) {
  const requested = Number(value);
  const rate = Number.isFinite(requested) ? Math.max(1, Math.min(3, Math.round(requested * 4) / 4)) : 1;
  els.readerPlaybackRate.value = String(rate);
  els.readerPlaybackRateValue.value = `${String(rate).replace('.', ',')}×`;
  els.player.defaultPlaybackRate = rate;
  els.player.playbackRate = rate;
  els.player.preservesPitch = true;
  if (persist) {
    try { window.localStorage.setItem(READER_RATE_STORAGE_KEY, String(rate)); } catch (_) {}
  }
}

function seekReaderPlayer() {
  const duration = Number(els.player.duration);
  const target = Number(els.readerPlayerSeek.value);
  if (Number.isFinite(duration) && duration > 0 && Number.isFinite(target)) {
    els.player.currentTime = Math.max(0, Math.min(duration, target));
    readingHighlight.sync();
  }
}

function toggleReaderPlayer() {
  if (!els.player.src) return;
  pendingReaderPlayback = null;
  if (els.player.paused) {
    els.player.play().catch(() => log('No pude iniciar la reproducción.'));
  } else {
    els.player.pause();
  }
}

function wait(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function dialogueFlushWaitMs() {
  return dialogue.finalFlushMs;
}

function visibleChunkIndex() {
  const current = status && Number(status.current || 0);
  return current > 0 ? current - 1 : null;
}

function fmtMs(ms) {
  const value = Math.max(0, Number(ms || 0));
  if (value >= 1000) {
    return `${(value / 1000).toFixed(2)}s`;
  }
  return `${Math.round(value)}ms`;
}

function formatDialogueTrace(data, trace, responseWallMs) {
  const server = data && data.trace && typeof data.trace === 'object' ? data.trace : {};
  const sttTimings = server.stt_timings && typeof server.stt_timings === 'object' ? server.stt_timings : {};
  const recordedMs = trace && Number(trace.recordedMs || 0) > 0
    ? Number(trace.recordedMs || 0)
    : (trace && trace.speechStopAt && trace.speechStartAt ? trace.speechStopAt - trace.speechStartAt : 0);
  const fromStopMs = trace && trace.speechStopAt && trace.responseAt ? trace.responseAt - trace.speechStopAt : responseWallMs;
  const uploadAndServerMs = trace && trace.sendStartedAt && trace.responseAt ? trace.responseAt - trace.sendStartedAt : responseWallMs;
  const parts = [
    `Traza turno ${trace && trace.turnId || '?'}`,
    `audio ${fmtMs(recordedMs)}`,
    `WAV ${Math.round(Number(trace && (trace.audioSizeBytes || trace.blobSize) || 0) / 1024)}KB`,
    `RMS ${Number(trace && trace.micRms || 0).toFixed(4)}`,
    `pico ${Number(trace && trace.micPeak || 0).toFixed(4)}`,
    `voz ${trace && trace.voiceDetected ? 'sí' : 'no'}`,
    `corte ${trace && trace.captureStopReason || 'n/d'}`,
    `silencio corte ${fmtMs(dialogue.silenceStopMs)}`,
    `flush ${fmtMs(trace && trace.flushWaitMs || 0)}`,
    `subida+servidor ${fmtMs(uploadAndServerMs)}`,
    `STT ${fmtMs(data && data.stt_ms)}`
  ];
  if (sttTimings.convert_ms !== undefined || sttTimings.decode_ms !== undefined) {
    parts.push(`ffmpeg ${fmtMs(sttTimings.convert_ms || 0)}`);
    parts.push(`whisper ${fmtMs(sttTimings.decode_ms || 0)}`);
  }
  parts.push(`intención ${fmtMs(server.intent_ms || 0)}`);
  parts.push(`nota ${fmtMs(server.note_ms || 0)}`);
  if (data?.external_research) {
    const provider = { searxng: 'SearXNG', openclaw_bridge: 'OpenClaw', reader_sources: 'enlaces guardados', reader_source: 'fuente pública' }[data.external_provider];
    parts.push(provider
      ? `investigación ${provider} ${fmtMs(server.external_ms || 0)}`
      : 'búsqueda sin ejecutar');
  } else if (data?.detail === 'external_research_intent_unclear') {
    parts.push('búsqueda pendiente de aclaración');
  } else {
    parts.push(`chat ${fmtMs(data && data.chat_ms)}`);
  }
  parts.push(`voz ${fmtMs(data && data.tts_ms)}`);
  parts.push(`desde fin de habla ${fmtMs(fromStopMs)}`);
  parts.push(`total servidor ${fmtMs(server.server_total_ms || data && data.duration_ms || 0)}`);
  return parts.join(' | ');
}

function selectLocalFemaleSpanishVoice() {
  if (!('speechSynthesis' in window) || typeof window.speechSynthesis.getVoices !== 'function') {
    return null;
  }
  const voices = window.speechSynthesis.getVoices() || [];
  if (!voices.length) {
    return null;
  }
  const spanish = voices.filter(voice => String(voice.lang || '').toLowerCase().startsWith('es'));
  const pool = spanish.length ? spanish : voices;
  const femaleHints = /(female|mujer|femenina|m[oó]nica|monica|paulina|helena|elena|sabina|soledad|laura|lucia|luc[ií]a|maria|mar[ií]a|carmen|isabel|paloma|google espa[ñn]ol)/i;
  const maleHints = /(male|hombre|masculina|pablo|jorge|juan|carlos|diego|miguel|antonio|enrique|ricardo)/i;
  return (
    pool.find(voice => femaleHints.test(`${voice.name} ${voice.voiceURI}`) && !maleHints.test(`${voice.name} ${voice.voiceURI}`)) ||
    spanish.find(voice => !maleHints.test(`${voice.name} ${voice.voiceURI}`)) ||
    spanish[0] ||
    null
  );
}

if ('speechSynthesis' in window) {
  window.speechSynthesis.onvoiceschanged = () => {
    selectLocalFemaleSpanishVoice();
  };
}

function speakLocal(text, onDone) {
  if (!('speechSynthesis' in window)) {
    if (typeof onDone === 'function') {
      onDone();
    }
    return;
  }
  const clean = String(text || '').trim();
  if (!clean) {
    if (typeof onDone === 'function') {
      onDone();
    }
    return;
  }
  try {
    window.speechSynthesis.cancel();
    dialogue.localSpeechStartedAt = performance.now();
    dialogue.suppressUntil = Math.max(dialogue.suppressUntil || 0, dialogue.localSpeechStartedAt + dialogue.localSelfMuteMs);
    const utterance = new SpeechSynthesisUtterance(clean);
    utterance.lang = 'es-ES';
    const selectedVoice = selectLocalFemaleSpanishVoice();
    if (selectedVoice) {
      utterance.voice = selectedVoice;
      utterance.lang = selectedVoice.lang || 'es-ES';
    }
    utterance.rate = 1.08;
    utterance.onend = () => {
      if (typeof onDone === 'function') {
        onDone();
      }
    };
    utterance.onerror = () => {
      if (typeof onDone === 'function') {
        onDone();
      }
    };
    window.speechSynthesis.speak(utterance);
  } catch (_) {
    if (typeof onDone === 'function') {
      onDone();
    }
  }
}

function setImportProgress(percent) {
  const value = Math.max(0, Math.min(100, Number(percent || 0)));
  els.importProgress.value = value;
}

function updateQuickTextInfo(message = '') {
  const characters = String(els.quickTextInput && els.quickTextInput.value || '').length;
  els.quickTextInfo.textContent = message || `${characters.toLocaleString('es-AR')} caracteres. Nada se guardará automáticamente.`;
}

function quickTextIsActive() {
  const main = status && status.main_document && typeof status.main_document === 'object' ? status.main_document : {};
  return String(main.source_type || status && status.document && status.document.source_type || '') === 'quick_text';
}

async function loadQuickText(fromCursor = false) {
  const text = String(els.quickTextInput.value || '');
  if (!text.trim()) {
    updateQuickTextInfo('Pegá algún texto antes de leer.');
    els.quickTextInput.focus();
    return;
  }
  const startOffset = fromCursor ? Number(els.quickTextInput.selectionStart || 0) : 0;
  const releaseBusy = beginBusyLease();
  try {
    resetAudioLifecycle('Reemplazando la lectura activa por texto temporal.');
    const data = await api('/api/quick-text', {
      text,
      title: 'Texto pegado',
      start_offset: startOffset,
    });
    renderStatus(data);
    const quick = data.quick_text || {};
    updateQuickTextInfo(`${Number(quick.characters || text.length).toLocaleString('es-AR')} caracteres · ${data.total || 0} bloques · temporal.`);
    log(`Texto rápido listo desde el bloque ${quick.start_chunk || data.current || 1}. Generando voz...`);
    await readCurrent();
  } catch (err) {
    const max = err && err.data && err.data.max_characters;
    updateQuickTextInfo(max ? `El límite es ${Number(max).toLocaleString('es-AR')} caracteres.` : `No pude cargar el texto: ${err.message}`);
    log(`No pude leer el texto pegado: ${err.message}`);
  } finally {
    releaseBusy();
  }
}

async function clearQuickText() {
  els.quickTextInput.value = '';
  updateQuickTextInfo();
  resetAudioLifecycle('Texto rápido descartado.');
  if (!quickTextIsActive()) {
    return;
  }
  const releaseBusy = beginBusyLease();
  try {
    const data = await api('/api/document/clear', {});
    renderStatus(data);
    log('Texto rápido eliminado; no quedó una copia persistente.');
  } catch (err) {
    log(`No pude limpiar el texto rápido: ${err.message}`);
  } finally {
    releaseBusy();
  }
}



function voiceLabel(filename) {
  const labels = {
    'female_01.wav': 'M01 — Afrodita',
    'female_02.wav': 'M02 — Atenea',
    'female_03.wav': 'M03 — Hera',
    'female_04.wav': 'M04 — Freyja',
    'female_05.wav': 'M05 — Isis',
    'female_06.wav': 'M06 — Lakshmi',
    'female_07.wav': 'M07 — Selene',
    'Lucy_Cunningham.wav': 'M08 — Perséfone',
    'Lisa_Gerrard.wav': 'M09 — Hécate',
    'male_01.wav': 'V01 — Zeus',
    'male_02.wav': 'V02 — Odín',
    'male_03.wav': 'V03 — Shiva',
    'male_04.wav': 'V04 — Anubis',
    'male_05.wav': 'V05 — Apolo',
    'Morgan_Freeman CC3.wav': 'V06 — Hermes',
    'James_Earl_Jones CC3.wav': 'V07 — Ares',
    'David_Attenborough CC3.wav': 'V08 — Heimdall',
    'Clint_Eastwood CC3.wav': 'V09 — Hades',
    'Clint_Eastwood CC3 (enhanced).wav': 'V10 — Thor',
    'arnold.wav': 'V11 — Hércules'
  };
  return labels[filename] || filename;
}

function voiceGroup(filename) {
  const m = ['female_01.wav', 'female_02.wav', 'female_03.wav', 'female_04.wav', 'female_05.wav', 'female_06.wav', 'female_07.wav', 'Lucy_Cunningham.wav', 'Lisa_Gerrard.wav'];
  const v = ['male_01.wav', 'male_02.wav', 'male_03.wav', 'male_04.wav', 'male_05.wav', 'Morgan_Freeman CC3.wav', 'James_Earl_Jones CC3.wav', 'David_Attenborough CC3.wav', 'Clint_Eastwood CC3.wav', 'Clint_Eastwood CC3 (enhanced).wav', 'arnold.wav'];
  if (m.includes(filename) || filename.startsWith('female_')) return 'Voces M';
  if (v.includes(filename) || filename.startsWith('male_')) return 'Voces V';
  return 'Otras voces';
}

function voiceSortKey(filename) {
  const order = [
    'female_01.wav', 'female_02.wav', 'female_03.wav', 'female_04.wav', 'female_05.wav', 'female_06.wav', 'female_07.wav', 'Lucy_Cunningham.wav', 'Lisa_Gerrard.wav',
    'male_01.wav', 'male_02.wav', 'male_03.wav', 'male_04.wav', 'male_05.wav', 'Morgan_Freeman CC3.wav', 'James_Earl_Jones CC3.wav', 'David_Attenborough CC3.wav', 'Clint_Eastwood CC3.wav', 'Clint_Eastwood CC3 (enhanced).wav', 'arnold.wav'
  ];
  const idx = order.indexOf(filename);
  return idx === -1 ? 999 : idx;
}

function voiceColor(filename) {
  const colors = {
    'female_01.wav': '#ffb3ba', 'female_02.wav': '#ffdfba', 'female_03.wav': '#ffffba', 'female_04.wav': '#baffc9', 'female_05.wav': '#bae1ff', 'female_06.wav': '#eecbff', 'female_07.wav': '#ffc1e3', 'Lucy_Cunningham.wav': '#21d07a', 'Lisa_Gerrard.wav': '#38c6d8',
    'male_01.wav': '#ff7474', 'male_02.wav': '#ffc857', 'male_03.wav': '#4cc9f0', 'male_04.wav': '#7209b7', 'male_05.wav': '#4895ef', 'Morgan_Freeman CC3.wav': '#f1f5ef', 'James_Earl_Jones CC3.wav': '#ff4d4d', 'David_Attenborough CC3.wav': '#a0d468', 'Clint_Eastwood CC3.wav': '#8e44ad', 'Clint_Eastwood CC3 (enhanced).wav': '#9b59b6', 'arnold.wav': '#e67e22'
  };
  return colors[filename] || 'var(--text)';
}

async function refreshVoices() {
  try {
    const data = await api('/api/voices');
    renderVoices(data);
  } catch (err) {
    log(`No pude cargar el catálogo de voces: ${err.message}`);
  }
}

function renderVoices(data) {
  if (!data || !Array.isArray(data.voices)) return;
  for (const select of [els.voiceSelect, els.dictationVoiceSelect]) {
    renderVoiceSelect(select, data);
  }
}

function renderVoiceSelect(select, data) {
  if (!select) return;
  const hadMany = select.options.length > 1;
  const gotMany = data.voices.length > 1;
  if (!gotMany && hadMany) {
    if (data.current) select.value = data.current;
    return;
  }
  select.replaceChildren();
  select.dataset.catalogSource = String(data.source || 'provider');
  select.title = data.source === 'known_fallback'
    ? 'Catálogo conocido de Fusion. El motor de voz todavía no está listo.'
    : 'Voces disponibles en el motor activo de Fusion.';

  const sorted = [...data.voices].sort((a, b) => voiceSortKey(a) - voiceSortKey(b));

  const groups = {
    'Voces M': [],
    'Voces V': [],
    'Otras voces': []
  };

  sorted.forEach(v => {
    const group = voiceGroup(v);
    if (!groups[group]) groups[group] = [];
    groups[group].push(v);
  });

  ['Voces M', 'Voces V', 'Otras voces'].forEach(groupName => {
    const voices = groups[groupName];
    if (voices.length === 0) return;

    const g = document.createElement('optgroup');
    g.label = groupName;

    voices.forEach(v => {
      const opt = document.createElement('option');
      opt.value = v;
      opt.textContent = `● ${voiceLabel(v)}`;
      opt.title = v;
      opt.dataset.voiceColor = voiceColor(v);
      if (v === data.current) opt.selected = true;
      g.appendChild(opt);
    });
    select.appendChild(g);
  });
}

async function changeVoice() {
  const voice = String(els.voiceSelect.value || '');
  if (!voice) return;
  const releaseBusy = beginBusyLease();
  try {
    resetAudioLifecycle('Cambiando voz; audio anterior detenido.');
    dictationController.stopSpeech();
    const data = await api('/api/voice', { voice });
    renderStatus(data);
    log(`Voz cambiada a ${voice}.`);
  } catch (err) {
    log(`No pude cambiar la voz: ${err.message}`);
    await refreshVoices();
  } finally {
    releaseBusy();
  }
}

async function changeDictationVoice() {
  els.voiceSelect.value = els.dictationVoiceSelect.value;
  await changeVoice();
}

async function ensureVoiceCatalog() {
  const selectorsReady = [els.voiceSelect, els.dictationVoiceSelect]
    .filter(Boolean)
    .every(select => select.options.length > 1);
  if (selectorsReady || voiceCatalogRefreshInFlight) return;
  voiceCatalogRefreshInFlight = true;
  try {
    await refreshVoices();
  } finally {
    voiceCatalogRefreshInFlight = false;
  }
}

function renderVoiceStatus(voice) {
  for (const select of [els.voiceSelect, els.dictationVoiceSelect]) {
    if (select && voice && select.value !== voice) select.value = voice;
  }
  if (els.voiceSelect.options.length <= 1 || els.dictationVoiceSelect.options.length <= 1) {
    ensureVoiceCatalog();
  }
}

function resetReaderViewport() {
  const reader = document.querySelector('.reader');
  if (reader && typeof reader.scrollTop === 'number') {
    reader.scrollTop = 0;
  }
  if (els.chunk && typeof els.chunk.scrollTop === 'number') {
    els.chunk.scrollTop = 0;
  }
}

function syncReaderEditControls() {
  if (!els.readerEditOpen) return;
  els.readerEditOpen.disabled = readerEditBusy || !status?.document?.loaded;
  els.readerEditSave.disabled = readerEditBusy;
  els.readerEditCancel.disabled = readerEditBusy;
  els.readerEditText.readOnly = readerEditBusy;
}

function showReaderEditor(open) {
  els.readerEditor.hidden = !open;
  els.chunk.hidden = open;
  els.readerControls.hidden = open;
  els.readerEditor.closest('main').classList.toggle('reader-editing', open);
  if (open) {
    els.readerEditText.focus();
  } else {
    readerEdit = null;
    els.readerEditText.value = '';
    els.readerEditStatus.textContent = '';
    readingHighlight.sync();
  }
}

function readerTextSelection() {
  const selection = window.getSelection();
  if (!selection?.rangeCount || !status?.document?.loaded || els.chunk.hidden) return null;
  const range = selection.getRangeAt(0);
  if (!els.chunk.contains(range.startContainer) || !els.chunk.contains(range.endContainer)) return null;
  const prefix = document.createRange();
  prefix.selectNodeContents(els.chunk);
  prefix.setEnd(range.startContainer, range.startOffset);
  const start = prefix.toString().length;
  return { block: visibleChunkIndex(), start, end: start + range.toString().length };
}

function startEditAtSelection(action = null) {
  if (readerEditInput) {
    if (action) readerEditInput.push(action);
    return true;
  }
  if (!els.readerEditOpen || readerEdit || readerEditBusy) return false;
  const selection = readerTextSelection();
  if (!selection) return false;
  readerEditInput = action ? [action] : [];
  void openReaderEditor(selection).finally(() => { readerEditInput = null; });
  return true;
}

async function openReaderEditor(selection = null) {
  if (readerEdit || readerEditBusy || !status?.document?.loaded) return;
  readerEditBusy = true;
  syncReaderEditControls();
  try {
    const suffix = selection ? `?${new URLSearchParams(selection)}` : '';
    const snapshot = await api(`/api/reader/edit${suffix}`);
    if (snapshot.doc_id !== status?.doc_id || snapshot.document_generation !== status?.document_generation) {
      await refresh();
      log('Cambió el documento activo. Volvé a abrir el editor.');
      return;
    }
    invalidatePendingRead();
    els.player.pause();
    els.readerEditText.value = snapshot.text;
    readerEdit = {
      doc_id: snapshot.doc_id,
      document_generation: snapshot.document_generation,
      original: els.readerEditText.value
    };
    els.readerEditText.readOnly = false;
    showReaderEditor(true);
    if (selection) {
      els.readerEditText.setSelectionRange(snapshot.selection_start, snapshot.selection_end);
      // Apply the key that opened the editor as a native, undoable edit.
      for (const { command, value } of readerEditInput || []) {
        document.execCommand(command, false, value);
      }
    }
  } catch (error) {
    log(`No pude abrir el editor. ${error.data?.detail || error.message}`);
  } finally {
    readerEditBusy = false;
    syncReaderEditControls();
  }
}

async function saveReaderEdit() {
  if (!readerEdit || readerEditBusy) return;
  readerEditBusy = true;
  syncReaderEditControls();
  els.readerEditStatus.textContent = 'Guardando la copia de Word…';
  try {
    const { doc_id, document_generation } = readerEdit;
    const data = await api('/api/reader/edit', { doc_id, document_generation, text: els.readerEditText.value });
    if (data.edited_copy) resetAudioLifecycle();
    showReaderEditor(false);
    renderStatus(data);
    log(data.edited_copy ? `Copia guardada en ${data.edited_copy.path}` : 'El documento sigue igual.');
  } catch (error) {
    els.readerEditStatus.textContent = error.data?.detail || error.message;
  } finally {
    readerEditBusy = false;
    syncReaderEditControls();
    if (!readerEdit) els.readerEditOpen.focus();
  }
}

async function cancelReaderEdit() {
  if (!readerEdit || readerEditBusy) return;
  if (els.readerEditText.value !== readerEdit.original) {
    const discard = await pandaDialog.confirm({
      title: '¿Descartar la edición?',
      message: 'Se perderán los cambios de esta edición.',
      danger: true
    });
    if (!discard) return;
  }
  showReaderEditor(false);
  els.readerEditOpen.focus();
}

function renderStatus(data, scopedLaboratory = false) {
  const sameContext = status?.document_generation === data.document_generation
    && status?.laboratory_mode?.mode === data.laboratory_mode?.mode;
  if (status?.document_generation != null && data.document_generation != null && !sameContext) invalidateLaboratoryTurn();
  if (!scopedLaboratory) data.laboratory_focus = sameContext ? status?.laboratory_focus : {};
  const selectedNotesDocId = data.doc_id || LAB_NOTES_DOC_ID;
  const notesState = notesController.state();
  const shouldRefreshNotes = selectedNotesDocId !== notesState.docId || data.current !== notesState.current || Boolean(data.notes && data.notes.count !== notesState.items.length);
  const nextDocId = String(data.doc_id || data.document && data.document.doc_id || '');
  const nextBlockIndex = Number(data.current || data.document && data.document.current || 0);
  status = data;
  syncReaderEditControls();
  busyControls.setStatus(data, els.noteInput ? els.noteInput.value : '');
  renderReasoningStatus(data.reasoning || {});
  renderProfileStatus(data.profile || {});
  renderVeilStatus(data.veil || {});
  renderChatProviderStatus(data.chat_provider || {});
  renderLaboratoryMode(data.laboratory_mode || {});
  if (!dialogue.active && !dialogue.processing && !dialogue.speaking) {
    setDialogueInfo(`Diálogo apagado. ${laboratoryModeSummary()}`);
  }
  const header = documentHeaderState(data);
  els.docTitle.textContent = header.title;
  els.docMeta.textContent = header.meta;
  const mainDocument = data.main_document && typeof data.main_document === 'object' ? data.main_document : {};
  els.mainDocTitle.textContent = mainDocument.title || data.title || 'Ningún documento principal';
  els.mainDocMeta.textContent = mainDocument.doc_id ? `${mainDocument.doc_id} | ${mainDocument.total || data.total || 0} bloques` : 'Sin lectura activa.';
  renderReferenceDocuments(Array.isArray(data.reference_documents) ? data.reference_documents : []);
  renderLabFocus(data.laboratory_focus || {});
  els.jumpInput.max = data.total || 1;
  els.jumpInput.value = data.current || 1;
  readingHighlight.setText(header.chunk, `${nextDocId}:${nextBlockIndex}:${data.document_generation}:${data.voice}:${data.language}`);
  els.chunk.classList.toggle('empty', !data.text);
  renderAudioExportStatus(data.audio_export || {});
  const didChangeViewport = nextDocId !== lastRenderedDocId || nextBlockIndex !== lastRenderedBlockIndex || header.chunk !== lastRenderedBlockText;
  if (didChangeViewport) {
    resetReaderViewport();
  }
  lastRenderedDocId = nextDocId;
  lastRenderedBlockIndex = nextBlockIndex;
  lastRenderedBlockText = header.chunk;
  const ttsState = describeTtsStatus(data);
  const ttsOk = ttsState.state !== 'down';
  els.ttsDot.classList.toggle('ok', ttsOk);
  els.ttsDot.classList.toggle('warn', ttsState.state === 'fallback');
  els.ttsStatus.textContent = ttsState.label;
  if (els.ttsChip) els.ttsChip.title = ttsState.tooltip || ttsState.label;
  const ttsMessage = ttsState.tooltip || 'TTS no disponible';
  const canRead = Boolean(data && data.document && data.document.loaded && data.text);
  if (els.readBtn) {
    els.readBtn.title = canRead ? (ttsActionAvailable(data) ? 'Leer bloque actual' : 'Intentar leer; el backend comprobará cache y TTS actual') : ttsMessage;
  }
  if (els.repeatBtn) {
    els.repeatBtn.title = canRead ? 'Repetir bloque actual' : ttsMessage;
  }
  const sttState = describeSttStatus(data);
  const sttOk = sttState.state !== 'down';
  els.sttDot.classList.toggle('ok', sttOk);
  els.sttDot.classList.toggle('warn', sttState.state === 'fallback');
  els.sttStatus.textContent = sttState.label;
  if (els.sttChip) els.sttChip.title = sttState.tooltip || sttState.label;
  renderPrepareStatus(data.prepare);
  renderVoiceStatus(data.voice);
  if (shouldRefreshNotes) {
    refreshNotes().catch(() => {});
  }
}

function describeTtsStatus(data) {
  const services = data && data.services && typeof data.services === 'object' ? data.services : {};
  const tts = services.tts && typeof services.tts === 'object' ? services.tts : data && data.tts || {};
  const ok = Boolean(tts && (tts.ready || tts.ok));
  if (!ok) {
    const detail = friendlyTtsMessage(tts && tts.detail);
    const isBlocked = String(tts && tts.detail || '').startsWith('tts_owner_');
    return { state: 'down', label: isBlocked ? 'TTS bloqueado' : 'TTS off', tooltip: detail };
  }
  const url = String(tts.url || '');
  if (url.includes(':7853')) {
    return { state: 'gpu', label: 'TTS 7853', tooltip: 'TTS GPU 7853 listo' };
  }
  if (url.includes(':7851')) {
    return { state: 'fallback', label: 'TTS 7851', tooltip: 'TTS CPU 7851 fallback' };
  }
  return { state: 'ready', label: 'TTS listo', tooltip: 'TTS listo' };
}

function describeSttStatus(data) {
  const services = data && data.services && typeof data.services === 'object' ? data.services : {};
  const stt = services.stt && typeof services.stt === 'object' ? services.stt : {};
  const ready = Boolean(stt && (stt.ready || stt.ok));
  if (!ready) {
    return { state: 'down', label: 'STT: no disponible', tooltip: 'STT no disponible' };
  }
  const selected = String(stt.selected || stt.provider || '').trim();
  const provider = String(stt.provider || selected || '').trim();
  const model = String(stt.model || '').trim();
  const command = String(stt.command || '').trim();
  const primary = stt.primary && typeof stt.primary === 'object' ? stt.primary : {};
  const primaryProvider = String(primary.provider || 'faster_whisper_server').trim();
  const primaryUrl = String(primary.url || 'http://127.0.0.1:8021').trim();
  const primaryOk = Boolean(primary.ok);
  const primaryDetail = String(primary.detail || '').trim();
  const primaryLabel = primaryProvider === 'faster_whisper_server' ? 'faster-whisper 8021' : `${primaryProvider || 'primario'} 8021`;
  if (selected === 'whisper_cli' || provider === 'whisper_cli') {
    const tooltip = [
      command ? `command: ${command}` : '',
      model ? `model: ${model}` : '',
      `primary: ${primaryLabel}`,
      primaryUrl ? `url: ${primaryUrl}` : '',
      primaryDetail ? `detail: ${primaryDetail}` : '',
    ].filter(Boolean).join(' | ');
    return {
      state: 'fallback',
      label: 'STT: whisper_cli · fallback operativo · primario 8021 offline',
      tooltip: tooltip || 'STT whisper_cli fallback; primario 8021 offline',
    };
  }
  if (selected === 'faster_whisper_server' || provider === 'faster_whisper_server' || primaryOk) {
    const tooltip = [
      `provider: ${primaryLabel}`,
      primaryUrl ? `url: ${primaryUrl}` : '',
      model ? `model: ${model}` : '',
    ].filter(Boolean).join(' | ');
    return {
      state: 'ready',
      label: 'STT: faster-whisper 8021 · primario online',
      tooltip: tooltip || 'STT faster-whisper 8021 primario online',
    };
  }
  return {
    state: 'ready',
    label: `STT: ${selected || provider || 'listo'}`,
    tooltip: [command ? `command: ${command}` : '', model ? `model: ${model}` : ''].filter(Boolean).join(' | ') || 'STT listo',
  };
}

function currentReasoningMode() {
  return String(status && status.reasoning && status.reasoning.mode || 'thinking');
}

function currentReasoningLabel() {
  return String(status && status.reasoning && status.reasoning.label || 'Pensamiento');
}

function currentLaboratoryMode() {
  return String(status && status.laboratory_mode && status.laboratory_mode.mode || 'document');
}

function laboratoryModeSummary() {
  const profile = String(status && status.profile && status.profile.label || 'Académica');
  return `${profile}. ${currentLaboratoryMode() === 'free' ? 'Modo libre.' : 'Anclado al texto.'}`;
}

function documentHeaderState(data) {
  const item = data && data.document && typeof data.document === 'object' ? data.document : {};
  const anchor = data && data.anchor && typeof data.anchor === 'object' ? data.anchor : {};
  const loaded = Boolean(item.loaded);
  const title = String(item.title || data && data.title || '').trim();
  const current = Number(item.current || data && data.current || 0);
  const total = Number(item.total || data && data.total || 0);
  const hasChunkText = Boolean(data && String(data.text || '').trim());
  const anchorMode = String(anchor.mode || currentLaboratoryMode() || 'document');
  const usesDocument = Boolean(anchor.uses_document);
  const documentActive = Boolean(loaded || usesDocument || (title && (current > 0 || total > 0 || hasChunkText)));
  const documentAvailable = Boolean(anchor.document_available !== undefined ? anchor.document_available : documentActive);
  if (anchorMode === 'free') {
    return {
      title: 'Modo libre',
      meta: documentAvailable && title ? `Documento disponible: ${title}` : 'Sin documento activo',
      chunk: data && data.text ? data.text : 'Subí un documento para empezar.'
    };
  }
  if (documentActive && title) {
    const sourceType = String(item.source_type || data && data.main_document && data.main_document.source_type || '');
    return {
      title: sourceType === 'quick_text' ? `Texto rápido — ${title}` : `Documento — ${title}`,
      meta: `Bloque ${current || 0} de ${total || 0}`,
      chunk: data && data.text ? data.text : 'Subí un documento para empezar.'
    };
  }
  return {
    title: 'Ningún documento activo',
    meta: 'Sin documento activo',
    chunk: data && data.text ? data.text : 'Subí un documento para empezar.'
  };
}

function dialogueAppliedReasoningLabel(data) {
  const applied = String(data && (data.reasoning_mode_applied || data.reasoning_mode) || currentReasoningMode());
  if (applied === 'supreme') {
    return 'Pensamiento supremo';
  }
  if (applied === 'contrapunto' || applied === 'pensamiento_critico') {
    return 'Pensamiento crítico';
  }
  if (applied === 'normal') {
    return 'Normal';
  }
  return 'Pensamiento';
}

function dialogueModeSummary(data) {
  const requested = String(data && data.reasoning_mode_requested || currentReasoningMode());
  const applied = String(data && (data.reasoning_mode_applied || data.reasoning_mode) || requested);
  if (Boolean(data && data.reasoning_degraded) && requested === 'supreme' && applied === 'thinking') {
    return 'Supremo pedido; diálogo usa Pensamiento para cuidar latencia.';
  }
  const profile = String(status && status.profile && status.profile.label || 'Académica');
  const veilLabel = String(status && status.veil && status.veil.label || 'Lucy');
  return `${profile} (${veilLabel}). ${dialogueAppliedReasoningLabel(data)} activo.`;
}

function pendingThoughtLabel() {
  const mode = currentReasoningMode();
  const scope = currentLaboratoryMode() === 'free' ? 'con laboratorio libre' : 'con el documento abierto';
  const profile = String(status && status.profile && status.profile.label || 'Académica');
  const veilLabel = String(status && status.veil && status.veil.label || 'Lucy');
  if (mode === 'supreme' || mode === 'contrapunto' || mode === 'pensamiento_critico') {
    return `${profile} (${veilLabel}): Repensando en profundidad ${scope}...`;
  }
  if (mode === 'normal') {
    return `${profile} (${veilLabel}): Respondiendo ${scope}...`;
  }
  return `${profile} (${veilLabel}): Pensando ${scope}...`;
}

function renderReasoningStatus(reasoning) {
  const item = reasoning && typeof reasoning === 'object' ? reasoning : {};
  const mode = String(item.mode || 'thinking');
  const buttons = {
    normal: els.reasoningNormalBtn,
    thinking: els.reasoningThinkingBtn,
    supreme: els.reasoningSupremeBtn,
    pensamiento_critico: els.reasoningPensamientoCriticoBtn
  };
  Object.entries(buttons).forEach(([key, button]) => {
    button.classList.toggle('active', key === mode || (key === 'pensamiento_critico' && mode === 'contrapunto'));
    button.setAttribute('aria-pressed', (key === mode || (key === 'pensamiento_critico' && mode === 'contrapunto')) ? 'true' : 'false');
  });
  const label = String(item.label || (mode === 'supreme' ? 'Pensamiento supremo' : (mode === 'contrapunto' || mode === 'pensamiento_critico') ? 'Pensamiento crítico' : mode === 'normal' ? 'Normal' : 'Pensamiento'));
  const description = String(item.description || '');
  const passes = Number(item.passes || (mode === 'supreme' ? 3 : 1));
  const think = Object.prototype.hasOwnProperty.call(item, 'think') ? Boolean(item.think) : mode !== 'normal';
  els.reasoningCaption.textContent = `${label} | ${think ? 'thinking activo' : 'sin thinking'} | ${passes} pasada${passes === 1 ? '' : 's'}${description ? ` | ${description}` : ''}`;
}

function renderLaboratoryMode(modeInfo) {
  const item = modeInfo && typeof modeInfo === 'object' ? modeInfo : {};
  const mode = String(item.mode || 'document');
  els.freeModeBtn.classList.toggle('active', mode === 'free');
  els.freeModeBtn.setAttribute('aria-pressed', mode === 'free' ? 'true' : 'false');
  els.freeModeBtn.textContent = mode === 'free' ? 'Modo libre activo' : 'Modo libre';
  els.freeModeBtn.title = String(item.description || '');
  els.chatInput.placeholder = mode === 'free' ? 'Escribí lo que quieras conversar...' : 'Escribí sobre el texto actual...';
}

async function clearDocument() {
  if (!await pandaDialog.confirm({
    title: '¿Limpiar el documento activo?',
    message: 'El texto y el audio cargados se descartarán.',
    acceptLabel: 'Sí, limpiar',
    danger: true
  })) return;
  const releaseBusy = beginBusyLease();
  try {
    resetAudioLifecycle('Documento y audio anteriores descartados.');
    const res = await fetch('/api/document/clear', { method: 'POST' });
    const data = await res.json();
    renderStatus(data);
    addChatMessage('system', 'Documento activo eliminado.');
  } catch (err) {
    await pandaDialog.notice({ title: 'No pude limpiar el documento', message: err.message, acceptLabel: 'Entendido' });
  } finally {
    releaseBusy();
  }
}

async function setLaboratoryMode(mode) {
  const targetMode = String(mode || '').trim();
  try {
    invalidateLaboratoryTurn();
    const data = await api('/api/laboratory/mode', { mode: targetMode });
    if (!status) {
      status = {};
    }
    status.laboratory_mode = data;
    renderLaboratoryMode(data);
    status.laboratory_focus = {};
    renderLabFocus({});
    await refresh().catch(() => {});
    log(`${data.label || 'Modo de laboratorio'} activado.`);
    if (dialogue.active && !dialogue.processing && !dialogue.speaking) {
      setDialogueInfo(`Escuchando... ${dialogueModeSummary({})} ${laboratoryModeSummary()}`);
    } else if (!dialogue.active) {
      setDialogueInfo(`Diálogo apagado. ${laboratoryModeSummary()}`);
    }
  } catch (err) {
    log(`No pude cambiar el modo del laboratorio: ${err.message}`);
  }
}

function renderProfileStatus(profile) {
  const item = profile && typeof profile === 'object' ? profile : {};
  const mode = String(item.mode || 'academica');
  els.profileSelect.value = mode;
}

function renderVeilStatus(veilInfo) {
  const item = veilInfo && typeof veilInfo === 'object' ? veilInfo : {};
  const mode = String(item.mode || 'lucy');
  const available = Array.isArray(item.available) ? item.available : [];
  if (available.length > 0 && els.veilSelect.children.length === 0) {
    els.veilSelect.replaceChildren();
    for (const v of available) {
      const opt = document.createElement('option');
      opt.value = v.mode;
      opt.textContent = `Velo: ${v.label}`;
      opt.title = v.description;
      els.veilSelect.appendChild(opt);
    }
  }
  els.veilSelect.value = mode;
  els.veilSelect.title = item.description || '';
}

const startupChatProvider = els.chatProviderSelect?.value || 'openai';
let chatProviderChoice = startupChatProvider;
const LABORATORY_SESSION_KEY = 'pandafusion.lab.active.v1';
let laboratorySession = crypto.randomUUID();
try {
  const saved = window.sessionStorage.getItem(LABORATORY_SESSION_KEY);
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(saved || '')) laboratorySession = saved;
  window.sessionStorage.setItem(LABORATORY_SESSION_KEY, laboratorySession);
} catch (_) {}
let laboratoryView = 0;
let activeChatRequest = null;
let changingChatProvider = false;
let laboratoryBefore = null;
let deletingLaboratoryConversation = false;

function cancelChatRequest() {
  activeChatRequest?.abort();
  activeChatRequest = null;
  if (els.cancelChatBtn) els.cancelChatBtn.hidden = true;
}

function invalidateLaboratoryTurn() {
  cancelChatRequest();
  if (dialogue.active || dialogue.starting) stopDialogue();
}
let laboratorySelection = 0;
let laboratoryListRequest = 0;
const laboratoryDrafts = new Map();

function renderChatProviderStatus(providerInfo) {
  const item = providerInfo && typeof providerInfo === 'object' ? providerInfo : {};
  const selected = chatProviderChoice;
  if (els.openaiUsageMenu) {
    els.openaiUsageMenu.hidden = selected !== 'openai';
    if (els.openaiUsageMenu.hidden) els.openaiUsageMenu.open = false;
  }
  const available = Array.isArray(item.available) ? item.available : [];
  if (available.length > 0) {
    els.chatProviderSelect.replaceChildren();
    for (const provider of available) {
      const opt = document.createElement('option');
      opt.value = String(provider.id || '');
      opt.textContent = `IA: ${String(provider.label || provider.id || '')}`;
      opt.title = provider.cloud ? 'Este modo envía el contexto conversacional a OpenAI.' : 'Procesamiento local.';
      els.chatProviderSelect.appendChild(opt);
    }
  }
  els.chatProviderSelect.value = selected;
  const active = available.find(provider => String(provider.id || '') === selected) || item;
  els.chatProviderSelect.title = active.cloud
    ? 'OpenAI vía el agente aislado fusion-dialogue. La voz continúa siendo local.'
    : `${active.label || 'Modelo local'}. Procesamiento en esta computadora.`;
  if (selected === 'openai' && item.detail === 'openclaw_auth_required') {
    els.chatProviderSelect.title = 'ChatGPT requiere volver a iniciar sesión para Panda.';
  }
}

async function refreshOpenAIUsage() {
  const output = els.openaiUsageStatus;
  const button = els.openaiUsageRefresh;
  if (!output || !button || button.disabled) return;
  button.disabled = true;
  output.textContent = 'Consultando el uso de tu cuenta…';
  try {
    const data = await api('/api/chat/openai/usage');
    output.replaceChildren();
    const addLine = text => {
      const line = document.createElement('p');
      line.textContent = text;
      output.append(line);
    };
    const windows = Array.isArray(data.windows) ? data.windows : [];
    if (!windows.length) addLine('Cuota de ChatGPT no disponible en este momento.');
    for (const window of windows) {
      const percent = Number(window.remaining_percent).toLocaleString('es-AR');
      const reset = window.reset_at
        ? new Date(window.reset_at).toLocaleString('es-AR', { weekday: 'short', day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit' })
        : '';
      addLine(`${window.label} · ${percent}% disponible${reset ? ` · Reinicio ${reset}` : ''}`);
    }
    if (data.last_call?.total) {
      const total = data.last_call.total.toLocaleString('es-AR');
      const cached = data.last_call.cacheRead ? data.last_call.cacheRead.toLocaleString('es-AR') : '';
      addLine(`Última llamada registrada · ${total} tokens procesados${cached ? ` (${cached} de caché)` : ''}`);
    }
  } catch (_) {
    output.textContent = 'Cuota de ChatGPT no disponible en este momento.';
  } finally {
    button.disabled = false;
  }
}

els.openaiUsageMenu?.addEventListener('toggle', () => {
  if (els.openaiUsageMenu.open) void refreshOpenAIUsage();
});
els.openaiUsageRefresh?.addEventListener('click', () => void refreshOpenAIUsage());

async function setChatProvider(providerId) {
  const target = String(providerId || '').trim();
  if (!target || changingChatProvider || target === chatProviderChoice) return;
  changingChatProvider = true;
  els.chatProviderSelect.disabled = true;
  invalidateLaboratoryTurn();
  try {
    const data = await api('/api/chat/provider', { provider: target });
    if (!data.ok) throw new Error(data.error || 'No se pudo cambiar la IA');
    if (data.id !== target) throw new Error('El servidor confirmó otro modelo');
    chatProviderChoice = target;
    if (!status) status = {};
    status.chat_provider = data;
    renderChatProviderStatus(data);
    status.laboratory_focus = {};
    renderLabFocus({});
    await refresh().catch(() => {});
    const destination = data.label || target;
    if (data.detail === 'model_not_installed') {
      log(`Los pesos de ${destination} todavía no están instalados.`);
    } else if (data.detail === 'openclaw_auth_required') {
      log('ChatGPT requiere volver a iniciar sesión para Panda. La autorización guardada fue invalidada.');
    } else {
      log(`IA seleccionada: ${destination}. La conexión se comprueba al responder.`);
    }
  } catch (err) {
    log(`No pude cambiar el proveedor de diálogo: ${err.message}`);
    els.chatProviderSelect.value = chatProviderChoice;
  } finally {
    changingChatProvider = false;
    els.chatProviderSelect.disabled = false;
  }
}

async function setProfileMode(mode) {
  const targetMode = String(mode || '').trim();
  try {
    const data = await api('/api/profile', { mode: targetMode });
    if (!status) {
      status = {};
    }
    status.profile = data;
    renderProfileStatus(data);
    log(`Perfil de Lucy cambiado a ${data.label || targetMode}.`);
    if (dialogue.active && !dialogue.processing && !dialogue.speaking) {
      setDialogueInfo(`Escuchando... ${dialogueModeSummary({})} ${laboratoryModeSummary()}`);
    } else if (!dialogue.active) {
      setDialogueInfo(`Diálogo apagado. ${laboratoryModeSummary()}`);
    }
  } catch (err) {
    log(`No pude cambiar el perfil: ${err.message}`);
    if (status && status.profile) els.profileSelect.value = status.profile.mode;
  }
}

async function setVeilMode(mode) {
  const targetMode = String(mode || '').trim();
  try {
    const data = await api('/api/veil', { mode: targetMode });
    if (!status) {
      status = {};
    }
    status.veil = data;
    renderVeilStatus(data);
    log(`Velo cambiado a ${data.label || targetMode}.`);
    if (dialogue.active && !dialogue.processing && !dialogue.speaking) {
      setDialogueInfo(`Escuchando... ${dialogueModeSummary({})} ${laboratoryModeSummary()}`);
    } else if (!dialogue.active) {
      setDialogueInfo(`Diálogo apagado. ${laboratoryModeSummary()}`);
    }
  } catch (err) {
    log(`No pude cambiar el velo: ${err.message}`);
    if (status && status.veil) els.veilSelect.value = status.veil.mode;
  }
}

async function setReasoningMode(mode) {
  const targetMode = String(mode || '').trim();
  if (!targetMode || currentReasoningMode() === targetMode) {
    return;
  }
  const releaseBusy = beginBusyLease();
  try {
    const data = await api('/api/reasoning/mode', { mode: targetMode });
    if (!status) {
      status = {};
    }
    status.reasoning = data;
    status.dialogue_reasoning = data.dialogue_reasoning || status.dialogue_reasoning || {};
    renderReasoningStatus(data);
    const dialogueReasoning = status && status.dialogue_reasoning && typeof status.dialogue_reasoning === 'object' ? status.dialogue_reasoning : {};
    if (String(data.mode || targetMode) === 'supreme' && String(dialogueReasoning.applied_mode || '') === 'thinking' && Boolean(dialogueReasoning.degraded)) {
      log(`Modo de razonamiento: ${data.label || targetMode}. En Dialogar se usa Pensamiento para cuidar latencia.`);
    } else {
      log(`Modo de razonamiento: ${data.label || targetMode}.`);
    }
    if (dialogue.active && !dialogue.processing && !dialogue.speaking) {
      setDialogueInfo(`Escuchando... ${dialogueModeSummary({ reasoning_mode_requested: String(data.mode || targetMode), reasoning_mode_applied: String(dialogueReasoning.applied_mode || data.mode || targetMode), reasoning_degraded: Boolean(dialogueReasoning.degraded) })} ${laboratoryModeSummary()}`);
    }
  } catch (err) {
    log(`No pude cambiar el modo mental: ${err.message}`);
  } finally {
    releaseBusy();
  }
}

function renderLabFocus(focus) {
  renderLaboratoryFocus(els.labFocus, focus);
}

async function promoteReference(docId) {
  const releaseBusy = beginBusyLease();
  try {
    resetAudioLifecycle('Cambiando documento principal; audio anterior detenido.');
    const data = await api('/api/reference/promote', { doc_id: docId });
    renderStatus(data);
    log(data.message || 'Documento de consulta promovido a principal.');
  } catch (err) {
    log(`No pude promover la consulta: ${err.message}`);
  } finally {
    releaseBusy();
  }
}

async function removeReference(docId) {
  try {
    const data = await api('/api/reference/remove', { doc_id: docId });
    renderReferenceDocuments(data.items || []);
    if (status) {
      status.reference_documents = data.items || [];
    }
    log('Documento de consulta quitado.');
  } catch (err) {
    log(`No pude quitar la consulta: ${err.message}`);
  }
}

function renderReferenceDocuments(items) {
  const references = Array.isArray(items) ? items : [];
  els.referenceList.replaceChildren();
  if (!references.length) {
    const empty = document.createElement('div');
    empty.className = 'reference-empty';
    empty.textContent = 'Todavía no cargaste documentos de consulta.';
    els.referenceList.appendChild(empty);
    return;
  }
  for (const item of references) {
    const card = document.createElement('details');
    card.className = 'reference-card';
    const summary = document.createElement('summary');
    const title = document.createElement('span');
    title.className = 'reference-title';
    title.textContent = item.title || item.doc_id || 'Consulta';
    const caret = document.createElement('span');
    caret.className = 'reference-caret';
    caret.setAttribute('aria-hidden', 'true');
    caret.textContent = '▾';
    summary.append(title, caret);
    const content = document.createElement('div');
    content.className = 'reference-content';
    const meta = document.createElement('span');
    meta.className = 'reference-meta';
    meta.textContent = `${item.doc_id || ''}${item.source_type ? ` | ${item.source_type}` : ''}${item.total ? ` | ${item.total} bloques` : ''}`;
    const preview = document.createElement('p');
    preview.className = 'reference-meta';
    preview.textContent = item.preview || 'Sin extracto.';
    const actions = document.createElement('div');
    actions.className = 'reference-actions';
    const promoteBtn = document.createElement('button');
    promoteBtn.type = 'button';
    promoteBtn.textContent = 'Hacer principal';
    promoteBtn.addEventListener('click', () => promoteReference(item.doc_id));
    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.textContent = 'Quitar';
    removeBtn.addEventListener('click', () => removeReference(item.doc_id));
    actions.append(promoteBtn, removeBtn);
    content.append(meta, preview, actions);
    card.append(summary, content);
    els.referenceList.appendChild(card);
  }
}

function invalidatePendingRead() {
  pendingReaderPlayback = null;
  audioLifecycleSequence += 1;
  activeReadRequest += 1;
  if (activeReadController) {
    activeReadController.abort();
    activeReadController = null;
  }
}

function resetAudioLifecycle(message = '') {
  invalidatePendingRead();
  readingHighlight.clearAudio();
  readerSeeking = false;
  els.continuousToggle.checked = false;
  try { els.player.pause(); } catch (_) {}
  try { els.player.currentTime = 0; } catch (_) {}
  els.player.removeAttribute('src');
  els.player.load();
  if (message) log(message);
}

function playAudio(data, expectedSequence, expectedRequest) {
  if (!data.audio_url) {
    return false;
  }
  const currentGeneration = Number(status && status.document_generation || 0);
  const currentDocId = String(status && status.doc_id || '');
  const currentIndex = Math.max(0, Number(status && status.current || 1) - 1);
  const currentVoice = String(status && status.voice || '');
  const currentLanguage = String(status && status.language || '');
  if (data.stale || data.cancelled || expectedSequence !== audioLifecycleSequence || expectedRequest !== activeReadRequest || Number(data.document_generation || 0) !== currentGeneration || String(data.requested_doc_id || '') !== currentDocId || Number(data.requested_chunk_index) !== currentIndex || String(data.voice || '') !== currentVoice || String(data.language || '') !== currentLanguage) {
    log('Audio descartado porque cambió el documento o el bloque.');
    return false;
  }
  els.player.src = data.audio_url;
  setReaderPlaybackRate(els.readerPlaybackRate.value, { persist: false });
  const source = els.player.src;
  const playback = {};
  pendingReaderPlayback = playback;
  const alignmentReady = readingHighlight.load(data.audio_url);
  let timeout;
  const maximumWait = new Promise(resolve => {
    timeout = window.setTimeout(resolve, READER_HIGHLIGHT_START_WAIT_MS);
  });
  void Promise.race([alignmentReady, maximumWait]).then(() => {
    window.clearTimeout(timeout);
    if (pendingReaderPlayback !== playback) return;
    pendingReaderPlayback = null;
    if (els.player.src !== source || !els.player.paused) return;
    els.player.play().catch(() => {
      log('Audio generado. Tocá play si el navegador bloqueó la reproducción automática.');
    });
  });
  return true;
}

function addChatMessage(kind, text, target = els.chatLog) {
  const node = document.createElement('div');
  node.className = `chat-msg ${kind}`;
  const label = kind === 'user' ? 'Vos' : kind === 'assistant' ? 'Laboratorio' : 'Sistema';
  node.textContent = `${label}: ${text}`;
  target.appendChild(node);
  if (target === els.chatLog) target.scrollTop = target.scrollHeight;
  return node;
}

function addLaboratoryAnswer(data, { archived = false, target = els.chatLog } = {}) {
  const answer = data.answer || '(sin respuesta)';
  const text = data.truncated ? `${answer}\n[Respuesta cortada por el límite de generación.]` : answer;
  const node = addChatMessage('assistant', text, target);
  const sources = Array.isArray(data.external_sources) ? data.external_sources : [];
  const links = document.createElement('ul');
  for (const source of sources) {
    let url;
    try {
      url = new URL(source.url);
    } catch {
      continue;
    }
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) continue;
    const link = document.createElement('a');
    link.href = source.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = source.title || url.hostname;
    const item = document.createElement('li');
    item.append(link);
    links.append(item);
  }
  if (links.childElementCount) {
    node.append(links);
    if (target === els.chatLog) target.scrollTop = target.scrollHeight;
  }
  if (!archived) {
    if (data.archive_warning) addChatMessage('system', data.archive_warning);
    void refreshLaboratoryConversations();
  }
}

async function refreshLaboratoryConversations() {
  if (!els.laboratoryConversations) return;
  const request = ++laboratoryListRequest;
  try {
    const data = await api('/api/laboratory/conversations');
    if (request !== laboratoryListRequest) return;
    const list = els.laboratoryConversations;
    list.replaceChildren();
    const items = Array.isArray(data.items) ? data.items : [];
    els.laboratoryConversationsInfo.textContent = items.length ? '' : 'Todavía no hay conversaciones guardadas.';
    for (const item of items) {
      const li = document.createElement('li');
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'compact-btn';
      button.textContent = item.title || 'Conversación';
      if (item.id === laboratorySession) button.setAttribute('aria-current', 'true');
      button.addEventListener('click', () => void openLaboratoryConversation(item.id));
      const deleteButton = document.createElement('button');
      deleteButton.type = 'button';
      deleteButton.className = 'compact-btn danger-btn laboratory-conversation-delete';
      deleteButton.textContent = 'Borrar';
      deleteButton.setAttribute('aria-label', `Borrar conversación: ${button.textContent}`);
      deleteButton.addEventListener('click', () => void clearLaboratoryHistory(item.id, button.textContent));
      li.append(button, deleteButton);
      list.append(li);
    }
  } catch (_) {
    if (request === laboratoryListRequest) {
      els.laboratoryConversationsInfo.textContent = 'No pude cargar el historial.';
    }
  }
}

function setLaboratoryBefore(before) {
  laboratoryBefore = before ?? null;
  if (els.laboratoryOlder) els.laboratoryOlder.hidden = laboratoryBefore === null;
}

function appendArchivedTurns(turns, target) {
  for (const turn of turns) {
    addChatMessage('user', turn.question, target);
    addLaboratoryAnswer({ ...turn, external_sources: turn.sources }, { archived: true, target });
  }
}

async function loadOlderLaboratoryTurns() {
  const button = els.laboratoryOlder;
  if (button.disabled || laboratoryBefore === null) return;
  const session = laboratorySession;
  const view = laboratoryView;
  button.disabled = true;
  try {
    const params = new URLSearchParams({ session, before: laboratoryBefore });
    const data = await api(`/api/laboratory/conversation?${params}`);
    if (session !== laboratorySession || view !== laboratoryView) return;
    const earlier = document.createDocumentFragment();
    appendArchivedTurns(data.turns || [], earlier);
    const height = els.chatLog.scrollHeight;
    const top = els.chatLog.scrollTop;
    els.chatLog.prepend(earlier);
    els.chatLog.scrollTop = top + els.chatLog.scrollHeight - height;
    setLaboratoryBefore(data.next_before);
  } catch (_) {
    if (session === laboratorySession && view === laboratoryView) {
      addChatMessage('system', 'No pude cargar los turnos anteriores.');
    }
  } finally {
    button.disabled = false;
  }
}

function displayLaboratoryConversation(session, turns, before = null) {
  if (session !== laboratorySession) {
    invalidateLaboratoryTurn();
    laboratoryDrafts.set(laboratorySession, els.chatInput.value);
    laboratorySession = session;
    laboratoryView += 1;
    els.chatInput.value = laboratoryDrafts.get(session) || '';
    try { window.sessionStorage.setItem(LABORATORY_SESSION_KEY, session); } catch (_) {}
    renderLabFocus({});
  }
  els.chatLog.replaceChildren();
  if (!turns.length) addChatMessage('system', 'Escribí o empezá a conversar.');
  setLaboratoryBefore(before);
  appendArchivedTurns(turns, els.chatLog);
}

async function openLaboratoryConversation(session) {
  if (session === laboratorySession) return;
  const selection = ++laboratorySelection;
  try {
    const data = await api(`/api/laboratory/conversation?session=${encodeURIComponent(session)}`);
    if (selection !== laboratorySelection) return;
    displayLaboratoryConversation(session, Array.isArray(data.turns) ? data.turns : [], data.next_before);
    void refreshLaboratoryConversations();
    void refresh().catch(() => {});
  } catch (_) {
    if (selection === laboratorySelection) addChatMessage('system', 'No pude abrir la conversación.');
  }
}

function startLaboratoryConversation() {
  laboratorySelection += 1;
  displayLaboratoryConversation(crypto.randomUUID(), []);
  void refreshLaboratoryConversations();
  els.chatInput.focus();
}

async function restoreLaboratoryConversation() {
  const session = laboratorySession;
  const view = laboratoryView;
  try {
    const data = await api(`/api/laboratory/conversation?session=${encodeURIComponent(session)}`);
    if (laboratorySession === session && laboratoryView === view && data.turns?.length
        && !els.chatLog.querySelector('.chat-msg.user')) {
      displayLaboratoryConversation(session, data.turns, data.next_before);
    }
  } catch (_) {}
}

function setDialogueInfo(text) {
  els.dialogueInfo.textContent = text;
}

async function refresh() {
  const session = laboratorySession;
  const provider = chatProviderChoice;
  const params = new URLSearchParams({ laboratory_session: session, provider });
  const data = await api(`/api/status?${params}`);
  if (session === laboratorySession && provider === chatProviderChoice) renderStatus(data, true);
}

function canReadFile(file) {
  const name = file.name.toLowerCase();
  const accepted = ['.txt', '.md', '.markdown', '.pdf', '.doc', '.docm', '.docx', '.dot', '.dotx', '.odt', '.ott', '.sxw', '.pages', '.rtf', '.html', '.htm', '.csv', '.log'];
  return accepted.some(ext => name.endsWith(ext)) || file.type.startsWith('text/');
}

async function pollImportJob(jobId) {
  while (true) {
    await wait(700);
    const data = await api(`/api/import-status?id=${encodeURIComponent(jobId)}`);
    setImportProgress(data.percent || 0);
    const total = data.total ? ` ${data.current || 0}/${data.total}` : '';
    els.uploadInfo.textContent = `${data.filename}: ${data.message || data.stage || 'convirtiendo...'}${total}`;
    log(data.message || 'Convirtiendo documento...');
    if (data.status === 'done') {
      setImportProgress(100);
      return data.result;
    }
    if (data.status === 'error') {
      throw new Error(data.error || data.message || 'import_failed');
    }
    if (data.status === 'cancelled') {
      throw new Error(data.message || 'Importación cancelada.');
    }
  }
}

async function loadFile(file) {
  if (!file) {
    return;
  }
  if (!canReadFile(file)) {
    log('Ese formato todavía no lo reconozco. Probá PDF, DOCX/DOTX, ODT, RTF, TXT o MD.');
    els.uploadInfo.textContent = `${file.name}: formato no soportado todavía.`;
    return;
  }
  const role = els.referenceModeToggle.checked ? 'reference' : 'main';
  const releaseBusy = beginBusyLease();
  try {
    if (role === 'main') {
      resetAudioLifecycle('Cargando documento nuevo; audio anterior detenido.');
    }
    log(role === 'reference' ? 'Agregando documento de consulta...' : 'Preparando documento...');
    setImportProgress(0);
    els.uploadInfo.textContent = `${file.name}: convirtiendo para ${role === 'reference' ? 'consulta' : 'lectura'}...`;
    const url = `/api/import-file/start?filename=${encodeURIComponent(file.name)}&mime=${encodeURIComponent(file.type || '')}&role=${encodeURIComponent(role)}`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': file.type || 'application/octet-stream' },
      body: file
    });
    const started = await res.json();
    if (!res.ok || started.ok === false) {
      throw new Error(started.error || 'import_start_failed');
    }
    setImportProgress(started.percent || 1);
    els.uploadInfo.textContent = `${file.name}: documento recibido. Convirtiendo...`;
    const data = await pollImportJob(started.job_id);
    renderStatus(data);
    const convertedKb = data.converted_bytes ? ` Texto convertido: ${Math.max(1, Math.round(data.converted_bytes / 1024))} KB.` : '';
    els.uploadInfo.textContent = `${file.name} ${data.role === 'reference' ? 'agregado como consulta' : 'cargado como documento principal'}. ${data.total || 0} bloques listos. ${data.import_detail || ''}.${convertedKb}`;
    setReferenceMode(false);
    if (data.role !== 'reference' && els.autoReadToggle.checked) {
      log('Texto cargado. Generando voz del primer bloque...');
      await readCurrent();
    } else if (data.role === 'reference') {
      log(data.message || 'Documento de consulta agregado.');
    } else {
      log('Texto cargado. La voz ya puede leer el bloque actual.');
    }
  } catch (err) {
    log(`No pude cargar el archivo: ${err.message}`);
  } finally {
    releaseBusy();
  }
}

function canConvertPdf(file) {
  if (!file) {
    return false;
  }
  return file.name.toLowerCase().endsWith('.pdf') || String(file.type || '').toLowerCase().includes('pdf');
}

 async function convertPdfToWord(file) {
  if (!file) return;
  if (!canConvertPdf(file)) {
    els.pdfToWordInfo.textContent = `${file.name}: solo PDF.`;
    els.pdfToWordDownload.classList.add('is-hidden');
    log('La herramienta PDF → Word solo acepta archivos PDF.');
    return;
  }
  els.pdfToWordInfo.textContent = 'Subiendo...';
  els.pdfToWordDownload.classList.add('is-hidden');
  log('Iniciando conversión de PDF...');

  const form = new FormData();
  form.append('file', file, file.name);

  try {
    const res = await fetch('/api/tools/pdf-to-docx', { method: 'POST', body: form });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || 'upload_failed');

    const jobId = data.job_id;
    log(`Conversión en segundo plano: job ${jobId}`);

    // Polling loop
    let attempts = 0;
    const maxAttempts = 1800; // 1 hour at 2s polling

    while (attempts < maxAttempts) {
      const statusRes = await fetch(`/api/tools/pdf-to-docx/status/${jobId}`);
      const statusData = await statusRes.json();

      if (!statusRes.ok || statusData.ok === false) throw new Error(statusData.error || 'status_failed');

      const s = statusData;
      if (s.state === 'done') {
        const warningText = Array.isArray(s.warnings) && s.warnings.length ? ` Avisos: ${s.warnings.join(' | ')}` : '';
        els.pdfToWordInfo.textContent = `Listo: guardado en Descargas. ${s.filename}.${warningText}`.trim();
        els.pdfToWordDownload.href = s.download_url;
        els.pdfToWordDownload.textContent = 'Descargar';
        els.pdfToWordDownload.classList.remove('is-hidden');
        log(`Conversión finalizada: ${s.filename}`);
        break;
      } else if (s.state === 'error') {
        throw new Error(s.error || 'conversion_failed');
      } else if (s.state === 'cancelled') {
        els.pdfToWordInfo.textContent = 'Conversión cancelada.';
        log('Conversión cancelada por el usuario.');
        break;
      } else {
        // progress
        els.pdfToWordInfo.textContent = s.message || 'Procesando...';

        if (!document.getElementById('pdfCancelBtn')) {
          const cancelBtn = document.createElement('a');
          cancelBtn.id = 'pdfCancelBtn';
          cancelBtn.href = '#';
          cancelBtn.textContent = ' [Cancelar]';
          cancelBtn.className = 'pdf-cancel-link';
          cancelBtn.onclick = async (e) => {
            e.preventDefault();
            cancelBtn.textContent = ' [Cancelando...]';
            await fetch(`/api/tools/pdf-to-docx/cancel/${jobId}`, { method: 'POST' });
          };
          els.pdfToWordInfo.appendChild(cancelBtn);
        }
      }

      await new Promise(r => setTimeout(r, 2000));
      attempts++;
    }
  } catch (err) {
    const msg = String(err && err.message || 'conversion_failed');
    els.pdfToWordInfo.textContent = `Error: ${msg}`;
    els.pdfToWordDownload.classList.add('is-hidden');
    log(`No pude convertir el PDF: ${msg}`);
  }
}

async function navigate(path, body = {}) {
  const releaseBusy = beginBusyLease();
  try {
    invalidatePendingRead();
    const data = await api(path, body);
    renderStatus(data);
    log('Ubicación actualizada.');
  } catch (err) {
    log(`No pude navegar: ${err.message}`);
  } finally {
    releaseBusy();
  }
}

async function readCurrent() {
  const releaseBusy = beginBusyLease();
  const controller = new AbortController();
  try {
    invalidatePendingRead();
    const sequence = audioLifecycleSequence;
    const request = activeReadRequest;
    activeReadController = controller;
    log('Solicitud aceptada: comprobando cache y generando el bloque si hace falta...');
    const data = await api('/api/read', { play: false }, { signal: controller.signal });
    if (!playAudio(data, sequence, request)) return;
    log(`${data.cached ? 'Audio listo desde cache.' : 'Audio neural generado.'} Listo en ${data.ready_ms} ms; síntesis ${data.synthesis_ms || 0} ms.`);
  } catch (err) {
    if (err && err.name === 'AbortError') {
      log('Lectura cancelada por cambio de documento o bloque.');
      return;
    }
    const friendly = err && err.data && (err.data.error || err.data.detail) ? friendlyTtsMessage(err.data.error || err.data.detail) : friendlyTtsMessage(err.message);
    log(`Falló la voz: ${friendly}`);
  } finally {
    if (activeReadController === controller) {
      activeReadController = null;
    }
    releaseBusy();
  }
}

async function readNextWhenAudioEnds() {
  if (!els.continuousToggle.checked || !status || !status.total || status.current >= status.total) {
    return;
  }
  const releaseBusy = beginBusyLease();
  try {
    log('Avanzando al siguiente bloque...');
    const nextData = await api('/api/next', {});
    renderStatus(nextData);
  } catch (err) {
    log(`No pude avanzar: ${err.message}`);
    return;
  } finally {
    releaseBusy();
  }
  await readCurrent();
}

async function sendChat() {
  if (changingChatProvider || activeChatRequest) return;
  const message = els.chatInput.value.trim();
  if (!message) {
    return;
  }
  els.chatInput.value = '';
  addChatMessage('user', message);
  const releaseBusy = beginBusyLease();
  if (dialogue.active) {
    try {
      await sendTypedDialogue(message);
    } finally {
      releaseBusy();
    }
    return;
  }
  const session = laboratorySession;
  const view = laboratoryView;
  const controller = new AbortController();
  activeChatRequest = controller;
  if (els.cancelChatBtn) els.cancelChatBtn.hidden = false;
  let pending;
  try {
    pending = addChatMessage('system', pendingThoughtLabel());
    const data = await api('/api/chat', {
      message, chunk_index: visibleChunkIndex(), provider: chatProviderChoice,
      laboratory_session: session,
      document_generation: status?.document_generation,
      allow_external_research: externalResearchEnabled()
    }, { signal: controller.signal });
    if (controller.signal.aborted || session !== laboratorySession || view !== laboratoryView) {
      void refreshLaboratoryConversations();
      return;
    }
    pending?.remove();
    addLaboratoryAnswer(data);
    if (data.note) {
      await refreshNotes();
    }
    await refresh().catch(() => {});
    log(`Chat listo con ${data.model || 'modelo local'} en ${data.duration_ms || 0} ms. ${currentReasoningLabel()} (${data.reasoning_passes || 1} pasada${Number(data.reasoning_passes || 1) === 1 ? '' : 's'}).`);
  } catch (err) {
    if (controller.signal.aborted) return;
    if (session !== laboratorySession || view !== laboratoryView) {
      void refreshLaboratoryConversations();
      return;
    }
    pending?.remove();
    if (renderGracefulResearchFailure(err.data || null)) {
      await refresh().catch(() => {});
      return;
    }
    const detail = err.data?.detail === 'generation_limit'
      ? 'El modelo agotó el límite de generación. Probá con un pedido más acotado.'
      : `Falló el chat: ${err.message}`;
    addChatMessage('system', detail);
    log(`Falló el chat: ${err.message}`);
  } finally {
    pending?.remove();
    if (activeChatRequest === controller) {
      activeChatRequest = null;
      if (els.cancelChatBtn) els.cancelChatBtn.hidden = true;
    }
    releaseBusy();
  }
}

function stopDialoguePlaybackForTypedTurn() {
  if ('speechSynthesis' in window) {
    window.speechSynthesis.cancel();
  }
  els.dialoguePlayer.pause();
  els.dialoguePlayer.currentTime = 0;
  dialogue.speaking = false;
  dialogue.bargeInSpeechMs = 0;
  dialogue.speechMs = 0;
  dialogue.silenceMs = 0;
  dialogue.suppressUntil = performance.now() + 180;
}

function beginDialogueTurn() {
  if (dialogue.request) dialogue.request.controller.abort();
  const token = { epoch: dialogue.epoch, controller: new AbortController() };
  dialogue.request = token;
  dialogue.processing = true;
  return token;
}

function currentDialogueTurn(token) {
  return dialogue.active && token.epoch === dialogue.epoch && dialogue.request === token && !token.controller.signal.aborted;
}

async function playDialogueAnswer(data, token = null) {
  if (!dialogue.active || (token && !currentDialogueTurn(token))) return;
  if (data.audio_url) {
    dialogue.speaking = true;
    els.dialoguePlayer.src = data.audio_url;
    try {
      await els.dialoguePlayer.play();
    } catch (_) {
      if (token && !currentDialogueTurn(token)) return;
      dialogue.speaking = false;
      log('Voz generada. Tocá play si el navegador bloqueó la reproducción automática.');
    }
  } else if (data.answer && data.provider === 'text_ack') {
    dialogue.speaking = true;
    speakLocal(data.spoken_answer || data.answer, () => {
      if (token && !currentDialogueTurn(token)) return;
      dialogue.speaking = false;
      if (dialogue.active) {
      setDialogueInfo(`Escuchando... ${currentReasoningLabel()}. ${laboratoryModeSummary()}`);
    }
  });
  }
}

function externalResearchEnabled() {
  return Boolean(document.getElementById?.('allowExternalResearch')?.checked);
}

async function sendTypedDialogue(message) {
  if (dialogue.speaking) {
    stopDialoguePlaybackForTypedTurn();
  }
  const token = beginDialogueTurn();
  dialogue.recording = false;
  dialogue.finalizing = false;
  dialogue.pcmChunks = [];
  dialogue.pcmPreRoll = [];
  dialogue.pcmPreRollSamples = 0;
  const pending = addChatMessage('system', currentReasoningMode() === 'supreme' ? 'Dialogando por voz; Supremo se baja a Pensamiento para no romper latencia...' : 'Dialogando por voz...');
  const startedAt = performance.now();
  try {
    const data = await api('/api/dialogue/turn', {
      text: message, chunk_index: visibleChunkIndex(), provider: chatProviderChoice,
      laboratory_session: laboratorySession,
      document_generation: status?.document_generation,
      allow_external_research: externalResearchEnabled()
    }, { signal: token.controller.signal });
    if (!currentDialogueTurn(token)) return;
    if (pending && pending.isConnected) {
      pending.remove();
    }
    if (data.model === 'reader_control') {
      addChatMessage('system', 'Respuesta detenida.');
    } else {
      addLaboratoryAnswer(data);
    }
    if (data.note) {
      await refreshNotes();
      if (!currentDialogueTurn(token)) return;
    }
    await refresh().catch(() => {});
    if (!currentDialogueTurn(token)) return;
    const wallMs = Math.round(performance.now() - startedAt);
    const info = `${dialogueModeSummary(data)} | chat ${fmtMs(data.chat_ms)} | voz ${fmtMs(data.tts_ms)} | total ${fmtMs(data.duration_ms || wallMs)} | ${Number(data.reasoning_passes || 1)} pasada${Number(data.reasoning_passes || 1) === 1 ? '' : 's'}`;
    setDialogueInfo(`${laboratoryModeSummary()} ${info}`);
    log(`Diálogo escrito listo con ${data.model || 'modelo local'} en ${wallMs} ms. ${dialogueModeSummary(data)}`);
    await playDialogueAnswer(data, token);
  } catch (err) {
    if (!currentDialogueTurn(token) || err.name === "AbortError") return;
    if (pending && pending.isConnected) {
      pending.remove();
    }
    if (renderGracefulResearchFailure(err.data || null)) {
      await refresh().catch(() => {});
      return;
    }
    addChatMessage('system', `Falló el diálogo: ${err.message}`);
    setDialogueInfo(`Falló el diálogo: ${err.message}`);
    log(`Falló el diálogo: ${err.message}`);
  } finally {
    if (pending && pending.isConnected) pending.remove();
    if (!currentDialogueTurn(token)) return;
    dialogue.processing = false;
    if (!dialogue.speaking && dialogue.active) {
      setDialogueInfo(`Escuchando... ${dialogueModeSummary(status && status.dialogue_reasoning ? { reasoning_mode_requested: status.reasoning && status.reasoning.mode, reasoning_mode_applied: status.dialogue_reasoning.applied_mode, reasoning_degraded: status.dialogue_reasoning.degraded } : {})} ${laboratoryModeSummary()}`);
    }
  }
}

async function clearLaboratoryHistory(session = laboratorySession, title = '') {
  if (deletingLaboratoryConversation) return;
  deletingLaboratoryConversation = true;
  const releaseBusy = beginBusyLease();
  try {
    const confirmed = await pandaDialog.confirm({
      title: '¿Borrar esta conversación?',
      message: title ? `Se borrará «${title}» y sus turnos guardados.` : 'Se borrarán los turnos de la conversación actual.',
      acceptLabel: 'Sí, borrar',
      danger: true
    });
    if (!confirmed) return;
    laboratorySelection += 1;
    if (session === laboratorySession) invalidateLaboratoryTurn();
    await api('/api/laboratory/reset', { laboratory_session: session });
    if (session === laboratorySession) {
      els.chatInput.value = '';
      startLaboratoryConversation();
      addChatMessage('system', 'Conversación borrada.');
      if (status) status.laboratory_focus = {};
    }
    laboratoryDrafts.delete(session);
    void refreshLaboratoryConversations();
    log('Conversación borrada del historial del Laboratorio.');
  } catch (err) {
    addChatMessage('system', `No pude borrar la conversación: ${err.message}`);
  } finally {
    deletingLaboratoryConversation = false;
    releaseBusy();
  }
}

function dialogueMimeType() {
  if (window.MediaRecorder && MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) {
    return 'audio/webm;codecs=opus';
  }
  if (window.MediaRecorder && MediaRecorder.isTypeSupported('audio/webm')) {
    return 'audio/webm';
  }
  return '';
}

async function toggleDialogue() {
  if (dialogue.active || dialogue.starting) {
    stopDialogue();
    return;
  }
  await startDialogue();
}

async function microphonePermissionState() {
  if (!navigator.permissions || !navigator.permissions.query) {
    return '';
  }
  try {
    const permission = await navigator.permissions.query({ name: 'microphone' });
    return permission && permission.state ? permission.state : '';
  } catch (_) {
    return '';
  }
}

async function startDialogue() {
  if (dialogue.active || dialogue.starting || document.hidden) return;
  dialogue.starting = true;
  const epoch = ++dialogue.epoch;
  if (!navigator.mediaDevices || !(window.AudioContext || window.webkitAudioContext)) {
    dialogue.starting = false;
    setDialogueInfo('Tu navegador no permite grabar audio desde esta página.');
    return;
  }
  try {
    const permissionState = await microphonePermissionState();
    if (epoch !== dialogue.epoch || !dialogue.starting) return;
    if (permissionState === 'denied') {
      setDialogueInfo('El micrófono está bloqueado en el navegador. Permitilo para usar Dialogar.');
      return;
    }
    if (permissionState === 'prompt') {
      setDialogueInfo('Permiso de micrófono pendiente. Aprobalo en el navegador para empezar a escuchar.');
    }
    api('/api/prepare/cancel', {}).catch(() => {});
    const captured = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
        sampleRate: 48000,
        sampleSize: 16
      }
    });
    if (epoch !== dialogue.epoch || !dialogue.starting || document.hidden) {
      captured.getTracks().forEach(track => track.stop());
      return;
    }
    dialogue.stream = captured;
    const audioTrack = dialogue.stream.getAudioTracks()[0];
    dialogue.micDeviceLabel = audioTrack && audioTrack.label ? audioTrack.label : 'Micrófono activo';
    dialogue.audioContext = new (window.AudioContext || window.webkitAudioContext)();
    dialogue.sampleRate = dialogue.audioContext.sampleRate || 48000;
    const source = dialogue.audioContext.createMediaStreamSource(dialogue.stream);
    dialogue.analyser = dialogue.audioContext.createAnalyser();
    dialogue.analyser.fftSize = 1024;
    source.connect(dialogue.analyser);
    const processor = dialogue.audioContext.createScriptProcessor(4096, 1, 1);
    const silentGain = dialogue.audioContext.createGain();
    silentGain.gain.value = 0;
    source.connect(processor);
    processor.connect(silentGain);
    silentGain.connect(dialogue.audioContext.destination);
    processor.onaudioprocess = event => { if (dialogue.epoch === epoch) handleDialoguePcm(event); };
    dialogue.processor = processor;
    dialogue.silentGain = silentGain;
    dialogue.active = true;
    dialogue.speechMs = 0;
    dialogue.silenceMs = 0;
    dialogue.pcmChunks = [];
    dialogue.pcmPreRoll = [];
    dialogue.pcmPreRollSamples = 0;
    dialogue.noiseFloor = 0.012;
    dialogue.lastTick = performance.now();
    els.dialogueBtn.textContent = 'Detener diálogo';
    setDialogueInfo(`Escuchando... ${currentReasoningLabel()}. ${laboratoryModeSummary()} Hacé una pausa corta y respondo. Mic: ${dialogue.micDeviceLabel}`);
    monitorDialogue();
  } catch (err) {
    if (epoch !== dialogue.epoch) return;
    stopDialogue();
    const failedEpoch = dialogue.epoch;
    const permissionState = await microphonePermissionState();
    if (failedEpoch !== dialogue.epoch) return;
    if (permissionState === 'denied' || (err && err.name === 'NotAllowedError')) {
      setDialogueInfo('El micrófono está bloqueado o fue rechazado. Permitilo en el navegador y volvé a intentar.');
      return;
    }
    setDialogueInfo(`No pude abrir el micrófono: ${err.message}`);
  } finally {
    if (epoch === dialogue.epoch) dialogue.starting = false;
  }
}

function stopDialogue() {
  dialogue.epoch += 1;
  dialogue.starting = false;
  if (dialogue.request) dialogue.request.controller.abort();
  dialogue.request = null;
  dialogue.recording = false;
  if (dialogue.captureTimerId) window.clearTimeout(dialogue.captureTimerId);
  dialogue.captureTimerId = 0;
  dialogue.active = false;
  dialogue.processing = false;
  dialogue.speaking = false;
  dialogue.bargeInSpeechMs = 0;
  dialogue.suppressUntil = 0;
  if ('speechSynthesis' in window) {
    window.speechSynthesis.cancel();
  }
  if (dialogue.monitorId) {
    cancelAnimationFrame(dialogue.monitorId);
  }
  if (dialogue.finalizeTimeoutId) {
    window.clearTimeout(dialogue.finalizeTimeoutId);
  }
  dialogue.finalizeTimeoutId = 0;
  if (dialogue.stream) {
    dialogue.stream.getTracks().forEach(track => track.stop());
  }
  if (dialogue.processor) {
    try {
      dialogue.processor.disconnect();
    } catch (_) {}
  }
  if (dialogue.silentGain) {
    try {
      dialogue.silentGain.disconnect();
    } catch (_) {}
  }
  if (dialogue.audioContext) {
    try { dialogue.audioContext.close().catch(() => {}); } catch (_) {}
  }
  els.dialoguePlayer.pause();
  els.dialoguePlayer.removeAttribute('src');
  dialogue.stream = null;
  dialogue.audioContext = null;
  dialogue.analyser = null;
  dialogue.processor = null;
  dialogue.silentGain = null;
  dialogue.pcmChunks = [];
  dialogue.pcmPreRoll = [];
  dialogue.pcmPreRollSamples = 0;
  dialogue.captureStopReason = '';
  dialogue.micDeviceLabel = '';
  dialogue.finalizing = false;
  els.dialogueBtn.textContent = 'Dialogar';
  setDialogueInfo(`Diálogo apagado. ${laboratoryModeSummary()}`);
}

function monitorDialogue() {
  if (!dialogue.active || !dialogue.analyser) {
    return;
  }
  const now = performance.now();
  const delta = Math.max(16, Math.min(250, now - (dialogue.lastTick || now)));
  dialogue.lastTick = now;
  const level = micLevel();
  const threshold = Math.max(dialogue.minThreshold, dialogue.noiseFloor * dialogue.thresholdMultiplier);
  const releaseThreshold = threshold * 0.72;
  const isSpeech = dialogue.recording ? level >= releaseThreshold : level >= threshold;
  if (now < (dialogue.suppressUntil || 0)) {
    dialogue.speechMs = 0;
    dialogue.silenceMs += delta;
    dialogue.monitorId = requestAnimationFrame(monitorDialogue);
    return;
  }
  if (isSpeech) {
    dialogue.speechMs += delta;
    dialogue.silenceMs = 0;
  } else {
    dialogue.silenceMs += delta;
    dialogue.speechMs = Math.max(0, dialogue.speechMs - delta * 0.5);
    if (!dialogue.recording && !dialogue.processing && !dialogue.speaking) {
      dialogue.noiseFloor = dialogue.noiseFloor * 0.96 + level * 0.04;
    }
  }
  if (dialogue.speaking && isSpeech && !dialogue.recording) {
    dialogue.bargeInSpeechMs += delta;
    if (dialogue.bargeInSpeechMs >= dialogue.bargeInMs) {
      stopAssistantSpeechForBargeIn();
    }
  } else if (!isSpeech) {
    dialogue.bargeInSpeechMs = 0;
  }
  if (dialogue.speaking && !dialogue.recording) {
    // Mientras habla Fusion, no grabamos su propia voz como si fuera el usuario.
  } else if (!dialogue.speaking && !dialogue.processing && !dialogue.recording && !dialogue.finalizing && dialogue.speechMs >= dialogue.speechStartMs) {
    beginDialogueRecording();
  }
  if (dialogue.recording) {
    const elapsed = now - dialogue.startedAt;
    if ((elapsed >= dialogue.minRecordMs && dialogue.silenceMs >= dialogue.silenceStopMs) || elapsed >= dialogue.maxRecordMs) {
      stopDialogueRecording();
    }
  }
  dialogue.monitorId = requestAnimationFrame(monitorDialogue);
}

function stopAssistantSpeechForBargeIn() {
  const interruptedWhileSpeech = dialogue.bargeInSpeechMs > 0;
  if ('speechSynthesis' in window) {
    window.speechSynthesis.cancel();
  }
  els.dialoguePlayer.pause();
  els.dialoguePlayer.currentTime = 0;
  dialogue.speaking = false;
  dialogue.bargeInSpeechMs = 0;
  if (interruptedWhileSpeech) {
    // Conservamos el arranque de la frase que disparo el barge-in para que
    // comandos cortos como "toma nota..." no pierdan sus primeras silabas.
    dialogue.speechMs = Math.max(dialogue.speechMs, dialogue.speechStartMs);
  } else {
    dialogue.speechMs = 0;
  }
  dialogue.silenceMs = 0;
  dialogue.pcmChunks = [];
  dialogue.finalizing = false;
  dialogue.suppressUntil = performance.now() + 40;
  addChatMessage('system', 'Interrumpiste la respuesta.');
  setDialogueInfo('Te escucho...');
}

function micLevel() {
  const data = new Uint8Array(dialogue.analyser.fftSize);
  dialogue.analyser.getByteTimeDomainData(data);
  let sum = 0;
  for (const value of data) {
    const centered = (value - 128) / 128;
    sum += centered * centered;
  }
  return Math.sqrt(sum / data.length);
}

function dialoguePreRollLimitSamples() {
  return Math.max(0, Math.round((dialogue.sampleRate || 48000) * (dialogue.preRollMs / 1000)));
}

function trimPcmPreRoll() {
  const limit = dialoguePreRollLimitSamples();
  while (dialogue.pcmPreRoll.length > 1 && dialogue.pcmPreRollSamples > limit) {
    const removed = dialogue.pcmPreRoll.shift();
    dialogue.pcmPreRollSamples = Math.max(0, dialogue.pcmPreRollSamples - (removed ? removed.length : 0));
  }
}

function handleDialoguePcm(event) {
  if (!dialogue.active || !event || !event.inputBuffer) {
    return;
  }
  const source = event.inputBuffer.getChannelData(0);
  if (!source || !source.length) {
    return;
  }
  const chunk = new Float32Array(source.length);
  chunk.set(source);
  if (!dialogue.recording && !dialogue.finalizing) {
    dialogue.pcmPreRollSamples += appendPcmChunk(dialogue.pcmPreRoll, chunk);
    trimPcmPreRoll();
    return;
  }
  if (dialogue.recording || (dialogue.finalizing && performance.now() <= (dialogue.captureStopAt || 0))) {
    const limit = Math.ceil(dialogue.sampleRate * (dialogue.maxRecordMs + dialogue.preRollMs + dialogue.finalFlushMs) / 1000);
    const remaining = Math.max(0, limit - dialogue.capturedSamples);
    dialogue.capturedSamples += appendPcmChunk(dialogue.pcmChunks, chunk.subarray(0, remaining));
    if (dialogue.recording && (dialogue.capturedSamples >= limit || performance.now() - dialogue.startedAt >= dialogue.maxRecordMs)) {
      stopDialogueRecording();
    }
  }
}

function finishDialogueRecording() {
  if (!dialogue.finalizing) {
    return;
  }
  dialogue.finalizing = false;
  dialogue.captureStopAt = 0;
  dialogue.finalizeTimeoutId = 0;
  const stats = dialoguePcmStats(dialogue.pcmChunks, dialogue);
  const blob = encodeDialogueWav(dialogue.pcmChunks, dialogue.sampleRate);
  if (dialogue.trace) {
    dialogue.trace.audioSamples = stats.samples;
    dialogue.trace.captureDurationMs = stats.durationMs;
    dialogue.trace.micRms = stats.rms;
    dialogue.trace.micPeak = stats.peak;
    dialogue.trace.voiceDetected = stats.voiceDetected;
    dialogue.trace.audioSizeBytes = blob.size;
    dialogue.trace.audioMime = blob.type || 'audio/wav';
  }
  dialogue.pcmChunks = [];
  sendDialogueAudio(blob, 'audio/wav');
}

function beginDialogueRecording() {
  if (!dialogue.active || dialogue.recording || dialogue.processing || dialogue.finalizing || !dialogue.stream) {
    return;
  }
  const now = performance.now();
  dialogue.turnId += 1;
  dialogue.pcmChunks = dialogue.pcmPreRoll.slice();
  dialogue.capturedSamples = dialogue.pcmChunks.reduce((total, chunk) => total + chunk.length, 0);
  const epoch = dialogue.epoch;
  const turn = dialogue.turnId;
  dialogue.captureTimerId = window.setTimeout(() => {
    if (dialogue.active && dialogue.epoch === epoch && dialogue.turnId === turn) stopDialogueRecording();
  }, dialogue.maxRecordMs);
  dialogue.recording = true;
  dialogue.finalizing = false;
  dialogue.chunkIndex = visibleChunkIndex();
  dialogue.documentGeneration = status?.document_generation;
  dialogue.session = laboratorySession;
  dialogue.chatProvider = chatProviderChoice;
  dialogue.laboratoryMode = status?.laboratory_mode?.mode;
  dialogue.startedAt = now;
  dialogue.turnStartedAt = now;
  dialogue.trace = {
    turnId: dialogue.turnId,
    speechStartAt: now,
    chunkIndex: dialogue.chunkIndex,
    chunkNumber: dialogue.chunkIndex === null || dialogue.chunkIndex === undefined ? null : dialogue.chunkIndex + 1,
    silenceStopMs: dialogue.silenceStopMs,
    finalFlushMs: dialogue.finalFlushMs,
    flushWaitMs: dialogueFlushWaitMs(),
    micDeviceLabel: dialogue.micDeviceLabel
  };
  dialogue.silenceMs = 0;
  setDialogueInfo('Te escucho...');
}

function stopDialogueRecording() {
  if (!dialogue.recording || dialogue.finalizing) {
    return;
  }
  if (dialogue.captureTimerId) window.clearTimeout(dialogue.captureTimerId);
  dialogue.captureTimerId = 0;
  dialogue.recording = false;
  dialogue.finalizing = true;
  dialogue.captureStopAt = performance.now() + dialogueFlushWaitMs();
  const heardMs = Math.max(0, performance.now() - (dialogue.turnStartedAt || performance.now()));
  const elapsed = Math.max(0, performance.now() - (dialogue.startedAt || performance.now()));
  dialogue.captureStopReason = elapsed >= dialogue.maxRecordMs ? 'timeout' : 'silence';
  if (dialogue.trace) {
    dialogue.trace.speechStopAt = performance.now();
    dialogue.trace.recordedMs = heardMs;
    dialogue.trace.captureStopReason = dialogue.captureStopReason;
  }
  setDialogueInfo(`Procesando (${Math.round(heardMs)} ms de audio)...`);
  if (dialogue.finalizeTimeoutId) {
    window.clearTimeout(dialogue.finalizeTimeoutId);
  }
  const epoch = dialogue.epoch;
  const turn = dialogue.turnId;
  dialogue.finalizeTimeoutId = window.setTimeout(() => {
    if (dialogue.active && dialogue.epoch === epoch && dialogue.turnId === turn) finishDialogueRecording();
  }, dialogueFlushWaitMs());
}

async function sendDialogueAudio(blob, mimeType) {
  if (!dialogue.active || dialogue.processing) {
    return;
  }
  dialogue.finalizing = false;
  dialogue.speechMs = 0;
  dialogue.silenceMs = 0;
  if (blob.size < 1200) {
    setDialogueInfo(`Escuchando... ${currentReasoningLabel()}. ${laboratoryModeSummary()}`);
    return;
  }
  if (dialogue.session !== laboratorySession || dialogue.chatProvider !== chatProviderChoice
    || dialogue.laboratoryMode !== status?.laboratory_mode?.mode) {
    setDialogueInfo('Cambió el contexto del laboratorio. Repetí el pedido.');
    return;
  }
  const token = beginDialogueTurn();
  const requestStartedAt = performance.now();
  const audioMime = mimeType || blob.type || 'audio/webm';
  const turnTrace = dialogue.trace ? { ...dialogue.trace, sendStartedAt: requestStartedAt, blobSize: blob.size, audioMime } : { sendStartedAt: requestStartedAt, blobSize: blob.size, audioMime };
  try {
    const params = new URLSearchParams({
      filename: 'dialogue.wav', provider: dialogue.chatProvider, laboratory_session: dialogue.session
    });
    if (dialogue.documentGeneration != null) {
      params.set('document_generation', String(dialogue.documentGeneration));
    }
    if (externalResearchEnabled()) params.set('allow_external_research', '1');
    params.set('audio_size_bytes', String(blob.size || 0));
    params.set('capture_ms', String(Math.round(turnTrace.captureDurationMs || turnTrace.recordedMs || 0)));
    params.set('mic_rms', String(Number(turnTrace.micRms || 0).toFixed(6)));
    params.set('mic_peak', String(Number(turnTrace.micPeak || 0).toFixed(6)));
    params.set('voice_detected', turnTrace.voiceDetected ? '1' : '0');
    params.set('cut_reason', String(turnTrace.captureStopReason || 'unknown'));
    params.set('mime', String(audioMime));
    if (dialogue.chunkIndex !== null && dialogue.chunkIndex !== undefined) {
      params.set('chunk_index', String(dialogue.chunkIndex));
    }
    const res = await fetch(`/api/dialogue/turn?${params.toString()}`, {
      method: 'POST',
      headers: { 'Content-Type': audioMime },
      body: blob,
      signal: token.controller.signal
    });
    const data = await res.json();
    if (!currentDialogueTurn(token)) return;
    turnTrace.responseAt = performance.now();
    if (!res.ok || data.ok === false) {
      const wallMs = Math.round(performance.now() - requestStartedAt);
      const traceText = formatDialogueTrace(data, turnTrace, wallMs);
      if (renderGracefulResearchFailure(data, traceText)) {
        await refresh().catch(() => {});
        return;
      }
      const provider = data.stt_provider ? ` (${data.stt_provider})` : '';
      const detail = data.detail ? `: ${data.detail}` : '';
      throw new Error(`${data.error || 'dialogue_failed'}${provider}${detail}`);
    }
    const wallMs = Math.round(performance.now() - requestStartedAt);
    const traceText = formatDialogueTrace(data, turnTrace, wallMs);
    if (data.ignored || data.detail === 'hallucinated_transcript') {
      addChatMessage('system', 'Ignoré una transcripción espuria de Whisper.');
      addChatMessage('system', traceText);
      setDialogueInfo(`${laboratoryModeSummary()} ${dialogueModeSummary(data)} | ${traceText}`);
      return;
    }
    addChatMessage('user', data.transcript || '(audio)');
    if (data.model === 'reader_control') {
      addChatMessage('system', 'Respuesta detenida.');
    } else {
      addLaboratoryAnswer(data);
    }
    if (data.note) {
      await refreshNotes();
      if (!currentDialogueTurn(token)) return;
    }
    await refresh().catch(() => {});
    if (!currentDialogueTurn(token)) return;
    addChatMessage('system', traceText);
    if (data.detail === 'empty_transcript' || data.detail === 'empty_audio') {
      log(`Diálogo sin transcripción útil (${data.detail}). ${traceText}`);
    } else {
      log(`Diálogo por audio listo. ${dialogueModeSummary(data)} ${traceText}`);
    }
    setDialogueInfo(`${laboratoryModeSummary()} ${dialogueModeSummary(data)} | ${traceText}`);
    await playDialogueAnswer(data, token);
  } catch (err) {
    if (!currentDialogueTurn(token) || err.name === "AbortError") return;
    addChatMessage('system', `Falló el diálogo: ${err.message}`);
    setDialogueInfo(`Falló el diálogo: ${err.message}`);
    log(`Falló el diálogo: ${err.message}`);
  } finally {
    if (!currentDialogueTurn(token)) return;
    dialogue.processing = false;
    dialogue.chunkIndex = null;
    if (!dialogue.speaking && dialogue.active) {
      setDialogueInfo(`Escuchando... ${dialogueModeSummary(status && status.dialogue_reasoning ? { reasoning_mode_requested: status.reasoning && status.reasoning.mode, reasoning_mode_applied: status.dialogue_reasoning.applied_mode, reasoning_degraded: status.dialogue_reasoning.degraded } : {})} ${laboratoryModeSummary()}`);
    }
  }
}

els.prevBtn.addEventListener('click', () => navigate('/api/previous'));
els.quickReadStartBtn.addEventListener('click', () => loadQuickText(false));
els.quickReadCursorBtn.addEventListener('click', () => loadQuickText(true));
els.quickClearBtn.addEventListener('click', clearQuickText);
els.quickTextInput.addEventListener('input', () => updateQuickTextInfo());
els.nextBtn.addEventListener('click', () => navigate('/api/next'));
els.repeatBtn.addEventListener('click', readCurrent);
els.readBtn.addEventListener('click', readCurrent);
els.jumpBtn.addEventListener('click', () => navigate('/api/jump', { index: Number(els.jumpInput.value || 1) }));
els.prepareBtn.addEventListener('click', prepareDocument);
els.cancelPrepareBtn.addEventListener('click', cancelPrepare);
els.audioExportMode.addEventListener('change', syncAudioExportInputs);
els.audioExportBtn.addEventListener('click', startAudioExport);
els.audioExportCancelBtn.addEventListener('click', cancelAudioExport);
els.readerEditOpen?.addEventListener('click', () => openReaderEditor());
els.chunk.addEventListener('dblclick', () => startEditAtSelection());
document.addEventListener('keydown', event => {
  if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.altKey || event.metaKey) return;
  if (event.target !== document.body && !els.chunk.contains(event.target)) return;
  const command = {
    Backspace: 'delete',
    Delete: 'forwardDelete',
    Enter: 'insertText',
  }[event.key];
  if (!command && Array.from(event.key).length !== 1) return;
  if (startEditAtSelection({ command: command || 'insertText', value: event.key === 'Enter' ? '\n' : event.key })) {
    event.preventDefault();
  }
});
document.addEventListener('paste', event => {
  if (event.defaultPrevented || (event.target !== document.body && !els.chunk.contains(event.target))) return;
  const value = event.clipboardData?.getData('text/plain');
  if (value && startEditAtSelection({ command: 'insertText', value })) event.preventDefault();
});
els.readerEditSave?.addEventListener('click', saveReaderEdit);
els.readerEditCancel?.addEventListener('click', cancelReaderEdit);
els.readerEditText?.addEventListener('keydown', event => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault();
    saveReaderEdit();
  }
});

els.clearDocBtn.addEventListener('click', clearDocument);
els.saveNoteBtn.addEventListener('click', saveCurrentNote);
els.noteInput.addEventListener('input', () => busyControls.setNoteText(els.noteInput.value));
els.sendChatBtn.addEventListener('click', sendChat);
els.cancelChatBtn?.addEventListener('click', cancelChatRequest);
els.laboratoryOlder?.addEventListener('click', loadOlderLaboratoryTurns);
els.clearLabHistoryBtn.addEventListener('click', () => void clearLaboratoryHistory());
els.newLabConversation?.addEventListener('click', startLaboratoryConversation);
els.reasoningNormalBtn.addEventListener('click', () => setReasoningMode('normal'));
els.reasoningThinkingBtn.addEventListener('click', () => setReasoningMode('thinking'));
els.reasoningSupremeBtn.addEventListener('click', () => setReasoningMode('supreme'));
els.reasoningPensamientoCriticoBtn.addEventListener('click', () => setReasoningMode('pensamiento_critico'));
els.profileSelect.addEventListener('change', event => setProfileMode(event.target.value));
els.veilSelect.addEventListener('change', event => setVeilMode(event.target.value));
els.chatProviderSelect.addEventListener('change', event => setChatProvider(event.target.value));
els.voiceSelect.addEventListener('change', changeVoice);
els.dictationVoiceSelect.addEventListener('change', changeDictationVoice);
els.freeModeBtn.addEventListener('click', () => setLaboratoryMode(currentLaboratoryMode() === 'free' ? 'document' : 'free'));
els.dialogueBtn.addEventListener('click', toggleDialogue);
document.addEventListener('visibilitychange', () => { if (document.hidden) stopDialogue(); });
els.chatInput.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    sendChat();
  }
});
els.readerPlayerToggleBtn.addEventListener('click', toggleReaderPlayer);
els.readerPlayerSeek.addEventListener('pointerdown', () => { readerSeeking = true; });
els.readerPlayerSeek.addEventListener('input', seekReaderPlayer);
els.readerPlayerSeek.addEventListener('change', () => {
  seekReaderPlayer();
  readerSeeking = false;
  syncReaderPlayer();
});
els.readerPlayerSeek.addEventListener('pointercancel', () => {
  readerSeeking = false;
  syncReaderPlayer();
});
els.readerPlayerSeek.addEventListener('blur', () => { readerSeeking = false; syncReaderPlayer(); });
els.readerPlaybackRate.addEventListener('input', () => setReaderPlaybackRate(els.readerPlaybackRate.value));
let savedReaderRate = 1;
try { savedReaderRate = window.localStorage.getItem(READER_RATE_STORAGE_KEY) || 1; } catch (_) {}
setReaderPlaybackRate(savedReaderRate, { persist: false });
for (const eventName of ['loadedmetadata', 'durationchange', 'timeupdate', 'play', 'pause', 'ended', 'emptied']) {
  els.player.addEventListener(eventName, syncReaderPlayer);
}
els.player.addEventListener('ended', readNextWhenAudioEnds);
syncReaderPlayer();
syncAudioExportInputs();
els.dialoguePlayer.addEventListener('ended', () => {
  dialogue.speaking = false;
  if (dialogue.active) {
    setDialogueInfo(`Escuchando... ${currentReasoningLabel()}.`);
  }
});
els.chooseFileBtn.addEventListener('click', event => {
  event.preventDefault();
  event.stopPropagation();
  els.fileInput.click();
});
els.pdfToWordTool.addEventListener('click', event => {
  event.preventDefault();
  event.stopPropagation();
  els.pdfToWordInput.click();
});
els.pdfToWordTool.addEventListener('keydown', event => {
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault();
    els.pdfToWordInput.click();
  }
});
els.dropzone.addEventListener('click', () => els.fileInput.click());
els.dropzone.addEventListener('keydown', event => {
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault();
    els.fileInput.click();
  }
});
els.fileInput.addEventListener('change', () => {
  loadFile(els.fileInput.files && els.fileInput.files[0]);
  els.fileInput.value = '';
});
els.pdfToWordInput.addEventListener('change', () => {
  convertPdfToWord(els.pdfToWordInput.files && els.pdfToWordInput.files[0]);
  els.pdfToWordInput.value = '';
});
els.mediaTranscribeBtn.addEventListener('click', () => els.mediaTranscribeInput.click());
els.mediaTranscribeInput.addEventListener('change', () => {
  mediaController.start('transcribe', els.mediaTranscribeInput.files && els.mediaTranscribeInput.files[0])
    .catch(error => log(error.message));
  els.mediaTranscribeInput.value = '';
});
els.mediaTranslateBtn.addEventListener('click', () => els.mediaTranslateInput.click());
els.mediaTranslateInput.addEventListener('change', () => {
  mediaController.start('translate', els.mediaTranslateInput.files && els.mediaTranslateInput.files[0])
    .catch(error => log(`Falló la traducción: ${error.message}`));
  els.mediaTranslateInput.value = '';
});
els.mediaCancelBtn.addEventListener('click', () => mediaController.cancel().catch(error => log(error.message)));
els.mediaMountBtn.addEventListener('click', () => mediaController.mount().catch(error => log(error.message)));
['dragenter', 'dragover'].forEach(name => {
  els.dropzone.addEventListener(name, event => {
    event.preventDefault();
    els.dropzone.classList.add('dragover');
  });
});
['dragleave', 'drop'].forEach(name => {
  els.dropzone.addEventListener(name, event => {
    event.preventDefault();
    els.dropzone.classList.remove('dragover');
  });
});
els.dropzone.addEventListener('drop', event => {
  const files = event.dataTransfer && event.dataTransfer.files;
  loadFile(files && files[0]);
});
['dragenter', 'dragover'].forEach(name => {
  els.pdfToWordTool.addEventListener(name, event => {
    event.preventDefault();
    event.stopPropagation();
    els.pdfToWordTool.classList.add('dragover');
  });
});
['dragleave', 'drop'].forEach(name => {
  els.pdfToWordTool.addEventListener(name, event => {
    event.preventDefault();
    event.stopPropagation();
    els.pdfToWordTool.classList.remove('dragover');
  });
});
els.pdfToWordTool.addEventListener('drop', event => {
  const files = event.dataTransfer && event.dataTransfer.files;
  convertPdfToWord(files && files[0]);
});

window.addEventListener('beforeunload', event => {
  if (readerEdit && els.readerEditText.value !== readerEdit.original) {
    event.preventDefault();
    event.returnValue = '';
    return;
  }
  readingHighlight.dispose();
  if (activeReadController) activeReadController.abort();
  preparation.dispose();
  audioExport.dispose();
  mediaController.dispose();
  dictationController.dispose();
  stopDialogue();
  clearDialogueTimers(dialogue);
  try { els.player.pause(); } catch (_) {}
  try { els.dialoguePlayer.pause(); } catch (_) {}
});

void refreshLaboratoryConversations();
if (els.laboratoryConversations) void restoreLaboratoryConversation();
refresh()
  .then(() => Promise.all([refreshVoices(), mediaController.poll()]))
  .catch(err => log(`Arranque incompleto: ${err.message}`));
