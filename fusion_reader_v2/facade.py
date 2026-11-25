"""Public Fusion Reader facade."""

from __future__ import annotations

from .veils import veil_catalog as build_veil_catalog
from .health_observation import health_scope, observe_health

import json
import hashlib
import os
import threading
import time
import re
import tempfile
import sqlite3
import unicodedata
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import environment_value
from .laboratory_turn import check_laboratory_turn, turn_cancellation
from .turn_provider import (
    LABORATORY_LOCAL_PROVIDERS,
    external_research_permission,
    laboratory_generation_for_turn,
    laboratory_session_for_turn,
    provider_for_turn,
)

from .audio_export import (
    AudioExportJob,
    AudioExportSnapshot,
    concat_wav_files,
)
from .conversation import ConversationCore
from .dialogue import STTProvider, default_stt_provider
from .documents import IMPORTED_TEXTS_DIRECTORY, converted_document_id, doc_id_for_filename
from .dictation import interpret_dictation_transcript
from .dictation_assistant import REVIEW_MAX_CHARS, REVIEW_MAX_REQUEST_CHARS, REVIEW_MAX_REQUESTS, DictationAssistant
from .metrics import VoiceMetric, VoiceMetricsStore
from .notes import ReaderNotesStore
from .local_web_bridge import default_external_research_bridge
from .openclaw_bridge import ExternalResearchBridge, ExternalResearchResult
from .reader import Document, ReaderSession, chunk_index_for_offset, utf16_offset_to_index
from .tts import AllTalkProvider, AudioArtifact, AudioCache, TTSProvider
from .transcript_correction import OllamaTranscriptCorrector
from .pdf_to_docx import find_downloads_dir
from .services.lifecycle import BackgroundLifecycleService, BackgroundShutdownContext
from .services.notes import NotesService
from .services.laboratory_archive import ArchiveScope, LaboratoryArchive
from .services.research import ResearchService, WebIntent
from .services.source_reader import (
    OpenedSource,
    SourceError,
    SourceReader,
    public_international_headlines,
    source_action,
    source_candidates,
    split_search_and_read,
)
from .services.reader import ReaderService
from .services.preparation import PreparationService, new_prepare_status
from .services.dialogue import DialogueService, LaboratoryResearch, LaboratoryResearchRequest, LaboratoryScope
from .owned_subprocess import run_owned
from .services.audio_export import AudioExportService
from .services.audio import AudioService
from .services.persistence import AtomicJSONStore
from .services.session_persistence import SessionPersistenceService, SessionPreferences


_ACTIVE_DOCUMENT_SELECTOR = re.compile(
    r"(?:(?:el|este|ese|mi)\s+)?(?:principal|(?:documento|archivo|pdf)(?:\s+(?:principal|activo|actual|1|uno))?)"
)


def _document_transition(method):
    """Serialize main-document replacement with guarded import publication."""

    @wraps(method)
    def transition(self, *args, **kwargs):
        with self._document_lock:
            return method(self, *args, **kwargs)

    return transition


@dataclass
class VoiceSettings:
    voice: str = field(
        default_factory=lambda: environment_value("FUSION_READER_VOICE", "female_03.wav") or "female_03.wav"
    )
    language: str = "es"


