#!/usr/bin/env python3
"""Tests for general utilities."""

import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import hephaestus.utils.helpers as helpers
from hephaestus.utils.helpers import (
    CompletedProcess,
    TimeoutExpired,
    _format_cmd_for_log,
    flatten_dict,
    get_repo_root,
    human_readable_size,
    install_package,
    run_subprocess,
    slugify,
    strip_null_bytes,
)


class TestStripNullBytes:
    """Tests for strip_null_bytes (#1661)."""

    def test_removes_embedded_null(self) -> None:
        """An embedded NUL byte is removed, surrounding text preserved."""
        assert strip_null_bytes("a\x00b") == "ab"

    def test_removes_leading_and_trailing_null(self) -> None:
        """Leading and trailing NULs are stripped."""
        assert strip_null_bytes("\x00abc\x00") == "abc"

    def test_removes_multiple_nulls(self) -> None:
        """Every NUL is removed regardless of count or position."""
        assert strip_null_bytes("\x00a\x00\x00b\x00c") == "abc"

    def test_nul_adjacent_to_multibyte_unicode(self) -> None:
        """A NUL next to multibyte characters is removed without corrupting them."""
        assert strip_null_bytes("✓\x00é\x00中") == "✓é中"

    def test_clean_text_unchanged(self) -> None:
        """Text without NULs compares equal (value contract, not identity)."""
        text = "no nulls here — just unicode ✓"
        assert strip_null_bytes(text) == text

    def test_clean_text_is_not_copied(self) -> None:
        """Micro-optimization: clean text is returned without allocating a copy.

        Separated from the value-equality contract above so a conformant
        implementation that always calls ``.replace`` would fail only this
        explicitly-labeled optimization test, not the behavioral one.
        """
        text = "no nulls here"
        assert strip_null_bytes(text) is text

    def test_empty_string(self) -> None:
        """An empty string is handled without error."""
        assert strip_null_bytes("") == ""

    def test_only_nulls(self) -> None:
        """A string of only NULs becomes empty."""
        assert strip_null_bytes("\x00\x00\x00") == ""


class TestSlugify:
    """Tests for slugify."""

    def test_basic_slug(self):
        """Converts basic text to slug."""
        assert slugify("Hello World") == "hello-world"

    def test_version_in_text(self):
        """Handles version strings with dots."""
        assert slugify("My Project v1.0") == "my-project-v1-0"

    def test_special_characters_removed(self):
        """Special characters are stripped."""
        assert slugify("Special!@#$%Characters") == "specialcharacters"

    def test_multiple_spaces(self):
        """Multiple spaces become single hyphen."""
        assert slugify("a   b") == "a-b"

    def test_underscores_become_hyphens(self):
        """Underscores are converted to hyphens."""
        assert slugify("foo_bar") == "foo-bar"

    def test_dots_become_hyphens(self):
        """Dots are converted to hyphens."""
        assert slugify("foo.bar") == "foo-bar"

    def test_leading_trailing_hyphens_removed(self):
        """Leading and trailing hyphens are stripped."""
        assert slugify("-hello-") == "hello"

    def test_consecutive_hyphens_collapsed(self):
        """Multiple consecutive hyphens become one."""
        assert slugify("a--b") == "a-b"

    def test_empty_string(self):
        """Empty string returns empty string."""
        assert slugify("") == ""

    def test_unicode_normalized(self):
        """Unicode characters are normalized to ASCII."""
        result = slugify("café")
        assert "caf" in result

    def test_already_valid_slug(self):
        """Already-valid slug is unchanged."""
        assert slugify("hello-world") == "hello-world"


class TestHumanReadableSize:
    """Tests for human_readable_size."""

    def test_zero_bytes(self):
        assert human_readable_size(0) == "0 B"

    def test_bytes(self):
        assert human_readable_size(1023) == "1023.0 B"

    def test_kilobytes(self):
        assert human_readable_size(1024) == "1.0 KB"

    def test_megabytes(self):
        assert human_readable_size(1048576) == "1.0 MB"

    def test_gigabytes(self):
        assert human_readable_size(1073741824) == "1.0 GB"

    def test_terabytes(self):
        assert human_readable_size(1099511627776) == "1.0 TB"

    def test_float_input(self):
        """Accepts float inputs."""
        result = human_readable_size(1024.0)
        assert result == "1.0 KB"


class TestFlattenDict:
    """Tests for flatten_dict."""

    def test_basic_nested(self):
        """Flattens one level of nesting."""
        nested = {"a": 1, "b": {"c": 2}}
        assert flatten_dict(nested) == {"a": 1, "b.c": 2}

    def test_deeply_nested(self):
        """Flattens multiple levels of nesting."""
        nested = {"a": 1, "b": {"c": 2, "d": {"e": 3}}}
        assert flatten_dict(nested) == {"a": 1, "b.c": 2, "b.d.e": 3}

    def test_already_flat(self):
        """Flat dict is unchanged."""
        flat = {"a": 1, "b": 2}
        assert flatten_dict(flat) == flat

    def test_empty_dict(self):
        """Empty dict returns empty dict."""
        assert flatten_dict({}) == {}

    def test_custom_separator(self):
        """Custom separator is used."""
        nested = {"a": {"b": 1}}
        result = flatten_dict(nested, sep="/")
        assert "a/b" in result

    def test_list_values_preserved(self):
        """List values are preserved as-is."""
        nested = {"a": [1, 2, 3]}
        assert flatten_dict(nested) == {"a": [1, 2, 3]}


