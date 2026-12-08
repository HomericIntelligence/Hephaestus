"""Tests for Claude invocation helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hephaestus.agents.claude_invoke import (
    describe_claude_failure,
    detect_model_usage_cap,
    detect_server_overload,
    format_called_process_error,
)
from hephaestus.agents.execution_policy import SessionLifecycle

# The exact model-cap phrasing observed in output2.log (2026-07-03). Unlike a
# session-limit 429 it carries NO reset time — the remediation is a model
# switch, not a wait (#1793).
MODEL_CAP_MESSAGE = (
    "You've reached your Fable 5 limit. "
    "Run /usage-credits to continue or switch models with /model."
)


class TestDetectModelUsageCap:
    """Tests for the model-specific usage-cap classifier (#1793)."""

    def test_production_phrasing(self) -> None:
        """The exact envelope text from the 2026-07-03 loop run is detected."""
        assert detect_model_usage_cap(MODEL_CAP_MESSAGE) is True

    def test_other_model_name(self) -> None:
        """The regex generalizes to any model tier name, not just Fable."""
        assert detect_model_usage_cap("You've reached your Opus 4.8 limit.") is True

    def test_phrase_signals_alone(self) -> None:
        """Each remediation-hint phrase is an independent signal."""
        assert detect_model_usage_cap("Run /usage-credits to continue") is True
        assert detect_model_usage_cap("switch models with /model") is True

    def test_session_limit_not_matched(self) -> None:
        """Session-limit phrasings stay owned by detect_session_limit (wait path)."""
        assert (
            detect_model_usage_cap(
                "You've hit your session limit · resets 12:30pm (America/Los_Angeles)"
            )
            is False
        )
        assert detect_model_usage_cap("You've reached your session limit") is False

    def test_usage_cap_not_matched(self) -> None:
        """Generic usage-cap phrasings stay owned by detect_claude_usage_cap."""
        assert (
            detect_model_usage_cap(
                "You're out of extra usage · resets May 8, 5pm (America/Los_Angeles)"
            )
            is False
        )
        assert detect_model_usage_cap("You've reached your usage limit") is False

    def test_scans_multiple_streams(self) -> None:
        """Detection spans both stderr and stdout streams."""
        assert detect_model_usage_cap("clean stderr", MODEL_CAP_MESSAGE) is True

    def test_empty_and_no_streams(self) -> None:
        """Empty or absent streams are skipped without error."""
        assert detect_model_usage_cap("", "") is False
        assert detect_model_usage_cap() is False

    def test_model_cap_has_no_reset_epoch(self) -> None:
        """Documents WHY fallback (not wait): the message yields no reset epoch."""
        from hephaestus.git.gh.rate_limit import resolve_quota_reset_epoch

        assert resolve_quota_reset_epoch(MODEL_CAP_MESSAGE) is None


class TestDetectServerOverload:
    """Tests for the transient server-overload classifier (#1374)."""

    def test_529_overloaded_api_error(self) -> None:
        """The exact phrasing from output.log L30/L414 is retryable."""
        assert detect_server_overload("Claude failed: API Error: 529 Overloaded") is True

    def test_overloaded_word_alone(self) -> None:
        """A bare ``Overloaded`` token is recognized."""
        assert detect_server_overload("", "the service is Overloaded right now") is True

    def test_overloaded_error_json(self) -> None:
        """The Anthropic ``overloaded_error`` JSON payload is recognized."""
        assert detect_server_overload('{"error":{"type":"overloaded_error"}}') is True

    def test_5xx_statuses_retryable(self) -> None:
        """Generic 5xx overload statuses are retryable."""
        assert detect_server_overload("API Error: 503 Service Unavailable") is True
        assert detect_server_overload("status code: 502 Bad Gateway") is True
        assert detect_server_overload("status 504") is True
        assert detect_server_overload("API Error: 500 Internal Server Error") is True

    def test_scans_multiple_streams(self) -> None:
        """Detection spans both stderr and stdout streams."""
        assert detect_server_overload("clean stderr", "API Error: 529 Overloaded") is True

    def test_quota_429_not_overload(self) -> None:
        """A 429 quota cap is NOT an overload (handled by scan_quota_reset)."""
        assert detect_server_overload("API Error: 429 rate limit exceeded") is False

    def test_fatal_4xx_not_overload(self) -> None:
        """Genuinely fatal client errors stay fatal — no over-broad retry."""
        assert detect_server_overload("API Error: 400 Bad Request") is False
        assert detect_server_overload("API Error: 401 Unauthorized") is False

    def test_unrelated_529_digits_not_matched(self) -> None:
        """A bare ``529`` without an error/status context is not matched."""
        assert detect_server_overload("processed 529 files successfully") is False

    def test_empty_and_none_streams(self) -> None:
        """Empty or falsy streams are skipped without error."""
        assert detect_server_overload("", "") is False
        assert detect_server_overload() is False


class TestRaiseForErrorEnvelope:
    """Tests for the central is_error JSON envelope guard (#1528 follow-up)."""

    def test_429_envelope_raises_usage_cap_with_reset(self) -> None:
        """A 429 envelope raises ClaudeUsageCapError carrying the reset epoch."""
        import json

        from hephaestus.agents.claude_invoke import raise_for_error_envelope
        from hephaestus.git.gh.client import ClaudeUsageCapError

        stdout = json.dumps(
            {
                "is_error": True,
                "api_error_status": 429,
                "result": "You've hit your session limit · resets 5pm (America/Los_Angeles)",
            }
        )
        with pytest.raises(ClaudeUsageCapError) as exc:
            raise_for_error_envelope(stdout)
        assert exc.value.reset_epoch is not None and exc.value.reset_epoch > 0

    def test_non_quota_error_envelope_raises_runtime_error(self) -> None:
        """A non-quota is_error envelope raises a plain RuntimeError."""
        import json

        from hephaestus.agents.claude_invoke import raise_for_error_envelope
        from hephaestus.git.gh.client import ClaudeUsageCapError

        stdout = json.dumps({"is_error": True, "result": "tool execution failed"})
        with pytest.raises(RuntimeError) as exc:
            raise_for_error_envelope(stdout)
        assert not isinstance(exc.value, ClaudeUsageCapError)

    def test_success_envelope_does_not_raise(self) -> None:
        """A normal (is_error absent/false) result is left untouched."""
        import json

        from hephaestus.agents.claude_invoke import raise_for_error_envelope

        raise_for_error_envelope(json.dumps({"result": "Grade: A\nVerdict: GO"}))
        raise_for_error_envelope(json.dumps({"is_error": False, "result": "ok"}))

    def test_non_json_stdout_does_not_raise(self) -> None:
        """Plain-text or empty stdout is ignored (not every caller uses json)."""
        from hephaestus.agents.claude_invoke import raise_for_error_envelope

        raise_for_error_envelope("just some prose")
        raise_for_error_envelope("")

    def test_prompt_too_long_envelope_raises_distinct_error(self) -> None:
        """A 'Prompt is too long' envelope raises PromptTooLongError, not RuntimeError (#1847)."""
        import json

        from hephaestus.agents.claude_invoke import raise_for_error_envelope
        from hephaestus.git.gh.client import ClaudeUsageCapError, PromptTooLongError

        stdout = json.dumps({"is_error": True, "result": "Prompt is too long"})
        with pytest.raises(PromptTooLongError):
            raise_for_error_envelope(stdout)

        # Also confirm it's not misclassified as a quota cap.
        try:
            raise_for_error_envelope(stdout)
        except PromptTooLongError as exc:
            assert not isinstance(exc, ClaudeUsageCapError)


class TestFormatCalledProcessError:
    """Edge cases for the bounded stdout/stderr formatter (#1799)."""

    @staticmethod
    def _error(
        output: str | bytes | None = None, stderr: str | bytes | None = None
    ) -> subprocess.CalledProcessError:
        return subprocess.CalledProcessError(
            returncode=1, cmd=["claude", "-p"], output=output, stderr=stderr
        )

    def test_bytes_streams_are_decoded(self) -> None:
        """Bytes stdout/stderr (non-text subprocess mode) decode into the message."""
        err = self._error(stderr=b"boom stderr", output=b"boom stdout")
        detail = format_called_process_error(err)
        assert "stderr='boom stderr'" in detail
        assert "stdout='boom stdout'" in detail

    def test_invalid_utf8_bytes_are_replaced_not_raised(self) -> None:
        """Undecodable bytes degrade via errors='replace' instead of raising."""
        err = self._error(stderr=b"\xff\xfe bad")
        detail = format_called_process_error(err)
        assert "stderr=" in detail
        assert "�" in detail

    def test_truncates_beyond_500_chars(self) -> None:
        """Each stream is bounded at 500 chars plus an explicit truncation marker."""
        err = self._error(stderr="x" * 501)
        detail = format_called_process_error(err)
        assert "x" * 500 + "... [truncated]" in detail
        assert "x" * 501 not in detail

    def test_exactly_500_chars_is_not_truncated(self) -> None:
        err = self._error(stderr="y" * 500)
        detail = format_called_process_error(err)
        assert "y" * 500 in detail
        assert "[truncated]" not in detail

    def test_stdout_only_when_stderr_absent(self) -> None:
        """With no stderr, stdout still surfaces (some CLIs report errors there)."""
        err = self._error(output="only stdout detail")
        detail = format_called_process_error(err)
        assert "stdout='only stdout detail'" in detail
        assert "stderr=" not in detail

    def test_no_streams_falls_back_to_str(self) -> None:
        err = self._error()
        assert format_called_process_error(err) == str(err)

    def test_custom_max_chars(self) -> None:
        err = self._error(stderr="abcdef")
        detail = format_called_process_error(err, max_chars=3)
        assert "abc... [truncated]" in detail


class TestDescribeClaudeFailure:
    """Dispatch helper shared by the advise/implementer/post-merge call sites."""

    def test_called_process_error_gets_stream_detail(self) -> None:
        err = subprocess.CalledProcessError(
            returncode=1, cmd=["claude"], stderr="No conversation found"
        )
        detail = describe_claude_failure(err)
        assert detail == format_called_process_error(err)
        assert "No conversation found" in detail

    def test_other_exceptions_fall_back_to_str(self) -> None:
        assert describe_claude_failure(TimeoutError("too slow")) == "too slow"


@pytest.mark.parametrize("cached", [False, True])
def test_model_cap_without_explicit_fallback_does_not_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cached: bool,
) -> None:
    """A quota cap cannot choose another model without an explicit fallback."""
    from hephaestus.agents import claude_invoke

    seen: list[str] = []

    def attempt(**kwargs: object) -> tuple[str, str]:
        seen.append(str(kwargs["model"]))
        raise subprocess.CalledProcessError(1, ["claude"], stderr=MODEL_CAP_MESSAGE)

    monkeypatch.setattr(claude_invoke, "_invoke_claude_once", attempt)
    monkeypatch.setattr(claude_invoke, "is_model_capped", lambda _: cached)
    with pytest.raises(subprocess.CalledProcessError):
        claude_invoke.invoke_claude_with_session(
            repo="Repo", issue=1, agent="implementer", prompt="Work", model="MyModel", cwd=tmp_path
        )
    assert seen == ["MyModel"]


