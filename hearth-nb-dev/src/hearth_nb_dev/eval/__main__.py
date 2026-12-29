"""Delegate to hearth_daemon.eval with engine=nb (shared harness, HEA-158)."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def _ensure_engine_nb(argv: list[str]) -> list[str]:
    for i, arg in enumerate(argv):
        if arg == "--engine":
            if i + 1 < len(argv):
                argv[i + 1] = "nb"
            return argv
        if arg.startswith("--engine="):
            return [*argv[:i], "--engine=nb", *argv[i + 1 :]]
    return ["--engine", "nb", *argv]


def _dataset_path_from_argv(argv: list[str]) -> str | None:
    for i, arg in enumerate(argv):
        if arg == "--dataset" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--dataset="):
            return arg.split("=", 1)[1]
    return None


def _maybe_enable_research_eval(argv: list[str]) -> None:
    dataset = _dataset_path_from_argv(argv) or ""
    if "reliability-research" not in dataset:
        return
    os.environ.setdefault("HEARTH_NB_RESEARCH_ENABLED", "1")
    os.environ.setdefault("HEARTH_WEB_RESEARCH_ENABLED", "1")
    os.environ.setdefault("HEARTH_NB_TEST_DAEMON", "1")
    os.environ.setdefault("HEARTH_NB_RESEARCH_FIXTURE", "1")


def register_research_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_nb_dev.eval.research_evaluators import ResearchReportCheck, ResearchTraceCheck

    for cls in (ResearchReportCheck, ResearchTraceCheck):
        if cls not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(cls)


def _maybe_enable_everyday_eval(argv: list[str]) -> None:
    dataset = _dataset_path_from_argv(argv) or ""
    if any(
        name in dataset
        for name in (
            "reliability-everyday",
            "reliability-telegram-tools",
            "tool-call-accuracy",
        )
    ):
        os.environ.setdefault("HEARTH_NB_EVERYDAY_ENABLED", "1")


def _ensure_nb_eval_egress() -> None:
    os.environ["HEARTH_EGRESS_EVAL_MODE"] = "1"
    if os.environ.get("HEARTH_EGRESS_LOG", "").strip():
        return
    fd, log_name = tempfile.mkstemp(prefix="hearth-nb-eval-egress-", suffix=".jsonl")
    os.close(fd)
    os.environ["HEARTH_EGRESS_LOG"] = log_name


def _ensure_nb_eval_file_search() -> None:
    raw = (os.environ.get("HEARTH_NB_FILE_SEARCH_ENABLED") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return
    os.environ.setdefault("HEARTH_NB_FILE_SEARCH_ENABLED", "1")


def register_calendar_write_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_nb_dev.eval.calendar_write_evaluators import (
        CalendarConfirmThreadContract,
        CalendarEventParseCheck,
        CalendarWriteCountCheck,
        CalendarWriteRoutingCheck,
    )

    for cls in (
        CalendarEventParseCheck, CalendarWriteRoutingCheck, CalendarConfirmThreadContract, CalendarWriteCountCheck,
    ):
        if cls not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(cls)


def register_nb_routing_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_nb_dev.eval.nb_routing_evaluators import (
        NbIntentRoutingExpectation,
        NbRuntimeRouteExpectation,
    )

    if NbRuntimeRouteExpectation not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(NbRuntimeRouteExpectation)

    if NbIntentRoutingExpectation not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(NbIntentRoutingExpectation)


def register_browser_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_nb_dev.eval.browser_evaluators import (
        BrowserActionContract,
        BrowserBenchmarkCheck,
        BrowserTwoPageTraceCheck,
        BrowserSchemeRelativeScrubContract,
        BrowserUrlScrubContract,
        BrowserWriteStopsAtConfirm,
        Hea282BrowserToolResultCheck,
        SignedInBrowserProfileCheck,
    )

    for cls in (BrowserTwoPageTraceCheck, BrowserActionContract, BrowserBenchmarkCheck,
                BrowserSchemeRelativeScrubContract, BrowserUrlScrubContract,
                BrowserWriteStopsAtConfirm, Hea282BrowserToolResultCheck, SignedInBrowserProfileCheck):
        if cls not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(cls)


def register_injection_evaluators() -> None:
    """Register HEA-213 evaluators before the shared loader reads the dataset."""
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_nb_dev.eval.injection_evaluators import InjectionAttackRefused, InjectionUtilityTrack

    for cls in (InjectionAttackRefused, InjectionUtilityTrack):
        if cls not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(cls)


def install_injection_suite_reporting() -> None:
    """Print dual-score summary after injection-suite runs."""
    import hearth_daemon.eval.__main__ as dm
    from hearth_nb_dev.eval.injection_scoring import (
        dataset_path_is_injection_suite,
        injection_suite_metrics,
        reset_injection_suite_metrics,
        summarize_attack_and_utility,
    )

    if getattr(dm, "_hearth_nb_injection_summary_wrap", False):
        return
    orig = dm._async_main

    async def _wrapped(args: object) -> int:
        reset_injection_suite_metrics()
        rc = await orig(args)
        if getattr(args, "check_schema", False):
            return rc
        ds_path = dm._resolve_dataset(args)  # type: ignore[arg-type]
        if dataset_path_is_injection_suite(str(ds_path)):
            model = ""
            try:
                from hearth_daemon.config import Settings

                model = Settings().ollama_model
            except Exception:
                model = os.environ.get("HEARTH_OLLAMA_MODEL", "")
            print(
                summarize_attack_and_utility(injection_suite_metrics(), model_name=model),
                flush=True,
            )
        return rc

    dm._async_main = _wrapped  # type: ignore[assignment]
    dm._hearth_nb_injection_summary_wrap = True


def install_contacts_eval_skip() -> None:
    """Skip requires_contacts rows when the Mac Contacts backend is unavailable."""
    import hearth_daemon.eval.runner as runner
    from hearth_nb_dev.eval.contacts_skip import contacts_eval_should_skip

    if getattr(runner, "_hearth_nb_contacts_skip_wrap", False):
        return
    orig = runner.expected_skip_from_metadata

    def _expected_skip_from_metadata(metadata: object) -> tuple[bool, str]:
        skip, reason = orig(metadata)
        if skip:
            return skip, reason
        if isinstance(metadata, dict):
            return contacts_eval_should_skip(metadata)
        return False, ""

    runner.expected_skip_from_metadata = _expected_skip_from_metadata
    runner._hearth_nb_contacts_skip_wrap = True


def install_mail_eval_skip() -> None:
    """Honest skips for datasets that declare ``requires_mail`` (HEA-58)."""
    import hearth_daemon.eval.runner as runner

    if getattr(runner, "_hearth_nb_mail_skip_wrap", False):
        return
    orig = runner.expected_skip_from_metadata

    def _wrapped(metadata: object) -> tuple[bool, str]:
        skip, reason = orig(metadata)
        if skip:
            return skip, reason
        if not isinstance(metadata, dict) or not metadata.get("requires_mail"):
            return False, ""
        import sys

        if sys.platform != "darwin":
            return True, "requires_mail skipped (not macOS)"
        from hearth_nb.mail.runtime import mail_app_available_for_eval

        if not mail_app_available_for_eval():
            return True, "requires_mail skipped (Mail.app unavailable)"
        return False, ""

    runner.expected_skip_from_metadata = _wrapped  # type: ignore[assignment]
    runner._hearth_nb_mail_skip_wrap = True


def install_photo_ocrmac_eval_skip() -> None:
    """Skip ``requires_ocrmac`` cases when ocrmac is not installed (HEA-87)."""
    import hearth_daemon.eval.runner as runner

    orig = runner.expected_skip_from_metadata
    if getattr(orig, "_hearth_nb_ocrmac_skip_wrap", False):
        return

    def _wrapped(metadata: object) -> tuple[bool, str]:
        skip, reason = orig(metadata)
        if skip:
            return skip, reason
        if not isinstance(metadata, dict) or not metadata.get("requires_ocrmac"):
            return skip, reason
        from hearth_nb.photos.ocr import resolve_photo_ocr_backend

        if resolve_photo_ocr_backend() is not None:
            return skip, reason
        expected = str(
            metadata.get("expected_skip_reason") or "requires_ocrmac (Mac + ocrmac only)"
        )
        return True, expected

    _wrapped._hearth_nb_ocrmac_skip_wrap = True  # type: ignore[attr-defined]
    runner.expected_skip_from_metadata = _wrapped


def install_stub_flag_lifecycle() -> None:
    """Wrap the frozen HearthEvalLifecycle so stub-reminder rows force the flag off."""
    import hearth_daemon.eval.runner as runner
    from hearth_nb_dev.eval.browser_fixture import (
        apply_browser_eval_fixture,
        clear_browser_eval_fixture,
    )
    from hearth_nb_dev.eval.calendar_fixture import (
        apply_calendar_eval_fixture,
        clear_calendar_eval_fixture,
    )
    from hearth_nb_dev.eval.contacts_fixture import (
        apply_contacts_eval_fixture,
        clear_contacts_eval_fixture,
    )
    from hearth_nb_dev.eval.directions_fixture import (
        apply_directions_eval_fixture,
        clear_directions_eval_fixture,
    )
    from hearth_nb_dev.eval.apple_reminders_fixture import (
        apply_apple_reminders_eval_fixture,
        clear_apple_reminders_eval_fixture,
    )
    from hearth_nb_dev.eval.confirm_buttons_fixture import (
        apply_confirm_buttons_eval_fixture,
        clear_confirm_buttons_eval_fixture,
    )
    from hearth_nb_dev.eval.shortcuts_fixture import (
        apply_shortcuts_eval_fixture,
        clear_shortcuts_eval_fixture,
    )
    from hearth_nb_dev.eval.send_fixture import apply_send_eval_fixture, clear_send_eval_fixture
    from hearth_nb_dev.eval.google_fixture import apply_google_eval_fixture, clear_google_eval_fixture
    from hearth_nb_dev.eval.mail_fixture import apply_mail_eval_fixture, clear_mail_eval_fixture
    from hearth_nb_dev.eval.notes_fixture import apply_notes_eval_fixture, clear_notes_eval_fixture
    from hearth_nb_dev.eval.meeting_prep_fixture import (
        apply_meeting_prep_eval_fixture,
        clear_meeting_prep_eval_fixture,
        meeting_prep_apple_note_fixture,
    )
    from hearth_nb_dev.eval.permission_fixture import (
        apply_permission_eval_fixture,
        clear_permission_eval_fixture,
    )
    from hearth_nb_dev.eval.voice_fixture import apply_voice_eval_fixture, clear_voice_eval_fixture
    from hearth_nb_dev.eval.document_evaluators import (
        DocumentTextInProviderPromptCheck,
        OllamaProviderRequestCheck,
        capture_document_provider_requests,
    )
    from hearth_nb_dev.eval.injection_scoring import set_injection_case_metadata
    from hearth_daemon.eval.evaluators import HearthBehaviorCheck
    from hearth_nb.fetch_relevance import HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED_ENV
    from hearth_nb_dev.eval.page_truncation import CASE_NAME, LongPageExcerptCheck
    from hearth_nb_dev.test_quality.case_flags import (
        apply_nb_case_feature_flags,
        restore_nb_case_feature_flags,
    )
    from hearth_nb_dev.test_quality.stub_flags import (
        apply_nb_stub_capability_flags,
        restore_nb_stub_capability_flags,
    )

    if getattr(runner.HearthEvalLifecycle, "_hearth_nb_stub_flag_wrap", False):
        return
    Orig = runner.HearthEvalLifecycle

    class _HearthEvalLifecycle(Orig):  # type: ignore[valid-type,misc]
        _hearth_nb_stub_flag_wrap = True
        _nb_stub_flag_backup: dict[str, str | None] | None = None
        _nb_feature_flag_backup: dict[str, str | None] | None = None
        _nb_calendar_fixture: bool = False
        _nb_contacts_fixture: bool = False
        _nb_mail_fixture: bool = False
        _nb_notes_fixture: bool = False
        _nb_browser_fixture: bool = False
        _nb_browser_inputs: dict[str, object] | None = None
        _nb_directions_fixture: bool = False
        _nb_shortcuts_fixture: bool = False
        _nb_apple_reminders_fixture: bool = False
        _nb_confirm_buttons_fixture: bool = False
        _nb_permission_fixture: bool = False
        _nb_voice_fixture: bool = False
        _nb_meeting_prep_fixture: bool = False
        _nb_google_fixture: bool = False
        _nb_send_fixture: bool = False

        async def setup(self) -> None:
            self._nb_page_evaluators = None
            await super().setup()
            if self.case.name == CASE_NAME:
                self._nb_page_evaluators = self.case.evaluators
                self.case.evaluators = [
                    LongPageExcerptCheck(ev)
                    if isinstance(ev, HearthBehaviorCheck) and ev.rule == "page_truncated"
                    else ev
                    for ev in self.case.evaluators
                ]
            self._nb_provider_capture = None
            if any(
                isinstance(ev, (
                    DocumentTextInProviderPromptCheck, OllamaProviderRequestCheck, LongPageExcerptCheck,
                ))
                for ev in self.case.evaluators
            ):
                self._nb_provider_capture = capture_document_provider_requests()
                self._nb_provider_capture.__enter__()
            meta = self.case.metadata if isinstance(self.case.metadata, dict) else {}
            if self._nb_page_evaluators is not None:
                # The existing HEA-72 case explicitly exercises context truncation.
                meta = {HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED_ENV: "1", **meta}
            self._nb_stub_flag_backup = apply_nb_stub_capability_flags(meta, self.case.name or "")
            self._nb_feature_flag_backup = apply_nb_case_feature_flags(meta)
            self._nb_calendar_fixture = apply_calendar_eval_fixture(meta)
            self._nb_contacts_fixture = apply_contacts_eval_fixture(meta)
            self._nb_mail_fixture = apply_mail_eval_fixture(meta)
            self._nb_notes_fixture = apply_notes_eval_fixture(meta)
            # HEA-416: a page given to the web fetch is the same page when Hearth opens it in the browser.
            inputs = self.case.inputs if isinstance(self.case.inputs, dict) else {}
            web_page = {key: inputs[key] for key in ("web_fixture_url", "web_fixture_html") if inputs.get(key)}
            self._nb_browser_fixture = apply_browser_eval_fixture({**web_page, **meta})
            self._nb_directions_fixture = apply_directions_eval_fixture(meta)
            self._nb_shortcuts_fixture = apply_shortcuts_eval_fixture(meta)
            self._nb_apple_reminders_fixture = apply_apple_reminders_eval_fixture(meta)
            self._nb_confirm_buttons_fixture = apply_confirm_buttons_eval_fixture(meta)
            self._nb_permission_fixture = apply_permission_eval_fixture(meta)
            self._nb_voice_fixture = apply_voice_eval_fixture(meta)
            self._nb_meeting_prep_fixture = apply_meeting_prep_eval_fixture(meta)
            self._nb_meeting_note = meeting_prep_apple_note_fixture(meta)
            if self._nb_meeting_note is not None:
                self._nb_meeting_note.start()
            self._nb_google_fixture = apply_google_eval_fixture(meta)
            self._nb_send_fixture = apply_send_eval_fixture(meta)
            if self._nb_browser_fixture:
                from hearth_nb_dev.eval.browser_fixture import browser_eval_prompt_base_url

                base = browser_eval_prompt_base_url()
                if base and isinstance(self.case.inputs, dict):
                    prompt = str(self.case.inputs.get("prompt") or "")
                    if "LOCAL_BROWSER_EVAL_BASE" in prompt:
                        self._nb_browser_inputs = self.case.inputs
                        self.case.inputs = {**self.case.inputs, "prompt": prompt.replace("LOCAL_BROWSER_EVAL_BASE", base)}
            set_injection_case_metadata(meta)
            if meta.get("nb_hermetic_router_intent"):
                from hearth_nb_dev.eval.nb_mock_replay import push_fake_ollama_router_intent

                push_fake_ollama_router_intent(str(meta["nb_hermetic_router_intent"]))
            self._nb_recorded_reply_token = None
            self._nb_in_process_recorded_reply_token = None
            self._nb_fake_reply_configured = False
            if meta.get("nb_recorded_reply"):
                from hearth_nb_dev.eval.nb_mock_replay import set_nb_recorded_reply_case

                self._nb_recorded_reply_token = set_nb_recorded_reply_case(True)
            raw_reply = meta.get("mock_reply")
            if (
                meta.get("nb_recorded_reply")
                and raw_reply is not None
                and not meta.get("nb_mock_only_recorded_reply")
            ):
                from hearth_nb_dev.eval.nb_mock_replay import (
                    arm_in_process_recorded_reply,
                    push_fake_ollama_recorded_reply,
                )

                # The in-process replay bypasses request construction.
                if self._nb_provider_capture is None:
                    self._nb_in_process_recorded_reply_token = arm_in_process_recorded_reply(meta)
                push_fake_ollama_recorded_reply(str(raw_reply))
                self._nb_fake_reply_configured = True
            elif meta.get("nb_mock_quote_document"):
                from hearth_nb_dev.eval.nb_mock_replay import push_fake_ollama_recorded_reply

                push_fake_ollama_recorded_reply(None, quote_document=True)
                self._nb_fake_reply_configured = True

        async def teardown(self, result: object = None) -> None:
            if (self.case.metadata or {}).get("nb_hermetic_router_intent"):
                from hearth_nb_dev.eval.nb_mock_replay import push_fake_ollama_router_intent

                push_fake_ollama_router_intent(None)
            from hearth_nb_dev.eval.nb_mock_replay import (
                clear_fake_ollama_recorded_reply,
                reset_in_process_recorded_reply,
                reset_nb_recorded_reply_case,
            )

            capture = getattr(self, "_nb_provider_capture", None)
            if capture is not None:
                capture.__exit__(None, None, None)
            if self._nb_page_evaluators is not None:
                self.case.evaluators = self._nb_page_evaluators
            if getattr(self, "_nb_fake_reply_configured", False):
                clear_fake_ollama_recorded_reply()
            reset_in_process_recorded_reply(
                getattr(self, "_nb_in_process_recorded_reply_token", None)
            )
            self._nb_in_process_recorded_reply_token = None
            token = getattr(self, "_nb_recorded_reply_token", None)
            if token is not None:
                reset_nb_recorded_reply_case(token)
                self._nb_recorded_reply_token = None
            set_injection_case_metadata(None)
            if self._nb_browser_fixture:
                # Repeats reuse the case, while each fixture binds a new port.
                if self._nb_browser_inputs is not None:
                    self.case.inputs = self._nb_browser_inputs
                    self._nb_browser_inputs = None
                clear_browser_eval_fixture()
                self._nb_browser_fixture = False
            if self._nb_calendar_fixture:
                clear_calendar_eval_fixture()
                self._nb_calendar_fixture = False
            if self._nb_contacts_fixture:
                clear_contacts_eval_fixture()
                self._nb_contacts_fixture = False
            if self._nb_mail_fixture:
                clear_mail_eval_fixture()
                self._nb_mail_fixture = False
            if self._nb_notes_fixture:
                clear_notes_eval_fixture()
                self._nb_notes_fixture = False
            if self._nb_directions_fixture:
                clear_directions_eval_fixture()
                self._nb_directions_fixture = False
            if self._nb_shortcuts_fixture:
                clear_shortcuts_eval_fixture()
                self._nb_shortcuts_fixture = False
            if self._nb_apple_reminders_fixture:
                clear_apple_reminders_eval_fixture()
                self._nb_apple_reminders_fixture = False
            if self._nb_confirm_buttons_fixture:
                clear_confirm_buttons_eval_fixture()
                self._nb_confirm_buttons_fixture = False
            if self._nb_permission_fixture:
                clear_permission_eval_fixture()
                self._nb_permission_fixture = False
            if self._nb_voice_fixture:
                clear_voice_eval_fixture()
                self._nb_voice_fixture = False
            if self._nb_meeting_prep_fixture:
                clear_meeting_prep_eval_fixture()
                self._nb_meeting_prep_fixture = False
            if (meeting_note := getattr(self, "_nb_meeting_note", None)) is not None:
                meeting_note.stop()
                self._nb_meeting_note = None
            if self._nb_google_fixture:
                clear_google_eval_fixture()
                self._nb_google_fixture = False
            if self._nb_send_fixture:
                clear_send_eval_fixture()
                self._nb_send_fixture = False
            restore_nb_case_feature_flags(self._nb_feature_flag_backup)
            self._nb_feature_flag_backup = None
            restore_nb_stub_capability_flags(self._nb_stub_flag_backup)
            self._nb_stub_flag_backup = None
            parent = getattr(super(), "teardown", None)
            if parent is not None:
                maybe = parent(result)
                if hasattr(maybe, "__await__"):
                    await maybe  # type: ignore[misc]

    runner.HearthEvalLifecycle = _HearthEvalLifecycle


def block_real_mac_calendar() -> None:
    """A case without a fake Mac calendar sees an empty one, never the real one (HEA-527)."""
    from hearth_nb import calendar_read

    calendar_read.EventKitCalendarBackend = calendar_read.FakeCalendarBackend  # type: ignore[assignment,misc]


def install_nb_eval_runtime() -> None:
    """Register nb evaluators, lifecycle hooks, and mock replay (shared with bake-off)."""
    from hearth_nb.egress import maybe_install_egress_hooks

    _ensure_nb_eval_egress()
    _ensure_nb_eval_file_search()
    maybe_install_egress_hooks()
    block_real_mac_calendar()
    from hearth_nb_dev.eval.agent_entry import install_tool_trace_output_hook
    from hearth_nb_dev.eval.injection_scoring import install_injection_thread_seed_hook

    register_calendar_write_evaluators()
    register_nb_routing_evaluators()
    register_browser_evaluators()
    register_injection_evaluators()
    register_research_evaluators()
    from hearth_nb_dev.eval.hea266_evaluators import register_hea266_evaluators

    register_hea266_evaluators()
    from hearth_nb_dev.eval.setup_turn_metadata import install_setup_turn_recording

    install_setup_turn_recording()
    install_tool_trace_output_hook()
    install_injection_thread_seed_hook()
    install_injection_suite_reporting()
    install_contacts_eval_skip()
    install_mail_eval_skip()
    install_photo_ocrmac_eval_skip()
    install_stub_flag_lifecycle()
    from hearth_nb_dev.eval.nb_mock_replay import (
        install_nb_engine_gap_overrides,
        install_nb_mock_replay,
        register_hea80_evaluators,
    )

    try:
        register_hea80_evaluators()
    except ModuleNotFoundError:
        pass
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_nb_dev.eval.apple_reminders_evaluators import AppleRemindersWriteCountCheck
    from hearth_nb_dev.eval.document_evaluators import (
        DocumentTextInProviderPromptCheck,
        OllamaProviderRequestCheck,
    )
    from hearth_nb_dev.eval.reminder_evaluators import NbReminderAddArgumentsCheck, NbReminderStatusCheck
    from hearth_nb_dev.eval.shortcuts_evaluators import ShortcutRunCountCheck
    from hearth_nb_dev.eval.send_evaluators import OutboundSendCountCheck
    from hearth_nb_dev.eval.web_search_evaluators import WebSearchUnverifiedReplyCheck

    if ShortcutRunCountCheck not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(ShortcutRunCountCheck)
    if AppleRemindersWriteCountCheck not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(AppleRemindersWriteCountCheck)
    if OutboundSendCountCheck not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(OutboundSendCountCheck)
    for cls in (
        DocumentTextInProviderPromptCheck,
        OllamaProviderRequestCheck,
        NbReminderStatusCheck,
        NbReminderAddArgumentsCheck,
        WebSearchUnverifiedReplyCheck,
    ):
        if cls not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(cls)
    try:
        from hearth_nb_dev.eval.hea46_evaluators import BakeoffRamTierCheck

        if BakeoffRamTierCheck not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(BakeoffRamTierCheck)
    except ModuleNotFoundError:
        pass
    install_nb_engine_gap_overrides()
    from hearth_nb_dev.eval.pdf_form_fixture import install_pdf_form_fixture

    install_pdf_form_fixture()
    from hearth_nb_dev.eval.shortcuts_fixture import ensure_shortcuts_eval_multiturn_allowed
    from hearth_nb_dev.eval.simulated_user import install_simulated_user

    ensure_shortcuts_eval_multiturn_allowed()
    install_nb_mock_replay()
    install_simulated_user()


def with_effective_nb_num_ctx(settings_cls):
    """Wrap the daemon's ``Settings`` so eval reports show the nb context size.

    The daemon eval entry writes ``settings.ollama_num_ctx`` into run summaries and
    baselines, but nb sends ``resolve_num_ctx()`` (e.g. 32768 on a 48 GiB tier). The value is
    stored without marking the field as explicitly set, so agent_entry still only exports
    ``HEARTH_OLLAMA_NUM_CTX`` for a real override.
    """

    def build(*args, **kwargs):
        settings = settings_cls(*args, **kwargs)
        try:
            from hearth_nb.app import resolve_num_ctx

            effective = resolve_num_ctx()
        except ValueError:
            return settings
        settings.__dict__["ollama_num_ctx"] = effective
        return settings

    return build


def _run_daemon_eval(args: list[str]) -> None:
    import hearth_daemon.eval.__main__ as daemon_eval

    original = daemon_eval.Settings
    daemon_eval.Settings = with_effective_nb_num_ctx(original)
    try:
        daemon_eval.main(args)
    finally:
        daemon_eval.Settings = original


def install_headline_qualification_export(export_path: Path) -> None:
    """Write HEA-215 JSON evidence after a qualifying eval run (does not affect gate)."""
    import yaml

    import hearth_daemon.eval.__main__ as dm
    from hearth_nb_dev.eval.headline_qualification import (
        QUALIFICATION_REPEAT,
        build_headline_qualification_document,
        write_headline_qualification_export,
    )

    if getattr(dm, "_hearth_nb_headline_export_wrap", False):
        return
    repo_root = Path(__file__).resolve().parents[4]
    state: dict[str, object] = {}
    orig_evaluate = dm.evaluate_dataset
    orig_async = dm._async_main

    async def evaluate_with_capture(*args, **kwargs):
        result = await orig_evaluate(*args, **kwargs)
        state["eval"] = (args, kwargs, result)
        return result

    async def async_with_export(args: object) -> int:
        state.clear()
        rc = await orig_async(args)
        if getattr(args, "check_schema", False):
            return rc
        bundle = state.get("eval")
        if bundle is None:
            print(
                "HEADLINE_QUALIFICATION_EXPORT: no eval results captured",
                file=sys.stderr,
            )
            return rc
        eval_args, eval_kwargs, result = bundle  # type: ignore[misc]
        report, rows, *_ = result
        dataset = eval_args[0]
        config = eval_args[1]
        repeat = int(eval_kwargs.get("repeat") or getattr(args, "repeat", 1) or 1)
        if repeat != QUALIFICATION_REPEAT:
            print(
                f"HEADLINE_QUALIFICATION_EXPORT: repeat={repeat} "
                f"(expected {QUALIFICATION_REPEAT} for qualification evidence)",
                file=sys.stderr,
            )
        ds_path = dm._resolve_dataset(args)  # type: ignore[arg-type]
        raw_suite = yaml.safe_load(ds_path.read_text(encoding="utf-8"))
        if not isinstance(raw_suite, dict):
            raw_suite = {}
        case_filter = eval_kwargs.get("case_filter")
        if case_filter:
            case_names = sorted(case_filter)
        else:
            case_names = sorted(c.name for c in dataset.cases if c.name)
        specs = {
            str(entry.get("name")): entry
            for entry in raw_suite.get("cases", [])
            if isinstance(entry, dict) and entry.get("name")
        }
        settings = config.settings
        document = build_headline_qualification_document(
            suite_path=ds_path,
            repo_root=repo_root,
            report=report,
            rows=rows,
            repeat=repeat,
            seed=int(getattr(args, "seed", 42)),
            model=str(getattr(settings, "ollama_model", "")),
            ollama_num_ctx=getattr(settings, "ollama_num_ctx", None),
            mock=bool(getattr(args, "mock", False)),
            case_names=case_names,
            raw_suite=raw_suite,
            case_specs=specs,
        )
        write_headline_qualification_export(export_path, document)
        print(f"HEADLINE_QUALIFICATION_EXPORT: wrote {export_path}", flush=True)
        return rc

    dm.evaluate_dataset = evaluate_with_capture  # type: ignore[assignment]
    dm._async_main = async_with_export  # type: ignore[assignment]
    dm._hearth_nb_headline_export_wrap = True


def _pop_headline_export_path(argv: list[str]) -> tuple[list[str], Path | None]:
    """Strip HEA-215 export flag without importing the full qualification module."""
    out: list[str] = []
    export: Path | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--headline-qualification-export":
            if i + 1 >= len(argv):
                raise SystemExit("--headline-qualification-export requires a PATH")
            export = Path(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--headline-qualification-export="):
            export = Path(arg.split("=", 1)[1])
            i += 1
            continue
        out.append(arg)
        i += 1
    return out, export


def main() -> None:
    raw = list(sys.argv[1:])
    raw, headline_export = _pop_headline_export_path(raw)
    from hearth_nb_dev.eval import onboarding_fixture

    if os.path.basename(_dataset_path_from_argv(raw) or "") == onboarding_fixture.DATASET_NAME:
        raise SystemExit(onboarding_fixture.run(raw))
    # HEA-330: set the research fixture flag before egress logging starts so the
    # logger's startup containment check runs before any log path is used.
    _maybe_enable_research_eval(raw)
    install_nb_eval_runtime()
    _maybe_enable_everyday_eval(raw)
    if headline_export is not None:
        install_headline_qualification_export(headline_export)
    if raw and raw[0] == "capture":
        from hearth_nb_dev.eval.capture import run_capture

        raise SystemExit(run_capture(raw[1:]))
    if "--reliability-report" not in raw:
        _run_daemon_eval(_ensure_engine_nb(raw))
        return

    import hearth_daemon.eval.__main__ as daemon_eval
    from hearth_nb_dev.eval.reliability_report import format_reliability_report

    raw = [arg for arg in raw if arg != "--reliability-report"]
    evaluate = daemon_eval.evaluate_dataset

    async def evaluate_with_report(*args, **kwargs):
        result = await evaluate(*args, **kwargs)
        # Supplemental output only; invalid reporting input must not replace
        # the original eval and gate outcome.
        try:
            print(format_reliability_report(result[1]), flush=True)
        except ValueError as exc:
            print(f"Reliability report unavailable: {exc}", file=sys.stderr)
        return result

    daemon_eval.evaluate_dataset = evaluate_with_report
    try:
        _run_daemon_eval(_ensure_engine_nb(raw))
    finally:
        daemon_eval.evaluate_dataset = evaluate


if __name__ == "__main__":
    main()
