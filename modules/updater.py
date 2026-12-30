import sys
import os
import json
import tempfile
import time
import subprocess
import urllib.request
from PySide6.QtCore import Qt, QTimer, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog


def _parse_version(tag: str) -> tuple[int, ...]:
    cleaned = tag.strip().lstrip("vV")
    parts = []
    for p in cleaned.split("."):
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def clean_child_env() -> dict:
    """Environment for relaunching a PyInstaller --onefile app after an update.

    The bootloader leaves _PYI_* variables (pointing at its temporary _MEIxxxx folder) in the
    environment. A relaunched copy that inherits them tries to reuse that folder, which is
    deleted the moment the old process exits -> "file missing" / "Failed to load Python DLL".
    PYINSTALLER_RESET_ENVIRONMENT=1 makes the new copy unpack itself from scratch.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("_PYI") and k not in ("_MEIPASS", "_MEIPASS2")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if "LD_LIBRARY_PATH_ORIG" in env:                      # Linux: undo bootloader's change
        env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


def real_exe_path() -> str:
    """Path of the outer PageSmith executable (not the _MEI temp folder)."""
    return os.path.abspath(sys.executable)


def is_valid_binary(path: str) -> bool:
    """Sanity check: verify downloaded file is large enough and has the right executable magic."""
    try:
        if os.path.getsize(path) < 5 * 1024 * 1024:
            return False
        with open(path, "rb") as f:
            head = f.read(4)
        if sys.platform == "win32":
            return head[:2] == b"MZ"
        return head == b"\x7fELF"
    except OSError:
        return False


def _cleanup_old_binary():
    """Remove leftover .old executable from a previous Windows self-update."""
    if not getattr(sys, "frozen", False):
        return
    old_path = real_exe_path() + ".old"
    if os.path.exists(old_path):
        try:
            os.remove(old_path)
        except OSError:
            pass


def is_installed_windows_app() -> bool:
    """True when PageSmith was installed via Inno Setup (unins000.exe sits beside exe)."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    exe_dir = os.path.dirname(real_exe_path())
    return any(
        os.path.isfile(os.path.join(exe_dir, name))
        for name in ("unins000.exe", "unins001.exe")
    )


def _can_write_dir(folder: str) -> bool:
    try:
        fd, probe = tempfile.mkstemp(prefix=".pagesmith_probe_", dir=folder)
        os.close(fd)
        os.remove(probe)
        return True
    except OSError:
        return False