class TestGetRepoRoot:
    """Tests for get_repo_root."""

    def test_finds_git_repo(self, mock_git_repo, tmp_path):
        """Finds repo root from a subdirectory."""
        subdir = mock_git_repo / "src" / "module"
        subdir.mkdir(parents=True)
        result = get_repo_root(subdir)
        assert result == mock_git_repo.resolve()

    def test_returns_start_path_when_no_git(self, tmp_path):
        """Returns start_path when no .git found."""
        # tmp_path has no .git directory above it (typically)
        result = get_repo_root(tmp_path)
        # Either finds a .git above tmp_path or returns tmp_path
        assert isinstance(result, Path)

    def test_accepts_string_path(self, mock_git_repo):
        """Accepts a string path argument."""
        result = get_repo_root(str(mock_git_repo))
        assert result == mock_git_repo.resolve()

    def test_uses_cwd_when_none(self):
        """Uses current working directory when start_path is None."""
        result = get_repo_root(None)
        assert isinstance(result, Path)
        assert result.is_absolute()

    def test_nested_git_stops_at_inner_git(self, tmp_path):
        """Inner .git wins over outer .git — first-match-up (innermost) semantics."""
        outer = tmp_path / "outer"
        inner = outer / "inner"
        (outer / ".git").mkdir(parents=True)
        (inner / ".git").mkdir(parents=True)
        seed = inner / "src" / "module"
        seed.mkdir(parents=True)
        assert get_repo_root(seed) == inner.resolve()

    def test_nested_pyproject_stops_at_inner_pyproject(self, tmp_path):
        """Inner pyproject.toml wins over outer pyproject.toml."""
        outer = tmp_path / "outer"
        inner = outer / "inner"
        outer.mkdir(parents=True)
        inner.mkdir(parents=True)
        (outer / "pyproject.toml").write_text("[project]\n")
        (inner / "pyproject.toml").write_text("[project]\n")
        seed = inner / "src"
        seed.mkdir(parents=True)
        assert get_repo_root(seed) == inner.resolve()

    def test_nested_pyproject_stops_at_inner_when_outer_has_git(self, tmp_path):
        """Inner pyproject.toml wins over outer .git."""
        outer = tmp_path / "outer"
        inner = outer / "inner"
        (outer / ".git").mkdir(parents=True)
        inner.mkdir(parents=True)
        (inner / "pyproject.toml").write_text("[project]\n")
        seed = inner / "src"
        seed.mkdir(parents=True)
        assert get_repo_root(seed) == inner.resolve()

    def test_nested_git_stops_at_inner_when_outer_has_pyproject(self, tmp_path):
        """Inner .git wins over outer pyproject.toml."""
        outer = tmp_path / "outer"
        inner = outer / "inner"
        outer.mkdir(parents=True)
        (outer / "pyproject.toml").write_text("[project]\n")
        (inner / ".git").mkdir(parents=True)
        seed = inner / "src"
        seed.mkdir(parents=True)
        assert get_repo_root(seed) == inner.resolve()