@pytest.mark.parametrize(
    "lifecycle",
    [
        "start-new",
        "resume-required",
        SessionLifecycle.START_NEW.value,
        SessionLifecycle.RESUME_REQUIRED.value,
    ],
)
def test_durable_review_never_changes_its_recorded_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lifecycle: str
) -> None:
    """Quota fallback cannot change a durable review's model identity."""
    from hephaestus.agents import claude_invoke

    seen: list[str] = []

    def attempt(**kwargs: object) -> tuple[str, str]:
        model = str(kwargs["model"])
        seen.append(model)
        if model == "Primary":
            raise subprocess.CalledProcessError(1, ["claude"], stderr=MODEL_CAP_MESSAGE)
        return "review", "fallback-session"

    monkeypatch.setattr(claude_invoke, "_invoke_claude_once", attempt)
    monkeypatch.setattr(claude_invoke, "is_model_capped", lambda _: False)
    with pytest.raises(subprocess.CalledProcessError):
        claude_invoke.invoke_claude_with_session(
            repo="Repo",
            issue=1,
            agent="plan-reviewer",
            prompt="Review",
            model="Primary",
            fallback_model_value="Fallback",
            cwd=tmp_path,
            session_lifecycle=lifecycle,
        )
    assert seen == ["Primary"]