def build_windows_swap_script(new_bin_path: str, current_exe: str, expected_size: int,
                              reopen_args: list[str], pids: list[int]) -> str:
    """Build a reliable, console-less Windows batch swap script.

    Key guarantees vs. the old script:
      * chcp 65001 for Unicode paths; NO enabledelayedexpansion (safe if path contains '!').
      * Exact CSV PID matching (tasklist field 2) so digits inside KB/other PIDs don't stall.
      * Handles cross-drive & Defender locks by renaming current exe to .old and using copy /y
        as a fallback when move /y fails.
      * Verifies exact byte size after swap; NEVER silently launches the old version on failure.
    """
    exe_dir = os.path.dirname(current_exe)
    old_exe = current_exe + ".old"
    quoted_args = " ".join(f'"{p}"' for p in reopen_args)
    pid_list = " ".join(str(p) for p in pids if p > 0)
    safe_new = new_bin_path.replace("'", "''")
    safe_exe = current_exe.replace("'", "''")
    ps_nl = "' + [char]10 + '"
    ps_msg = (
        f"PageSmith could not replace the old executable automatically.{ps_nl}"
        f"The new version was downloaded to:{ps_nl}{safe_new}{ps_nl}{ps_nl}"
        f"Please close any running PageSmith window and replace:{ps_nl}{safe_exe}{ps_nl}{ps_nl}"
        f"Log: %TEMP%\\pagesmith_update.log"
    )

    lines = [
        "@echo off",
        "chcp 65001 >nul",
        'set "LOG=%TEMP%\\pagesmith_update.log"',
        'echo [%date% %time%] swap start > "%LOG%"',
        f'echo new="{new_bin_path}" target="{current_exe}" expected={expected_size} >> "%LOG%"',
        "set PYINSTALLER_RESET_ENVIRONMENT=1",
        "set _MEIPASS=",
        "set _MEIPASS2=",
        'cd /d "%TEMP%"',
        "set /a n=0",
        ":waitpid",
        "set /a n+=1",
        "set alive=0",
        f"for %%P in ({pid_list}) do (",
        '  tasklist /FI "PID eq %%P" /FO CSV /NH 2>nul | findstr /C:",\\"%%P\\"," >nul && set alive=1',
        ")",
        'if "%alive%"=="1" if %n% LSS 25 (',
        "  ping -n 2 127.0.0.1 >nul",
        "  goto waitpid",
        ")",
        'echo old process wait done (loops=%n%) >> "%LOG%"',
        "ping -n 2 127.0.0.1 >nul",
        "set /a n=0",
        ":swap",
        "set /a n+=1",
        f'if exist "{old_exe}" del /f /q "{old_exe}" >> "%LOG%" 2>&1',
        f'move /y "{new_bin_path}" "{current_exe}" >> "%LOG%" 2>&1',
        "call :verify",
        'if "%OK%"=="1" goto launch_new',
        f'if exist "{current_exe}" move /y "{current_exe}" "{old_exe}" >> "%LOG%" 2>&1',
        f'copy /y "{new_bin_path}" "{current_exe}" >> "%LOG%" 2>&1',
        "call :verify",
        'if "%OK%"=="1" (',
        f'  if exist "{new_bin_path}" del /f /q "{new_bin_path}" >> "%LOG%" 2>&1',
        f'  if exist "{old_exe}" del /f /q "{old_exe}" >> "%LOG%" 2>&1',
        "  goto launch_new",
        ")",
        "if %n% LSS 30 (",
        "  ping -n 2 127.0.0.1 >nul",
        "  goto swap",
        ")",
        'echo SWAP_FAILED after %n% attempts >> "%LOG%"',
        f'if not exist "{current_exe}" if exist "{old_exe}" move /y "{old_exe}" "{current_exe}" >> "%LOG%" 2>&1',
        f'powershell -NoProfile -WindowStyle Hidden -Command "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.MessageBox]::Show(\'{ps_msg}\', \'PageSmith Update Failed\', \'OK\', \'Error\')" >nul 2>&1',
        '(goto) 2>nul & del "%~f0"',
        ":verify",
        'set "OK=0"',
        'set "NEWSIZE=0"',
        f'if exist "{current_exe}" for %%A in ("{current_exe}") do set "NEWSIZE=%%~zA"',
        f'echo verify size=%NEWSIZE% expected={expected_size} >> "%LOG%"',
        f'if "%NEWSIZE%"=="{expected_size}" set "OK=1"',
        "exit /b 0",
        ":launch_new",
        'echo SWAP_OK >> "%LOG%"',
        f'if exist "{old_exe}" del /f /q "{old_exe}" >> "%LOG%" 2>&1',
        "ping -n 2 127.0.0.1 >nul",
        f'start "" /d "{exe_dir}" "{current_exe}" {quoted_args}',
        'echo launched >> "%LOG%"',
        '(goto) 2>nul & del "%~f0"',
        "",
    ]
    return "\r\n".join(lines)