class TestRunSubprocess:
    """Tests for run_subprocess."""

    def test_successful_command(self):
        """Runs command successfully and returns result."""
        result = run_subprocess(["echo", "hello"], env={"PATH": os.defpath})
        assert result.returncode == 0
        assert "hello" in result.stdout

    def test_reexported_aliases_are_the_run_subprocess_contract(self):
        """The safe aliases are the exact types run_subprocess returns and raises."""
        result = run_subprocess(["true"], env={"PATH": os.defpath}, check=False)
        assert isinstance(result, CompletedProcess)
        with patch(
            "hephaestus.utils.helpers.subprocess.run",
            side_effect=TimeoutExpired("cmd", 1.0),
        ):
            with pytest.raises(TimeoutExpired):
                run_subprocess(["true"], env={"PATH": os.defpath}, check=False, timeout=0.5)

    def test_with_cwd(self, tmp_path):
        """Runs command in specified working directory."""
        result = run_subprocess(["pwd"], env={"PATH": os.defpath}, cwd=str(tmp_path))
        assert result.returncode == 0

    def test_default_environment_does_not_copy_parent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ambient variables are not propagated to a child by default."""
        monkeypatch.setenv("HEPHAESTUS_POISON", "must-not-leak")
        result = run_subprocess(
            [sys.executable, "-c", "import os; print(os.getenv('HEPHAESTUS_POISON', 'absent'))"],
            env={"PATH": os.defpath},
        )
        assert result.stdout.strip() == "absent"

    def test_failed_command_raises(self):
        """Raises CalledProcessError for non-zero exit."""
        with pytest.raises(subprocess.CalledProcessError):
            run_subprocess(["false"], env={"PATH": os.defpath})

    def test_log_on_error_false_suppresses_error_log(self):
        """When log_on_error=False, failure does not call logger.error."""
        with patch("hephaestus.utils.helpers.logger.error") as mock_error:
            with pytest.raises(subprocess.CalledProcessError):
                run_subprocess(["false"], env={"PATH": os.defpath}, log_on_error=False)

        assert not mock_error.called

    def test_log_on_error_true_emits_error_log(self):
        """When log_on_error=True (default), failure calls logger.error."""
        with patch("hephaestus.utils.helpers.logger.error") as mock_error:
            with pytest.raises(subprocess.CalledProcessError):
                run_subprocess(["false"], env={"PATH": os.defpath}, log_on_error=True)

        assert mock_error.called

    def test_long_argv_truncated_in_error_log(self):
        """Long argv values are truncated in the failure log line.

        Defense-in-depth: even with ``--body-file`` in place upstream, any
        future caller passing a multi-KB ``--body`` shouldn't blow up logs.
        """
        long_arg = "x" * 10_000

        with patch("hephaestus.utils.helpers.logger.error") as mock_error:
            with pytest.raises(subprocess.CalledProcessError):
                run_subprocess(["false", long_arg], env={"PATH": os.defpath})

        rendered = str(mock_error.call_args_list)
        assert long_arg not in rendered, "full long arg leaked into log"
        assert "more chars" in rendered, "truncation marker missing"

    def test_failed_command_logs_stdout_tail(self) -> None:
        """A failing command logs stdout tail where pre-commit reports failures."""
        stdout = "stdout prefix\n" + ("passed hook\n" * 300) + "failing-hook\nboom\n"
        error = subprocess.CalledProcessError(
            returncode=1,
            cmd=["pre-commit", "run"],
            output=stdout,
            stderr="stderr context",
        )

        with (
            patch("hephaestus.utils.helpers.subprocess.run", side_effect=error),
            patch("hephaestus.utils.helpers.logger.error") as mock_error,
        ):
            with pytest.raises(subprocess.CalledProcessError):
                run_subprocess(["pre-commit", "run"], env={"PATH": os.defpath})

        rendered = str(mock_error.call_args_list)
        assert "stdout:" in rendered
        assert "failing-hook" in rendered
        assert "boom" in rendered
        assert "stdout prefix" not in rendered

    def test_failed_command_logs_stderr_tail(self) -> None:
        """Long stderr keeps the tail instead of the first 200 characters."""
        stderr = "stderr prefix\n" + ("older stderr\n" * 300) + "useful stderr tail\n"
        error = subprocess.CalledProcessError(
            returncode=1,
            cmd=["tool"],
            output="stdout context",
            stderr=stderr,
        )

        with (
            patch("hephaestus.utils.helpers.subprocess.run", side_effect=error),
            patch("hephaestus.utils.helpers.logger.error") as mock_error,
        ):
            with pytest.raises(subprocess.CalledProcessError):
                run_subprocess(["tool"], env={"PATH": os.defpath})

        rendered = str(mock_error.call_args_list)
        assert "stderr:" in rendered
        assert "useful stderr tail" in rendered
        assert "stderr prefix" not in rendered

    @pytest.mark.parametrize("stream_fd", (1, 2))
    @pytest.mark.skipif(
        not hasattr(os, "killpg"),
        reason="requires POSIX process groups",
    )
    def test_output_limit_stops_and_reaps_a_streaming_child(self, stream_fd: int) -> None:
        """Neither child output stream can make captured output unbounded."""
        started = time.monotonic()

        with pytest.raises(
            helpers.SubprocessOutputLimitExceeded,
            match="output limit",
        ) as raised:
            run_subprocess(
                [
                    sys.executable,
                    "-c",
                    f"import os\nwhile True: os.write({stream_fd}, b'x' * 4096)",
                ],
                env={"PATH": os.defpath},
                timeout=10,
                max_output_bytes=8192,
            )

        assert time.monotonic() - started < 3
        assert len(raised.value.stdout.encode()) + len(raised.value.stderr.encode()) == 8192

    def test_output_limit_accepts_the_exact_combined_boundary(self) -> None:
        """Combined output equal to the limit completes without truncation."""
        result = run_subprocess(
            [
                sys.executable,
                "-c",
                "import os; os.write(1, b'out!'); os.write(2, b'err!')",
            ],
            env={"PATH": os.defpath},
            max_output_bytes=8,
        )

        assert result.stdout == "out!"
        assert result.stderr == "err!"

    @pytest.mark.skipif(
        not hasattr(os, "killpg"),
        reason="requires POSIX process groups",
    )
    def test_output_limit_stops_a_same_group_pipe_holder(self, tmp_path: Path) -> None:
        """Output-limit cleanup stops a descendant that keeps the pipe open."""
        pid_file = tmp_path / "descendant-pid"
        heartbeat_file = tmp_path / "descendant-heartbeat"
        descendant = (
            "import os, pathlib, signal, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "while True:\n"
            f" pathlib.Path({str(heartbeat_file)!r}).write_text(str(time.monotonic_ns()))\n"
            " try: os.write(1, b'x' * 4096)\n"
            " except BrokenPipeError: pass\n"
        )
        parent = (
            f"import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {descendant!r}])\n"
        )

        with pytest.raises(helpers.SubprocessOutputLimitExceeded):
            run_subprocess(
                [sys.executable, "-c", parent],
                env={"PATH": os.defpath},
                timeout=10,
                max_output_bytes=8192,
            )

        descendant_pid = int(pid_file.read_text())
        proc_stat = Path(f"/proc/{descendant_pid}/stat")
        original_start = None
        if sys.platform == "linux":
            try:
                original_fields = proc_stat.read_text().rsplit(")", 1)[1].split()
            except FileNotFoundError:
                pass
            else:
                original_start = original_fields[19]

        def execution_stopped() -> bool:
            if original_start is not None:
                try:
                    fields = proc_stat.read_text().rsplit(")", 1)[1].split()
                except FileNotFoundError:
                    return True
                return fields[19] != original_start or fields[0] in {"Z", "X"}
            try:
                os.kill(descendant_pid, 0)
            except ProcessLookupError:
                return True
            return False

        def emergency_cleanup() -> None:
            if not execution_stopped():
                with suppress(ProcessLookupError):
                    os.kill(descendant_pid, signal.SIGKILL)

        timer = threading.Timer(3, emergency_cleanup)
        timer.start()
        try:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not execution_stopped():
                time.sleep(0.01)
            assert execution_stopped()
            heartbeat = heartbeat_file.read_text()
            time.sleep(0.05)
            assert heartbeat_file.read_text() == heartbeat
        finally:
            timer.cancel()
            timer.join()
            emergency_cleanup()

    @pytest.mark.parametrize("invalid_limit", (0, -1, True, 1.5))
    def test_output_limit_rejects_invalid_values(self, invalid_limit: object) -> None:
        """The process does not start when its output limit is invalid."""
        with pytest.raises(ValueError, match="positive integer"):
            run_subprocess(
                [sys.executable, "-c", "raise SystemExit(99)"],
                env={"PATH": os.defpath},
                max_output_bytes=invalid_limit,  # type: ignore[arg-type]
            )


class TestFormatCmdForLog:
    """Tests for _format_cmd_for_log (private helper)."""

    def test_short_args_unchanged(self):
        out = _format_cmd_for_log(["gh", "issue", "view", "123"])
        assert out == "gh issue view 123"

    def test_long_arg_truncated(self):
        long = "a" * 500
        out = _format_cmd_for_log(["gh", "issue", "comment", "--body", long])
        assert long not in out
        assert "more chars" in out
        assert "a" * 100 in out


def test_get_proj_root_removed_from_utility_surfaces() -> None:
    """The dynamic ``<PROJECT>_ROOT`` environment API remains absent."""
    import hephaestus
    import hephaestus.utils as utils_pkg

    assert not hasattr(utils_pkg, "get_proj_root")
    assert "get_proj_root" not in utils_pkg.__all__
    assert not hasattr(hephaestus, "get_proj_root")
    assert "get_proj_root" not in hephaestus._LAZY_IMPORTS


class TestInstallPackage:
    """Tests for install_package."""

    @patch("hephaestus.utils.helpers.run_subprocess")
    def test_successful_install(self, mock_run):
        """Returns True on successful install."""
        mock_run.return_value = MagicMock(returncode=0)
        result = install_package("some-package")
        assert result is True

    @patch("hephaestus.utils.helpers.run_subprocess")
    def test_failed_install_returns_false(self, mock_run):
        """Returns False when install fails."""
        mock_run.side_effect = subprocess.CalledProcessError(1, ["pip"])
        result = install_package("bad-package")
        assert result is False

    @patch("hephaestus.utils.helpers.run_subprocess")
    def test_upgrade_flag_included(self, mock_run):
        """Includes --upgrade flag when upgrade=True."""
        mock_run.return_value = MagicMock(returncode=0)
        install_package("some-package", upgrade=True)
        cmd = mock_run.call_args[0][0]
        assert "--upgrade" in cmd

    def test_rejects_newline_in_package_name(self):
        """Rejects package names containing newlines."""
        with pytest.raises(ValueError, match="Invalid package requirement"):
            install_package("pkg\nmalicious")

    def test_rejects_tab_in_package_name(self):
        """Rejects package names containing tab characters."""
        with pytest.raises(ValueError, match="Invalid package requirement"):
            install_package("pkg\texploit")

    @patch("hephaestus.utils.helpers.run_subprocess")
    def test_accepts_version_constraints(self, mock_run):
        """Accepts valid package names with version constraints."""
        mock_run.return_value = MagicMock(returncode=0)
        assert install_package("torch>=2.0,<3") is True

    @patch("hephaestus.utils.helpers.run_subprocess")
    def test_accepts_extras(self, mock_run):
        """Accepts valid package names with extras."""
        mock_run.return_value = MagicMock(returncode=0)
        assert install_package("pkg[extra]") is True

    @pytest.mark.parametrize(
        "malicious_input",
        [
            "pkg; rm -rf /",
            "pkg | cat /etc/passwd",
            "pkg && echo pwned",
        ],
    )
    def test_shell_injection_rejected(self, malicious_input: str) -> None:
        """Reject package names containing shell injection characters."""
        with pytest.raises(ValueError, match="Invalid package requirement"):
            install_package(malicious_input)

    def test_empty_string_raises_value_error(self) -> None:
        """Empty string is rejected by package name validation."""
        with pytest.raises(ValueError, match="Invalid package requirement"):
            install_package("")

    @pytest.mark.parametrize("blank", ["   ", "\t", " \n "])
    def test_whitespace_only_raises_value_error(self, blank: str) -> None:
        """Whitespace-only strings are rejected before reaching pip."""
        with pytest.raises(ValueError, match="Invalid package requirement"):
            install_package(blank)

    def test_flag_injection_rejected(self) -> None:
        """Flag injection like 'pkg --index-url http://...' is rejected by PEP 508 parser."""
        with pytest.raises(ValueError, match="Invalid package requirement"):
            install_package("pkg --index-url http://example.com")

    @pytest.mark.parametrize(
        "name",
        [
            "requests",
            "my-package",
            "my_package",
            "pkg.name",
            "pkg[extra1]",
            "pkg[extra1,extra2]",
            "pkg>=1.0",
            "pkg>=1.0,<2",
            "pkg==1.2.3",
            "pkg!=1.3",
        ],
    )
    @patch("hephaestus.utils.helpers.run_subprocess")
    def test_valid_requirement_accepted(self, mock_run, name):
        """Accepts valid PEP 508 requirement strings."""
        mock_run.return_value = MagicMock(returncode=0)
        assert install_package(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            "pkg1 pkg2",
            "pkg; rm -rf /",
            "",
            "   ",
            "pkg && echo pwned",
            "pkg | cat /etc/passwd",
            "pkg\nnewline",
        ],
    )
    def test_invalid_requirement_rejected(self, name):
        """Rejects invalid or dangerous requirement strings."""
        with pytest.raises(ValueError, match="Invalid package requirement"):
            install_package(name)

    def test_url_requirement_rejected(self):
        """Rejects URL-based requirements for security."""
        with pytest.raises(ValueError, match="URL-based requirements are not supported"):
            install_package("pkg @ https://evil.com/malware.tar.gz")


class TestRunSubprocessTimeoutLogging:
    """Tests that run_subprocess logs TimeoutExpired correctly (#382/A4-07)."""

    def test_untracked_child_receives_text_input(self) -> None:
        """The ordinary subprocess path can receive text input."""
        real_run = subprocess.run
        with patch("hephaestus.utils.helpers.subprocess.run", wraps=real_run) as run:
            result = run_subprocess(
                [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
                env={"PATH": os.defpath},
                input_text="request",
            )

        assert result.stdout == "request\n"
        assert "stdin" not in run.call_args.kwargs

    def test_unsupported_process_group_fallback_receives_text_input(self) -> None:
        """The process-group fallback can receive text input."""
        real_run = subprocess.run
        with (
            patch("hephaestus.utils.subprocess_registry.supported", return_value=False),
            patch("hephaestus.utils.helpers.subprocess.run", wraps=real_run) as run,
        ):
            result = run_subprocess(
                [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
                env={"PATH": os.defpath},
                input_text="request",
                track_process_group=True,
            )

        assert result.stdout == "request\n"
        assert "stdin" not in run.call_args.kwargs

    def test_tracked_child_receives_text_input(self) -> None:
        """A tracked command can receive text through standard input."""
        process = MagicMock(pid=123, returncode=0)
        process.communicate.return_value = ("ok", "")
        with (
            patch("hephaestus.utils.subprocess_registry.supported", return_value=True),
            patch("subprocess.Popen", return_value=process) as popen,
            patch("hephaestus.utils.subprocess_registry.track_process_group"),
        ):
            result = run_subprocess(
                ["tool"],
                env={"PATH": os.defpath},
                input_text="request",
                timeout=60,
                track_process_group=True,
            )

        assert result.stdout == "ok"
        assert popen.call_args.kwargs["stdin"] is subprocess.PIPE
        assert process.communicate.call_args.kwargs["input"] == "request"
        assert 0 < process.communicate.call_args.kwargs["timeout"] <= 60

    def test_cancelled_tracked_child_stops_before_start(self) -> None:
        """A cancellation request must prevent child creation."""
        shutdown = threading.Event()
        shutdown.set()
        with patch("subprocess.Popen") as popen, pytest.raises(InterruptedError):
            run_subprocess(
                ["tool"],
                env={"PATH": os.defpath},
                timeout=60,
                track_process_group=True,
                shutdown=shutdown,
            )
        popen.assert_not_called()

    def test_cancellation_stops_an_active_tracked_child(self) -> None:
        """A cancelled child must stop before its full timeout expires."""
        shutdown = threading.Event()
        process = MagicMock(pid=123)

        def wait_for_cancellation(
            *, input: str | None = None, timeout: float | None
        ) -> tuple[str, str]:
            assert input == "request"
            assert timeout is not None and timeout <= 0.1
            shutdown.set()
            raise subprocess.TimeoutExpired(["tool"], timeout)

        process.communicate.side_effect = wait_for_cancellation
        with (
            patch("hephaestus.utils.subprocess_registry.supported", return_value=True),
            patch("subprocess.Popen", return_value=process),
            patch("hephaestus.utils.subprocess_registry.track_process_group"),
            patch("hephaestus.utils.helpers._stop_process_group", return_value=("", "")) as stop,
            pytest.raises(InterruptedError),
        ):
            run_subprocess(
                ["tool"],
                env={"PATH": os.defpath},
                timeout=60,
                track_process_group=True,
                shutdown=shutdown,
                input_text="request",
            )
        stop.assert_called_once_with(process)

    def test_timeout_expired_is_logged_and_reraised(self) -> None:
        """TimeoutExpired triggers an error log then re-raises the exception."""
        exc = subprocess.TimeoutExpired(cmd=["sleep", "99"], timeout=1)
        with (
            patch("subprocess.run", side_effect=exc),
            patch("hephaestus.utils.helpers.logger.error") as mock_error,
        ):
            with pytest.raises(subprocess.TimeoutExpired):
                run_subprocess(["sleep", "99"], env={"PATH": os.defpath}, timeout=1)

        # logger.error must have been called with a message that mentions the timeout
        assert mock_error.called
        call_args = mock_error.call_args_list
        messages = " ".join(str(a) for call in call_args for a in call.args)
        assert "1" in messages  # timeout value included
        assert "sleep" in messages  # command name included

    def test_timeout_does_not_suppress_exception(self) -> None:
        """TimeoutExpired is always re-raised (not swallowed)."""
        exc = subprocess.TimeoutExpired(cmd=["ls"], timeout=5)
        with patch("subprocess.run", side_effect=exc):
            with pytest.raises(subprocess.TimeoutExpired):
                run_subprocess(["ls"], env={"PATH": os.defpath}, timeout=5)

    def test_timeout_log_on_error_false_suppresses_error_log(self) -> None:
        """Expected timeout failures can suppress lower-level ERROR logs."""
        exc = subprocess.TimeoutExpired(cmd=["sleep", "99"], timeout=1)
        with (
            patch("subprocess.run", side_effect=exc),
            patch("hephaestus.utils.helpers.logger.error") as mock_error,
        ):
            with pytest.raises(subprocess.TimeoutExpired):
                run_subprocess(
                    ["sleep", "99"],
                    env={"PATH": os.defpath},
                    timeout=1,
                    log_on_error=False,
                )

        mock_error.assert_not_called()

    def test_tracked_process_falls_back_when_process_groups_are_unavailable(self) -> None:
        """A non-POSIX host uses the normal bounded subprocess path."""
        completed = subprocess.CompletedProcess(["tool"], 0, stdout="ok", stderr="")
        with (
            patch("hephaestus.utils.subprocess_registry.supported", return_value=False),
            patch("subprocess.run", return_value=completed) as run,
        ):
            result = run_subprocess(["tool"], env={"PATH": os.defpath}, track_process_group=True)

        assert result is completed
        run.assert_called_once()
        assert run.call_args.kwargs["stdin"] is subprocess.DEVNULL

    @pytest.mark.skipif(
        not hasattr(os, "killpg"),
        reason="requires POSIX process groups",
    )
    def test_tracked_timeout_terminates_descendants_within_bound(self) -> None:
        """A timed-out tracked command cannot wait for a child that holds pipes."""
        started = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            run_subprocess(
                [
                    sys.executable,
                    "-c",
                    (
                        "import subprocess,sys,time; "
                        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(5)']); "
                        "time.sleep(5)"
                    ),
                ],
                env={"PATH": os.defpath},
                timeout=0.1,
                track_process_group=True,
            )

        assert time.monotonic() - started < 2

    @pytest.mark.skipif(
        not hasattr(os, "killpg"),
        reason="requires POSIX process groups",
    )
    def test_tracked_timeout_does_not_wait_for_escaped_pipe_holder(
        self,
        tmp_path: Path,
    ) -> None:
        """A timed-out command returns after a pipe-holding child escapes."""
        child_pid_path = tmp_path / "escaped-child.pid"
        child_pid_tmp_path = tmp_path / "escaped-child.pid.tmp"
        child_code = (
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(4)"
        )
        parent_code = (
            "import pathlib,subprocess,sys,time; "
            f"child=subprocess.Popen([sys.executable,'-c',{child_code!r}],"
            "start_new_session=True); "
            f"pid_tmp=pathlib.Path({str(child_pid_tmp_path)!r}); "
            "pid_tmp.write_text(str(child.pid)); "
            f"pid_tmp.replace({str(child_pid_path)!r}); "
            "time.sleep(4)"
        )
        started = time.monotonic()

        try:
            with pytest.raises(subprocess.TimeoutExpired):
                run_subprocess(
                    [sys.executable, "-c", parent_code],
                    env={"PATH": os.defpath},
                    timeout=0.1,
                    track_process_group=True,
                )

            assert time.monotonic() - started < 2
        finally:
            if child_pid_path.exists():
                child_pid = int(child_pid_path.read_text(encoding="utf-8"))
                with suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)


def _controlled_child_script(guard_s: int) -> str:
    """One child executable with an independent finite guard and a guarded descendant."""
    return (
        "import os,pathlib,signal,subprocess,sys,time\n"
        "report=pathlib.Path(sys.argv[1])\n"
        f"guard={int(guard_s)}\n"
        "signal.alarm(guard)\n"
        "def publish(name,value):\n"
        "    tmp=report/(name+'.tmp')\n"
        "    tmp.write_text(value,encoding='utf-8')\n"
        "    tmp.replace(report/name)\n"
        "publish('child.pid',f'{os.getpid()} {os.getpgid(0)}')\n"
        "descendant=subprocess.Popen([sys.executable,'-c',"
        f"'import signal,time; signal.alarm({int(guard_s)}); time.sleep({int(guard_s)})'])\n"
        "publish('descendant.pid',str(descendant.pid))\n"
        "publish('ready','')\n"
        "time.sleep(guard)\n"
    )


def _wait_for_file(path: Path, *, timeout_s: float) -> bool:
    """Return whether *path* appears before the finite wait expires."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.01)
    return path.exists()


def _pid_exists(pid: int) -> bool:
    """Return whether *pid* still names a live or unreaped process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_is_running(pid: int) -> bool:
    """Return whether *pid* is running, rather than dead or a zombie.

    The runner stops its owned process group. It cannot reap a descendant that
    is not its own child: once that descendant's parent dies, reaping belongs
    to init, and a container PID 1 often does not reap. The descendant then
    stays a zombie. A zombie has stopped already, so it must not read as alive.
    """
    if not _pid_exists(pid):
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        # No procfs (macOS), or the process went away; the kill probe stands.
        return True
    fields = stat.rsplit(")", 1)[-1].split()
    return not (fields and fields[0] == "Z")


def _wait_for_death(pid: int, *, timeout_s: float) -> bool:
    """Return whether *pid* stops running before the finite wait expires."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _process_is_running(pid):
            return True
        with suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)
        time.sleep(0.02)
    return not _process_is_running(pid)


def _terminate_owned(child_pid: int | None, descendant_pid: int | None) -> None:
    """Terminate remaining owned processes with bounded kill escalation."""
    if child_pid is not None:
        with suppress(ProcessLookupError, OSError):
            os.killpg(child_pid, signal.SIGTERM)
        if not _wait_for_death(child_pid, timeout_s=2):
            with suppress(ProcessLookupError, OSError):
                os.killpg(child_pid, signal.SIGKILL)
            _wait_for_death(child_pid, timeout_s=2)
    if descendant_pid is not None:
        with suppress(ProcessLookupError, OSError):
            os.kill(descendant_pid, signal.SIGKILL)
        _wait_for_death(descendant_pid, timeout_s=2)


@pytest.mark.skipif(
    not hasattr(os, "killpg"),
    reason="requires POSIX process groups",
)
class TestTrackedProcessRealChildCleanup:
    """Real shared-runner children die with their tracked process group."""

    def _prepare_controlled_child(self, tmp_path: Path) -> tuple[Path, Path]:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        child = bin_dir / "grouped_child.py"
        child.write_text(_controlled_child_script(guard_s=20), encoding="utf-8")
        child.chmod(0o700)
        report_dir = tmp_path / "report"
        report_dir.mkdir()
        return child, report_dir

    def _read_owned_pids(self, report_dir: Path) -> tuple[int, int]:
        """Read the reported pids and prove the child owns its process group."""
        child_line = (report_dir / "child.pid").read_text(encoding="utf-8").split()
        child_pid, pgid = int(child_line[0]), int(child_line[1])
        assert pgid == child_pid  # the runner owns one process group for the child
        descendant_pid = int((report_dir / "descendant.pid").read_text(encoding="utf-8"))
        return child_pid, descendant_pid

    def test_cancellation_reaps_the_real_tracked_child_and_descendant(self, tmp_path: Path) -> None:
        """A shutdown after process start reaps the child and stops the descendant."""
        child, report_dir = self._prepare_controlled_child(tmp_path)
        shutdown = threading.Event()
        outcome: list[BaseException | subprocess.CompletedProcess[str]] = []

        def run() -> None:
            try:
                outcome.append(
                    run_subprocess(
                        [sys.executable, str(child), str(report_dir)],
                        env={"PATH": os.defpath},
                        timeout=60,
                        log_on_error=False,
                        track_process_group=True,
                        shutdown=shutdown,
                    )
                )
            except BaseException as exc:
                outcome.append(exc)

        worker = threading.Thread(target=run, name="supervised-child-run", daemon=True)
        child_pid: int | None = None
        descendant_pid: int | None = None
        try:
            worker.start()
            if not _wait_for_file(report_dir / "child.pid", timeout_s=10):
                pytest.fail("the controlled child never reported process-group ownership")
            if not _wait_for_file(report_dir / "ready", timeout_s=10):
                pytest.fail("the controlled child never reported readiness")
            child_pid, descendant_pid = self._read_owned_pids(report_dir)

            shutdown.set()  # cancellation through the controlled event boundary
            worker.join(timeout=15)
            assert not worker.is_alive()

            assert len(outcome) == 1
            assert isinstance(outcome[0], InterruptedError)
            assert _wait_for_death(child_pid, timeout_s=5)
            assert _wait_for_death(descendant_pid, timeout_s=5)
        finally:
            shutdown.set()
            _terminate_owned(child_pid, descendant_pid)
            worker.join(timeout=10)

    def test_deadline_reaps_the_real_tracked_child_and_descendant(self, tmp_path: Path) -> None:
        """A post-start deadline reaps the child and stops the descendant."""
        child, report_dir = self._prepare_controlled_child(tmp_path)
        outcome: list[BaseException | subprocess.CompletedProcess[str]] = []
        checks = 0

        def remaining_timeout() -> int:
            nonlocal checks
            checks += 1
            if checks == 1:
                return 60  # pre-spawn operation bound
            # Post-spawn: hold the check until the child reports its descendant,
            # then expire the operation budget through the controlled callback.
            if not _wait_for_file(report_dir / "ready", timeout_s=10):
                raise RuntimeError("the controlled child never reported readiness")
            raise subprocess.TimeoutExpired("compact operation deadline", 0)

        def run() -> None:
            try:
                outcome.append(
                    run_subprocess(
                        [sys.executable, str(child), str(report_dir)],
                        env={"PATH": os.defpath},
                        timeout=60,
                        log_on_error=False,
                        track_process_group=True,
                        remaining_timeout=remaining_timeout,
                    )
                )
            except BaseException as exc:
                outcome.append(exc)

        worker = threading.Thread(target=run, name="supervised-deadline-run", daemon=True)
        child_pid: int | None = None
        descendant_pid: int | None = None
        try:
            worker.start()
            worker.join(timeout=20)
            assert not worker.is_alive()

            assert len(outcome) == 1
            assert isinstance(outcome[0], subprocess.TimeoutExpired)
            if not _wait_for_file(report_dir / "ready", timeout_s=1):
                pytest.fail("the controlled child never reported readiness")
            child_pid, descendant_pid = self._read_owned_pids(report_dir)
            assert _wait_for_death(child_pid, timeout_s=5)
            assert _wait_for_death(descendant_pid, timeout_s=5)
        finally:
            _terminate_owned(child_pid, descendant_pid)
            worker.join(timeout=10)


class TestRunSubprocessPreLaunch:
    """The run_subprocess pre-launch seam runs only when a child starts."""

    def test_pre_launch_runs_before_the_child_process(self) -> None:
        """The validator completes before the child process is created."""
        order: list[str] = []
        real_run = subprocess.run

        def tracked_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            order.append("child")
            return real_run(cmd, **kwargs)

        with patch(f"{helpers.__name__}.subprocess.run", side_effect=tracked_run):
            result = helpers.run_subprocess(
                ["true"],
                env={},
                pre_launch=lambda: order.append("validate"),
            )

        assert result.returncode == 0
        assert order == ["validate", "child"]

    def test_pre_launch_failure_starts_no_child(self) -> None:
        """A validator exception propagates and no child process starts."""

        def validate() -> None:
            raise RuntimeError("local state changed")

        with patch(f"{helpers.__name__}.subprocess.run") as run:
            with pytest.raises(RuntimeError, match=r"local state changed"):
                helpers.run_subprocess(["true"], env={}, pre_launch=validate)

        run.assert_not_called()

    def test_dry_run_skips_the_pre_launch_validator(self) -> None:
        """A dry-run never starts a child, so validation never runs."""
        launches: list[int] = []

        helpers.run_subprocess(
            ["true"], env={}, dry_run=True, pre_launch=lambda: launches.append(1)
        )

        assert launches == []

    def test_pre_launch_runs_on_the_tracked_process_path(self) -> None:
        """Tracked process groups revalidate before the child starts."""
        order: list[str] = []
        completed: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(["true"], 0)

        def tracked_group(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            order.append("child")
            return completed

        with (
            patch(
                f"{helpers.__name__}._run_tracked_process_group",
                side_effect=tracked_group,
            ) as tracked,
            patch(
                f"{helpers.__name__}.subprocess.run",
                side_effect=AssertionError("tracked groups must not use plain run"),
            ),
        ):
            result = helpers.run_subprocess(
                ["true"],
                env={},
                track_process_group=True,
                pre_launch=lambda: order.append("validate"),
            )

        assert result.returncode == 0
        assert order == ["validate", "child"]
        tracked.assert_called_once()
