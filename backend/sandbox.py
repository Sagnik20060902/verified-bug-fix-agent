"""Sandbox runner: Docker container execution, repo cloning, baseline git reset, and diffing."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from backend.config import RUNS_DIR, Settings

SANDBOX_EXCLUDES = [
    ".venv/",
    "venv/",
    "node_modules/",
    ".m2/",
    "build/",
    "target/",
    "__pycache__/",
    ".pytest_cache/",
    "report.xml",
    "junit.xml",
]


@dataclass(frozen=True)
class CommandResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_seconds: float

    @property
    def combined_output(self) -> str:
        parts = []
        if self.stdout.strip():
            parts.append(self.stdout.strip())
        if self.stderr.strip():
            parts.append(self.stderr.strip())
        return "\n".join(parts)

    def tail_lines(self, n: int = 20) -> str:
        lines = self.combined_output.splitlines()
        return "\n".join(lines[-n:]) if lines else ""


def truncate_output(text: str, max_chars: int = 4000) -> str:
    """Keep up to max_chars, preserving the tail where test failures and tracebacks appear."""
    if len(text) <= max_chars:
        return text
    head_len = max_chars // 3
    tail_len = max_chars - head_len - 40
    return f"{text[:head_len]}\n\n... [truncated {len(text) - max_chars} chars] ...\n\n{text[-tail_len:]}"


def check_docker_available() -> tuple[bool, str]:
    """Return (available, detail) by checking the Docker daemon."""
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return True, f"Docker {proc.stdout.strip()}"
        return False, proc.stderr.strip() or "Docker daemon returned non-zero status"
    except FileNotFoundError:
        return False, "docker CLI not found in PATH"
    except subprocess.TimeoutExpired:
        return False, "docker info timed out"
    except Exception as exc:
        return False, str(exc)


def _dir_size_and_count(root: Path) -> tuple[int, int]:
    total_bytes = 0
    file_count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for fname in filenames:
            file_count += 1
            try:
                total_bytes += (Path(dirpath) / fname).stat().st_size
            except OSError:
                pass
    return total_bytes, file_count


def _force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _on_error(func, p, _exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_on_error)


def clone_or_copy_repo(source: str, work_dir: Path, settings: Settings) -> tuple[bool, str]:
    """Clone a public GitHub repo (or copy a local directory for CLI eval) and enforce size limits."""
    _force_rmtree(work_dir)
    work_dir.parent.mkdir(parents=True, exist_ok=True)

    source_path = Path(source)
    if source_path.exists() and source_path.is_dir():
        def _ignore(_dir: str, names: list[str]) -> set[str]:
            skip = {".git", ".venv", "venv", "node_modules", ".m2", "build", "target", "__pycache__", ".pytest_cache"}
            return {n for n in names if n in skip}

        shutil.copytree(source_path, work_dir, ignore=_ignore)
    else:
        try:
            proc = subprocess.run(
                ["git", "clone", "--depth", "1", source, str(work_dir)],
                capture_output=True,
                text=True,
                timeout=90,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except subprocess.TimeoutExpired:
            return False, "Repository clone timed out after 90 seconds."
        except Exception as exc:
            return False, f"Failed to run git clone: {exc}"

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            return False, f"Could not clone repository (is it public and valid?): {err[-400:]}"

    total_bytes, file_count = _dir_size_and_count(work_dir)
    max_bytes = settings.max_clone_size_mb * 1024 * 1024
    if total_bytes > max_bytes:
        mb = total_bytes / (1024 * 1024)
        return False, f"Repository is too large ({mb:.1f} MB > {settings.max_clone_size_mb} MB limit)."
    if file_count > settings.max_clone_files:
        return False, f"Repository has too many files ({file_count} > {settings.max_clone_files} file limit)."
    return True, "Cloned successfully"


def init_baseline_git(work_dir: Path) -> None:
    """Create a clean local baseline commit inside work_dir while ignoring dependency directories."""
    git_dir = work_dir / ".git"
    if git_dir.exists():
        shutil.rmtree(git_dir, ignore_errors=True)

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=work_dir,
            capture_output=True,
            text=True,
            check=True,
        )

    _git("init")
    _git("config", "user.email", "sandbox@bugfix-agent.local")
    _git("config", "user.name", "Bugfix Sandbox")

    exclude_file = work_dir / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text("\n".join(SANDBOX_EXCLUDES) + "\n", encoding="utf-8")

    _git("add", "-A")
    _git("commit", "--allow-empty", "-m", "baseline")


def reset_to_baseline(work_dir: Path) -> None:
    """Reset tracked files and remove untracked agent-written files, preserving ignored dependencies."""
    subprocess.run(
        ["git", "reset", "--hard", "HEAD"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(
        ["git", "clean", "-fd"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=True,
    )


def get_baseline_diff(work_dir: Path) -> str:
    """Return unified diff of tracked source changes against the baseline commit."""
    proc = subprocess.run(
        ["git", "diff", "HEAD"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    return proc.stdout


class SandboxRunner:
    """Executes setup (networked) and verify (offline) commands inside Docker or local dev mode."""

    def __init__(self, work_dir: Path, settings: Settings) -> None:
        self.work_dir = work_dir.resolve()
        self.settings = settings
        self.mode = settings.sandbox_mode

    def _adapt_local_command(self, command: str) -> str:
        """Translate POSIX venv/python paths when running in local Windows mode for testing."""
        if os.name != "nt":
            return command
        adapted = command
        adapted = adapted.replace(".venv/bin/pytest", ".venv\\Scripts\\pytest.exe")
        adapted = adapted.replace(".venv/bin/pip", ".venv\\Scripts\\pip.exe")
        adapted = adapted.replace(".venv/bin/python", ".venv\\Scripts\\python.exe")
        adapted = adapted.replace("python3 -m venv", f'"{sys.executable}" -m venv')
        if adapted.startswith("python3 "):
            adapted = f'"{sys.executable}" ' + adapted[len("python3 "):]
        return adapted

    def run(
        self,
        command: str,
        *,
        allow_network: bool = False,
        timeout_seconds: int | None = None,
    ) -> CommandResult:
        timeout = timeout_seconds or (
            self.settings.setup_timeout_seconds if allow_network else self.settings.command_timeout_seconds
        )
        start = time.monotonic()

        if self.mode == "local":
            return self._run_local(command, timeout, start)
        return self._run_docker(command, allow_network=allow_network, timeout=timeout, start=start)

    def _run_docker(
        self,
        command: str,
        *,
        allow_network: bool,
        timeout: int,
        start: float,
    ) -> CommandResult:
        cache_root = (RUNS_DIR / ".cache").resolve()
        pip_cache = cache_root / "pip"
        npm_cache = cache_root / "npm"
        if allow_network:
            pip_cache.mkdir(parents=True, exist_ok=True)
            npm_cache.mkdir(parents=True, exist_ok=True)

        docker_cmd: list[str] = [
            "docker",
            "run",
            "--rm",
            "--memory",
            "2g",
            "--cpus",
            "2",
            "--pids-limit",
            "256",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "1000:1000",
            "-v",
            f"{self.work_dir}:/work",
            "-w",
            "/work",
        ]

        if not allow_network:
            docker_cmd.extend(["--network", "none"])
        else:
            docker_cmd.extend([
                "-v", f"{pip_cache}:/tmp/.cache/pip",
                "-v", f"{npm_cache}:/tmp/.cache/npm",
                "-e", "PIP_CACHE_DIR=/tmp/.cache/pip",
                "-e", "npm_config_cache=/tmp/.cache/npm",
            ])

        docker_cmd.extend([
            self.settings.sandbox_image,
            "timeout",
            str(timeout),
            "bash",
            "-lc",
            command,
        ])

        try:
            proc = subprocess.run(
                docker_cmd,
                capture_output=True,
                text=True,
                timeout=timeout + 20,
            )
            elapsed = time.monotonic() - start
            # GNU timeout exits with 124 on timeout
            timed_out = proc.returncode == 124
            return CommandResult(
                command=command,
                exit_code=proc.returncode,
                stdout=truncate_output(proc.stdout, self.settings.max_output_chars),
                stderr=truncate_output(proc.stderr, self.settings.max_output_chars),
                timed_out=timed_out,
                duration_seconds=elapsed,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - start
            out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return CommandResult(
                command=command,
                exit_code=124,
                stdout=truncate_output(out, self.settings.max_output_chars),
                stderr=truncate_output(err + "\nCommand timed out.", self.settings.max_output_chars),
                timed_out=True,
                duration_seconds=elapsed,
            )

    def _run_local(self, command: str, timeout: int, start: float) -> CommandResult:
        adapted = self._adapt_local_command(command)
        try:
            if os.name == "nt":
                # Keep shell execution on Windows when bash isn't standard
                if adapted.startswith("if [ -f ") or "2>/dev/null || true" in adapted:
                    adapted = self._translate_posix_if_for_powershell(adapted)
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", adapted],
                    cwd=self.work_dir,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            else:
                proc = subprocess.run(
                    ["bash", "-lc", adapted],
                    cwd=self.work_dir,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            elapsed = time.monotonic() - start
            return CommandResult(
                command=command,
                exit_code=proc.returncode,
                stdout=truncate_output(proc.stdout, self.settings.max_output_chars),
                stderr=truncate_output(proc.stderr, self.settings.max_output_chars),
                timed_out=False,
                duration_seconds=elapsed,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - start
            out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return CommandResult(
                command=command,
                exit_code=124,
                stdout=truncate_output(out, self.settings.max_output_chars),
                stderr=truncate_output(err + "\nCommand timed out.", self.settings.max_output_chars),
                timed_out=True,
                duration_seconds=elapsed,
            )

    @staticmethod
    def _translate_posix_if_for_powershell(cmd: str) -> str:
        # Handle the profile conditional patterns cleanly on Windows local mode
        if "requirements.txt" in cmd:
            return "if (Test-Path requirements.txt) { .venv\\Scripts\\pip.exe install -r requirements.txt }"
        if "package-lock.json" in cmd:
            return "if (Test-Path package-lock.json) { npm ci } else { npm install }"
        if "2>/dev/null || true" in cmd:
            base = cmd.replace("2>/dev/null || true", "").strip()
            return f"try {{ {base} }} catch {{ }} ; $global:LASTEXITCODE = 0"
        return cmd