class UpdateCheckWorker(QThread):
    update_available = Signal(str, str, str)
    up_to_date = Signal(str)
    check_failed = Signal(str)

    def __init__(self, repo: str, current_version: str, manual: bool = False):
        super().__init__()
        self.repo = repo
        self.current_version = current_version
        self.manual = manual

    def run(self):
        try:
            url = f"https://api.github.com/repos/{self.repo}/releases/latest"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": f"PageSmith/{self.current_version}", "Accept": "application/vnd.github+json"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            latest_tag = data.get("tag_name", "").strip()
            if not latest_tag or _parse_version(latest_tag) <= _parse_version(self.current_version):
                if self.manual:
                    self.up_to_date.emit(self.current_version)
                return

            target_asset = "PageSmith.exe" if sys.platform == "win32" else "PageSmith"
            download_url = ""
            # Use Setup installer when installed via Inno Setup OR in a non-writable folder
            use_installer = (
                sys.platform == "win32"
                and getattr(sys, "frozen", False)
                and (
                    is_installed_windows_app()
                    or not _can_write_dir(os.path.dirname(real_exe_path()))
                )
            )
            installer_url = ""
            for asset in data.get("assets", []):
                name = asset.get("name", "")
                if name == target_asset:
                    download_url = asset.get("browser_download_url", "")
                elif name == "PageSmith-Setup.exe":
                    installer_url = asset.get("browser_download_url", "")

            if use_installer and installer_url:
                download_url = installer_url

            if download_url:
                notes = (data.get("body") or "Bug fixes and new features.").strip()
                self.update_available.emit(latest_tag, download_url, notes)
            elif self.manual:
                self.check_failed.emit(f"Release {latest_tag} is still compiling on GitHub Actions. Try again in 2 minutes.")
        except Exception as exc:
            if self.manual:
                self.check_failed.emit(f"Could not check for updates: {exc}")


class UpdateDownloadWorker(QThread):
    progress = Signal(int, int)      # bytes downloaded, total bytes (0 = unknown)
    finished = Signal(str)
    failed = Signal(str)

    IDLE_TIMEOUT = 20                # seconds without data before an attempt is abandoned
    ATTEMPTS = 3

    def __init__(self, download_url: str, current_version: str):
        super().__init__()
        self.download_url = download_url
        self.current_version = current_version

    def _download_once(self, temp_path: str) -> tuple[int, int]:
        req = urllib.request.Request(
            self.download_url,
            headers={
                "User-Agent": f"PageSmith/{self.current_version}",
                "Accept": "application/octet-stream",
                "Accept-Encoding": "identity",     # keep Content-Length accurate
            },
        )
        downloaded, last_emit = 0, 0.0
        with urllib.request.urlopen(req, timeout=self.IDLE_TIMEOUT) as resp:
            total_size = int(resp.headers.get("Content-Length", 0) or 0)
            self.progress.emit(0, total_size)
            with open(temp_path, "wb") as f:
                while True:
                    if self.isInterruptionRequested():
                        return -1, total_size
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_emit > 0.1:
                        last_emit = now
                        self.progress.emit(downloaded, total_size)
        self.progress.emit(downloaded, total_size)
        return downloaded, total_size

    def _create_temp_path(self) -> str:
        suffix = ".exe" if sys.platform == "win32" else ""
        # Download installers to %TEMP% (never inside {app}); portable exe next to itself if writable
        if self.download_url.endswith("PageSmith-Setup.exe"):
            fd, temp_path = tempfile.mkstemp(prefix="PageSmith_Setup_", suffix=suffix)
            os.close(fd)
            return temp_path
        exe_dir = os.path.dirname(real_exe_path()) if getattr(sys, "frozen", False) else ""
        if exe_dir and _can_write_dir(exe_dir):
            fd, temp_path = tempfile.mkstemp(prefix="PageSmith_update_", suffix=suffix, dir=exe_dir)
        else:
            fd, temp_path = tempfile.mkstemp(prefix="PageSmith_update_", suffix=suffix)
        os.close(fd)
        return temp_path

    def run(self):
        temp_path = self._create_temp_path()
        last_err = "unknown error"
        try:
            for attempt in range(1, self.ATTEMPTS + 1):
                try:
                    downloaded, total_size = self._download_once(temp_path)
                    if downloaded < 0:                      # user cancelled
                        self._cleanup(temp_path)
                        return
                    if (total_size > 0 and downloaded != total_size) or not is_valid_binary(temp_path):
                        raise RuntimeError(f"Incomplete or invalid download ({downloaded} bytes received).")
                    self.finished.emit(temp_path)
                    return
                except Exception as exc:
                    last_err = f"{type(exc).__name__}: {exc}"
                    if self.isInterruptionRequested():
                        self._cleanup(temp_path)
                        return
                    time.sleep(1.5)
            self._cleanup(temp_path)
            self.failed.emit(f"{last_err}\n\n(tried {self.ATTEMPTS} times)")
        except Exception as exc:
            self._cleanup(temp_path)
            self.failed.emit(str(exc))

    @staticmethod
    def _cleanup(path: str):
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


class UpdaterPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self._checker: UpdateCheckWorker | None = None
        self._downloader: UpdateDownloadWorker | None = None

        _cleanup_old_binary()

        # Place Check for Updates in the unified More menu (and subtle welcome footer)
        ctx.add_more_separator()
        ctx.add_more_action("Check for Updates…", lambda: self.check_for_updates(manual=True))
        if hasattr(ctx, "add_welcome_footer_action"):
            ctx.add_welcome_footer_action("Check for Updates", lambda: self.check_for_updates(manual=True))
        else:
            ctx.add_welcome_action("Check Updates", lambda: self.check_for_updates(manual=True))

        # Silent check 2 seconds after startup
        QTimer.singleShot(2000, lambda: self.check_for_updates(manual=False))

    def check_for_updates(self, manual: bool = False):
        if self._checker and self._checker.isRunning():
            return
        if manual:
            self.ctx.status_bar.showMessage("Checking GitHub for updates…")
        self._checker = UpdateCheckWorker(self.ctx.github_repo, self.ctx.app_version, manual=manual)
        self._checker.update_available.connect(self._prompt_update)
        self._checker.up_to_date.connect(
            lambda ver: QMessageBox.information(self.ctx.window, "PageSmith Up to Date", f"You are running the latest version ({ver}).")
        )
        self._checker.check_failed.connect(
            lambda msg: QMessageBox.warning(self.ctx.window, "Update Check", msg)
        )
        self._checker.start()

    def _prompt_update(self, latest_tag: str, download_url: str, notes: str):
        if not getattr(sys, "frozen", False):
            QMessageBox.information(
                self.ctx.window,
                f"Update Available ({latest_tag})",
                f"PageSmith {latest_tag} is available on GitHub!\nRun 'git pull' to update your local source checkout."
            )
            return

        reply = QMessageBox.question(
            self.ctx.window,
            f"Update Available — PageSmith {latest_tag}",
            f"A new version of PageSmith ({latest_tag}) is available! (Current: {self.ctx.app_version})\n\n"
            f"Release Notes:\n{notes[:400]}\n\n"
            f"Download and replace PageSmith automatically now?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes
        )
        if reply == QMessageBox.Yes:
            self._start_self_update(latest_tag, download_url)

    def _start_self_update(self, latest_tag: str, download_url: str):
        label = f"Downloading PageSmith {latest_tag}…"
        prog = QProgressDialog(label, "Cancel", 0, 100, self.ctx.window)
        prog.setWindowTitle("Updating PageSmith")
        prog.setWindowModality(Qt.WindowModal)
        prog.setAutoClose(False)
        prog.setAutoReset(False)
        prog.setMinimumDuration(0)
        prog.setRange(0, 0)                    # busy bar until we know the size / first bytes arrive
        prog.show()

        self._downloader = UpdateDownloadWorker(download_url, self.ctx.app_version)
        worker = self._downloader
        state = {"done": False}

        def on_progress(done: int, total: int):
            mb = done / 1048576
            if total > 0:
                if prog.maximum() != 100:
                    prog.setRange(0, 100)
                prog.setValue(int(done * 100 / total))
                prog.setLabelText(f"{label}\n{mb:.1f} / {total / 1048576:.1f} MB")
            else:
                prog.setRange(0, 0)
                prog.setLabelText(f"{label}\n{mb:.1f} MB (size unknown)")

        def on_cancel():
            if not state["done"]:
                worker.requestInterruption()

        def on_downloaded(temp_bin_path: str):
            state["done"] = True
            prog.close()
            if download_url.endswith("PageSmith-Setup.exe"):
                self._launch_windows_installer(temp_bin_path)
            else:
                self._apply_binary_replacement(temp_bin_path)

        def on_failed(err: str):
            state["done"] = True
            prog.close()
            QMessageBox.critical(
                self.ctx.window, "Update Failed",
                f"Failed to download update:\n{err}\n\n"
                f"You can also download the latest release manually from\n"
                f"https://github.com/{self.ctx.github_repo}/releases/latest")

        worker.progress.connect(on_progress)
        prog.canceled.connect(on_cancel)
        worker.finished.connect(on_downloaded)
        worker.failed.connect(on_failed)
        worker.start()

    def _launch_windows_installer(self, setup_path: str):
        """Launch PageSmith-Setup.exe silently (with UAC if needed) and relaunch after upgrade."""
        if not self.ctx.window.confirm_close_all():
            try:
                os.remove(setup_path)
            except OSError:
                pass
            return
        for i in range(self.ctx.tabs.count()):
            tab = self.ctx.tabs.widget(i)
            if hasattr(tab, "dispose"):
                tab.dispose()
        try:
            exe_dir = os.path.dirname(real_exe_path())
            params = f'/SP- /SILENT /CLOSEAPPLICATIONS /DIR="{exe_dir}"'
            if sys.platform == "win32":
                import ctypes
                needs_admin = not _can_write_dir(exe_dir)
                verb = "runas" if needs_admin else "open"
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, verb, setup_path, params, tempfile.gettempdir(), 1
                )
                if rc <= 32:
                    raise OSError(f"ShellExecuteW returned code {rc}")
            else:
                subprocess.Popen([setup_path], start_new_session=True, close_fds=True)
            QApplication.quit()
        except Exception as exc:
            QMessageBox.critical(
                self.ctx.window, "Installer Launch Failed",
                f"Downloaded installer to:\n{setup_path}\n\nCould not start it automatically: {exc}"
            )

    def _apply_binary_replacement(self, new_bin_path: str):
        current_exe = real_exe_path()
        exe_dir = os.path.dirname(current_exe)

        # If folder isn't writable (e.g. Program Files), inform user instead of failing silently
        if not _can_write_dir(exe_dir):
            QMessageBox.warning(
                self.ctx.window, "Update Needs Manual Replace",
                f"PageSmith cannot write to:\n{exe_dir}\n\n"
                f"The new version has been downloaded to:\n{new_bin_path}\n\n"
                f"Please close PageSmith and replace the executable manually (or move PageSmith to a writable folder)."
            )
            return

        # Offer to save unsaved edits first; abort the update if the user cancels
        if not self.ctx.window.confirm_close_all():
            try:
                os.remove(new_bin_path)
            except OSError:
                pass
            return

        reopen_args = [self.ctx.tabs.widget(i).file_path for i in range(self.ctx.tabs.count())
                       if hasattr(self.ctx.tabs.widget(i), "file_path")]
        for i in range(self.ctx.tabs.count()):
            tab = self.ctx.tabs.widget(i)
            if hasattr(tab, "dispose"):
                tab.dispose()

        env = clean_child_env()

        if sys.platform == "win32":
            expected_size = os.path.getsize(new_bin_path)
            bat_fd, bat_path = tempfile.mkstemp(prefix="pagesmith_swap_", suffix=".bat")
            os.close(bat_fd)
            bat_script = build_windows_swap_script(
                new_bin_path, current_exe, expected_size,
                reopen_args, [os.getpid(), os.getppid()],
            )
            with open(bat_path, "w", encoding="utf-8") as f:
                f.write(bat_script)

            subprocess.Popen(
                ["cmd.exe", "/c", bat_path],
                env=env, cwd=tempfile.gettempdir(), close_fds=True,
                creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP),
            )
        else:
            os.chmod(new_bin_path, 0o755)
            os.replace(new_bin_path, current_exe)       # rename over the running binary is allowed
            subprocess.Popen([current_exe] + reopen_args, env=env, cwd=os.path.expanduser("~"),
                             start_new_session=True, close_fds=True)
        QApplication.quit()


def register(ctx):
    return UpdaterPlugin(ctx)