class FusionReaderV2:
    resource_controller: Any = None

    def __init__(
        self,
        tts: TTSProvider | None = None,
        cache: AudioCache | None = None,
        voice: VoiceSettings | None = None,
        metrics: VoiceMetricsStore | None = None,
        conversation: ConversationCore | None = None,
        dictation_assistant: DictationAssistant | None = None,
        external_research: ExternalResearchBridge | None = None,
        stt: STTProvider | None = None,
        notes: ReaderNotesStore | None = None,
        prefetch_wait_seconds: float = 25.0,
        prefetch_ahead: int | None = None,
        prefetch_workers: int | None = None,
        session_state_path: Path | str | None = "runtime/fusion_reader_v2/session_state.json",
        audio_export_root: Path | str | None = None,
        job_max_items: int = 256,
        job_ttl_seconds: float = 6 * 60 * 60,
    ) -> None:
        self.session = ReaderSession()
        self.tts = tts or AllTalkProvider()
        self.cache = cache or AudioCache()
        self.voice = voice or VoiceSettings()
        self.metrics = metrics or VoiceMetricsStore()
        self.conversation = conversation or ConversationCore()
        self.dictation_assistant = dictation_assistant or DictationAssistant()
        self._dictation_corrector = OllamaTranscriptCorrector()
        self.external_research = external_research or default_external_research_bridge()
        self.stt = stt or default_stt_provider()
        self.notes = notes or ReaderNotesStore()
        self.prefetch_wait_seconds = prefetch_wait_seconds
        self.prefetch_ahead = max(
            0,
            int(
                prefetch_ahead
                if prefetch_ahead is not None
                else environment_value("FUSION_READER_PREFETCH_AHEAD", "3") or "3"
            ),
        )
        self.prefetch_workers = max(
            1,
            int(
                prefetch_workers
                if prefetch_workers is not None
                else environment_value("FUSION_READER_PREFETCH_WORKERS", "1") or "1"
            ),
        )
        self.tts_segment_chars = max(240, int(environment_value("FUSION_READER_TTS_SEGMENT_CHARS", "900") or "900"))
        self._executor = ThreadPoolExecutor(
            max_workers=self.prefetch_workers, thread_name_prefix="fusion-reader-v2-tts"
        )
        self._prefetch_executors: list[ThreadPoolExecutor] = [self._executor]
        self._prefetch_executor_futures: dict[ThreadPoolExecutor, set[Future]] = {self._executor: set()}
        self._prefetch_lock = threading.Lock()
        self._prefetch_futures: dict[tuple, Future[AudioArtifact]] = {}
        self._prefetch_started: dict[tuple, float] = {}
        self._prefetch_future: Future[AudioArtifact] | None = None
        self._prefetch_index: int | None = None
        self._prefetch_started_ts: float | None = None
        self._prefetch_promoted_keys: set[tuple] = set()
        self._tts_lock = threading.Lock()
        self._tts_gate = threading.Condition()
        self._document_generation = 0
        self._document_lock = threading.RLock()
        # Canonical coordination order for lifecycle-sensitive background work:
        # _background_work_condition -> {_audio_export_lock, _prepare_lock, _prefetch_lock} -> _tts_gate.
        # Never call _background_work_is_open() while holding _prefetch_lock or _tts_gate.
        self._lifecycle_service = BackgroundLifecycleService(
            capture_prefetch=self._capture_prefetch_for_shutdown,
            clear_prefetch=self._clear_prefetch_queue_impl,
            reset_prefetch=self._reset_prefetch_queue_impl,
        )
        # Keep individual neural TTS requests comfortably below the engine's input limit.
        self.dialogue_tts_segment_chars = 220
        self.fast_note_ack = (environment_value("FUSION_READER_FAST_NOTE_ACK", "0") or "0").strip().lower() not in {
            "0",
            "false",
            "no",
        }
        self.fast_dialogue_ack = (
            environment_value("FUSION_READER_FAST_DIALOGUE_ACK", "0") or "0"
        ).strip().lower() not in {
            "0",
            "false",
            "no",
        }
        self._reference_documents: dict[str, dict] = {}
        self._laboratory_focus: dict = {}
        self._main_source_path = ""
        self._main_source_type = ""
        self.dialogue_allow_supreme = (
            environment_value("FUSION_READER_DIALOGUE_ALLOW_SUPREME", "0") or "0"
        ).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self.session_state_path = Path(session_state_path) if session_state_path else None
        self._laboratory_archive = LaboratoryArchive(
            self.session_state_path.with_suffix(".laboratory.sqlite3") if self.session_state_path else None
        )
        self._dialogue_service = DialogueService(
            conversation=self.conversation,
            reasoning_mode=str(getattr(self.conversation, "default_reasoning_mode", "thinking") or "thinking"),
            dialogue_allow_supreme=self.dialogue_allow_supreme,
            persist=lambda: self._persist_session_state(),
            trace=lambda event: self._append_dialogue_trace(event),
            services_status=lambda: self._dialogue_services_status(),
            restore_laboratory=self._restore_laboratory_thread,
        )
        self._session_store = (
            AtomicJSONStore(self.session_state_path, schema_version=1, max_bytes=32 * 1024 * 1024)
            if self.session_state_path is not None
            else None
        )
        self._persistence_service = SessionPersistenceService(
            session=self.session,
            store=self._session_store,
            voice=self.voice,
            conversation=self.conversation,
            references=self._reference_documents,
            get_preferences=self._session_preferences,
            apply_preferences=self._apply_session_preferences,
            get_main_source=lambda: (self._main_source_path, self._main_source_type),
            set_main_source=self._set_main_source,
            reset_preparation=self._reset_prepare_for_new_document,
            build_document_record=self._document_record,
        )
        self._notes_service = NotesService(
            session=self.session,
            notes=self.notes,
            dialogue_history=self._dialogue_service.dialogue_history,
            dialogue_lock=self._dialogue_service.dialogue_lock,
            chat_history=self._dialogue_service.chat_history,
            chat_lock=self._dialogue_service.chat_lock,
            looks_like_note_request=self._looks_like_note_request,
        )
        self._research_service = ResearchService(self.external_research)
        self._source_reader = SourceReader()
        self.dialogue_trace_path = (
            (self.session_state_path.parent / "dialogue_trace.jsonl") if self.session_state_path else None
        )
        self.audio_export_root = (
            (Path(audio_export_root) if audio_export_root is not None else find_downloads_dir()).expanduser().resolve()
        )
        self._audio_export_service = AudioExportService(
            session=self.session,
            voice=self.voice,
            cache=self.cache,
            tts=self.tts,
            output_root=self.audio_export_root,
            background_condition=self._background_work_condition,
            background_is_open_locked=lambda: self._background_work_is_open_locked(),
            before_registration=lambda: self._before_audio_export_registration(),
            wait_for_interactive_tts=lambda: self._wait_for_interactive_tts(),
            synthesize=lambda text, voice, language: self._synthesize_cached_with_settings(text, voice, language),
            max_items=job_max_items,
            ttl_seconds=job_ttl_seconds,
        )
        self._preparation_service = PreparationService(
            session=self.session,
            voice=self.voice,
            cache=self.cache,
            tts=self.tts,
            background_condition=self._background_work_condition,
            background_is_open_locked=lambda: self._background_work_is_open_locked(),
            document_generation=lambda: self._document_generation,
            before_registration=lambda: self._before_prepare_registration(),
            synthesize=lambda text, voice, language: self._synthesize_cached_with_settings(text, voice, language),
            human_error=lambda detail: self._human_tts_error(detail, action="prepare"),
        )
        self._lifecycle_service.bind_background_services(
            audio_export=self._audio_export_service,
            preparation=self._preparation_service,
        )
        self._audio_service = AudioService(
            tts=self.tts,
            voice=self.voice,
            metrics=self.metrics,
            synthesize=self._synthesize_cached,
            play=self._play,
            record_metric=self._record_voice_metric,
            persist=self._persist_session_state,
            clear_prefetch=self._clear_prefetch_queue,
            prepare_status=self.prepare_status,
            cancel_prepare=self.cancel_prepare,
            status=self.status,
        )
        self._reader_service = ReaderService(
            self.session,
            voice=self.voice,
            cache=self.cache,
            persist=self._persist_session_state,
            prefetch_current=self.prefetch_current,
            prefetch_next=self.prefetch_next,
            status=self.status,
            document_generation=lambda: self._document_generation,
            artifact_for_index=self._artifact_for_index,
            play=self._play,
            record_metric=self._record_voice_metric,
            human_tts_error=lambda detail: self._human_tts_error(detail, action="read"),
            tts_gate=self._tts_gate,
        )
        self._restore_session_state()
        if self.session.document:
            self._document_generation = max(1, self._document_generation)

    @property
    def _audio_export_lock(self):
        return self._audio_export_service.lock

    @property
    def _audio_export_cancel(self):
        return self._audio_export_service.cancel_event

    @property
    def _audio_export_thread(self):
        return self._audio_export_service.thread

    @_audio_export_thread.setter
    def _audio_export_thread(self, value):
        self._audio_export_service.thread = value

    @property
    def _audio_export_jobs(self):
        return self._audio_export_service.jobs

    @property
    def _audio_export_active_job_id(self):
        return self._audio_export_service.active_job_id

    @_audio_export_active_job_id.setter
    def _audio_export_active_job_id(self, value):
        self._audio_export_service.active_job_id = value

    @property
    def _audio_export_latest_job_id(self):
        return self._audio_export_service.latest_job_id

    @_audio_export_latest_job_id.setter
    def _audio_export_latest_job_id(self, value):
        self._audio_export_service.latest_job_id = value

    @property
    def _background_work_condition(self):
        return self._lifecycle_service.condition

    @property
    def _background_work_state(self):
        return self._lifecycle_service.state

    @_background_work_state.setter
    def _background_work_state(self, value):
        self._lifecycle_service.state = value

    @property
    def _background_work_active_tts(self):
        return self._lifecycle_service.active_tts

    @_background_work_active_tts.setter
    def _background_work_active_tts(self, value):
        self._lifecycle_service.active_tts = value

    @property
    def _background_work_shutdown_context(self):
        return self._lifecycle_service.shutdown_context

    @_background_work_shutdown_context.setter
    def _background_work_shutdown_context(self, value):
        self._lifecycle_service.shutdown_context = value

    @property
    def _background_work_closing(self):
        return self._lifecycle_service.state == "closing"

    @property
    def _background_work_closed(self):
        return self._lifecycle_service.state == "closed"

    @property
    def _chat_lock(self):
        return self._dialogue_service.chat_lock

    @property
    def _chat_history(self):
        return self._dialogue_service.chat_history

    @_chat_history.setter
    def _chat_history(self, value):
        self._dialogue_service.chat_history[:] = value

    @property
    def _dialogue_lock(self):
        return self._dialogue_service.dialogue_lock

    @property
    def _dialogue_history(self):
        return self._dialogue_service.dialogue_history

    @_dialogue_history.setter
    def _dialogue_history(self, value):
        self._dialogue_service.dialogue_history[:] = value

    @property
    def reasoning_mode(self):
        return self._dialogue_service.reasoning_mode

    @reasoning_mode.setter
    def reasoning_mode(self, value):
        self._dialogue_service.reasoning_mode = value

    @property
    def laboratory_mode(self):
        return self._dialogue_service.laboratory_mode

    @laboratory_mode.setter
    def laboratory_mode(self, value):
        self._dialogue_service.laboratory_mode = value

    @property
    def profile(self):
        return self._dialogue_service.profile

    @profile.setter
    def profile(self, value):
        self._dialogue_service.profile = value

    @property
    def veil(self):
        return self._dialogue_service.veil

    @veil.setter
    def veil(self, value):
        self._dialogue_service.veil = value

    @property
    def dialogue_allow_supreme(self):
        service = self.__dict__.get("_dialogue_service")
        if service is not None:
            return service.dialogue_allow_supreme
        return bool(self.__dict__.get("_dialogue_allow_supreme_bootstrap", False))

    @dialogue_allow_supreme.setter
    def dialogue_allow_supreme(self, value):
        service = self.__dict__.get("_dialogue_service")
        if service is not None:
            service.dialogue_allow_supreme = bool(value)
        else:
            self.__dict__["_dialogue_allow_supreme_bootstrap"] = bool(value)

    @property
    def _interactive_tts_pending(self):
        service = self.__dict__.get("_reader_service")
        return service.interactive_tts_pending if service is not None else 0

    @_interactive_tts_pending.setter
    def _interactive_tts_pending(self, value):
        self._reader_service.interactive_tts_pending = value

    @property
    def _read_request_sequence(self):
        return self._reader_service.read_request_sequence

    @_read_request_sequence.setter
    def _read_request_sequence(self, value):
        self._reader_service.read_request_sequence = value

    @property
    def _read_lock(self):
        return self._reader_service.read_lock

    @property
    def _prepare_lock(self):
        return self._preparation_service.lock

    @property
    def _prepare_cancel(self):
        return self._preparation_service.cancel_event

    @_prepare_cancel.setter
    def _prepare_cancel(self, value):
        self._preparation_service.cancel_event = value

    @property
    def _prepare_thread(self):
        return self._preparation_service.thread

    @_prepare_thread.setter
    def _prepare_thread(self, value):
        self._preparation_service.thread = value

    @property
    def _prepare_generation(self):
        return self._preparation_service.generation

    @_prepare_generation.setter
    def _prepare_generation(self, value):
        self._preparation_service.generation = value

    @property
    def _prepare_status(self):
        return self._preparation_service.state

    @_prepare_status.setter
    def _prepare_status(self, value):
        self._preparation_service.state = value

    def _set_background_work_state_locked(self, state: str) -> None:
        self._lifecycle_service.set_state_locked(state)

    def _begin_tts_operation(self) -> bool:
        return self._lifecycle_service.begin_tts_operation()

    def _end_tts_operation(self) -> None:
        self._lifecycle_service.end_tts_operation()

    def _background_work_is_open(self) -> bool:
        return self._lifecycle_service.is_open()

    def _background_work_is_open_locked(self) -> bool:
        return self._lifecycle_service.is_open_locked()

    def _wait_for_active_tts_locked(self, deadline: float) -> None:
        self._lifecycle_service.wait_for_active_tts_locked(deadline)

    def _capture_background_shutdown_context(self, context: BackgroundShutdownContext) -> None:
        self._lifecycle_service.capture_shutdown_context(context)

    def _before_audio_export_registration(self) -> None:
        return

    def _before_prepare_registration(self) -> None:
        return

    def _effective_reasoning_mode(self, *, dialogue: bool = False) -> dict:
        return self._dialogue_service.effective_reasoning(dialogue=dialogue)

    def _append_dialogue_trace(self, event: dict) -> None:
        if self.dialogue_trace_path is None:
            return
        try:
            self.dialogue_trace_path.parent.mkdir(parents=True, exist_ok=True)
            categories = {
                "event",
                "failed_stage",
                "requested_mode",
                "applied_mode",
                "reasoning_mode",
                "selected_provider",
                "chat_provider",
                "external_provider",
                "research_detail",
                "stt_provider",
                "tts_provider",
            }
            metrics = {
                key: value
                for key, value in event.items()
                if isinstance(value, (bool, int, float))
                or (key in categories and isinstance(value, str) and re.fullmatch(r"[\w.:/-]{1,96}", value))
            }
            fd = os.open(self.dialogue_trace_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(json.dumps(metrics, ensure_ascii=True) + "\n")
        except Exception:
            return

    def _document_record(
        self,
        doc_id: str,
        title: str,
        text: str,
        source_path: str = "",
        source_type: str = "",
    ) -> dict:
        document = Document.from_text(doc_id, title, text)
        preview = " ".join(document.text.split())[:220]
        return {
            "doc_id": document.doc_id,
            "title": document.title,
            "text": document.text,
            "source_path": str(source_path or ""),
            "source_type": str(source_type or "text"),
            "total": len(document.chunks),
            "preview": preview,
        }

    def _public_document_record(self, record: dict) -> dict:
        return {
            "doc_id": str(record.get("doc_id") or ""),
            "title": str(record.get("title") or ""),
            "source_path": str(record.get("source_path") or ""),
            "source_type": str(record.get("source_type") or ""),
            "total": int(record.get("total") or 0),
            "preview": str(record.get("preview") or ""),
        }

    def _snapshot_document_record(self, record: dict) -> dict:
        document = Document.from_text(
            str(record.get("doc_id") or ""),
            str(record.get("title") or ""),
            str(record.get("text") or ""),
        )
        return {
            **self._public_document_record(record),
            "text": document.text,
            "chunks": [
                {
                    "chunk_number": index + 1,
                    "text": chunk,
                }
                for index, chunk in enumerate(document.chunks)
            ],
        }

    def _main_document_record(self) -> dict | None:
        document = self.session.document
        if not document:
            return None
        key = (
            id(document),
            document.doc_id,
            document.title,
            document.text,
            self._main_source_path,
            self._main_source_type,
            len(document.chunks),
        )
        cached = getattr(self, "_main_record_cache", None)
        if cached is None or cached[0] != key:
            record = {
                "doc_id": document.doc_id,
                "title": document.title,
                "text": document.text,
                "source_path": self._main_source_path,
                "source_type": self._main_source_type or "text",
                "total": len(document.chunks),
                "preview": " ".join(document.text.split())[:220],
            }
            self._main_record_cache = (key, record)
        return dict(self._main_record_cache[1])

    def _reference_document_items(self) -> list[dict]:
        return [self._public_document_record(item) for item in self._reference_documents.values()]

    def _all_document_records(self) -> list[dict]:
        records: list[dict] = []
        main_record = self._main_document_record()
        if main_record:
            records.append(
                {
                    **self._snapshot_document_record(main_record),
                    "role": "main",
                    "current": int(self.session.status().get("current") or 0),
                }
            )
        for item in self._reference_documents.values():
            records.append({**self._snapshot_document_record(item), "role": "reference"})
        return records

    def _normalize_search_text(self, text: str) -> str:
        lowered = str(text or "").strip().lower().replace("¿", "").replace("¡", "")
        plain = "".join(char for char in unicodedata.normalize("NFKD", lowered) if not unicodedata.combining(char))
        return " ".join(plain.split())

    def _meaningful_search_terms(self, text: str) -> list[str]:
        stopwords = {
            "a",
            "al",
            "alguna",
            "alguno",
            "andá",
            "anda",
            "andar",
            "bloque",
            "busca",
            "buscá",
            "buscar",
            "chunk",
            "con",
            "consulta",
            "de",
            "del",
            "dice",
            "donde",
            "dónde",
            "documento",
            "el",
            "en",
            "esa",
            "ese",
            "esta",
            "este",
            "exactamente",
            "habla",
            "ir",
            "la",
            "las",
            "lo",
            "los",
            "main",
            "muestra",
            "mostrame",
            "muéstrame",
            "para",
            "parte",
            "por",
            "principal",
            "que",
            "qué",
            "quiero",
            "sección",
            "seccion",
            "sobre",
            "texto",
            "ver",
            "vamos",
            "y",
        }
        tokens = re.findall(r"[a-záéíóúñ0-9_./-]{3,}", self._normalize_search_text(text))
        out: list[str] = []
        for token in tokens:
            if token in stopwords or token in out:
                continue
            out.append(token)
        return out

    def _normalized_external_key(self, text: str) -> str:
        return ResearchService.normalized_key(text)

    def _looks_like_external_research_request(self, text: str) -> bool:
        return self._research_service.is_explicit_request(text)

    @staticmethod
    def _source_result(message: str, detail: str, *, ok: bool = False, source=None) -> ExternalResearchResult:
        spoken = message.split("\n", 1)[0]
        return ExternalResearchResult(
            ok,
            answer=message,
            spoken_answer=spoken,
            detail=detail,
            provider="reader_source",
            model="reader_source",
            sources=[source.link()] if source is not None else [],
        )

    @staticmethod
    def _source_passage(opened: OpenedSource, message: str, max_chars: int) -> str:
        text = opened.text
        if len(text) <= max_chars:
            return text
        pages = re.split(r"(?=\[Pagina\s+\d+\])", text)
        if len(pages) < 2:
            return text[:max_chars]
        words = set(re.findall(r"[^\W\d_]{5,}", ResearchService.normalized_key(message)))
        requested_page = re.search(r"\bpagina\s+(\d+)\b", ResearchService.normalized_key(message))
        order = sorted(
            range(len(pages)),
            key=lambda i: len(words & set(re.findall(r"[^\W\d_]{5,}", ResearchService.normalized_key(pages[i])))),
            reverse=True,
        )
        if requested_page:
            target = f"[Pagina {requested_page[1]}]"
            order = sorted(order, key=lambda i: not pages[i].lstrip().startswith(target))
        selected, remaining = [], max_chars
        for i in order:
            if pages[i].strip():
                selected.append((i, pages[i][:remaining]))
                remaining -= min(len(pages[i]), remaining)
            if remaining <= 0:
                break
        return "\n\n".join(page for _, page in sorted(selected))

    def _run_source_action(
        self, action: str, message: str, *, chunk_index: int | None = None, shortlist: list[dict] | None = None
    ) -> ExternalResearchResult:
        if external_research_permission.get() is False:
            return self._source_result(
                "Activá «Buscar en internet» para abrir una fuente externa.", "external_research_permission_required"
            )
        with self._document_lock:
            key = self._laboratory_scope()
            generation = self._document_generation
            mode = self.laboratory_mode
            if self._laboratory_document_changed():
                return self._source_result("El documento cambió durante el turno.", "laboratory_document_changed")
            research = self._dialogue_service.laboratory_research(key) if key is not None else None
            last_url = research.opened_url if research is not None else ""
            last_digest = research.opened_digest if research is not None else ""
            sources = list(research.sources) if research is not None else []
        candidates = source_candidates(message, sources if shortlist is None else shortlist, last_url)
        if shortlist is not None:
            allowed_urls = {source["url"] for source in shortlist}
            candidates = [source for source in candidates if source["url"] in allowed_urls]
        source = candidates[0] if len(candidates) == 1 else None
        if source is None and candidates and action == "read":
            index = self.conversation.choose_research_source(
                message,
                [
                    {"número": i, "título": s.get("title", ""), "extracto": s.get("note", "")}
                    for i, s in enumerate(candidates, 1)
                ],
            )
            source = candidates[index] if index is not None else None
        if source is None:
            return self._source_result(
                "Decime el número de la fuente o pasame el enlace público específico.",
                "external_source_required",
            )
        cache_scope = key[0] if key is not None else ""
        try:
            opened = self._source_reader.open(cache_scope, source)
            check_laboratory_turn()
        except SourceError as exc:
            return self._source_result(str(exc), "external_source_unavailable")
        if action != "read" and opened.requested_url == last_url and last_digest and opened.digest != last_digest:
            return self._source_result(
                "El archivo cambió desde que lo leíste. Volvé a abrirlo antes de guardar esta versión.",
                "external_source_changed",
            )
        max_chars = min(42_000, self.conversation.max_input_chars // 2) if action == "read" else 12_000
        passage = self._source_passage(opened, message, max_chars)
        clean = self._normalize_search_text(self._normalize_block_number(message))
        with self._document_lock:
            if generation != self._document_generation:
                return self._source_result("El documento cambió durante el turno.", "laboratory_document_changed")
            if research is not None:
                research.opened_url = opened.requested_url
                research.opened_digest = opened.digest
                research.opened_context = f"{opened.title}\n{opened.url}\n{passage[:12_000]}"
                research.opened_link = {
                    **opened.link(),
                    "selected_topic": source.get("topic", ""),
                    "search_query": source.get("query", ""),
                }
            if action != "read":
                return self._save_research_source(action, opened, generation)
            target = re.search(r"\bbloque (\d{1,4})\b", clean)
            uses_reader = mode != "free" or bool(
                target or re.search(r"\b(?:este|el) (?:documento|texto|bloque)\b", clean)
            )
            cursor = self.session.cursor if chunk_index is None else chunk_index
            block = int(target[1]) if target else cursor + 1
            reading = self._research_block_text(block, "")[:5500] if uses_reader else ""
        publication_date = (
            f"Fecha de publicación: {opened.date}." if opened.date else "Fecha de publicación sin confirmar."
        )
        if re.search(r"\b(?:de cuando|de que fecha|cuando se publico)\b", clean) and " y " not in clean:
            return self._source_result(
                f"{publication_date}\n{opened.title}\n{opened.url}", "external_source_opened", ok=True, source=opened
            )
        explanation = self.conversation.explain_opened_source(
            message, opened.title, passage, date=opened.date, pdf=opened.kind == "pdf", reading=reading
        )
        lines = [
            explanation or f"Recuperé la fuente. Este es un fragmento: {passage[:340].strip()}",
            opened.title,
            publication_date,
        ]
        if opened.extraction:
            lines.append(opened.extraction)
        if opened.truncated or len(passage) < len(opened.text):
            lines.append("La respuesta se basa en los fragmentos incluidos de la fuente.")
        lines.append(opened.url)
        return self._source_result("\n".join(lines), "external_source_opened", ok=True, source=opened)

    def _save_research_source(self, action: str, opened: OpenedSource, generation: int) -> ExternalResearchResult:
        if opened.kind != "pdf":
            return self._source_result(
                "La fuente abierta es una página web. Para guardarla como documento de apoyo necesito el PDF de la publicación.",
                "external_source_pdf_required",
            )
        path = None
        try:
            with self._document_lock:
                if generation != self._document_generation:
                    return self._source_result("El documento cambió durante el turno.", "laboratory_document_changed")
                if action in {"save", "save_reference"}:
                    path = self._source_reader.save_pdf(opened, self.audio_export_root)
                if action in {"reference", "save_reference"}:
                    result = self.add_reference_text(
                        f"public-pdf-{opened.digest}",
                        opened.title,
                        opened.text,
                        source_path=str(path) if path else "",
                        source_type="pdf",
                    )
                    if not result.get("ok"):
                        raise SourceError("Panda no pudo agregar el papel como documento de apoyo.")
        except (OSError, RuntimeError, ValueError):
            suffix = f" El PDF quedó guardado en Descargas como «{path.name}»." if path else ""
            return self._source_result(
                "No pude completar el guardado o la incorporación." + suffix, "external_source_save_failed"
            )
        if action == "save_reference":
            answer = f"Guardé «{path.name}» en Descargas y agregué el PDF como documento de apoyo."
        elif action == "save":
            answer = f"Guardé «{path.name}» en Descargas."
        else:
            answer = f"Agregué «{opened.title}» como documento de apoyo."
        return self._source_result(answer, "external_source_saved", ok=True, source=opened)

    def _run_external_research(
        self, message: str, *, dialogue: bool = False, chunk_index: int | None = None, web_intent: WebIntent | None = None
    ) -> ExternalResearchResult:
        key = self._laboratory_scope()
        result = self._execute_external_research(
            message, dialogue=dialogue, chunk_index=chunk_index, web_intent=web_intent
        )
        check_laboratory_turn()
        if result.answer and key is not None:
            with self._document_lock:
                if self._laboratory_scope() == key and not self._laboratory_document_changed():
                    history = self._dialogue_service.laboratory_history(key)[0]
                    question, answer = message, result.answer
                    if key[1] == "openai" and result.sources:
                        question = "Mostrame las fuentes públicas encontradas."
                        answer = self._research_service.public_source_listing(result.sources)
                    elif key[1] == "openai" and result.query and result.detail != "external_research_news_no_relevant_results":
                        question = "Investigación externa solicitada."
                        answer = "La búsqueda terminó sin fuentes verificables."
                    self._dialogue_service.remember_laboratory_turn(
                        history, question, answer, research_failed=not result.ok
                    )
        elif result.ok and result.answer and key is None:
            self._dialogue_service.remember_turn(message, result.answer, dialogue=dialogue)
        return result

    def _execute_external_research(
        self, message: str, *, dialogue: bool = False, chunk_index: int | None = None, web_intent: WebIntent | None = None
    ) -> ExternalResearchResult:
        if action := source_action(message):
            return self._run_source_action(action, message, chunk_index=chunk_index)
        with self._document_lock:
            if self._laboratory_document_changed():
                answer = "El documento cambió durante el turno. Repetí el pedido en el documento actual."
                return ExternalResearchResult(
                    False, answer=answer, spoken_answer=answer, detail="laboratory_document_changed"
                )
            scope = self._laboratory_history()
            key = self._laboratory_scope()
            cursor = self.session.cursor if chunk_index is None else chunk_index
            prior_turns = [item for item in scope[1] if not item.get("research_failed")] if scope is not None else []
            previous_answer = (
                next((item["content"] for item in reversed(prior_turns) if item["role"] == "assistant"), "")
                if scope is not None
                else self._dialogue_service.last_assistant_answer(dialogue=dialogue)
            )
            previous_question = (
                next((item["content"] for item in reversed(prior_turns) if item["role"] == "user"), "")
                if scope is not None
                else ""
            )
            request = LaboratoryResearchRequest(
                message[:4000], cursor, previous_answer[:4000], previous_question[:1500], web_intent
            )
            if key is not None:
                research = self._dialogue_service.laboratory_research(key)
                if (
                    research.sources
                    and self._research_service.wants_source_links(message)
                    and not self._research_service.is_explicit_request(message)
                ):
                    sources = list(research.sources)
                    return ExternalResearchResult(
                        True,
                        answer=self._research_service.public_source_listing(sources),
                        spoken_answer="Te dejo los enlaces de la búsqueda en pantalla.",
                        detail="external_research_links",
                        provider="reader_sources",
                        model="reader_sources",
                        sources=sources,
                    )
                if web_intent and web_intent.operation == "resume":
                    previous = research.pending or research.previous_request
                    if previous is None:
                        return self._source_result("¿Qué tema querés que busque en internet?", "external_research_topic_required")
                    if research.pending is None and research.last_search and research.last_search.ok:
                        sources = list(research.sources)
                        answer = "Ya busqué sobre ese tema. Te dejo las fuentes encontradas."
                        return ExternalResearchResult(
                            True, answer=answer, spoken_answer=answer, detail="external_research_links",
                            provider="reader_sources", model="reader_sources", sources=sources,
                        )
                    request = previous
                elif research.pending is not None and self._research_service.resumes_pending(message):
                    pending = research.pending
                    request = LaboratoryResearchRequest(
                        pending.text,
                        pending.cursor,
                        pending.previous_answer or previous_answer,
                        pending.previous_question or previous_question,
                        pending.web_intent,
                    )
                elif self._research_service.requests_retry(message):
                    previous = research.last_attempt
                    if previous is None and self._research_service.explicitly_repeats_search(message):
                        previous = research.previous_request
                    if previous is not None:
                        request = LaboratoryResearchRequest(
                            previous.text, previous.cursor, previous.previous_answer, previous.previous_question,
                            previous.web_intent,
                        )
                if external_research_permission.get() is False:
                    research.pending = request
                    research.last_attempt = None
                else:
                    research.pending = None
                    research.last_attempt = request
                    research.previous_request = request
            else:
                research = None

        def plan_topics(request: str, passage: str) -> str:
            plan = self.conversation.plan_research_topics(request, passage)
            return plan if key is not None and key[2] == self._document_generation else ""

        search_text, follow_up = split_search_and_read(request.text)
        intent = request.web_intent
        result = (
            public_international_headlines(intent.topic, today=intent.today)
            if intent and intent.operation == "headlines" and external_research_permission.get() is not False
            else None
        )
        if result is None:
            result = self._research_service.research(
                search_text,
                previous_answer=lambda: request.previous_answer,
                previous_question=request.previous_question,
                block_text=self._research_block_text,
                visible_text=(
                    (lambda: self._research_block_text(request.cursor + 1, ""))
                    if key is None or key[3] != "free"
                    else (lambda: "")
                ),
                plan_topics=plan_topics if key is not None else None,
                review_sources=self.conversation.review_research_sources if key is not None else None,
                news_queries=self.conversation.news_queries if key is not None else None,
                review_news_sources=self.conversation.review_news_sources if key is not None else None,
                web_intent=intent,
            )
        check_laboratory_turn()
        if research is not None and (result.ok or (result.provider and result.query)):
            with self._document_lock:
                if research.last_attempt is not request:
                    return result
                research.opened_url = ""
                research.opened_digest = ""
                research.opened_context = ""
                research.opened_link = {}
                research.last_search = ExternalResearchResult(
                    result.ok,
                    detail=result.detail,
                    provider=result.provider,
                    query=result.query,
                    summary=result.summary[:450],
                    sources=self._research_service.web_sources(result.sources),
                )
        if result.ok and result.sources and follow_up:
            opened = self._run_source_action("read", follow_up, chunk_index=request.cursor, shortlist=result.sources)
            return replace(
                result,
                answer=f"{opened.answer}\n\nConsulta ejecutada: {result.query}",
                spoken_answer=opened.spoken_answer,
                detail=opened.detail,
                sources=opened.sources or result.sources,
            )
        return result

    def _research_block_text(self, number: int, selector: str) -> str:
        with self._document_lock:
            document = self.session.document
            if self._laboratory_document_changed() or document is None or not 1 <= number <= len(document.chunks):
                return ""
            normalized = self._normalize_search_text(selector)
            if (
                normalized
                and not _ACTIVE_DOCUMENT_SELECTOR.fullmatch(normalized)
                and normalized
                not in (self._normalize_search_text(document.title), self._normalize_search_text(document.doc_id))
            ):
                return ""
            return document.chunks[number - 1]

    def _external_research_chat_response(
        self, message: str, started: float, chunk_index: int | None, web_intent: WebIntent | None = None
    ) -> dict:
        snapshot = self.session.status()
        result = self._run_external_research(message, chunk_index=chunk_index, web_intent=web_intent)
        self._append_dialogue_trace(
            {
                "ts": time.time(),
                "event": "chat_research",
                "ok": result.ok,
                "external_provider": result.provider,
                "research_detail": result.detail,
                "external_source_count": len(result.sources),
            }
        )
        answer = str(result.answer or "").strip()
        return {
            "ok": result.ok,
            "answer": answer,
            "model": result.model or "openclaw_bridge",
            "detail": result.detail,
            "duration_ms": result.duration_ms or int((time.perf_counter() - started) * 1000),
            "reasoning_mode": self.reasoning_mode,
            "reasoning_passes": 1,
            "provider": result.provider or "openclaw_bridge",
            "external_research": True,
            "external_provider": result.provider,
            "external_query": result.query or str(message or "").strip(),
            "external_summary": result.summary,
            "external_findings": list(result.findings),
            "external_sources": list(result.sources),
            "doc_id": snapshot.get("doc_id") or "",
            "title": snapshot.get("title") or "",
            "current": snapshot.get("current") or 0,
            "total": snapshot.get("total") or 0,
        }

    def _resolve_document_record(self, selector: str = "") -> dict | None:
        clean_selector = self._normalize_search_text(selector)
        records = self._all_document_records()
        if not clean_selector:
            return records[0] if records else None
        for record in records:
            title = self._normalize_search_text(record.get("title") or "")
            doc_id = self._normalize_search_text(record.get("doc_id") or "")
            if clean_selector == title or clean_selector == doc_id:
                return record
        if _ACTIVE_DOCUMENT_SELECTOR.fullmatch(clean_selector):
            return next((record for record in records if record.get("role") == "main"), None)
        for record in records:
            haystack = " ".join(
                [
                    self._normalize_search_text(record.get("title") or ""),
                    self._normalize_search_text(record.get("doc_id") or ""),
                ]
            ).strip()
            if clean_selector and clean_selector in haystack:
                return record
        if re.search(r"\.(?:pdf|docx?|odt|txt|md|rtf|epub)$", clean_selector):
            return None
        selector_terms = self._meaningful_search_terms(clean_selector)
        ranked: list[tuple[int, dict]] = []
        for record in records:
            haystack = " ".join(
                [
                    self._normalize_search_text(record.get("title") or ""),
                    self._normalize_search_text(record.get("doc_id") or ""),
                    self._normalize_search_text(record.get("preview") or ""),
                ]
            ).strip()
            score = sum(1 for term in selector_terms if term in haystack)
            if score > 0:
                ranked.append((score, record))
        if ranked:
            ranked.sort(key=lambda item: item[0], reverse=True)
            return ranked[0][1]
        return None

    def _set_laboratory_focus(self, record: dict, chunk_index: int, query: str = "", reason: str = "") -> dict:
        chunks_value = record.get("chunks")
        chunks = chunks_value if isinstance(chunks_value, list) else []
        if chunk_index < 0 or chunk_index >= len(chunks):
            raise IndexError("chunk_out_of_bounds")
        item = chunks[chunk_index]
        text = str(item.get("text") or "").strip()
        focus = {
            "ok": True,
            "doc_id": str(record.get("doc_id") or ""),
            "title": str(record.get("title") or ""),
            "role": str(record.get("role") or "reference"),
            "source_type": str(record.get("source_type") or "text"),
            "total": int(record.get("total") or len(chunks)),
            "chunk_index": int(chunk_index),
            "chunk_number": int(item.get("chunk_number") or chunk_index + 1),
            "text": text,
            "query": str(query or "").strip(),
            "reason": str(reason or "").strip(),
            "updated_ts": time.time(),
        }
        scope = self._laboratory_scope()
        if scope is None:
            self._laboratory_focus = focus
        else:
            self._dialogue_service.set_laboratory_focus(scope, focus)
        return dict(focus)

    def laboratory_focus_status(self) -> dict:
        scope = self._laboratory_scope()
        if scope is not None:
            return self._dialogue_service.laboratory_focus(scope)
        return dict(self._laboratory_focus)

    def _focus_record(self) -> dict | None:
        focus = self.laboratory_focus_status()
        if not focus:
            return None
        record = self._resolve_document_record(str(focus.get("doc_id") or focus.get("title") or ""))
        if not record:
            return None
        return record

    def _new_prepare_status(self) -> dict:
        return new_prepare_status()

    def _new_audio_export_job(self, snapshot: AudioExportSnapshot) -> AudioExportJob:
        return self._audio_export_service.new_job(snapshot)

    def _resolve_audio_export_snapshot(
        self,
        mode: str,
        block: int | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> AudioExportSnapshot:
        return self._audio_export_service.resolve_snapshot(mode, block, start, end)

    @_document_transition
    def load_text(
        self,
        doc_id: str,
        title: str,
        text: str,
        prefetch: bool = True,
        source_path: str = "",
        source_type: str = "",
    ) -> dict:
        document = Document.from_text(doc_id, title, text)
        references = {
            key: value
            for key, value in self._reference_documents.items()
            if key != document.doc_id
            and not (source_type == "file" and source_path and value.get("source_path") == source_path)
        }
        self._publish_document(
            document, str(text or ""), str(source_path or ""), str(source_type or "text"), references
        )
        if prefetch:
            self.prefetch_current()
        return self.status()

    def _publish_document(
        self, document: Document, text: str, source_path: str, source_type: str, references: dict[str, dict]
    ) -> None:
        candidate = ReaderSession()
        candidate.load(document)
        self._persistence_service.persist(text, source_path, source_type, candidate=candidate, references=references)
        self._begin_document_lifecycle()
        self._laboratory_focus = {}
        self.session.load(document)
        self._main_source_path = source_path
        self._main_source_type = source_type
        self._reference_documents.clear()
        self._reference_documents.update(references)

    @_document_transition
    def load_quick_text(
        self,
        text: str,
        title: str = "Texto pegado",
        start_offset: int = 0,
        prefetch: bool = False,
    ) -> dict:
        original = str(text or "")
        if not original.strip():
            return {"ok": False, "error": "empty_quick_text"}
        self._begin_document_lifecycle()
        self._laboratory_focus = {}
        digest = hashlib.sha256(f"{time.time_ns()}:{original}".encode("utf-8")).hexdigest()[:16]
        document = Document.from_text(
            f"quick-{digest}", str(title or "Texto pegado").strip() or "Texto pegado", original
        )
        status = self.session.load(document)
        source_offset = utf16_offset_to_index(original, start_offset)
        selected_chunk = chunk_index_for_offset(original, document.chunks, source_offset)
        if document.chunks:
            self.session.cursor = selected_chunk
            self.session.updated_ts = time.time()
        self._main_source_path = ""
        self._main_source_type = "quick_text"
        self._reference_documents.pop(str(status.get("doc_id") or ""), None)
        # Persist preferences and references while deliberately writing no
        # recoverable copy of this transient document.
        self._persist_session_state(source_type="quick_text")
        if prefetch:
            self.prefetch_current()
        out = self.status()
        out["quick_text"] = {
            "transient": True,
            "characters": len(original),
            "start_offset": len(original[:source_offset].encode("utf-16-le", errors="surrogatepass")) // 2,
            "start_chunk": selected_chunk + 1 if document.chunks else 0,
        }
        return out

    @_document_transition
    def load_file(self, path: str | Path, prefetch: bool = True) -> dict:
        p = Path(path).resolve()
        text = p.read_text(encoding="utf-8")
        return self.load_text(
            self._library_file_id(p), p.name, text, prefetch=prefetch, source_path=str(p), source_type="file"
        )

    @staticmethod
    def _library_file_id(path: Path) -> str:
        return "file-" + hashlib.sha256(os.fsencode(path)).hexdigest()[:24]

    @_document_transition
    def add_reference_text(
        self,
        doc_id: str,
        title: str,
        text: str,
        source_path: str = "",
        source_type: str = "",
    ) -> dict:
        main_doc = self.session.document
        clean_doc_id = str(doc_id or "").strip()
        if main_doc and clean_doc_id and clean_doc_id == main_doc.doc_id:
            return {"ok": False, "error": "reference_matches_main_document"}
        record = self._document_record(
            clean_doc_id or title, title, text, source_path=source_path, source_type=source_type
        )
        references = {**self._reference_documents, record["doc_id"]: record}
        self._persistence_service.persist(references=references)
        self._reference_documents[record["doc_id"]] = record
        return {
            **self.status(),
            "reference_added": self._public_document_record(record),
            "message": f"{record['title']} agregado como documento de consulta.",
        }

    @_document_transition
    def add_reference_file(self, path: str | Path) -> dict:
        p = Path(path).resolve()
        if self._main_source_path == str(p):
            return {"ok": False, "error": "reference_matches_main_document"}
        text = p.read_text(encoding="utf-8")
        return self.add_reference_text(self._library_file_id(p), p.name, text, source_path=str(p), source_type="file")

    def list_reference_documents(self) -> dict:
        return {"ok": True, "items": self._reference_document_items()}

    @_document_transition
    def remove_reference_document(self, doc_id: str) -> dict:
        key = str(doc_id or "")
        removed = self._reference_documents.get(key)
        if not removed:
            return {"ok": False, "error": "reference_not_found"}
        references = {item: value for item, value in self._reference_documents.items() if item != key}
        self._persistence_service.persist(references=references)
        del self._reference_documents[key]
        self._dialogue_service.drop_laboratory_focus(key)
        if str(self._laboratory_focus.get("doc_id") or "") == str(removed.get("doc_id") or ""):
            self._laboratory_focus = {}
        return {
            "ok": True,
            "removed": True,
            "reference": self._public_document_record(removed),
            "items": self._reference_document_items(),
        }

    @_document_transition
    def promote_reference_document(self, doc_id: str, prefetch: bool = True) -> dict:
        selected_id = str(doc_id or "")
        record = self._reference_documents.get(selected_id)
        if not record:
            return {"ok": False, "error": "reference_not_found"}
        previous_main = self._main_document_record()
        text = str(record.get("text") or "")
        document = Document.from_text(selected_id, str(record.get("title") or ""), text)
        references = {key: value for key, value in self._reference_documents.items() if key != selected_id}
        if (
            previous_main
            and previous_main.get("source_type") != "quick_text"
            and previous_main["doc_id"] != selected_id
        ):
            references[previous_main["doc_id"]] = previous_main
        self._publish_document(
            document, text, str(record.get("source_path") or ""), str(record.get("source_type") or "text"), references
        )
        if prefetch:
            self.prefetch_current()
        return {
            **self.status(),
            "promoted_reference": self._public_document_record(record),
            "message": f"{record['title']} ahora es el documento principal.",
        }

    def _chat_health(self) -> dict:
        provider = getattr(self.conversation, "provider", None)
        if provider is None:
            return {"ok": False, "provider": "unknown", "detail": "chat_provider_missing"}
        health = (
            observe_health(provider)
            if hasattr(provider, "health")
            else {"ok": False, "provider": getattr(provider, "name", "unknown"), "detail": "chat_health_missing"}
        )
        out = dict(health or {})
        out.setdefault("provider", getattr(provider, "name", "unknown"))
        out.setdefault("model", getattr(provider, "default_model", "") or "")
        return out

    def _active_chat_provider_name(self) -> str:
        provider = getattr(self.conversation, "provider", None)
        active = getattr(provider, "active", None)
        if active is not None:
            return str(getattr(active, "name", "") or getattr(provider, "selected", "") or "chat")
        # Preserve the historical trace contract for directly injected test and legacy providers.
        return "ollama"

    def _external_research_health(self) -> dict:
        return self._research_service.health()

    def _dialogue_services_status(self) -> dict:
        tts = dict(observe_health(self.tts) or {})
        stt = dict(observe_health(self.stt) or {})
        stt.setdefault("requested_provider", getattr(self.stt, "requested_provider", self.stt.name))
        chat = self._chat_health()
        external = self._external_research_health()
        reasoning = self._effective_reasoning_mode(dialogue=True)
        return {
            "tts": {
                **tts,
                "ready": bool(tts.get("ok")),
                "owner_valid": bool(tts.get("ok")) or "tts_owner" not in str(tts.get("detail") or ""),
            },
            "stt": {
                **stt,
                "ready": bool(stt.get("ok")),
                "fallback_ready": bool(((stt.get("fallback") or {}).get("ok"))),
            },
            "chat": {
                **chat,
                "ready": bool(chat.get("ok")) and chat.get("model_present") is not False,
            },
            "external_research": {
                **external,
                "ready": bool(external.get("ok")),
            },
            "dialogue_reasoning": {
                "requested_mode": reasoning["requested"],
                "applied_mode": reasoning["applied"],
                "degraded": reasoning["degraded"],
                "degraded_reason": reasoning["reason"],
            },
        }

    def _human_dialogue_error(self, detail: str, *, stage: str, provider: str = "") -> str:
        clean_detail = str(detail or "").strip()
        if stage == "stt":
            if clean_detail in {"empty_transcript", "empty_audio"}:
                return "No alcancé a escuchar una frase completa. Repetímela un poco más cerca o un poco más lento."
            if clean_detail == "hallucinated_transcript":
                return ""
            return "No pude entender bien el audio que llegó a Dialogar. Probemos otra vez con una frase más clara."
        if stage == "chat":
            if clean_detail == "generation_limit":
                return "El modelo agotó su límite de generación. Probá con un pedido más acotado."
            chat_provider = getattr(self.conversation, "provider", None)
            selected_id = str(
                getattr(chat_provider, "effective_provider", getattr(chat_provider, "selected", "")) or ""
            ).strip().lower()
            active_obj = getattr(chat_provider, "active", None)
            active_is_cloud = getattr(active_obj, "cloud", None)
            norm_provider = str(provider or "").strip().lower()
            if norm_provider == "openai":
                cloud = True
            elif norm_provider == "openclaw":
                cloud = bool(active_is_cloud) if active_is_cloud is not None else (selected_id == "openai")
            else:
                cloud = False
            if cloud:
                if clean_detail == "openclaw_auth_required":
                    return (
                        "La autorización de ChatGPT para Panda venció o fue invalidada. "
                        "Hace falta volver a iniciar sesión en OpenAI para el agente fusion-dialogue; "
                        "repetir la consulta no puede renovar una autorización revocada."
                    )
                if clean_detail in {
                    "openclaw_config_invalid",
                    "openclaw_version_mismatch",
                    "openclaw_runtime_conflict",
                }:
                    return "La instalación o configuración de OpenClaw no es compatible con la conexión de Panda. Revisá el diagnóstico de OpenAI."
                if clean_detail == "openclaw_rate_limit":
                    return "OpenAI alcanzó un límite de uso. Esperá antes de volver a consultar o elegí Local 14B."
                if clean_detail == "empty_answer":
                    return (
                        "Me quedé sin respuesta útil de OpenAI mediante OpenClaw. "
                        "Repetímelo en una frase corta y vuelvo a intentarlo."
                    )
                if (
                    "http_" in clean_detail
                    or "Connection refused" in clean_detail
                    or "timed out" in clean_detail
                    or clean_detail == "openclaw_timeout"
                ):
                    return (
                        "OpenAI mediante OpenClaw no respondió a tiempo desde Fusion. "
                        "La lectura sigue sana; probemos otra vez en unos segundos."
                    )
                return (
                    "Se cayó el diálogo con OpenAI mediante OpenClaw justo cuando estaba respondiendo. "
                    "La lectura sigue sana; si querés, repetímelo y lo intento de nuevo."
                )
            if clean_detail == "empty_answer":
                return (
                    "Me quedé sin respuesta útil del modelo local. Repetímelo en una frase corta y vuelvo a intentarlo."
                )
            if clean_detail == "openclaw_timeout":
                return "El modelo local mediante OpenClaw no respondió a tiempo desde Fusion. La lectura sigue sana; probemos otra vez en unos segundos."
            if clean_detail in {
                "openclaw_unavailable",
                "openclaw_config_invalid",
                "openclaw_version_mismatch",
                "openclaw_runtime_conflict",
                "dedicated_ollama_unavailable",
            }:
                return "El modelo local mediante OpenClaw no está disponible en este momento desde Fusion. La lectura sigue sana."
            if "http_" in clean_detail or "Connection refused" in clean_detail or "timed out" in clean_detail:
                return "El modelo local de diálogo no respondió a tiempo desde Fusion. La lectura sigue sana; probemos otra vez en unos segundos."
            return "Se cayó el diálogo local justo cuando estaba respondiendo. La lectura sigue sana; si querés, repetímelo y lo intento de nuevo."
        if stage == "tts":
            return "Pude preparar la respuesta, pero la voz neural no salió esta vez. Te dejo el texto y la lectura sigue disponible."
        if stage == "external":
            return "Salí a buscar afuera, pero esta vez no pude cerrar bien la consulta externa. Te dejo lo que alcancé a recuperar sin romper Dialogar."
        return "Hubo un problema puntual en Dialogar, pero la lectura sigue sana."

    def _finalize_dialogue_failure(
        self,
        *,
        started: float,
        transcript: str,
        answer: str,
        detail: str,
        model: str,
        provider: str,
        stage: str,
        artifact: AudioArtifact | None = None,
        stt_provider: str = "",
        stt_ms: int = 0,
        chat_ms: int = 0,
        tts_ms: int = 0,
        reasoning: dict | None = None,
        trace_extra: dict | None = None,
    ) -> dict:
        reasoning = reasoning or self._effective_reasoning_mode(dialogue=True)
        chosen_answer = str(answer or self._human_dialogue_error(detail, stage=stage, provider=provider)).strip()
        chosen_artifact = artifact
        measured_tts_ms = int(tts_ms or 0)
        if chosen_answer and chosen_artifact is None:
            tts_started = time.perf_counter()
            chosen_artifact = self._synthesize_cached(chosen_answer)
            measured_tts_ms = chosen_artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
        if chosen_artifact is None:
            chosen_artifact = AudioArtifact(False, provider=provider or "null", detail="no_audio_attempt")
        return {
            "ok": True,
            "transcript": transcript,
            "answer": chosen_answer,
            "audio": str(chosen_artifact.path or ""),
            "cached": chosen_artifact.cached,
            "provider": chosen_artifact.provider or provider,
            "detail": detail,
            "model": model,
            "stt_provider": stt_provider,
            "stt_ms": int(stt_ms or 0),
            "chat_ms": int(chat_ms or 0),
            "tts_ms": measured_tts_ms,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "voice_ok": bool(chosen_artifact.ok),
            "audio_available": bool(chosen_artifact.ok and chosen_artifact.path),
            "human_error": chosen_answer,
            "failed_stage": stage,
            "reasoning_mode_requested": reasoning["requested"],
            "reasoning_mode_applied": reasoning["applied"],
            "reasoning_degraded": reasoning["degraded"],
            "trace": {
                "chat_ms": int(chat_ms or 0),
                "tts_ms": measured_tts_ms,
                "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                **(trace_extra or {}),
            },
        }

    @health_scope
    def status(self) -> dict:
        out = self.session.status()
        out["voice"] = self.voice.voice
        out["language"] = self.voice.language
        out["tts"] = observe_health(self.tts)
        out["services"] = self._dialogue_services_status()
        out["reasoning"] = self.reasoning_status()
        out["laboratory_mode"] = self.laboratory_mode_status()
        out["profile"] = self.profile_status()
        out["veil"] = self.veil_status()
        out["chat_provider"] = self.chat_provider_status()
        out["dictation_assistant"] = self.dictation_assistant_status()
        main_record = self._main_document_record()
        total = int(out.get("total") or 0)
        current = int(out.get("current") or 0)
        document_loaded = bool(main_record and total > 0)
        anchor_mode = str(self.laboratory_mode or "document").strip().lower() or "document"
        document_doc_id = str(out.get("doc_id") or "") if document_loaded else ""
        document_title = str(out.get("title") or "") if document_loaded else ""
        document_current = current if document_loaded else 0
        document_total = total if document_loaded else 0
        out["document"] = {
            "loaded": document_loaded,
            "doc_id": document_doc_id,
            "title": document_title,
            "current": document_current,
            "total": document_total,
            "source_type": self._main_source_type if document_loaded else "",
            "transient": bool(document_loaded and self._main_source_type == "quick_text"),
        }
        out["anchor"] = {
            "mode": "free" if anchor_mode == "free" else "document",
            "uses_document": bool(document_loaded and anchor_mode != "free"),
            "document_available": document_loaded,
        }
        out["main_document"] = self._public_document_record(main_record) if main_record else {}
        out["reference_documents"] = self._reference_document_items()
        out["laboratory_focus"] = self.laboratory_focus_status()
        with self._prefetch_lock:
            out["prefetch_index"] = self._prefetch_index
            out["prefetch_done"] = bool(self._prefetch_future and self._prefetch_future.done())
            out["prefetch_age_ms"] = (
                int((time.time() - self._prefetch_started_ts) * 1000) if self._prefetch_started_ts else 0
            )
            out["prefetch_indexes"] = sorted({self._prefetch_index_from_key(key) for key in self._prefetch_futures})
            out["prefetch_done_indexes"] = sorted(
                {self._prefetch_index_from_key(key) for key, future in self._prefetch_futures.items() if future.done()}
            )
            out["prefetch_ahead"] = self.prefetch_ahead
        out["document_generation"] = self._document_generation
        current_text = self.session.current_chunk()
        cached_audio = bool(current_text and self.cache.get(current_text, self.voice.voice, self.voice.language))
        out["audio_state"] = "cached" if cached_audio else ("needs_generation" if current_text else "empty")
        out["audio_ready"] = cached_audio
        out["audio_cached"] = cached_audio
        tts_health = dict(out.get("tts") or {})
        detail = str(tts_health.get("detail") or "").lower()
        out["tts_state"] = (
            "ready"
            if tts_health.get("ok")
            else ("starting" if "start" in detail or "loading" in detail else "temporarily_unavailable")
        )
        out["prepare"] = self.prepare_status()
        out["audio_export"] = self.audio_export_overview()
        out["notes"] = self.notes_summary()
        return out

    def _synthesize_cached(self, text: str) -> AudioArtifact:
        check_laboratory_turn()
        return self._synthesize_cached_with_settings(text, self.voice.voice, self.voice.language, dialogue=True)

    def synthesize_for_export(self, text: str, voice: str = "", language: str = "es") -> AudioArtifact:
        """Generate cache-aware audio for an explicit, non-interactive export workflow."""
        return self._synthesize_cached_with_settings(
            text,
            str(voice or self.voice.voice),
            str(language or self.voice.language),
        )

    def _synthesize_cached_with_settings(
        self, text: str, voice: str, language: str, *, interactive: bool = False,
        prefetch_key: tuple | None = None, dialogue: bool = False,
    ) -> AudioArtifact:
        if not self._begin_tts_operation():
            return AudioArtifact(False, provider=self.tts.name, detail="shutdown_in_progress")
        tts_locked = False
        cache_text = f"dialogue-full-v1\0{text}" if dialogue else text
        try:
            cached = self.cache.get(cache_text, voice, language)
            if cached:
                return cached
            if not interactive:
                while True:
                    check_laboratory_turn()
                    if not self._background_work_is_open():
                        return AudioArtifact(False, provider=self.tts.name, detail="shutdown_in_progress")
                    with self._tts_gate:
                        should_wait = self._interactive_tts_pending and not self._prefetch_key_is_promoted_locked(
                            prefetch_key
                        )
                        if should_wait:
                            self._tts_gate.wait(timeout=0.1)
                    if should_wait:
                        continue
                    if not self._background_work_is_open():
                        return AudioArtifact(False, provider=self.tts.name, detail="shutdown_in_progress")
                    if not self._tts_lock.acquire(timeout=0.1):
                        continue
                    tts_locked = True
                    with self._tts_gate:
                        should_retry = self._interactive_tts_pending and not self._prefetch_key_is_promoted_locked(
                            prefetch_key
                        )
                    if not should_retry:
                        break
                    self._tts_lock.release()
                    tts_locked = False
            else:
                self._tts_lock.acquire()
                tts_locked = True
            try:
                check_laboratory_turn()
                if not self._background_work_is_open():
                    return AudioArtifact(False, provider=self.tts.name, detail="shutdown_in_progress")
                cached = self.cache.get(cache_text, voice, language)
                if cached:
                    return cached
                if dialogue:
                    limit = self.dialogue_tts_segment_chars
                    provider_limit = getattr(self.tts, "max_input_chars", 0)
                    if provider_limit > 0:
                        limit = min(limit, provider_limit)
                    pieces = [
                        piece
                        for paragraph in re.split(r"\n\s*\n+", text.strip())
                        for piece in self._split_text_for_tts(paragraph, limit)
                    ]
                else:
                    pieces = [text]
                if len(pieces) > 1:
                    artifact = self._synthesize_segmented_with_settings(pieces, voice, language)
                else:
                    artifact = self.tts.synthesize(text, voice=voice, language=language)
                    if not artifact.ok and artifact.detail == "http_400":
                        segment_limit = getattr(self.tts, "max_input_chars", 0) or self.tts_segment_chars
                        pieces = self._split_text_for_tts(text, max(80, int(segment_limit)))
                        if len(pieces) > 1:
                            artifact = self._synthesize_segmented_with_settings(pieces, voice, language)
                try:
                    return self.cache.put(cache_text, voice, language, artifact)
                except BaseException:
                    if artifact.owned_temporary and artifact.path:
                        artifact.path.unlink(missing_ok=True)
                    raise
            finally:
                if tts_locked:
                    self._tts_lock.release()
        finally:
            self._end_tts_operation()

    def _synthesize_segmented_with_settings(self, pieces: list[str], voice: str, language: str) -> AudioArtifact:
        artifacts: list[AudioArtifact] = []
        paths: list[Path] = []
        output_path: Path | None = None
        completed = False
        started = time.perf_counter()
        try:
            for piece in pieces:
                check_laboratory_turn()
                artifact = self.tts.synthesize(piece, voice=voice, language=language)
                artifacts.append(artifact)
                if not artifact.ok:
                    return artifact
                if not artifact.path:
                    return AudioArtifact(False, provider=self.tts.name, detail="missing_audio_segment")
                paths.append(Path(artifact.path))
            check_laboratory_turn()
            fd, name = tempfile.mkstemp(prefix="fusion_reader_v2_segmented_", suffix=".wav")
            os.close(fd)
            output_path = Path(name)
            method = concat_wav_files(paths, output_path)
            completed = True
            return AudioArtifact(
                True,
                path=output_path,
                provider=self.tts.name,
                owned_temporary=True,
                detail=f"segmented:{method}",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
        finally:
            for artifact in artifacts:
                if artifact.owned_temporary and artifact.path:
                    artifact.path.unlink(missing_ok=True)
            if output_path is not None and not completed:
                output_path.unlink(missing_ok=True)

    def _split_text_for_tts(self, text: str, max_chars: int) -> list[str]:
        cleaned = str(text or "").strip()
        if not cleaned:
            return []
        if len(cleaned) <= max_chars:
            return [cleaned]
        parts: list[str] = []
        paragraphs = [piece.strip() for piece in re.split(r"\n\s*\n+", cleaned) if piece.strip()]
        for paragraph in paragraphs or [cleaned]:
            if len(paragraph) <= max_chars:
                parts.append(paragraph)
                continue
            sentences = [piece.strip() for piece in re.split(r"(?<=[.!?])\s+", paragraph) if piece.strip()]
            if not sentences:
                sentences = [paragraph]
            current = ""
            for sentence in sentences:
                if len(sentence) > max_chars:
                    if current:
                        parts.append(current)
                        current = ""
                    parts.extend(self._split_long_tts_unit(sentence, max_chars))
                    continue
                candidate = sentence if not current else f"{current} {sentence}"
                if current and len(candidate) > max_chars:
                    parts.append(current)
                    current = sentence
                else:
                    current = candidate
            if current:
                parts.append(current)
        return parts or [cleaned]

    def _split_long_tts_unit(self, text: str, max_chars: int) -> list[str]:
        words = text.split()
        if not words:
            return []
        parts: list[str] = []
        current = ""
        for word in words:
            if len(word) > max_chars:
                if current:
                    parts.append(current)
                    current = ""
                for offset in range(0, len(word), max_chars):
                    parts.append(word[offset : offset + max_chars])
                continue
            candidate = word if not current else f"{current} {word}"
            if current and len(candidate) > max_chars:
                parts.append(current)
                current = word
            else:
                current = candidate
        if current:
            parts.append(current)
        return parts

    def _prefetch_key(self, generation: int, index: int, text: str, voice: str, language: str) -> tuple:
        return (generation, index, voice, language, hashlib.sha256(text.encode("utf-8")).hexdigest())

    def _prefetch_index_from_key(self, key) -> int:
        return int(key[1]) if isinstance(key, tuple) else int(key)

    def _prefetch_key_is_promoted_locked(self, key: tuple | None) -> bool:
        return bool(key is not None and key in self._prefetch_promoted_keys)

    def _promote_prefetch_key(self, key: tuple) -> None:
        with self._tts_gate:
            self._prefetch_promoted_keys.add(key)
            self._tts_gate.notify_all()

    def _forget_prefetch_promotion(self, key: tuple) -> None:
        with self._tts_gate:
            if key in self._prefetch_promoted_keys:
                self._prefetch_promoted_keys.discard(key)
                self._tts_gate.notify_all()

    def _artifact_for_index(self, generation: int, index: int, text: str, voice: str, language: str) -> AudioArtifact:
        key = self._prefetch_key(generation, index, text, voice, language)
        with self._prefetch_lock:
            future = self._prefetch_futures.get(key)
        if future:
            self._promote_prefetch_key(key)
            try:
                artifact = future.result(timeout=self.prefetch_wait_seconds)
                self._forget_prefetch(key, future)
                return artifact
            except TimeoutError:
                self._forget_prefetch(key, future)
                self._reset_prefetch_queue(future)
                return AudioArtifact(False, provider=self.tts.name, detail="prefetch_timeout")
            finally:
                self._forget_prefetch_promotion(key)
        cached = self.cache.get(text, voice, language)
        if cached:
            return cached
        return self._synthesize_cached_with_settings(text, voice, language, interactive=True)

    def prefetch_current(self) -> None:
        self.prefetch_window(self.session.cursor)

    def prefetch_next(self) -> None:
        self.prefetch_window(self.session.cursor + 1)

    def prefetch_window(self, start_index: int) -> None:
        for offset in range(self.prefetch_ahead + 1):
            self._prefetch(start_index + offset)

    def _prefetch(self, index: int) -> None:
        document = self.session.document
        if not document or index < 0 or index >= len(document.chunks):
            return
        text = document.chunks[index]
        generation = self._document_generation
        voice = self.voice.voice
        language = self.voice.language
        key = self._prefetch_key(generation, index, text, voice, language)
        with self._background_work_condition:
            if not self._background_work_is_open_locked():
                return
            with self._prefetch_lock:
                if not self._background_work_is_open_locked():
                    return
                existing = self._prefetch_futures.get(key)
                if existing and not existing.done():
                    return
                future = self._executor.submit(
                    self._synthesize_cached_with_settings, text, voice, language, prefetch_key=key
                )
                owned = self._prefetch_executor_futures.setdefault(self._executor, set())
                owned.difference_update(item for item in tuple(owned) if item.done())
                owned.add(future)
                self._prefetch_futures[key] = future
                self._prefetch_started[key] = time.time()
                self._set_primary_prefetch_locked()

    def _forget_prefetch(self, key, future: Future[AudioArtifact]) -> None:
        with self._prefetch_lock:
            if self._prefetch_futures.get(key) is future:
                self._prefetch_futures.pop(key, None)
                self._prefetch_started.pop(key, None)
            if self._prefetch_future is future:
                self._set_primary_prefetch_locked()

    def _set_primary_prefetch_locked(self) -> None:
        if not self._prefetch_futures:
            self._prefetch_future = None
            self._prefetch_index = None
            self._prefetch_started_ts = None
            return
        current = self.session.cursor
        key = min(
            self._prefetch_futures,
            key=lambda item: (abs(self._prefetch_index_from_key(item) - current), self._prefetch_index_from_key(item)),
        )
        self._prefetch_index = self._prefetch_index_from_key(key)
        self._prefetch_future = self._prefetch_futures[key]
        self._prefetch_started_ts = self._prefetch_started.get(key)

    def _reset_prefetch_queue(self, stale_future: Future[AudioArtifact]) -> None:
        self._lifecycle_service.reset_prefetch_queue(stale_future)

    def read_current(self, play: bool = True) -> dict:
        return self._reader_service.read_current(play)

    def next(self) -> dict:
        return self._reader_service.next()

    def previous(self) -> dict:
        return self._reader_service.previous()

    def jump(self, one_based_index: int) -> dict:
        return self._reader_service.jump(one_based_index)

    def prepare_document(self, start: str = "cursor") -> dict:
        return self._preparation_service.start(start)

    def cancel_prepare(self) -> dict:
        return self._preparation_service.cancel()

    def prepare_status(self) -> dict:
        return self._preparation_service.status()

    def _reset_prepare_for_new_document(self) -> None:
        self._preparation_service.reset()

    def _wait_for_interactive_tts(self, cancel_event: threading.Event | None = None) -> None:
        event = cancel_event or self._prepare_cancel
        while True:
            if event.is_set() or not self._background_work_is_open():
                return
            with self._tts_gate:
                if not self._interactive_tts_pending or event.is_set():
                    return
                self._tts_gate.wait(timeout=0.1)

    def _begin_document_lifecycle(self) -> None:
        self._document_generation += 1
        self._reset_prepare_for_new_document()
        self._clear_prefetch_queue()

    def _human_tts_error(self, detail: str, *, action: str = "read") -> str:
        clean = str(detail or "").strip()
        if clean.startswith("tts_owner_"):
            return "El servicio de voz no está disponible para Fusion. Iniciá el TTS de Fusion o seleccioná un motor válido."
        if clean.startswith("tts_foreign_doctora_lucy_port"):
            return "La voz disponible pertenece a otro proyecto. Fusion no va a usar ese puerto."
        if clean.startswith("tts_historic_unassigned_port"):
            return "El puerto histórico 7852 no es válido para la voz de Fusion."
        if clean in {"empty_tts_text", "no_current_chunk"}:
            return "No encontré texto legible para leer en este bloque."
        if "timed out" in clean or "timeout" in clean:
            return "La voz tardó demasiado en responder. Probemos otra vez en unos segundos."
        if clean.startswith("http_400"):
            return "La voz rechazó este bloque tal como llegó. Probá con otro bloque o con una voz distinta."
        if clean.startswith("http_") or "Connection refused" in clean or "refused" in clean:
            return "El servicio de voz no respondió desde Fusion. Iniciá TTS o seleccioná otro motor."
        if clean == "shutdown_in_progress":
            return "La lectura se detuvo porque el servicio se está cerrando."
        if action == "prepare":
            return "No pude preparar el audio porque la voz no está disponible en este momento."
        return "No pude leer este bloque porque la voz no está disponible en este momento."

    def audio_export_overview(self) -> dict:
        return self._audio_export_service.overview()

    def audio_export_status(self, job_id: str) -> dict:
        return self._audio_export_service.status(job_id)

    def start_audio_export(
        self, mode: str, block: int | None = None, start: int | None = None, end: int | None = None
    ) -> dict:
        return self._audio_export_service.start(mode, block, start, end)

    def cancel_audio_export(self, job_id: str) -> dict:
        return self._audio_export_service.cancel(job_id)

    def get_audio_export_download(self, job_id: str) -> dict:
        return self._audio_export_service.download(job_id)

    def _finish_audio_export_job(
        self,
        job_id: str,
        state: str,
        detail: str,
        *,
        output_path: Path | None = None,
        concat_method: str = "",
        error: str = "",
    ) -> None:
        self._audio_export_service.finish(
            job_id,
            state,
            detail,
            output_path=output_path,
            concat_method=concat_method,
            error=error,
        )

    def _audio_export_worker(self, job_id: str) -> None:
        self._audio_export_service.worker(job_id)

    def test_voice(self, text: str = "Prueba de voz neural del lector conversacional.", play: bool = True) -> dict:
        return self._audio_service.test(text, play=play)

    def voices(self) -> dict:
        return self._audio_service.catalog()

    def recent_voice_metrics(self, limit: int = 20) -> dict:
        return self._audio_service.recent(limit)

    def voice_metrics_summary(self, limit: int = 500) -> dict:
        return self._audio_service.summary(limit)

    def voice_metrics_by_document(self, limit: int = 1000) -> dict:
        return self._audio_service.by_document(limit)

    def voice_metrics_by_chunk(self, doc_id: str = "", limit: int = 1000) -> dict:
        return self._audio_service.by_chunk(doc_id, limit)

    def reader_snapshot(self, chunk_index: int | None = None) -> dict:
        document = self.session.document
        status = self.session.status()
        if not document:
            return {
                **status,
                "current_chunk": "",
                "previous_chunk": "",
                "next_chunk": "",
                "document_text": "",
                "notes": [],
                "main_document": {},
                "document_chunks": [],
                "reference_documents": [
                    self._snapshot_document_record(item) for item in self._reference_documents.values()
                ],
                "laboratory_focus": self.laboratory_focus_status(),
                "laboratory_mode": self.laboratory_mode_status(),
            }
        chunks = document.chunks
        cursor = chunk_index if chunk_index is not None and 0 <= chunk_index < len(chunks) else self.session.cursor
        main_record = self._main_document_record()
        return {
            **status,
            "current": cursor + 1 if chunks else 0,
            "current_chunk": chunks[cursor] if chunks else "",
            "previous_chunk": chunks[cursor - 1] if cursor > 0 else "",
            "next_chunk": chunks[cursor + 1] if cursor + 1 < len(chunks) else "",
            "document_text": document.text,
            "notes": self.list_notes(doc_id=document.doc_id, chunk_index=None).get("items", []),
            "main_document": self._snapshot_document_record(main_record) if main_record else {},
            "document_chunks": [
                {
                    "chunk_number": index + 1,
                    "text": chunk,
                }
                for index, chunk in enumerate(chunks)
            ],
            "reference_documents": [
                self._snapshot_document_record(item) for item in self._reference_documents.values()
            ],
            "laboratory_focus": self.laboratory_focus_status(),
            "laboratory_mode": self.laboratory_mode_status(),
        }

    @staticmethod
    def _normalize_block_number(text: str) -> str:
        ordinals = (
            "primer(?:o)?",
            "segundo",
            "tercer(?:o)?",
            "cuarto",
            "quinto",
            "sexto",
            "s[eé]ptimo",
            "octavo",
            "noveno",
            "d[eé]cimo",
        )
        cardinals = ("uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve", "diez")
        for number, (ordinal, cardinal) in enumerate(zip(ordinals, cardinals, strict=True), 1):
            text = re.sub(
                rf"\b(?:{ordinal}\s+bloque|bloque\s+(?:n[uú]mero\s+)?{cardinal})\b",
                f"bloque {number}",
                text,
                flags=re.IGNORECASE,
            )
        return text

    def _extract_navigation_plan(self, text: str) -> dict | None:
        clean = " ".join(str(text or "").strip().replace("¿", "").replace("¡", "").split()).rstrip(" .,:;!?")
        clean = re.sub(r"[,;]\s*por favor$", "", clean, flags=re.IGNORECASE)
        if not clean:
            return None
        normalized = self._normalize_search_text(clean)
        if re.match(
            r"^(?:por favor[, ]+)?(?:no|sin)\s+(?:\w+\s+){0,3}(?:busc\w*|investig\w*|ir|vayas|andes|salt\w*|mostr\w*|abr\w*)\b",
            normalized,
        ):
            return None
        plan: dict[str, object] = {}
        block_match = re.search(
            r"\b(?:bloque|chunk|parte|secci[oó]n)\s+(\d{1,4})\b(?:\s+(?:de|del|en)\s+(.+?))??"
            r"(?=\s+y\s+(?:busca|busc[aá]|buscar|encuentra|encontr[aá]|encontrar|ubica|ubic[aá]|d[oó]nde|donde)\b"
            r"|[, ]+a ver qu[eé] te parece$"
            r"|\s+en\s+(?:(?:un|una|dos|tres|pocas?)\s+)?(?:lista|tabla|viñetas|p[aá]rrafos?|frases?)\b"
            r"[^.!?]*$|$)",
            self._normalize_block_number(clean),
            flags=re.IGNORECASE,
        )
        if block_match:
            plan["focus_chunk_number"] = int(block_match.group(1))
            plan["focus_selector"] = str(block_match.group(2) or "").strip(" .,:;!?")
        search_match = re.search(
            r"\b(?:busca|busc[aá]|buscar|encuentra|encontr[aá]|encontrar|ubica|ubic[aá])\b\s*(?:d[oó]nde\s+(?:habla|dice)\s+de\s+)?(.+)$",
            clean,
            flags=re.IGNORECASE,
        )
        if search_match and not (
            self._explicit_navigation_action(clean, search=True)
            or (plan.get("focus_chunk_number") and self._explicit_navigation_action(clean))
        ):
            search_match = None
        if search_match:
            tail = str(search_match.group(1) or "").strip(" .,:;!?")
            query, selector = self._split_search_tail(tail)
            if query:
                plan["search_query"] = query
                plan["search_selector"] = selector
        where_match = re.search(
            r"\b(?:d[oó]nde\s+habla\s+de|d[oó]nde\s+dice|donde\s+habla\s+de|donde\s+dice)\s+(.+)$",
            clean,
            flags=re.IGNORECASE,
        )
        if where_match:
            tail = str(where_match.group(1) or "").strip(" .,:;!?")
            query, selector = self._split_search_tail(tail)
            if query:
                plan["search_query"] = query
                plan["search_selector"] = selector
        return plan or None

    def _split_search_tail(self, tail: str) -> tuple[str, str]:
        clean_tail = str(tail or "").strip(" .,:;!?")
        if not clean_tail:
            return "", ""
        quote_match = re.search(r"[\"“”']([^\"“”']{2,})[\"“”']", clean_tail)
        quoted = str(quote_match.group(1) or "").strip() if quote_match else ""
        selector = ""
        split_match = re.match(r"(.+?)\s+\ben\b\s+(.+)$", clean_tail, flags=re.IGNORECASE)
        if split_match:
            query = quoted or str(split_match.group(1) or "").strip(" .,:;!?")
            selector = str(split_match.group(2) or "").strip(" .,:;!?")
            return query, selector
        return quoted or clean_tail, selector

    def _extract_compare_plan(self, text: str, *, chunk_index: int | None = None) -> dict | None:
        clean = " ".join(str(text or "").strip().replace("¿", "").replace("¡", "").split())
        if not clean:
            return None
        command = re.match(
            r"^(?:(?:por favor|che|bueno|bien)[,.]?\s+)*"
            r"(?:(?:quiero que|me gustaría que|podés|podrías|puedes)\s+)?"
            r"(?:compará|compara|comparar|compares|comparame|compárame)\b\s+",
            clean,
            flags=re.IGNORECASE,
        )
        if not command:
            return None
        clean = clean[command.end() :]
        if " con " not in clean.lower():
            return None
        left_raw, right_raw = re.split(r"\bcon\b", clean, maxsplit=1, flags=re.IGNORECASE)
        left_raw = left_raw.strip(" .,:;!?")
        right_raw = str(right_raw or "").strip(" .,:;!?")
        if not left_raw or not right_raw:
            return None
        left = self._parse_compare_target(left_raw, prefer_focus=True, chunk_index=chunk_index)
        right = self._parse_compare_target(right_raw, chunk_index=chunk_index)
        if not left or not right:
            return None
        return {"left": left, "right": right}

    def _parse_compare_target(
        self, text: str, *, prefer_focus: bool = False, chunk_index: int | None = None
    ) -> dict | None:
        clean = str(text or "").strip(" .,:;!?")
        if not clean:
            return None
        pointer = re.search(r"\b(?:este|ese|actual)\s+bloque\b|\bbloque\s+actual\b", clean, flags=re.IGNORECASE)
        if pointer:
            scoped = bool(laboratory_session_for_turn.get())
            use_focus = pointer[0].lower().startswith("ese ") if scoped else prefer_focus
            focus = self.laboratory_focus_status() if use_focus else {}
            if focus:
                return {
                    "source": "focus",
                    "doc_id": str(focus.get("doc_id") or ""),
                    "title": str(focus.get("title") or ""),
                    "chunk_number": int(focus.get("chunk_number") or 0),
                }
            status = self.session.status()
            if status.get("doc_id"):
                return {
                    "source": "main",
                    "doc_id": str(status.get("doc_id") or ""),
                    "title": str(status.get("title") or ""),
                    "chunk_number": (
                        chunk_index + 1 if scoped and chunk_index is not None else int(status.get("current") or 0)
                    ),
                }
        match = re.search(
            r"\b(?:bloque|chunk|parte|secci[oó]n)\s+(\d{1,4})(?:\s+(?:de|del|en)\s+(.+))?$",
            self._normalize_block_number(clean),
            flags=re.IGNORECASE,
        )
        if match:
            return {
                "source": "explicit",
                "doc_selector": str(match.group(2) or "").strip(" .,:;!?"),
                "chunk_number": int(match.group(1)),
            }
        # fall back to current block of selected document
        record = self._resolve_document_record(clean)
        if record:
            default_chunk = 1
            if record.get("role") == "main":
                default_chunk = int(self.session.status().get("current") or 1)
            return {
                "source": "document_only",
                "doc_selector": clean,
                "chunk_number": default_chunk,
            }
        return None

    def _resolve_compare_target(self, target: dict) -> dict | None:
        chunk_number = int(target.get("chunk_number") or 0)
        if chunk_number <= 0:
            return None
        record = None
        if target.get("source") == "focus":
            record = self._focus_record()
        if record is None and target.get("doc_id"):
            record = self._resolve_document_record(str(target.get("doc_id") or ""))
        if record is None:
            record = self._resolve_document_record(str(target.get("doc_selector") or ""))
        if not record:
            return None
        chunks = record.get("chunks")
        if not isinstance(chunks, list) or chunk_number > len(chunks):
            return None
        item = chunks[chunk_number - 1]
        return {
            "doc_id": str(record.get("doc_id") or ""),
            "title": str(record.get("title") or ""),
            "role": str(record.get("role") or "reference"),
            "source_type": str(record.get("source_type") or "text"),
            "total": int(record.get("total") or len(chunks)),
            "chunk_number": chunk_number,
            "chunk_index": chunk_number - 1,
            "text": str(item.get("text") or "").strip(),
        }

    def _compare_terms(self, text: str) -> list[str]:
        return self._meaningful_search_terms(text)

    def _compare_summary(self, left: dict, right: dict, dialogue: bool = False) -> str:
        left_terms = set(self._compare_terms(left.get("text") or ""))
        right_terms = set(self._compare_terms(right.get("text") or ""))
        overlap = [term for term in left_terms.intersection(right_terms)]
        overlap = sorted(overlap, key=len, reverse=True)[:6]
        left_only = sorted(left_terms - right_terms, key=len, reverse=True)[:4]
        right_only = sorted(right_terms - left_terms, key=len, reverse=True)[:4]
        left_excerpt = self._navigation_excerpt(str(left.get("text") or ""), max_chars=190 if dialogue else 240)
        right_excerpt = self._navigation_excerpt(str(right.get("text") or ""), max_chars=190 if dialogue else 240)
        if dialogue:
            parts = [
                f"Comparé {left['title']} bloque {left['chunk_number']} con {right['title']} bloque {right['chunk_number']}.",
                f"Coinciden en {', '.join(overlap[:3])}."
                if overlap
                else "No comparten vocabulario fuerte en esta muestra.",
                f"El primero dice: {left_excerpt}",
                f"El segundo dice: {right_excerpt}",
            ]
            return " ".join(parts)
        lines = [
            "Comparación:",
            f"- {left['title']} | bloque {left['chunk_number']} de {left['total']}: {left_excerpt}",
            f"- {right['title']} | bloque {right['chunk_number']} de {right['total']}: {right_excerpt}",
            f"Coincidencias: {', '.join(overlap) if overlap else 'no encontré coincidencias léxicas fuertes en esta muestra.'}",
            f"Rasgos del primero: {', '.join(left_only) if left_only else 'sin rasgos diferenciales claros.'}",
            f"Rasgos del segundo: {', '.join(right_only) if right_only else 'sin rasgos diferenciales claros.'}",
        ]
        return "\n".join(lines)

    def _handle_compare_intent(
        self, text: str, dialogue: bool = False, *, chunk_index: int | None = None
    ) -> dict | None:
        plan = self._extract_compare_plan(text, chunk_index=chunk_index)
        if not plan:
            return None
        left = self._resolve_compare_target(plan["left"])
        right = self._resolve_compare_target(plan["right"])
        if not left or not right:
            return {
                "ok": True,
                "answer": "No pude identificar los dos pasajes. Indicame de qué documento y bloque es cada uno.",
                "model": "reader_compare",
                "detail": "compare_target_not_found",
            }
        summary = self._compare_summary(left, right, dialogue=dialogue)
        focus_record = self._resolve_document_record(str(right.get("doc_id") or right.get("title") or ""))
        if not focus_record:
            return {
                "ok": False,
                "answer": "",
                "model": "reader_compare",
                "detail": "document_not_found",
                "error": "document_not_found",
            }
        focus = self._set_laboratory_focus(focus_record, int(right["chunk_index"]), reason="compare")
        return {
            "ok": True,
            "answer": summary,
            "model": "reader_compare",
            "detail": "compare_blocks",
            "doc_id": focus.get("doc_id") or "",
            "title": focus.get("title") or "",
            "current": focus.get("chunk_number") or 0,
            "total": focus.get("total") or 0,
            "comparison": {"left": left, "right": right},
            "laboratory_focus": focus,
        }

    def _search_chunk_matches(self, query: str, selector: str = "", limit: int = 5) -> list[dict]:
        selected_record = self._resolve_document_record(selector) if selector else None
        records = [selected_record] if selector else self._all_document_records()
        normalized_query = self._normalize_search_text(query)
        terms = self._meaningful_search_terms(query)
        matches: list[tuple[int, int, dict]] = []
        for record in records:
            if not record:
                continue
            chunks = record.get("chunks")
            if not isinstance(chunks, list):
                continue
            for index, item in enumerate(chunks):
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                haystack = self._normalize_search_text(text)
                score = 0
                if normalized_query and normalized_query in haystack:
                    score += 30 + len(terms)
                score += sum(4 for term in terms if term and term in haystack)
                if score <= 0:
                    continue
                matches.append(
                    (
                        score,
                        -index,
                        {
                            "doc_id": str(record.get("doc_id") or ""),
                            "title": str(record.get("title") or ""),
                            "role": str(record.get("role") or "reference"),
                            "source_type": str(record.get("source_type") or "text"),
                            "total": int(record.get("total") or len(chunks)),
                            "chunk_index": index,
                            "chunk_number": int(item.get("chunk_number") or index + 1),
                            "text": text,
                        },
                    )
                )
        matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in matches[: max(1, int(limit or 1))]]

    def _navigation_excerpt(self, text: str, max_chars: int = 280) -> str:
        excerpt = " ".join(str(text or "").split())
        if len(excerpt) <= max_chars:
            return excerpt
        return excerpt[:max_chars].rstrip() + "..."

    def _search_no_matches_answer(self, query: str, dialogue: bool = False) -> str:
        clean_query = str(query or "").strip() or "eso"
        if dialogue:
            return f"No encontré coincidencias para {clean_query} en los documentos cargados. Si querés, probamos otra forma de nombrarlo o busco por una frase más larga."
        return (
            f"No encontré coincidencias para '{clean_query}' en los documentos cargados.\n\n"
            "Probá con otra forma de nombrarlo, sinónimos, o una frase más larga."
        )

    def _explicit_navigation_action(self, text: str, search: bool = False) -> bool:
        clean = self._normalize_search_text(text).lstrip("¿¡ ")
        prefix = (
            r"(?:(?:por favor|che|bueno|bien|hola)[,.]?\s+)*"
            r"(?:(?:necesito|quiero|quisiera|te pido|me gustaria)\s+que\s+)?"
            r"(?:(?:me\s+)?(?:podes|podrias|puedes|puede)\s+)?"
        )
        verbs = (
            r"busca(?:r|me|s)?|busques|encuentra|encontra(?:r)?|ubica(?:r)?"
            if search
            else (r"anda|ir|ite|vamos|salta|mostrame|muestrame|llevame|abri|abre|quiero\s+(?:ver|ir\s+a)|ver")
        )
        return bool(re.match(rf"^{prefix}(?:{verbs})\b", clean))

    def _is_reflective_navigation_request(self, text: str) -> bool:
        clean = " ".join(str(text or "").strip().replace("¿", "").replace("¡", "").split()).lower()
        if not clean:
            return False
        if re.search(
            r"\b(?:exactamente|literal|textual(?:mente)?|cita|citame|cit[aá]melo|recita|repite|leer|le[eé]me|leelo|le[eé]lo|que\s+dice(?:\s+exactamente)?)\b",
            clean,
            flags=re.IGNORECASE,
        ):
            return False
        return not self._explicit_navigation_action(text) or bool(
            re.search(
                r"\b(?:pens(?:a|á|ar|emos)|filos[oó]fic\w*|interpret\w*|analiz\w*|explic\w*|lectura|reflexion|reflexi[oó]n|opina|opin[aá]s|opinas|opin[ií]on|"
                r"qu[eé]\s+ves|qu[eé]\s+interpret|qu[eé]\s+te\s+parece|qu[eé]\s+plantea|qu[eé]\s+implica|qu[eé]\s+significa|"
                r"tension|problematiz|critic|latente|vuelo\s+propio|desarroll|pensamiento\s+cr[ií]tico)\b",
                clean,
                flags=re.IGNORECASE,
            )
        )

    def _handle_navigation_intent(self, text: str, dialogue: bool = False) -> dict | None:
        plan = self._extract_navigation_plan(text)
        if not plan:
            return None
        focused_record: dict | None = None
        if plan.get("focus_chunk_number"):
            selected = self._resolve_document_record(str(plan.get("focus_selector") or ""))
            if not selected:
                return {
                    "ok": True,
                    "answer": "No pude identificar ese documento. Decime el nombre del archivo o pedime el bloque del documento activo.",
                    "model": "reader_navigation",
                    "detail": "document_not_found",
                }
            chunk_number = int(plan.get("focus_chunk_number") or 0)
            chunks_value = selected.get("chunks")
            chunks = chunks_value if isinstance(chunks_value, list) else []
            if chunk_number < 1 or chunk_number > len(chunks):
                return {
                    "ok": True,
                    "answer": f"El bloque {chunk_number} no existe en {selected['title']}. Hay {len(chunks)} bloques.",
                    "model": "reader_navigation",
                    "detail": "chunk_out_of_bounds",
                    "doc_id": selected.get("doc_id") or "",
                    "title": selected.get("title") or "",
                    "total": len(chunks),
                }
            if selected.get("role") == "main" and self._explicit_navigation_action(text):
                self.jump(chunk_number)
                selected = self._resolve_document_record(selected.get("doc_id") or "") or selected
            focused_record = selected
            if not plan.get("search_query"):
                focus = self._set_laboratory_focus(selected, chunk_number - 1, reason="focus_block")
                if self._is_reflective_navigation_request(text):
                    return {
                        "ok": True,
                        "answer": "",
                        "model": "reader_navigation",
                        "detail": "focus_block_context",
                        "doc_id": focus.get("doc_id") or "",
                        "title": focus.get("title") or "",
                        "current": focus.get("chunk_number") or 0,
                        "total": focus.get("total") or 0,
                        "laboratory_focus": focus,
                        "continue_with_llm": True,
                    }
                excerpt = self._navigation_excerpt(focus["text"], max_chars=340 if dialogue else 460)
                answer = (
                    f"Quedé en {focus['title']}, bloque {focus['chunk_number']} de {focus['total']}. {excerpt}"
                    if dialogue
                    else f"Foco de laboratorio en {focus['title']}, bloque {focus['chunk_number']} de {focus['total']}.\n\n{excerpt}"
                )
                return {
                    "ok": True,
                    "answer": answer,
                    "model": "reader_navigation",
                    "detail": "focus_block",
                    "doc_id": focus.get("doc_id") or "",
                    "title": focus.get("title") or "",
                    "current": focus.get("chunk_number") or 0,
                    "total": focus.get("total") or 0,
                    "laboratory_focus": focus,
                }
        if plan.get("search_query"):
            selector = str(plan.get("search_selector") or "")
            if not selector and focused_record:
                selector = str(focused_record.get("doc_id") or focused_record.get("title") or "")
            matches = self._search_chunk_matches(str(plan.get("search_query") or ""), selector=selector, limit=5)
            if not matches:
                return {
                    "ok": True,
                    "answer": self._search_no_matches_answer(str(plan.get("search_query") or ""), dialogue=dialogue),
                    "model": "reader_navigation",
                    "detail": "search_no_matches",
                    "error": "",
                    "matches": [],
                }
            focus_record = self._resolve_document_record(
                matches[0].get("doc_id") or ""
            ) or self._resolve_document_record(matches[0].get("title") or "")
            if not focus_record:
                return {
                    "ok": False,
                    "answer": "",
                    "model": "reader_navigation",
                    "detail": "document_not_found",
                    "error": "document_not_found",
                }
            focus = self._set_laboratory_focus(
                focus_record,
                int(matches[0]["chunk_index"]),
                query=str(plan.get("search_query") or ""),
                reason="search",
            )
            if dialogue:
                answer = (
                    f"Encontré {plan.get('search_query')} en {focus['title']}, bloque {focus['chunk_number']}. "
                    f"{self._navigation_excerpt(focus['text'], max_chars=300)}"
                )
            else:
                lines = [f"Encontré coincidencias para '{plan.get('search_query')}'."]
                for item in matches[:3]:
                    lines.append(
                        f"- {item['title']} | bloque {item['chunk_number']} de {item['total']}: {self._navigation_excerpt(item['text'], max_chars=180)}"
                    )
                answer = "\n".join(lines)
            return {
                "ok": True,
                "answer": answer,
                "model": "reader_navigation",
                "detail": "search_matches",
                "doc_id": focus.get("doc_id") or "",
                "title": focus.get("title") or "",
                "current": focus.get("chunk_number") or 0,
                "total": focus.get("total") or 0,
                "laboratory_focus": focus,
                "matches": matches,
            }
        return None

    def _laboratory_document_changed(self) -> bool:
        generation = laboratory_generation_for_turn.get()
        return generation is not None and generation != self._document_generation

    def _prepare_laboratory_turn(
        self, text: str, chunk_index: int | None, *, dialogue: bool
    ) -> tuple[str, dict, tuple[dict, list[dict], list[dict] | None] | None]:
        with self._document_lock:
            check_laboratory_turn()
            if self._laboratory_document_changed():
                return (
                    "navigation",
                    {
                        "ok": True,
                        "answer": "El documento cambió durante el turno. Repetí el pedido en el documento actual.",
                        "model": "reader_navigation",
                        "detail": "laboratory_document_changed",
                    },
                    None,
                )
            action, result = self._laboratory_action(text, chunk_index, dialogue=dialogue)
            key = self._laboratory_scope()
            research = self._dialogue_service.laboratory_research(key) if key is not None else None
            if research is not None and action != "research":
                research.last_attempt = None
            model_context = None
            if action == "conversation":
                model_context = self._laboratory_model_context(chunk_index, dialogue=dialogue)
                model_context[0].update(result)
            elif (
                action in {"navigation", "compare"}
                and result.get("ok")
                and result.get("detail") in {"focus_block", "search_matches", "compare_blocks"}
            ):
                self._remember_laboratory_action(text, result.get("answer") or "", dialogue=dialogue)
        if (
            action == "conversation"
            and not result
            and model_context is not None
            and key is not None
            and self._research_service.may_request_web_action(text)
        ):
            receipt = research.last_search if research else None
            previous_topic = (
                receipt.query.partition(" | ")[0]
                if receipt and receipt.detail.startswith("external_research_news")
                else ""
            )
            raw = self.conversation.classify_laboratory_web_request(text, model_context[1], previous_topic)
            if intent := self._research_service.parse_web_intent(raw):
                previous = research.previous_request if research else None
                if previous:
                    intent = self._research_service.keep_news_date(intent, text, previous_topic, previous.text)
                with self._document_lock:
                    if self._laboratory_scope() == key and not self._laboratory_document_changed():
                        return "research", {"web_intent": intent}, None
        return action, result, model_context

    def _laboratory_action(self, text: str, chunk_index: int | None, *, dialogue: bool) -> tuple[str, dict]:
        note_allowed = not re.search(
            r"\b(?:no|nunca|jamas)\s+(?:(?:lo|la|les?|me|eso|esto|quiero|que|te|pido)\s+){0,5}"
            r"(?:guard\w*|anot\w*|tom\w*\s+notas?)\b",
            self._normalize_search_text(text),
        )
        note_text = self._extract_note_command(text) if note_allowed else ""
        if note_text:
            started = time.perf_counter()
            scope = self._laboratory_history()
            history = scope[1] if scope is not None else None
            if self._notes_service.should_create_laboratory(text, history=history) or (
                self._notes_service.should_route_generic_to_laboratory(text, note_text, history=history)
            ):
                created = self._notes_service.create_laboratory(note_text, history=history)
                if history is not None and created.get("error") == "empty_note":
                    return "navigation", {
                        "ok": True,
                        "answer": "Decime qué querés guardar en la nota.",
                        "detail": "missing_note_reference",
                        "model": "reader_notes",
                    }
            else:
                created = self.create_note(note_text, chunk_index=self._resolve_note_chunk_index(chunk_index))
            return "note", {**created, "note_ms": int((time.perf_counter() - started) * 1000)}
        if note_allowed and self._looks_like_note_request(text):
            return "note_help", {}
        if source_action(text):
            return "research", {}
        if self._looks_like_external_research_request(text):
            return "research", {}
        key = self._laboratory_scope()
        research = self._dialogue_service.laboratory_research(key) if key is not None else None
        if (
            research is not None
            and (research.pending is not None or research.previous_request is not None)
            and self._research_service.grants_web_permission(text)
        ):
            return "research", {"web_intent": WebIntent("resume")}
        if self._research_service.asks_why_no_search(text):
            return "navigation", self._research_service.explain_search_routing(
                permitted=external_research_permission.get() is not False,
                result=research.last_search if research is not None else None,
            )
        if self._research_service.needs_search_clarification(text):
            return "navigation", {
                "ok": True,
                "answer": "¿Querés que busque en internet? Decime qué tema querés buscar.",
                "model": "reader_research",
                "detail": "external_research_intent_unclear",
            }
        if research is not None:
            if self._research_service.cancels_pending(text):
                research.pending = None
                research.previous_request = None
            elif self._research_service.asks_how_researched(text) or re.match(
                r"^(?:y )?de donde (?:lo |la )?(?:bajaste|descargaste|sacaste)\b", self._normalize_search_text(text)
            ):
                receipt = self._research_service.describe_last_search(research.last_search)
                if research.opened_link:
                    link = research.opened_link
                    proof = f"Recuperé el contenido de «{link['title']}» desde {link['url']}."
                    if link.get("selected_topic"):
                        proof += f" Lo seleccioné por su relación con «{link['selected_topic']}»."
                    elif link.get("search_query"):
                        proof += f" Llegó como resultado de la consulta «{link['search_query']}»."
                    else:
                        proof += " Abrí el enlace indicado en el pedido."
                    return "navigation", {
                        **receipt,
                        "answer": f"{proof}\n\n{receipt['answer']}",
                        "spoken_answer": "Recuperé el contenido de esa fuente. Te dejé su dirección y la procedencia en el chat.",
                        "external_sources": [link],
                    }
                return "navigation", receipt
            elif (
                self._research_service.asks_to_repeat_web_search(text)
                and research.pending is None
                and research.previous_request is None
            ):
                return "navigation", {
                    "ok": True,
                    "answer": "¿Qué tema querés que busque en internet?",
                    "model": "reader_research",
                    "detail": "external_research_topic_required",
                }
            elif self._research_service.is_incomplete_document_request(text):
                cursor = self.session.cursor if chunk_index is None else chunk_index
                research.pending = LaboratoryResearchRequest(text[:4000], cursor)
                return "navigation", {
                    "ok": True,
                    "answer": "Puedo buscar fuentes sobre los temas de este bloque. Decime «buscá» para confirmar.",
                    "detail": "external_research_confirmation",
                    "model": "reader_research",
                }
            elif (
                (research.pending is not None and self._research_service.resumes_pending(text))
                or (research.last_attempt is not None and self._research_service.requests_retry(text))
                or (research.previous_request is not None and self._research_service.explicitly_repeats_search(text))
                or (research.sources and self._research_service.wants_source_links(text))
            ):
                return "research", {}
        comparison = self._handle_compare_intent(text, dialogue=dialogue, chunk_index=chunk_index)
        if comparison is not None:
            if laboratory_session_for_turn.get() and comparison.get("comparison"):
                return "conversation", {"laboratory_comparison": comparison["comparison"]}
            return "compare", comparison
        navigation = self._handle_navigation_intent(text, dialogue=dialogue)
        if navigation is not None and not navigation.get("continue_with_llm"):
            return "navigation", navigation
        return "conversation", {}

    def chat(self, message: str, model: str = "", chunk_index: int | None = None) -> dict:
        started = time.perf_counter()
        action, result, model_context = self._prepare_laboratory_turn(message, chunk_index, dialogue=False)
        if action == "note":
            created = result
            if not created.get("ok"):
                return {
                    "ok": False,
                    "answer": "",
                    "model": "reader_notes",
                    "detail": created.get("error") or "note_failed",
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "doc_id": self.session.status().get("doc_id") or "",
                    "title": self.session.status().get("title") or "",
                    "current": self.session.status().get("current") or 0,
                    "total": self.session.status().get("total") or 0,
                }
            note = created["note"]
            return {
                "ok": True,
                "answer": self._note_saved_answer(note),
                "model": "reader_notes",
                "detail": "",
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "doc_id": note.get("doc_id") or "",
                "title": note.get("title") or "",
                "current": note.get("chunk_number") or 0,
                "total": self.session.status().get("total") or 0,
                "note": note,
            }
        if action == "note_help":
            snapshot = self.session.status()
            return {
                "ok": True,
                "answer": "Sí, puedo guardar notas. Decime: tomá nota de ...",
                "model": "reader_notes",
                "detail": "missing_note_text",
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "doc_id": snapshot.get("doc_id") or "",
                "title": snapshot.get("title") or "",
                "current": snapshot.get("current") or 0,
                "total": snapshot.get("total") or 0,
            }
        if action == "research":
            return self._external_research_chat_response(message, started, chunk_index, result.get("web_intent"))
        if action in {"compare", "navigation"}:
            result["duration_ms"] = int((time.perf_counter() - started) * 1000)
            return result
        assert model_context is not None
        snapshot, history, scope = model_context
        selected_model = model
        if not selected_model and self.profile == "bohemia":
            selected_model = environment_value("FUSION_READER_BOHEMIA_CHAT_MODEL") or ""
        result = self.conversation.ask(
            message,
            snapshot=snapshot,
            model=selected_model,
            history=history,
            reasoning_mode=self.reasoning_mode,
            profile=self.profile,
            veil=self.veil,
        )
        check_laboratory_turn()
        if result.ok:
            if scope is not None:
                self._dialogue_service.remember_laboratory_turn(scope, message, result.answer)
            else:
                self._dialogue_service.remember_turn(message, result.answer)
        return {
            "ok": result.ok,
            "answer": result.answer,
            "model": result.model,
            "detail": result.detail,
            "truncated": result.truncated,
            "duration_ms": result.duration_ms or int((time.perf_counter() - started) * 1000),
            "reasoning_mode": result.reasoning_mode or self.reasoning_mode,
            "reasoning_passes": result.reasoning_passes or 1,
            "doc_id": snapshot.get("doc_id") or "",
            "title": snapshot.get("title") or "",
            "current": snapshot.get("current") or 0,
            "total": snapshot.get("total") or 0,
        }

    def _remember_laboratory_action(self, user_message: str, assistant_answer: str, *, dialogue: bool) -> None:
        scope = self._laboratory_history()
        if scope is not None:
            if provider_for_turn.get() in LABORATORY_LOCAL_PROVIDERS:
                self._dialogue_service.remember_laboratory_turn(scope[0], user_message, assistant_answer)
            return
        self._dialogue_service.remember_turn(user_message, assistant_answer, dialogue=dialogue)

    def _laboratory_scope(self) -> LaboratoryScope | None:
        session = laboratory_session_for_turn.get()
        if not session:
            return None
        return session, provider_for_turn.get() or "local", self._document_generation, self.laboratory_mode

    def capture_laboratory_archive_scope(self) -> ArchiveScope | None:
        with self._document_lock:
            key = self._laboratory_scope()
            if key is None:
                return None
            document = self.session.document
            return ArchiveScope(key[0], key[1], document.doc_id if document else "", key[3])

    def _restore_laboratory_thread(self, key: LaboratoryScope) -> tuple[list[dict], LaboratoryResearch]:
        document = self.session.document
        scope = ArchiveScope(key[0], key[1], document.doc_id if document else "", key[3])
        try:
            return self._laboratory_archive.restore(scope)
        except (OSError, sqlite3.Error, ValueError):
            return [], LaboratoryResearch()

    def archive_laboratory_turn(self, scope: ArchiveScope | None, question: str, result: dict) -> dict:
        check_laboratory_turn()
        answer = str(result.get("answer") or "").strip()
        if scope is None or not question.strip() or not answer:
            return result
        try:
            with self._document_lock:
                check_laboratory_turn()
                current = self.capture_laboratory_archive_scope()
                key = self._laboratory_scope()
                history = (
                    self._dialogue_service.laboratory_history(key)[1] if key is not None and current == scope else None
                )
                research = self._dialogue_service.laboratory_research(key) if history is not None else None
                self._laboratory_archive.record(
                    scope, question, answer, result.get("external_sources") or [], history, research,
                    truncated=result.get("truncated") is True,
                )
        except (OSError, sqlite3.Error, ValueError):
            return {**result, "archive_warning": "No pude guardar este turno en el historial."}
        return result

    def archived_laboratory_conversations(self) -> dict:
        return {"ok": True, "items": self._laboratory_archive.conversations()}

    def archived_laboratory_turns(self, session: str, before: int | None = None) -> dict:
        return {"ok": True, **self._laboratory_archive.turn_page(session, before)}

    def _laboratory_history(self) -> tuple[list[dict], list[dict]] | None:
        with self._document_lock:
            scope = self._laboratory_scope()
            return self._dialogue_service.laboratory_history(scope) if scope is not None else None

    def _laboratory_model_context(
        self, chunk_index: int | None, *, dialogue: bool
    ) -> tuple[dict, list[dict], list[dict] | None]:
        with self._document_lock:
            scope = self._laboratory_history()
            snapshot = self.reader_snapshot(chunk_index)
        if scope is not None:
            snapshot["laboratory_scoped"] = True
            snapshot["laboratory_web_enabled"] = external_research_permission.get() is not False
            key = self._laboratory_scope()
            research = self._dialogue_service.laboratory_research(key)
            if research.opened_context:
                snapshot["laboratory_opened_source"] = research.opened_context
            last_search = research.last_search
            if last_search is not None and last_search.provider and last_search.query:
                snapshot["laboratory_search_source_count"] = len(last_search.sources)
                snapshot["laboratory_search_detail"] = last_search.detail
            return snapshot, scope[1], scope[0]
        # Existing API callers keep their channel history. Cloud callers without
        # a window identifier remain stateless.
        if provider_for_turn.get() == "openai":
            return snapshot, [], None
        with self._chat_lock:
            chat_history = list(self._chat_history)
        if not dialogue:
            return snapshot, chat_history, None
        snapshot["laboratory_history"] = chat_history
        with self._dialogue_lock:
            return snapshot, list(self._dialogue_history), None

    def clear_laboratory_history(self, session: str = "") -> dict:
        if session:
            with self._document_lock:
                self._laboratory_archive.remove(session)
                count = self._dialogue_service.clear_laboratory_session(session)
            return {
                "ok": True,
                "cleared": True,
                "chat_items": count,
                "dialogue_items": 0,
            }
        return self._dialogue_service.clear_history()

    def dialogue_status(self) -> dict:
        out = self._dialogue_service.status()
        out["chat_provider"] = self.chat_provider_status()
        return out

    def chat_provider_status(self) -> dict:
        provider = getattr(self.conversation, "provider", None)
        if provider is None:
            return {"id": "unknown", "label": "No disponible", "selected": True, "available": []}
        selected = str(getattr(provider, "effective_provider", getattr(provider, "selected", "local")) or "local")
        catalog = provider.catalog() if hasattr(provider, "catalog") else []
        if not catalog:
            catalog = [
                {
                    "id": selected,
                    "label": "Local 14B" if selected == "local" else selected,
                    "model": str(getattr(provider, "default_model", "") or ""),
                    "cloud": selected == "openai",
                }
            ]
        active = next((item for item in catalog if str(item.get("id") or "") == selected), catalog[0])
        health = observe_health(provider) if hasattr(provider, "health") else {}
        return {
            **active,
            "id": selected,
            "selected": True,
            "ready": bool((health or {}).get("ok")) and (health or {}).get("model_present") is not False,
            "connection_verified": (health or {}).get("connection_verified"),
            "detail": str((health or {}).get("detail") or ""),
            "active_provider": str((health or {}).get("active_provider") or (health or {}).get("provider") or ""),
            "available": catalog,
        }

    def openai_usage_status(self) -> dict:
        provider = getattr(self.conversation, "provider", None)
        cloud = getattr(provider, "providers", {}).get("openai")
        usage_status = getattr(cloud, "usage_status", None)
        return usage_status() if callable(usage_status) else {"ok": False, "windows": [], "last_call": None}

    def set_chat_provider(self, provider_id: str) -> dict:
        provider = getattr(self.conversation, "provider", None)
        if provider is None or not hasattr(provider, "select"):
            return {"ok": False, "error": "chat_provider_not_selectable"}
        try:
            selected = provider.select(provider_id)
        except ValueError:
            return {"ok": False, "error": "invalid_chat_provider"}
        self._persist_session_state()
        self._append_dialogue_trace(
            {"ts": time.time(), "event": "chat_provider_changed", "selected_provider": selected}
        )
        return {"ok": True, **self.chat_provider_status()}

    def reasoning_status(self) -> dict:
        return self._dialogue_service.reasoning_status()

    def get_voice_catalog(self) -> dict:
        return self._audio_service.catalog(fallback_current=True)

    def set_voice(self, voice: str) -> dict:
        return self._audio_service.set_voice(voice)

    def laboratory_mode_status(self) -> dict:
        return self._dialogue_service.laboratory_mode_status()

    def set_reasoning_mode(self, mode: str) -> dict:
        return self._dialogue_service.set_reasoning_mode(mode)

    def set_laboratory_mode(self, mode: str) -> dict:
        with self._document_lock:
            return self._dialogue_service.set_laboratory_mode(mode)

    def profile_status(self) -> dict:
        return self._dialogue_service.profile_status()

    def set_profile(self, mode: str) -> dict:
        return self._dialogue_service.set_profile(mode)

    def veil_catalog(self) -> list[dict]:
        return build_veil_catalog()

    @_document_transition
    def clear_document(self) -> dict:
        self._begin_document_lifecycle()
        self.session.document = None
        self.session.cursor = 0
        self.session.state = "idle"
        self.session.updated_ts = time.time()
        self._main_source_path = ""
        self._main_source_type = ""
        self._persist_session_state()
        self._append_dialogue_trace(
            {
                "ts": time.time(),
                "event": "document_cleared",
            }
        )
        return self.status()

    def veil_status(self) -> dict:
        mode = str(getattr(self, "veil", "lucy") or "lucy").strip().lower()
        catalog = self.veil_catalog()
        item = next((v for v in catalog if v["mode"] == mode), catalog[0])
        return {
            "mode": item["mode"],
            "label": item["label"],
            "description": item["description"],
            "available": catalog,
        }

    def set_veil(self, mode: str) -> dict:
        mode = str(mode or "lucy").strip().lower()
        catalog = self.veil_catalog()
        item = next((v for v in catalog if v["mode"] == mode), catalog[0])
        self.veil = item["mode"]
        self._persist_session_state()
        self._append_dialogue_trace(
            {
                "ts": time.time(),
                "event": "veil_changed",
                "selected_mode": self.veil,
            }
        )
        return self.veil_status()

    def dialogue_reset(self) -> dict:
        return self._dialogue_service.reset()

    def dictation_assistant_status(self) -> dict:
        return self.dictation_assistant.status()

    def set_dictation_assistant(self, provider_id: str) -> dict:
        try:
            selected = self.dictation_assistant.select(provider_id)
        except ValueError:
            return {"ok": False, "error": "invalid_dictation_assistant", "detail": "Asistente no reconocido."}
        self._persist_session_state()
        self._append_dialogue_trace(
            {"ts": time.time(), "event": "dictation_assistant_changed", "selected_provider": selected}
        )
        return self.dictation_assistant.status(selected)

    def dictation_assist(
        self,
        text: str,
        draft: str = "",
        selection_start: int = 0,
        selection_end: int = 0,
    ) -> dict:
        clean = str(text or "").strip()
        if not clean:
            return {"ok": False, "error": "empty_dictation_command", "detail": "La orden está vacía."}
        result = self.dictation_assistant.interpret(
            clean,
            draft=str(draft or ""),
            selection_start=selection_start,
            selection_end=selection_end,
        )
        out = result.to_dict()
        out["transcript"] = clean
        if not result.ok:
            out.update(
                {
                    "error": "dictation_assistant_failed",
                    "detail": self._human_dictation_assistant_error(result.detail),
                    "technical_detail": result.detail,
                }
            )
        return out

    @staticmethod
    def _human_dictation_assistant_error(detail: str) -> str:
        clean = str(detail or "").strip()
        if clean == "rules_only":
            return "El modo actual sólo usa reglas instantáneas."
        if clean == "model_not_installed" or "not found" in clean.lower():
            return "El modelo ligero local todavía no está instalado."
        if clean in {"openclaw_unavailable", "openclaw_disabled"}:
            return "El asistente OpenAI no está disponible mediante OpenClaw."
        if clean == "openclaw_rate_limit":
            return "OpenAI alcanzó el límite de uso. Podés elegir un asistente local para continuar."
        if clean in {"openclaw_timeout"} or "timed out" in clean.lower():
            return "El asistente tardó demasiado y no cambié el texto."
        if clean == "gpu_measurement_unavailable":
            return "Panda no pudo comprobar la memoria de video."
        if clean == "gpu_budget_insufficient":
            return "No hay suficiente memoria de video para interpretar la orden con ese modelo."
        if clean.startswith("assistant_"):
            return "El asistente no devolvió una operación editorial segura; no cambié el texto."
        return "El asistente no pudo interpretar la orden; no cambié el texto."

    def dictation_turn_text(
        self,
        text: str,
        commands_enabled: bool = True,
        require_wake_word: bool = False,
    ) -> dict:
        clean = str(text or "").strip()
        if not clean:
            return {"ok": False, "error": "empty_dictation_text", "detail": "empty_dictation_text"}
        instruction = interpret_dictation_transcript(
            clean,
            commands_enabled=commands_enabled,
            require_wake_word=require_wake_word,
        )
        return {
            "ok": True,
            "transcript": clean,
            "instruction": instruction.to_dict(),
            "stt_provider": "text",
            "stt_ms": 0,
        }

    def dictation_review(self, text: str, requests: list[str], previous: str) -> dict:
        if (
            not text.strip()
            or not requests
            or len(requests) > REVIEW_MAX_REQUESTS
            or any(not request.strip() or len(request) > REVIEW_MAX_REQUEST_CHARS for request in requests)
        ):
            return {"ok": False, "error": "dictation_invalid_review", "detail": "Indicá qué querés revisar."}
        if len(text) > REVIEW_MAX_CHARS or len(previous) > REVIEW_MAX_CHARS:
            return {
                "ok": False,
                "error": "dictation_proofread_too_large",
                "detail": f"Elegí un tramo de hasta {REVIEW_MAX_CHARS:,} caracteres.".replace(",", "."),
            }
        result = self.dictation_assistant.review(text, requests, previous)
        if result.get("technical_detail") == "openclaw_rate_limit":
            result["detail"] = self._human_dictation_assistant_error("openclaw_rate_limit")
        return result

    def dictation_proofread(self, text: str, *, prose: bool = False) -> dict:
        original = str(text or "")
        if not original.strip():
            return {"ok": False, "error": "empty_dictation_proofread", "detail": "El tramo está vacío."}
        if len(original) > 12_000:
            return {
                "ok": False,
                "error": "dictation_proofread_too_large",
                "detail": "Seleccioná un tramo de hasta 12.000 caracteres para corregirlo con seguridad.",
                "max_characters": 12_000,
            }
        if prose:
            result = self.dictation_assistant.revise_prose(original)
            if result.get("technical_detail") == "openclaw_rate_limit":
                result["detail"] = self._human_dictation_assistant_error("openclaw_rate_limit")
            return result
        health = dict(self._dictation_corrector.health() or {})
        if not health.get("ok"):
            return {
                "ok": False,
                "error": "dictation_proofread_unavailable",
                "detail": "El corrector local Qwen 14B no está disponible.",
                "technical_detail": str(health.get("detail") or "corrector_unavailable"),
                "model": str(health.get("model") or getattr(self._dictation_corrector, "model", "")),
            }

        safe_rejections = {
            "protected_negation_changed",
            "protected_numbers_changed",
            "protected_quote_changed",
            "empty_candidate",
            "explanatory_output",
            "protocol_echo",
            "word_count_delta",
            "character_length_delta",
            "rewrite_risk",
        }
        parts = re.split(r"(\n\s*\n+)", original)
        output: list[str] = []
        processed = accepted = changed = unchanged = rejected = 0
        duration_ms = 0
        model = str(health.get("model") or getattr(self._dictation_corrector, "model", ""))
        for part in parts:
            if not part or re.fullmatch(r"\n\s*\n+", part):
                output.append(part)
                continue
            core = part.strip()
            if not core:
                output.append(part)
                continue
            processed += 1
            outcome = self._dictation_corrector.correct(
                core,
                context="Borrador de dictado de Panda Fusión. Corregí sólo errores evidentes de ASR, ortografía y puntuación.",
            )
            duration_ms += int(outcome.duration_ms or 0)
            model = str(outcome.model or model)
            if not outcome.accepted:
                if outcome.detail not in safe_rejections:
                    return {
                        "ok": False,
                        "error": "dictation_proofread_failed",
                        "detail": "La corrección local falló; conservé el borrador sin cambios.",
                        "technical_detail": str(outcome.detail or "corrector_failed"),
                        "model": model,
                        "text": original,
                        "processed_parts": processed,
                        "duration_ms": duration_ms,
                    }
                rejected += 1
                output.append(part)
                continue
            accepted += 1
            if outcome.changed:
                changed += 1
            else:
                unchanged += 1
            leading = part[: len(part) - len(part.lstrip())]
            trailing = part[len(part.rstrip()) :]
            output.append(f"{leading}{outcome.text}{trailing}")

        corrected = "".join(output)
        return {
            "ok": True,
            "text": corrected,
            "model": model,
            "completed": True,
            "processed_parts": processed,
            "accepted_parts": accepted,
            "changed_parts": changed,
            "unchanged_parts": unchanged,
            "rejected_parts": rejected,
            "duration_ms": duration_ms,
            "warning": "dictation_proofread_partial" if rejected else "",
        }

    def dictation_speak(self, text: str) -> dict:
        clean = str(text or "").strip()
        if not clean:
            return {
                "ok": False,
                "error": "empty_dictation_speech",
                "detail": "No encontré texto para leer.",
            }
        self._prioritize_dialogue()
        started = time.perf_counter()
        artifact = self._synthesize_cached_with_settings(
            clean,
            self.voice.voice,
            self.voice.language,
            interactive=True,
        )
        ready_ms = int((time.perf_counter() - started) * 1000)
        out = {
            "ok": artifact.ok,
            "audio": str(artifact.path or ""),
            "cached": artifact.cached,
            "detail": artifact.detail,
            "provider": artifact.provider,
            "voice": self.voice.voice,
            "language": self.voice.language,
            "synthesis_ms": artifact.duration_ms,
            "ready_ms": ready_ms,
        }
        if not artifact.ok:
            out.update(
                {
                    "error": "dictation_speech_failed",
                    "technical_detail": artifact.detail,
                    "detail": self._human_tts_error(artifact.detail),
                }
            )
        self._record_voice_metric("dictation_read", out, clean)
        return out

    def dictation_turn_audio(
        self,
        path: str | Path,
        mime: str = "",
        commands_enabled: bool = True,
    ) -> dict:
        self._prioritize_dialogue()
        started = time.perf_counter()
        transcript = self.stt.transcribe_file(path, mime=mime, language=self.voice.language)
        if not transcript.ok:
            return {
                "ok": False,
                "error": "dictation_transcription_failed",
                "detail": transcript.detail or "dictation_transcription_failed",
                "transcript": transcript.text,
                "stt_provider": transcript.provider,
                "stt_ms": transcript.duration_ms,
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }
        instruction = interpret_dictation_transcript(
            transcript.text,
            commands_enabled=commands_enabled,
            require_wake_word=True,
        )
        return {
            "ok": True,
            "transcript": transcript.text,
            "instruction": instruction.to_dict(),
            "stt_provider": transcript.provider,
            "stt_ms": transcript.duration_ms,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }

    def dialogue_turn_text(self, text: str, model: str = "", chunk_index: int | None = None) -> dict:
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "error": "empty_dialogue_text"}
        self._prioritize_dialogue()
        started = time.perf_counter()
        reasoning = self._effective_reasoning_mode(dialogue=True)
        trace_event = {
            "ts": time.time(),
            "event": "dialogue_turn_text",
            "requested_mode": reasoning["requested"],
            "applied_mode": reasoning["applied"],
            "reasoning_degraded": reasoning["degraded"],
            "degraded_reason": reasoning["reason"],
            "chunk_index": chunk_index,
            "transcript": text,
            "text_preview": text[:220],
        }
        if self._is_stop_dialogue_command(text):
            out = {
                "ok": True,
                "transcript": text,
                "answer": "",
                "audio": "",
                "cached": False,
                "provider": "text_ack",
                "detail": "dialogue_stopped",
                "model": "reader_control",
                "stt_ms": 0,
                "chat_ms": 0,
                "tts_ms": 0,
                "trace": {
                    "intent_ms": int((time.perf_counter() - started) * 1000),
                    "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                },
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "voice_ok": True,
                "reasoning_mode_requested": reasoning["requested"],
                "reasoning_mode_applied": reasoning["applied"],
                "reasoning_degraded": reasoning["degraded"],
            }
            self._append_dialogue_trace(
                {**trace_event, "ok": True, "detail": "dialogue_stopped", "duration_ms": out["duration_ms"]}
            )
            return out
        action, action_result, model_context = self._prepare_laboratory_turn(text, chunk_index, dialogue=True)
        intent_ms = int((time.perf_counter() - started) * 1000)
        if action == "note":
            created = action_result
            note_ms = created["note_ms"]
            if not created.get("ok"):
                out = {
                    "ok": False,
                    "transcript": text,
                    "answer": "",
                    "model": "reader_notes",
                    "detail": created.get("error") or "note_failed",
                    "chat_ms": 0,
                    "trace": {
                        "intent_ms": intent_ms,
                        "note_ms": note_ms,
                        "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                    },
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "reasoning_mode_requested": reasoning["requested"],
                    "reasoning_mode_applied": reasoning["applied"],
                    "reasoning_degraded": reasoning["degraded"],
                }
                self._append_dialogue_trace(
                    {**trace_event, "ok": False, "detail": out["detail"], "duration_ms": out["duration_ms"]}
                )
                return out
            note = created["note"]
            spoken_answer = self._note_saved_answer(note, spoken=True)
            if self.fast_note_ack:
                artifact = AudioArtifact(True, provider="text_ack", detail="fast_note_ack")
                tts_ms = 0
            else:
                tts_started = time.perf_counter()
                artifact = self._synthesize_cached(spoken_answer)
                tts_ms = artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
            if not laboratory_session_for_turn.get():
                self._dialogue_service.remember_turn(text, spoken_answer, dialogue=True)
            out = {
                "ok": True,
                "transcript": text,
                "answer": spoken_answer,
                "audio": str(artifact.path or ""),
                "cached": artifact.cached,
                "provider": artifact.provider,
                "detail": artifact.detail,
                "model": "reader_notes",
                "stt_ms": 0,
                "chat_ms": 0,
                "tts_ms": tts_ms,
                "trace": {
                    "intent_ms": intent_ms,
                    "note_ms": note_ms,
                    "tts_ms": tts_ms,
                    "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                },
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "note": note,
                "voice_ok": artifact.ok,
                "reasoning_mode_requested": reasoning["requested"],
                "reasoning_mode_applied": reasoning["applied"],
                "reasoning_degraded": reasoning["degraded"],
            }
            self._append_dialogue_trace(
                {
                    **trace_event,
                    "ok": bool(out["ok"]),
                    "detail": str(out.get("detail") or ""),
                    "note": True,
                    "tts_ok": bool(artifact.ok),
                    "duration_ms": out["duration_ms"],
                }
            )
            return out
        if action == "note_help":
            spoken_answer = "Sí, puedo guardar notas. Decime: tomá nota de, y lo que querés guardar."
            if self.fast_dialogue_ack:
                artifact = AudioArtifact(True, provider="text_ack", detail="fast_dialogue_ack")
                tts_ms = 0
            else:
                tts_started = time.perf_counter()
                artifact = self._synthesize_cached(spoken_answer)
                tts_ms = artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
            out = {
                "ok": True,
                "transcript": text,
                "answer": spoken_answer,
                "audio": str(artifact.path or ""),
                "cached": artifact.cached,
                "provider": artifact.provider,
                "detail": "missing_note_text",
                "model": "reader_notes",
                "stt_ms": 0,
                "chat_ms": 0,
                "tts_ms": tts_ms,
                "trace": {
                    "intent_ms": intent_ms,
                    "tts_ms": tts_ms,
                    "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                },
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "voice_ok": artifact.ok,
                "reasoning_mode_requested": reasoning["requested"],
                "reasoning_mode_applied": reasoning["applied"],
                "reasoning_degraded": reasoning["degraded"],
            }
            self._append_dialogue_trace(
                {
                    **trace_event,
                    "ok": True,
                    "detail": "missing_note_text",
                    "tts_ok": bool(artifact.ok),
                    "duration_ms": out["duration_ms"],
                }
            )
            return out
        if action == "compare":
            comparison = action_result
            spoken_answer = str(comparison.get("answer") or "").strip()
            if not comparison.get("ok"):
                out = {
                    "ok": False,
                    "transcript": text,
                    "answer": "",
                    "model": comparison.get("model") or "reader_compare",
                    "detail": comparison.get("detail") or comparison.get("error") or "compare_failed",
                    "chat_ms": 0,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "reasoning_mode_requested": reasoning["requested"],
                    "reasoning_mode_applied": reasoning["applied"],
                    "reasoning_degraded": reasoning["degraded"],
                }
                self._append_dialogue_trace(
                    {**trace_event, "ok": False, "detail": out["detail"], "duration_ms": out["duration_ms"]}
                )
                return out
            if self.fast_dialogue_ack and len(spoken_answer) <= self.dialogue_tts_segment_chars:
                artifact = AudioArtifact(True, provider="text_ack", detail="fast_dialogue_ack")
                tts_ms = 0
            else:
                tts_started = time.perf_counter()
                artifact = self._synthesize_cached(spoken_answer)
                tts_ms = artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
            out = {
                "ok": True,
                "transcript": text,
                "answer": spoken_answer,
                "audio": str(artifact.path or ""),
                "cached": artifact.cached,
                "provider": artifact.provider,
                "detail": comparison.get("detail") or artifact.detail,
                "model": comparison.get("model") or "reader_compare",
                "stt_ms": 0,
                "chat_ms": 0,
                "tts_ms": tts_ms,
                "trace": {
                    "intent_ms": intent_ms,
                    "tts_ms": tts_ms,
                    "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                },
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "voice_ok": artifact.ok,
                "laboratory_focus": comparison.get("laboratory_focus") or {},
                "comparison": comparison.get("comparison") or {},
                "reasoning_mode_requested": reasoning["requested"],
                "reasoning_mode_applied": reasoning["applied"],
                "reasoning_degraded": reasoning["degraded"],
            }
            self._append_dialogue_trace(
                {
                    **trace_event,
                    "ok": True,
                    "detail": str(out.get("detail") or ""),
                    "tts_ok": bool(artifact.ok),
                    "duration_ms": out["duration_ms"],
                }
            )
            return out
        if action == "research":
            research_started = time.perf_counter()
            external_result = self._run_external_research(
                text, dialogue=True, chunk_index=chunk_index, web_intent=action_result.get("web_intent")
            )
            research_ms = external_result.duration_ms or int((time.perf_counter() - research_started) * 1000)
            answer = str(external_result.answer or "").strip() or self._human_dialogue_error(
                str(external_result.detail or ""), stage="external", provider=str(external_result.provider or "")
            )
            spoken_answer = self._dialogue_spoken_text(answer)
            if self.fast_dialogue_ack and len(spoken_answer) <= self.dialogue_tts_segment_chars:
                artifact = AudioArtifact(True, provider="text_ack", detail="fast_dialogue_ack")
                tts_ms = 0
            else:
                tts_started = time.perf_counter()
                artifact = self._synthesize_cached(spoken_answer)
                tts_ms = artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
            out = {
                "ok": True,
                "transcript": text,
                "answer": answer,
                "spoken_answer": spoken_answer,
                "audio": str(artifact.path or ""),
                "cached": artifact.cached,
                "provider": artifact.provider,
                "detail": external_result.detail or artifact.detail,
                "model": external_result.model or "openclaw_bridge",
                "stt_ms": 0,
                "chat_ms": research_ms,
                "tts_ms": tts_ms,
                "trace": {
                    "intent_ms": intent_ms,
                    "external_ms": research_ms,
                    "external_provider": external_result.provider,
                    "tts_ms": tts_ms,
                    "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                },
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "voice_ok": artifact.ok,
                "reasoning_mode": self.reasoning_mode,
                "reasoning_passes": 1,
                "reasoning_mode_requested": reasoning["requested"],
                "reasoning_mode_applied": reasoning["applied"],
                "reasoning_degraded": reasoning["degraded"],
                "external_research": True,
                "external_provider": external_result.provider,
                "external_query": external_result.query or text,
                "external_summary": external_result.summary,
                "external_findings": list(external_result.findings),
                "external_sources": list(external_result.sources),
                "audio_available": bool(artifact.ok and artifact.path),
                "human_error": ""
                if external_result.ok
                else (
                    str(external_result.answer or "").strip()
                    or self._human_dialogue_error(
                        str(external_result.detail or ""),
                        stage="external",
                        provider=str(external_result.provider or ""),
                    )
                ),
            }
            self._append_dialogue_trace(
                {
                    **trace_event,
                    "ok": bool(external_result.ok),
                    "detail": str(out.get("detail") or ""),
                    "human_error": str(out.get("human_error") or ""),
                    "external_research": True,
                    "external_provider": str(external_result.provider or ""),
                    "external_model": str(external_result.model or ""),
                    "external_source_count": len(external_result.sources),
                    "research_detail": external_result.detail,
                    "chat_provider": self._active_chat_provider_name(),
                    "tts_provider": str(artifact.provider or ""),
                    "external_ms": research_ms,
                    "tts_ok": bool(artifact.ok),
                    "audio_available": bool(out.get("audio_available")),
                    "duration_ms": out["duration_ms"],
                }
            )
            return out
        if action == "navigation":
            navigation = action_result
            answer = str(navigation.get("answer") or "").strip()
            spoken_answer = self._dialogue_spoken_text(answer)
            if not navigation.get("ok"):
                out = {
                    "ok": False,
                    "transcript": text,
                    "answer": "",
                    "model": navigation.get("model") or "reader_navigation",
                    "detail": navigation.get("detail") or navigation.get("error") or "navigation_failed",
                    "chat_ms": 0,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "reasoning_mode_requested": reasoning["requested"],
                    "reasoning_mode_applied": reasoning["applied"],
                    "reasoning_degraded": reasoning["degraded"],
                }
                self._append_dialogue_trace(
                    {**trace_event, "ok": False, "detail": out["detail"], "duration_ms": out["duration_ms"]}
                )
                return out
            if self.fast_dialogue_ack and len(spoken_answer) <= self.dialogue_tts_segment_chars:
                artifact = AudioArtifact(True, provider="text_ack", detail="fast_dialogue_ack")
                tts_ms = 0
            else:
                tts_started = time.perf_counter()
                artifact = self._synthesize_cached(spoken_answer)
                tts_ms = artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
            out = {
                "ok": True,
                "transcript": text,
                "answer": answer,
                "spoken_answer": spoken_answer,
                **{
                    key: navigation[key]
                    for key in ("external_provider", "external_query", "external_sources")
                    if key in navigation
                },
                "audio": str(artifact.path or ""),
                "cached": artifact.cached,
                "provider": artifact.provider,
                "detail": navigation.get("detail") or artifact.detail,
                "model": navigation.get("model") or "reader_navigation",
                "stt_ms": 0,
                "chat_ms": 0,
                "tts_ms": tts_ms,
                "trace": {
                    "intent_ms": intent_ms,
                    "tts_ms": tts_ms,
                    "server_text_total_ms": int((time.perf_counter() - started) * 1000),
                },
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "voice_ok": artifact.ok,
                "laboratory_focus": navigation.get("laboratory_focus") or {},
                "matches": navigation.get("matches") or [],
                "reasoning_mode_requested": reasoning["requested"],
                "reasoning_mode_applied": reasoning["applied"],
                "reasoning_degraded": reasoning["degraded"],
            }
            self._append_dialogue_trace(
                {
                    **trace_event,
                    "ok": True,
                    "detail": str(out.get("detail") or ""),
                    "tts_ok": bool(artifact.ok),
                    "research_provenance": out["detail"] == "external_research_provenance",
                    "duration_ms": out["duration_ms"],
                }
            )
            return out
        assert model_context is not None
        snapshot, history, scope = model_context
        chat_started = time.perf_counter()
        selected_model = model
        if not selected_model and self.profile == "bohemia":
            selected_model = environment_value("FUSION_READER_BOHEMIA_CHAT_MODEL") or ""
        chat_result = self.conversation.ask_dialogue(
            text,
            snapshot=snapshot,
            history=history,
            model=selected_model,
            reasoning_mode=reasoning["applied"],
            profile=self.profile,
            veil=self.veil,
        )
        chat_ms = chat_result.duration_ms or int((time.perf_counter() - chat_started) * 1000)
        if not chat_result.ok:
            out = self._finalize_dialogue_failure(
                started=started,
                transcript=text,
                answer="",
                detail=str(chat_result.detail or "dialogue_failed"),
                model=chat_result.model or self._active_chat_provider_name(),
                provider=self._active_chat_provider_name(),
                stage="chat",
                chat_ms=chat_ms,
                reasoning=reasoning,
                trace_extra={"intent_ms": intent_ms},
            )
            out["reasoning_mode"] = chat_result.reasoning_mode or reasoning["applied"]
            out["reasoning_passes"] = chat_result.reasoning_passes or 1
            self._append_dialogue_trace(
                {
                    **trace_event,
                    "ok": False,
                    "detail": out["detail"],
                    "human_error": str(out.get("human_error") or ""),
                    "chat_provider": self._active_chat_provider_name(),
                    "chat_model": str(out.get("model") or ""),
                    "chat_ms": chat_ms,
                    "tts_provider": str(out.get("provider") or ""),
                    "tts_ok": bool(out.get("voice_ok")),
                    "audio_available": bool(out.get("audio_available")),
                    "duration_ms": out["duration_ms"],
                }
            )
            return out
        check_laboratory_turn()
        full_answer = str(chat_result.answer or "").strip()
        spoken_answer = self._dialogue_spoken_text(full_answer)
        if self.fast_dialogue_ack and len(spoken_answer) <= self.dialogue_tts_segment_chars:
            artifact = AudioArtifact(True, provider="text_ack", detail="fast_dialogue_ack")
            tts_ms = 0
        else:
            tts_started = time.perf_counter()
            artifact = self._synthesize_cached(spoken_answer)
            tts_ms = artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
        check_laboratory_turn()
        if scope is not None:
            self._dialogue_service.remember_laboratory_turn(scope, text, full_answer)
        elif full_answer:
            self._dialogue_service.remember_turn(text, full_answer, dialogue=True)
        out = {
            "ok": True,
            "transcript": text,
            "answer": full_answer,
            "spoken_answer": spoken_answer,
            "audio": str(artifact.path or ""),
            "cached": artifact.cached,
            "provider": artifact.provider,
            "detail": artifact.detail or chat_result.detail,
            "truncated": chat_result.truncated,
            "model": chat_result.model,
            "stt_ms": 0,
            "chat_ms": chat_ms,
            "tts_ms": tts_ms,
            "reasoning_mode": chat_result.reasoning_mode or reasoning["applied"],
            "reasoning_passes": chat_result.reasoning_passes or 1,
            "reasoning_mode_requested": reasoning["requested"],
            "reasoning_mode_applied": reasoning["applied"],
            "reasoning_degraded": reasoning["degraded"],
            "trace": {
                "intent_ms": intent_ms,
                "chat_ms": chat_ms,
                "tts_ms": tts_ms,
                "server_text_total_ms": int((time.perf_counter() - started) * 1000),
            },
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "voice_ok": artifact.ok,
            "audio_available": bool(artifact.ok and artifact.path),
        }
        self._append_dialogue_trace(
            {
                **trace_event,
                "ok": True,
                "detail": str(out.get("detail") or ""),
                "chat_provider": self._active_chat_provider_name(),
                "chat_model": str(out.get("model") or ""),
                "chat_ms": chat_ms,
                "tts_ms": tts_ms,
                "reasoning_passes": out["reasoning_passes"],
                "duration_ms": out["duration_ms"],
                "tts_provider": str(artifact.provider or ""),
                "tts_ok": bool(artifact.ok),
                "audio_available": bool(out.get("audio_available")),
            }
        )
        return out

    def dialogue_turn_audio(
        self,
        path: str | Path,
        mime: str = "",
        model: str = "",
        chunk_index: int | None = None,
        audio_meta: dict | None = None,
    ) -> dict:
        self._prioritize_dialogue()
        started = time.perf_counter()
        audio_path = Path(path)
        audio_meta = audio_meta or {}

        def _meta_int(name: str, default: int = 0) -> int:
            try:
                return max(0, int(float(str(audio_meta.get(name, "") or default))))
            except Exception:
                return default

        def _meta_float(name: str, default: float = 0.0) -> float:
            try:
                return max(0.0, float(str(audio_meta.get(name, "") or default)))
            except Exception:
                return default

        def _meta_text(name: str, default: str = "") -> str:
            return str(audio_meta.get(name, "") or default)[:80]

        audio_trace = {
            "audio_size_bytes": _meta_int("audio_size_bytes", audio_path.stat().st_size if audio_path.exists() else 0),
            "audio_mime": str(mime or "")[:80],
            "capture_ms": _meta_int("capture_ms"),
            "mic_rms": round(_meta_float("mic_rms"), 6),
            "mic_peak": round(_meta_float("mic_peak"), 6),
            "voice_detected": _meta_text("voice_detected") in {"1", "true", "True", "yes", "si", "sí"},
            "cut_reason": _meta_text("cut_reason", "unknown"),
        }
        check_laboratory_turn()
        cancel = turn_cancellation.get()
        if cancel is not None:
            transcript = self.stt.transcribe_file_cancellable(
                path, mime=mime, language=self.voice.language, cancel_event=cancel, request_id=uuid4().hex
            )
        else:
            transcript = self.stt.transcribe_file(path, mime=mime, language=self.voice.language)
        check_laboratory_turn()
        stt_elapsed_ms = int((time.perf_counter() - started) * 1000)
        if not transcript.ok:
            if transcript.detail == "hallucinated_transcript":
                out = {
                    "ok": True,
                    "ignored": True,
                    "transcript": transcript.text,
                    "answer": "",
                    "audio": "",
                    "cached": False,
                    "provider": "text_ack",
                    "detail": transcript.detail,
                    "model": "reader_stt",
                    "stt_provider": transcript.provider,
                    "stt_ms": transcript.duration_ms,
                    "chat_ms": 0,
                    "tts_ms": 0,
                    "trace": {
                        **audio_trace,
                        "stt_ms": transcript.duration_ms,
                        "stt_wall_ms": stt_elapsed_ms,
                        "stt_detail": transcript.detail,
                        "stt_timings": transcript.timings or {},
                        "tts_ms": 0,
                        "server_total_ms": int((time.perf_counter() - started) * 1000),
                    },
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "voice_ok": True,
                }
                self._append_dialogue_trace(
                    {
                        "ts": time.time(),
                        "event": "dialogue_turn_audio",
                        "ok": True,
                        "ignored": True,
                        "detail": transcript.detail,
                        **audio_trace,
                        "stt_provider": transcript.provider,
                        "stt_ms": transcript.duration_ms,
                        "duration_ms": out["duration_ms"],
                    }
                )
                return out
            if transcript.detail in {"empty_transcript", "empty_audio"}:
                spoken_answer = (
                    "No alcancé a escuchar una frase completa. Repetímela un poco más cerca o un poco más lento."
                )
                if self.fast_dialogue_ack:
                    artifact = AudioArtifact(True, provider="text_ack", detail="fast_dialogue_ack")
                    tts_ms = 0
                else:
                    tts_started = time.perf_counter()
                    artifact = self._synthesize_cached(spoken_answer)
                    tts_ms = artifact.duration_ms or int((time.perf_counter() - tts_started) * 1000)
                out = {
                    "ok": True,
                    "transcript": transcript.text,
                    "answer": spoken_answer,
                    "audio": str(artifact.path or ""),
                    "cached": artifact.cached,
                    "provider": artifact.provider,
                    "detail": transcript.detail,
                    "model": "reader_stt",
                    "stt_provider": transcript.provider,
                    "stt_ms": transcript.duration_ms,
                    "chat_ms": 0,
                    "tts_ms": tts_ms,
                    "trace": {
                        **audio_trace,
                        "stt_ms": transcript.duration_ms,
                        "stt_wall_ms": stt_elapsed_ms,
                        "stt_detail": transcript.detail,
                        "stt_timings": transcript.timings or {},
                        "tts_ms": tts_ms,
                        "server_total_ms": int((time.perf_counter() - started) * 1000),
                    },
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "voice_ok": artifact.ok,
                }
                self._append_dialogue_trace(
                    {
                        "ts": time.time(),
                        "event": "dialogue_turn_audio",
                        "ok": True,
                        "detail": transcript.detail,
                        **audio_trace,
                        "stt_provider": transcript.provider,
                        "stt_ms": transcript.duration_ms,
                        "tts_ms": tts_ms,
                        "duration_ms": out["duration_ms"],
                        "tts_ok": bool(artifact.ok),
                    }
                )
                return out
            out = self._finalize_dialogue_failure(
                started=started,
                transcript=str(transcript.text or ""),
                answer="",
                detail=str(transcript.detail or "transcription_failed"),
                model="reader_stt",
                provider="reader_stt",
                stage="stt",
                stt_provider=str(transcript.provider or ""),
                stt_ms=transcript.duration_ms,
                trace_extra={
                    **audio_trace,
                    "stt_ms": transcript.duration_ms,
                    "stt_wall_ms": stt_elapsed_ms,
                    "stt_detail": transcript.detail,
                    "stt_timings": transcript.timings or {},
                    "server_total_ms": int((time.perf_counter() - started) * 1000),
                },
            )
            out["error"] = "transcription_failed"
            self._append_dialogue_trace(
                {
                    "ts": time.time(),
                    "event": "dialogue_turn_audio",
                    "ok": False,
                    "detail": transcript.detail,
                    "error": "transcription_failed",
                    **audio_trace,
                    "human_error": str(out.get("human_error") or ""),
                    "transcript": str(transcript.text or ""),
                    "stt_provider": transcript.provider,
                    "stt_ms": transcript.duration_ms,
                    "tts_provider": str(out.get("provider") or ""),
                    "tts_ok": bool(out.get("voice_ok")),
                    "audio_available": bool(out.get("audio_available")),
                    "duration_ms": out["duration_ms"],
                }
            )
            return out
        after_stt = time.perf_counter()
        out = self.dialogue_turn_text(transcript.text, model=model, chunk_index=chunk_index)
        text_turn_ms = int((time.perf_counter() - after_stt) * 1000)
        out["stt_provider"] = transcript.provider
        out["stt_ms"] = transcript.duration_ms
        trace_value = out.get("trace")
        existing_trace = trace_value if isinstance(trace_value, dict) else {}
        out["trace"] = {
            **existing_trace,
            **audio_trace,
            "stt_ms": transcript.duration_ms,
            "stt_wall_ms": stt_elapsed_ms,
            "stt_timings": transcript.timings or {},
            "text_turn_ms": text_turn_ms,
            "server_total_ms": int((time.perf_counter() - started) * 1000),
        }
        out["duration_ms"] = int((time.perf_counter() - started) * 1000)
        self._append_dialogue_trace(
            {
                "ts": time.time(),
                "event": "dialogue_turn_audio",
                "ok": bool(out.get("ok")),
                "detail": str(out.get("detail") or ""),
                **audio_trace,
                "transcript": str(out.get("transcript") or ""),
                "human_error": str(out.get("human_error") or ""),
                "stt_provider": transcript.provider,
                "stt_ms": transcript.duration_ms,
                "reasoning_mode_requested": str(out.get("reasoning_mode_requested") or ""),
                "reasoning_mode_applied": str(out.get("reasoning_mode_applied") or out.get("reasoning_mode") or ""),
                "reasoning_degraded": bool(out.get("reasoning_degraded")),
                "chat_provider": str(out.get("model") or ""),
                "tts_provider": str(out.get("provider") or ""),
                "tts_ok": bool(out.get("voice_ok", False)),
                "audio_available": bool(out.get("audio_available", False)),
                "duration_ms": out["duration_ms"],
            }
        )
        return out

    def _prioritize_dialogue(self) -> None:
        self._lifecycle_service.prioritize_dialogue()

    def _capture_prefetch_for_shutdown(self) -> tuple[list[ThreadPoolExecutor], list[Future[AudioArtifact]]]:
        with self._prefetch_lock:
            executors = list(dict.fromkeys(self._prefetch_executors + [self._executor]))
            futures = list(self._prefetch_futures.values())
            self._prefetch_futures = {}
            self._prefetch_started = {}
            self._prefetch_future = None
            self._prefetch_index = None
            self._prefetch_started_ts = None
        with self._tts_gate:
            self._prefetch_promoted_keys.clear()
            self._tts_gate.notify_all()
        return executors, futures

    def _rotate_prefetch_executor_locked(self) -> ThreadPoolExecutor | None:
        # Keep only executors that can still own work; never keep an idle history.
        for executor in list(self._prefetch_executors):
            futures = self._prefetch_executor_futures.setdefault(executor, set())
            futures.difference_update(f for f in tuple(futures) if f.done())
            if executor is not self._executor and not futures:
                self._prefetch_executors.remove(executor)
                self._prefetch_executor_futures.pop(executor, None)
        if not self._prefetch_executor_futures[self._executor]:
            return None
        if len(self._prefetch_executors) >= max(2, self.prefetch_workers + 1):
            return None
        old = self._executor
        self._executor = ThreadPoolExecutor(
            max_workers=self.prefetch_workers, thread_name_prefix="fusion-reader-v2-tts"
        )
        self._prefetch_executors.append(self._executor)
        self._prefetch_executor_futures[self._executor] = set()
        return old

    def _clear_prefetch_queue_impl(self) -> None:
        with self._background_work_condition:
            background_open = self._background_work_is_open_locked()
            with self._prefetch_lock:
                tracked_futures = list(self._prefetch_futures.values())
                old_executor = self._rotate_prefetch_executor_locked() if background_open else self._executor
                self._prefetch_futures = {}
                self._prefetch_started = {}
                self._prefetch_future = None
                self._prefetch_index = None
                self._prefetch_started_ts = None
        for future in tracked_futures:
            future.cancel()
        with self._tts_gate:
            self._prefetch_promoted_keys.clear()
            self._tts_gate.notify_all()
        if old_executor is not None:
            old_executor.shutdown(wait=False, cancel_futures=True)

    def _reset_prefetch_queue_impl(self, stale_future: Future[AudioArtifact]) -> None:
        old_executor: ThreadPoolExecutor | None = None
        stale_keys: list[tuple] = []
        stale_futures: list[Future[AudioArtifact]] = []
        with self._background_work_condition:
            background_open = self._background_work_is_open_locked()
            with self._prefetch_lock:
                stale_keys = [key for key, future in self._prefetch_futures.items() if future is stale_future]
                stale_futures = [future for future in self._prefetch_futures.values() if future is stale_future]
                if not background_open:
                    for key in stale_keys:
                        self._prefetch_futures.pop(key, None)
                        self._prefetch_started.pop(key, None)
                    if self._prefetch_future is stale_future:
                        self._prefetch_future = None
                        self._prefetch_index = None
                        self._prefetch_started_ts = None
                else:
                    if self._prefetch_future is not stale_future and not stale_keys:
                        return
                    old_executor = self._rotate_prefetch_executor_locked()
                    for key in stale_keys:
                        self._prefetch_futures.pop(key, None)
                        self._prefetch_started.pop(key, None)
                    self._prefetch_future = None
                    self._prefetch_index = None
                    self._prefetch_started_ts = None
                    self._set_primary_prefetch_locked()
        for future in stale_futures:
            future.cancel()
        if stale_keys:
            with self._tts_gate:
                removed = False
                for key in stale_keys:
                    if key in self._prefetch_promoted_keys:
                        self._prefetch_promoted_keys.discard(key)
                        removed = True
                if removed:
                    self._tts_gate.notify_all()
        if old_executor is not None:
            old_executor.shutdown(wait=False, cancel_futures=True)

    def _clear_prefetch_queue(self) -> None:
        self._lifecycle_service.clear_prefetch_queue()

    def _wait_for_thread(self, thread: threading.Thread | None, *, label: str, deadline: float) -> None:
        self._lifecycle_service.wait_for_thread(thread, label=label, deadline=deadline)

    def shutdown_background_work(self, timeout: float = 10.0) -> dict:
        return self._lifecycle_service.shutdown(timeout)

    @staticmethod
    def _dialogue_spoken_text(answer: str) -> str:
        text = re.sub(r"\[([^\]\n]+)\]\(https?://[^\s)]+\)", r"\1", answer)
        return re.sub(r"(?:[ \t]*\|[ \t]*)?https?://[^\s<>]+", "", text).strip()

    def notes_summary(self) -> dict:
        result = self._notes_service.summary()
        archive = self._legacy_note_source(str(self.session.status().get("doc_id") or ""))
        if archive and self.notes.has_saved_notes(archive[1]):
            result["legacy_archive_available"] = True
        return result

    def list_notes(self, doc_id: str = "", chunk_index: int | None = None, current_only: bool = False) -> dict:
        return self._notes_service.list(doc_id, chunk_index, current_only)

    def _legacy_note_source(self, doc_id: str) -> tuple[Document, str] | None:
        document = self.session.document
        if not document or document.doc_id != doc_id or not self._main_source_path:
            return None
        path = Path(self._main_source_path)
        if (
            self._main_source_type == "file"
            and document.title == path.name
            and re.fullmatch(r"file-[a-f0-9]{24}", doc_id)
        ):
            legacy_id = path.stem
        elif path.parent.name == IMPORTED_TEXTS_DIRECTORY:
            legacy_id = doc_id_for_filename(document.title)
            if path.name not in {f"{doc_id}.txt", f"{legacy_id}.txt"}:
                return None
        else:
            return None
        return (document, legacy_id) if legacy_id != doc_id else None

    @_document_transition
    def list_legacy_notes(self, doc_id: str) -> dict:
        archive = self._legacy_note_source(doc_id)
        if not archive:
            return {"ok": True, "items": []}
        document, legacy_id = archive
        return {"ok": True, "items": self.notes.legacy_notes(legacy_id, doc_id, document.title, document.chunks)}

    @_document_transition
    def copy_legacy_note(self, doc_id: str, note_id: str) -> dict:
        archive = self._legacy_note_source(doc_id)
        if not archive or not note_id:
            return {"ok": False, "error": "legacy_note_document_changed"}
        document, legacy_id = archive
        try:
            self.notes.copy_legacy_note(legacy_id, doc_id, document.title, document.chunks, note_id)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def create_note(self, text: str, chunk_index: int | None = None) -> dict:
        return self._notes_service.create(text, chunk_index)

    def create_laboratory_note(self, text: str) -> dict:
        return self._notes_service.create_laboratory(text)

    def _resolve_note_chunk_index(self, chunk_index: int | None = None) -> int | None:
        return self._notes_service.resolve_chunk_index(chunk_index)

    def update_note(self, note_id: str, text: str, doc_id: str = "") -> dict:
        return self._notes_service.update(note_id, text, doc_id)

    def rename_note(self, note_id: str, label: str, doc_id: str = "") -> dict:
        return self._notes_service.rename(note_id, label, doc_id)

    def delete_note(self, note_id: str, doc_id: str = "") -> dict:
        return self._notes_service.delete(note_id, doc_id)

    def _note_reference(self, note: dict) -> str:
        return self._notes_service.reference(note)

    def _note_saved_answer(self, note: dict, spoken: bool = False) -> str:
        return self._notes_service.saved_answer(note, spoken)

    def _recent_laboratory_quote(self) -> str:
        return self._notes_service.recent_laboratory_quote()

    def _resolve_laboratory_note_text(self, text: str) -> str:
        return self._notes_service.resolve_laboratory_text(text)

    def _recent_laboratory_note_target(self) -> str:
        return self._notes_service.recent_laboratory_target()

    def _is_generic_laboratory_note_text(self, text: str) -> bool:
        return self._notes_service.is_generic_laboratory_text(text)

    def _should_create_laboratory_note(self, text: str) -> bool:
        return self._notes_service.should_create_laboratory(text)

    def _should_route_generic_note_to_laboratory(self, text: str, note_text: str) -> bool:
        return self._notes_service.should_route_generic_to_laboratory(text, note_text)

    def _looks_like_recent_speech_reference(self, text: str) -> bool:
        return self._notes_service.looks_like_recent_speech_reference(text)

    def _looks_like_immediate_speech_reference(self, text: str) -> bool:
        return self._notes_service.looks_like_immediate_speech_reference(text)

    def _is_generic_note_pointer(self, text: str) -> bool:
        return self._notes_service.is_generic_pointer(text)

    def _persist_session_state(self, text: str | None = None, source_path: str = "", source_type: str = "") -> None:
        with self._document_lock:
            self._persistence_service.persist(text, source_path, source_type)

    def _session_preferences(self) -> SessionPreferences:
        return SessionPreferences(
            reasoning_mode=self.reasoning_mode,
            laboratory_mode=self.laboratory_mode,
            profile=self.profile,
            veil=self.veil,
            chat_provider=str(getattr(getattr(self.conversation, "provider", None), "selected", "local") or "local"),
            dictation_assistant=str(getattr(self.dictation_assistant, "selected", "rules") or "rules"),
        )

    def _apply_session_preferences(self, preferences: SessionPreferences) -> None:
        self.reasoning_mode = preferences.reasoning_mode
        self.laboratory_mode = preferences.laboratory_mode
        self.profile = preferences.profile
        self.veil = preferences.veil
        provider = getattr(self.conversation, "provider", None)
        if provider is not None and hasattr(provider, "select"):
            try:
                provider.select(preferences.chat_provider)
            except ValueError:
                provider.select("local")
        try:
            self.dictation_assistant.select(preferences.dictation_assistant)
        except ValueError:
            self.dictation_assistant.select("rules")

    def _set_main_source(self, source_path: str, source_type: str) -> None:
        self._main_source_path = source_path
        self._main_source_type = source_type

    def _read_session_state(self) -> dict:
        return self._persistence_service.read()

    def _restore_session_state(self) -> None:
        self._persistence_service.restore()
        document = self.session.document
        if document:
            document.doc_id = self._restored_file_identity(
                document.doc_id, document.title, document.text, self._main_source_path, self._main_source_type
            )
        for previous_id, record in tuple(self._reference_documents.items()):
            stable_id = self._restored_file_identity(
                previous_id, record["title"], record["text"], record["source_path"], record["source_type"]
            )
            if stable_id != previous_id:
                del self._reference_documents[previous_id]
                if not document or stable_id != document.doc_id:
                    self._reference_documents.setdefault(stable_id, {**record, "doc_id": stable_id})

    def _restored_file_identity(self, doc_id: str, title: str, text: str, source_path: str, source_type: str) -> str:
        if not source_path:
            return doc_id
        path = Path(source_path)
        if source_type == "file" and title == path.name and doc_id == path.stem:
            try:
                return self._library_file_id(path.resolve())
            except (OSError, RuntimeError):
                return self._library_file_id(path.absolute())
        if (
            path.parent.name != IMPORTED_TEXTS_DIRECTORY
            or path.name != f"{doc_id}.txt"
            or doc_id != doc_id_for_filename(title)
        ):
            return doc_id
        raw = ""
        # The raw file is usable only if the conversion still describes this snapshot.
        try:
            with path.open(encoding="utf-8") as handle:
                same_text = handle.read(len(text) + 1) == text
            raw_path = path.with_suffix(".raw.txt")
            if same_text and raw_path.is_file() and raw_path.stat().st_size <= 32 * 1024 * 1024:
                raw = raw_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            pass
        return converted_document_id(doc_id, title, source_type, text, raw)

    def _extract_note_command(self, text: str) -> str:
        clean = " ".join(str(text or "").strip().replace("¿", "").replace("¡", "").split())
        if not clean:
            return ""
        recent_speech_note = self._extract_recent_speech_note(clean)
        if recent_speech_note:
            return recent_speech_note
        prefix = (
            r"(?:(?:hola|por\s+favor|che|ok|okay|bueno|bien|s[ií]|y|adem[áa]s|tambi[ée]n|est[áa]\s+bien)[,.]?\s+)*"
            r"(?:(?:necesito|necesitar[ií]a|quiero|quisiera|me\s+gustar[ií]a|te\s+pido)\s+que\s+)?"
            r"(?:(?:me\s+)?(?:pod[eé]s|podr[ií]as|puedes|puede|podrias|podr[ií]a)\s+)?"
        )
        save_verbs = r"(?:guarda|guard[áa]|guardar|guarde|guardes|gu[áa]rdame|guardame|gu[áa]rdalo|guardalo|gu[áa]rdala|guardala)"
        make_note_verbs = r"(?:hac[eé]|hac[ée]me|hace|hacer|haga|hagas|haz|hazme|crea|cre[áa]|crear|agrega|agreg[áa]|agregar|sum[áa]|suma|sumar|deja|dej[áa]|dejar|dejame|d[eé]jame)"
        note_noun = r"(?:(?:una|la|esta|esa)\s+)?notas?"
        suffix_target = r"(?:eso|esto|lo\s+anterior|esta\s+frase|esta\s+idea|lo\s+que\s+dije|lo\s+que\s+te\s+dije)"
        suffix_patterns = [
            rf"^(.{{8,}}?)\s+(?:{save_verbs}|anota|anot[áa]|anotar|anotame|an[óo]tame)\s+{suffix_target}\s+(?:en|como)\s+(?:una\s+)?notas?\s*[.!?]*$",
            r"^(.{8,}?)\s+(?:gu[áa]rdalo|guardalo|gu[áa]rdala|guardala|an[óo]talo|anotalo|an[óo]tala|anotala)\s+(?:en|como)\s+(?:una\s+)?notas?\s*[.!?]*$",
            rf"^(.{{8,}}?)\s+(?:{save_verbs}|anota|anot[áa]|anotar)\s+{suffix_target}\s*[.!?]*$",
        ]
        for pattern in suffix_patterns:
            match = re.search(pattern, clean, flags=re.IGNORECASE)
            if match:
                return self._clean_note_text(match.group(1))
        patterns = [
            rf"^{prefix}(?:lo\s+que\s+)?(?:quiero|necesito|quisiera|me\s+gustar[ií]a)\s+que\s+guardes\s+(?:es\s+)?(?:lo\s+siguiente\s*)?[:.,-]?\s*(.+)$",
            rf"^{prefix}{make_note_verbs}\s+(?:me\s+)?{note_noun}\s+(?:de\s+|del\s+|sobre\s+|con\s+)?(.+)$",
            rf"^{prefix}{make_note_verbs}\s+(?:otra\s+|una\s+)?notas?\s*[:,-]\s*(.+)$",
            rf"^{prefix}{save_verbs}\s+(?:esto\s+|eso\s+)?como\s+notas?\s*[:,-]?\s*(.+)$",
            rf"^{prefix}{save_verbs}\s+{note_noun}\s+(?:de\s+|del\s+|sobre\s+|con\s+)?(.+)$",
            rf"^{prefix}{save_verbs}\s+(?:esto|eso|esto\s+de|eso\s+de|la|lo|este|esta)\s+(?:de\s+|del\s+|sobre\s+|con\s+)?(.+)$",
            rf"^{prefix}{save_verbs}\s+(?:de\s+|del\s+|sobre\s+|con\s+)(.+)$",
            rf"^{prefix}{save_verbs}\s+(?:tambi[ée]n\s+|adem[áa]s\s+)?(.{{6,}})$",
            rf"^{prefix}(?:pon|pon[eé]|poneme|ponm[eé])\s+(?:esto\s+|eso\s+)?(?:en|como)\s+(?:una\s+)?notas?\s*[:,-]?\s*(.+)$",
            rf"^{prefix}(?:toma|tom[áa]|tomad|tomar|tome|tomes|tomame|t[óo]mame)\s+(?:una\s+)?notas?\s*(?:de\s+|del\s+|sobre\s+|acerca\s+de\s+|con\s+|en\s+notas?\s+del\s+documento\s+(?:que\s+)?(?:vamos\s+a\s+hablar\s+de\s+)?|[:,-]\s*)?(.+)$",
            rf"^{prefix}(?:anota|anot[áa]|anotar|anotame|an[óo]tame)\s*(?:esto\s+|eso\s+)?(?:de\s+|sobre\s+|[:,-]\s*)?(.+)$",
            rf"^{prefix}(?:notas?|apunte|apuntes)\s*[:,-]\s*(.+)$",
        ]
        for pattern in patterns:
            match = re.match(pattern, clean, flags=re.IGNORECASE)
            if match:
                return self._clean_note_text(match.group(1))
        inline_patterns = [
            r"(?:^|[,.]\s*|\bas[ií]\s+que\s+)(?:toma|tom[áa]|tomad|tomar|tome|tomes|tomame|t[óo]mame)\s+(?:una\s+)?notas?\s*(?:de\s+|del\s+|sobre\s+|acerca\s+de\s+|con\s+|[:,-]\s*)?(.+)$",
            rf"(?:^|[,.]\s*|\bas[ií]\s+que\s+){save_verbs}\s+{note_noun}\s+(?:de\s+|del\s+|sobre\s+|con\s+)?(.+)$",
            rf"(?:^|[,.]\s*|\bas[ií]\s+que\s+){make_note_verbs}\s+(?:me\s+)?{note_noun}\s+(?:de\s+|del\s+|sobre\s+|con\s+)?(.+)$",
            rf"(?:^|[,.]\s*|\bas[ií]\s+que\s+){save_verbs}\s+(?:esto|eso|esto\s+de|eso\s+de|la|lo|este|esta)\s+(?:de\s+|del\s+|sobre\s+|con\s+)?(.+)$",
            r"(?:^|[,.]\s*|\bas[ií]\s+que\s+)(?:anota|anot[áa]|anotar|anotame|an[óo]tame)\s*(?:esto\s+|eso\s+)?(?:de\s+|sobre\s+|[:,-]\s*)?(.+)$",
        ]
        for pattern in inline_patterns:
            match = re.search(pattern, clean, flags=re.IGNORECASE)
            if match:
                return self._clean_note_text(match.group(1))
        if self._looks_like_note_request(clean):
            for pattern in (
                r"(?:vamos\s+a\s+hablar|hablemos|estamos\s+hablando)\s+de\s+(.+)$",
                r"notas?\s+(?:del?\s+|sobre\s+|acerca\s+de\s+|con\s+)(.+)$",
            ):
                match = re.search(pattern, clean, flags=re.IGNORECASE)
                if match:
                    return self._clean_note_text(match.group(1))
        return ""

    def _extract_recent_speech_note(self, text: str) -> str:
        clean = " ".join(str(text or "").strip().replace("¿", "").replace("¡", "").split())
        if not clean:
            return ""
        for pattern in (
            r"^\s*tomando\s+a\s+(.+)$",
            r"^\s*tom[ée]\s+nota\s+de\s+(.+)$",
            r"^\s*toma\s+de\s+(.+)$",
        ):
            match = re.match(pattern, clean, flags=re.IGNORECASE)
            if not match:
                continue
            candidate = str(match.group(1) or "").strip(" .,:;-¿?¡!")
            candidate = re.split(r"\.\s+", candidate)[0].strip(" .,:;-¿?¡!")
            if self._looks_like_immediate_speech_reference(candidate):
                return self._clean_note_text(candidate)
        return ""

    def _looks_like_note_request(self, text: str) -> bool:
        clean = " ".join(str(text or "").strip().replace("¿", "").replace("¡", "").split())
        if not clean:
            return False
        has_note_word = re.search(r"\bnotas?\b|\bapuntes?\b", clean, flags=re.IGNORECASE)
        has_note_action = re.search(
            r"\b(?:tomar|toma|tom[áa]|tomad|tome|tomes|guardar|guarda|guard[áa]|guarde|guardes|guardalo|guard[áa]lo|guardala|guard[áa]la|anotar|anota|anot[áa]|pon|pon[eé]|poneme|hac[eé]|haceme|haz|hazme|crea|cre[áa]|agrega|agreg[áa]|suma|sum[áa]|deja|dej[áa]|dejar|dejame|d[eé]jame)\b",
            clean,
            flags=re.IGNORECASE,
        )
        has_save_clause = re.search(
            r"\b(?:quiero|necesito|quisiera|me\s+gustar[ií]a)\s+que\s+guardes\b", clean, flags=re.IGNORECASE
        )
        has_suffix_reference = re.search(
            r"\b(?:guarda|guard[áa]|guardar|guarde|guardes|anota|anot[áa]|anotar)\s+(?:eso|esto|lo\s+anterior|esta\s+frase|esta\s+idea)\s+(?:en|como)\s+(?:una\s+)?notas?\b",
            clean,
            flags=re.IGNORECASE,
        )
        has_followup_save = re.search(
            r"^\s*(?:y\s+|adem[áa]s\s+|tambi[ée]n\s+)*(?:guarda|guard[áa]|guardar|guarde|guardes|gu[áa]rdame|guardame)\s+(?:tambi[ée]n\s+|adem[áa]s\s+)?.{6,}$",
            clean,
            flags=re.IGNORECASE,
        )
        return bool(
            (has_note_word and (has_note_action or has_save_clause)) or has_suffix_reference or has_followup_save
        )

    def _is_stop_dialogue_command(self, text: str) -> bool:
        clean = " ".join(str(text or "").strip().replace("¿", "").replace("¡", "").split()).strip(" .,:;-!?").lower()
        if not clean:
            return False
        return bool(
            re.fullmatch(
                r"(?:det[eé]nte|detente|par[áa]|para|stop|basta|callate|c[áa]llate|silencio|no\s+hables|esper[áa]|espera)(?:\s+por\s+favor)?",
                clean,
                flags=re.IGNORECASE,
            )
        )

    def _clean_note_text(self, text: str) -> str:
        note = str(text or "").strip(" .,:;-¿?¡!")
        cleanup_patterns = [
            r"^(?:en\s+)?notas?\s+del\s+documento\s+(?:que\s+)?(?:vamos\s+a\s+hablar\s+de\s+)?",
            r"^(?:que\s+)?(?:vamos\s+a\s+hablar|hablemos|estamos\s+hablando)\s+de\s+",
            r"^(?:de\s+)?que\s+",
            r"^(?:de\s+)?(?:lo\s+que\s+)?(?:vamos\s+a\s+hablar|hablemos|estamos\s+hablando)\s+",
            r"^(?:acerca|sobre)\s+de\s+",
            r"^(?:por\s+ejemplo|ejemplo)\s*[:,.-]?\s*",
        ]
        for pattern in cleanup_patterns:
            note = re.sub(pattern, "", note, flags=re.IGNORECASE).strip(" .,:;-¿?¡!")
        note = re.sub(r"\s+(?:en|del|para)\s+el\s+bloque\s+\d+\s*$", "", note, flags=re.IGNORECASE).strip(" .,:;-¿?¡!")
        note = re.sub(r"\s+", " ", note).strip()
        return note

    def _record_voice_metric(self, event: str, payload: dict, text: str) -> None:
        try:
            self.metrics.record(
                VoiceMetric(
                    event=event,
                    ok=bool(payload.get("ok")),
                    provider=str(payload.get("provider") or ""),
                    cached=bool(payload.get("cached")),
                    voice=self.voice.voice,
                    language=self.voice.language,
                    ready_ms=int(payload.get("ready_ms") or 0),
                    synthesis_ms=int(payload.get("synthesis_ms") or 0),
                    text_chars=len(text or ""),
                    doc_id=str(payload.get("doc_id") or ""),
                    title=str(payload.get("title") or ""),
                    current=int(payload.get("current") or 0),
                    total=int(payload.get("total") or 0),
                    detail=str(payload.get("detail") or ""),
                )
            )
        except Exception:
            return

    def _play(self, path: Path | None) -> None:
        if not path:
            return
        for cmd in (
            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)],
            ["paplay", str(path)],
            ["aplay", str(path)],
        ):
            try:
                run_owned(cmd, check=False, timeout=300)
                return
            except FileNotFoundError:
                continue
            except Exception:
                continue