def test_run_tracked_uses_supplied_process_tracker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Claude subprocess shares the agent-phase PID observation."""
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    from hephaestus.agents import claude_invoke

    process = MagicMock()
    process.pid = 2468
    process.returncode = 0
    process.communicate.return_value = ("quiet output", "")
    tracker = MagicMock(return_value=nullcontext())
    monkeypatch.setattr(claude_invoke.subprocess, "Popen", MagicMock(return_value=process))

    result = claude_invoke._run_tracked(
        ["claude", "--print"],
        stdin_text=None,
        timeout=10,
        env={},
        use_devnull_stdin=True,
        cwd=".",
        process_tracker=tracker,
    )

    assert result.stdout == "quiet output"
    tracker.assert_called_once_with(2468)
    process.communicate.assert_called_once_with(input=None, timeout=10)


def test_model_fallback_forwards_the_same_process_tracker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each model attempt receives the one outer agent-phase tracker."""
    from unittest.mock import MagicMock

    from hephaestus.agents import claude_invoke

    tracker = MagicMock()
    invoke = MagicMock(
        side_effect=[
            ('{"is_error":true,"result":"' + MODEL_CAP_MESSAGE + '"}', "first"),
            ('{"result":"ok"}', "fallback"),
        ]
    )
    monkeypatch.setattr(claude_invoke, "_invoke_claude_once", invoke)
    monkeypatch.setattr(claude_invoke, "is_model_capped", lambda _model: False)
    monkeypatch.setattr(claude_invoke, "_record_model_cap", lambda *_args: None)

    stdout, session_id = claude_invoke.invoke_claude_with_session(
        repo="org/repo",
        issue=3871,
        agent="implementer",
        prompt="test",
        model="primary",
        fallback_model_value="fallback",
        cwd=tmp_path,
        output_format="json",
        process_tracker=tracker,
    )

    assert stdout == '{"result":"ok"}'
    assert session_id == "fallback"
    assert invoke.call_count == 2
    assert [call.kwargs["process_tracker"] for call in invoke.call_args_list] == [
        tracker,
        tracker,
    ]
