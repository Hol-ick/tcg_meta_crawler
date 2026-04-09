"""
Marineford Collector GUI Launcher

Double-click to run. Handles venv creation, dependency installation,
Playwright browser setup, and the crawl pipeline -- all from a single window.

Build standalone .exe:
    pip install pyinstaller
    pyinstaller --onefile --noconsole --name Marineford_Collector launcher.py
"""

import os
import sys
import subprocess
import threading
import webbrowser
import tkinter as tk
from tkinter import ttk, scrolledtext
from pathlib import Path
from datetime import datetime

# ── Project root (works both as .py and as frozen .exe) ──
if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).parent
else:
    PROJECT_ROOT = Path(__file__).parent

VENV_DIR = PROJECT_ROOT / ".venv"
VENV_PYTHON = VENV_DIR / "Scripts" / "python.exe"
MAIN_PY = PROJECT_ROOT / "main.py"
REQUIREMENTS = PROJECT_ROOT / "requirements.txt"
SESSION_FILE = PROJECT_ROOT / "data" / "browser_session.json"

PYTHON_DOWNLOAD_URL = "https://www.python.org/downloads/"

# subprocess 한글 깨짐 방지 -- Windows cp949 대신 UTF-8 강제
_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


# ──────────────────────────────────────────────
#  Python discovery
# ──────────────────────────────────────────────
def find_system_python() -> str | None:
    """Return a working Python >= 3.11 command, or None."""
    candidates = ["python", "python3", "py -3"]
    for cmd in candidates:
        try:
            r = subprocess.run(
                cmd.split() + ["--version"],
                capture_output=True, text=True, timeout=10,
            )
            version_str = (r.stdout + r.stderr).strip()
            for token in version_str.split():
                parts = token.split(".")
                if len(parts) >= 2 and parts[0].isdigit():
                    major, minor = int(parts[0]), int(parts[1])
                    if major == 3 and minor >= 11:
                        return cmd
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return None


# ──────────────────────────────────────────────
#  GUI
# ──────────────────────────────────────────────
class MarinefordApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Marineford Collector")
        self.root.geometry("750x550")
        self.root.minsize(600, 420)
        self.root.configure(bg="#f5f5f5")

        self.process: subprocess.Popen | None = None
        self.running = False

        self._build_ui()

        # Check environment after UI is shown
        self.root.after(300, self._check_environment)

    # ── UI construction ──────────────────────────────────────
    def _build_ui(self):
        style = ttk.Style()
        style.theme_use("clam")

        # --- Title ---
        title = ttk.Label(
            self.root, text="Marineford Collector",
            font=("Segoe UI", 16, "bold"),
        )
        title.pack(pady=(12, 0))
        subtitle = ttk.Label(
            self.root, text="X (Twitter) 대회 결과 수집기",
            font=("Segoe UI", 9),
        )
        subtitle.pack()

        # --- Date frame ---
        date_frame = ttk.LabelFrame(
            self.root, text="  수집 기간 (YYMMDD)  ", padding=(15, 8),
        )
        date_frame.pack(fill="x", padx=15, pady=(10, 5))

        row = ttk.Frame(date_frame)
        row.pack(fill="x")

        ttk.Label(row, text="시작일").grid(row=0, column=0, sticky="w")
        self.since_var = tk.StringVar(value="260101")
        since_entry = ttk.Entry(row, textvariable=self.since_var, width=12,
                                font=("Consolas", 11))
        since_entry.grid(row=0, column=1, padx=(8, 5))

        ttk.Label(row, text="  ~  ", font=("Segoe UI", 11)).grid(
            row=0, column=2,
        )

        ttk.Label(row, text="종료일").grid(row=0, column=3, sticky="w")
        self.until_var = tk.StringVar(value="")
        until_entry = ttk.Entry(row, textvariable=self.until_var, width=12,
                                font=("Consolas", 11))
        until_entry.grid(row=0, column=4, padx=(8, 5))

        ttk.Label(row, text="비워두면 오늘", foreground="#888").grid(
            row=0, column=5, padx=(5, 0),
        )

        hint = ttk.Label(
            date_frame,
            text="예) 260401 = 2026-04-01",
            foreground="#888", font=("Segoe UI", 8),
        )
        hint.pack(anchor="w", pady=(4, 0))

        # --- Button frame ---
        btn_frame = ttk.Frame(self.root)
        btn_frame.pack(fill="x", padx=15, pady=5)

        self.start_btn = ttk.Button(
            btn_frame, text="  크롤링 시작  ", command=self._on_start,
        )
        self.start_btn.pack(side="left")

        self.stop_btn = ttk.Button(
            btn_frame, text="  중지  ", command=self._on_stop, state="disabled",
        )
        self.stop_btn.pack(side="left", padx=8)

        self.login_btn = ttk.Button(
            btn_frame, text="  X 로그인  ", command=self._on_login,
        )
        self.login_btn.pack(side="left", padx=8)

        self.open_btn = ttk.Button(
            btn_frame, text="  output 폴더 열기  ", command=self._open_output,
        )
        self.open_btn.pack(side="right")

        self.status_var = tk.StringVar(value="확인 중...")
        status_lbl = ttk.Label(
            btn_frame, textvariable=self.status_var,
            font=("Segoe UI", 9), foreground="#555",
        )
        status_lbl.pack(side="right", padx=10)

        # --- Log area ---
        log_frame = ttk.LabelFrame(self.root, text="  로그  ", padding=5)
        log_frame.pack(fill="both", expand=True, padx=15, pady=(5, 12))

        self.log_text = scrolledtext.ScrolledText(
            log_frame, wrap="word", font=("Consolas", 9),
            bg="#1e1e1e", fg="#cccccc", insertbackground="#cccccc",
            selectbackground="#264f78",
        )
        self.log_text.pack(fill="both", expand=True)

    # ── Logging ──────────────────────────────────────────────
    def _log(self, msg: str):
        """Append a line to the log (thread-safe via root.after)."""
        def _append():
            self.log_text.insert("end", msg + "\n")
            self.log_text.see("end")
        self.root.after(0, _append)

    def _log_section(self, title: str):
        self._log(f"\n{'=' * 50}")
        self._log(f"  {title}")
        self._log(f"{'=' * 50}\n")

    # ── Environment check ────────────────────────────────────
    def _check_environment(self):
        if VENV_PYTHON.exists():
            try:
                r = subprocess.run(
                    [str(VENV_PYTHON), "--version"],
                    capture_output=True, text=True, timeout=10,
                )
                if r.returncode == 0:
                    has_session = SESSION_FILE.exists()
                    if has_session:
                        self.status_var.set("준비 완료")
                        self._log("환경 확인 완료. 크롤링 시작 버튼을 누르세요.")
                    else:
                        self.status_var.set("X 로그인 필요")
                        self._log("환경 확인 완료.")
                        self._log("")
                        self._log("[!] X 로그인 세션이 없습니다.")
                        self._log("    'X 로그인' 버튼을 눌러 먼저 로그인하세요.")
                    return
            except (subprocess.TimeoutExpired, OSError):
                pass
            self._log("가상환경이 손상되었습니다. 시작 시 자동 재생성합니다.")
            self.status_var.set("환경 재설정 필요")
        else:
            self._log("첫 실행입니다. 크롤링 시작을 누르면 환경을 자동으로 구성합니다.")
            self._log("(패키지 설치 + 브라우저 다운로드로 첫 회에 2~3분 소요)")
            self.status_var.set("초기 설정 필요 (자동)")

    # ── Setup pipeline ───────────────────────────────────────
    def _setup_environment(self) -> bool:
        """Create venv, install deps, install Playwright. Returns success."""
        python_cmd: str | None = None
        if VENV_PYTHON.exists():
            try:
                r = subprocess.run(
                    [str(VENV_PYTHON), "--version"],
                    capture_output=True, text=True, timeout=10,
                )
                if r.returncode == 0:
                    python_cmd = str(VENV_PYTHON)
            except (subprocess.TimeoutExpired, OSError):
                pass

        if python_cmd is None:
            self._log("[1/3] Python 검색 중...")
            sys_python = find_system_python()
            if sys_python is None:
                self._log("")
                self._log("[ERROR] Python 3.11 이상이 설치되어 있지 않습니다.")
                self._log("")
                self._log("  아래 링크에서 Python을 설치한 후 다시 실행하세요:")
                self._log(f"  {PYTHON_DOWNLOAD_URL}")
                self._log("")
                self._log("  [중요] 설치할 때 'Add Python to PATH' 반드시 체크!")
                self._log("")
                webbrowser.open(PYTHON_DOWNLOAD_URL)
                return False

            self._log(f"  Python 발견: {sys_python}")

            if VENV_DIR.exists():
                self._log("  손상된 가상환경 삭제 중...")
                subprocess.run(
                    ["rmdir", "/s", "/q", str(VENV_DIR)],
                    shell=True, capture_output=True,
                )

            self._log("  가상환경 생성 중...")
            r = subprocess.run(
                sys_python.split() + ["-m", "venv", str(VENV_DIR)],
                capture_output=True, text=True,
            )
            if r.returncode != 0:
                self._log(f"[ERROR] 가상환경 생성 실패:\n{r.stderr}")
                return False
            self._log("  가상환경 생성 완료.")

        self._log("[2/3] 패키지 설치 중...")
        r = subprocess.run(
            [str(VENV_PYTHON), "-m", "pip", "install",
             "-r", str(REQUIREMENTS), "-q"],
            capture_output=True, text=True,
            cwd=str(PROJECT_ROOT),
        )
        if r.returncode != 0:
            self._log(f"[ERROR] 패키지 설치 실패:\n{r.stderr}")
            return False
        self._log("  패키지 설치 완료.")

        self._log("[3/3] Playwright Chromium 설치 확인 중...")
        r = subprocess.run(
            [str(VENV_PYTHON), "-m", "playwright", "install", "chromium"],
            capture_output=True, text=True,
            cwd=str(PROJECT_ROOT),
        )
        if r.returncode != 0:
            self._log(f"[ERROR] Playwright 설치 실패:\n{r.stderr}")
            return False
        self._log("  Playwright 준비 완료.")

        return True

    # ── Date validation ──────────────────────────────────────
    def _validate_date(self, s: str, label: str) -> bool:
        if not s:
            return True
        if len(s) != 6 or not s.isdigit():
            self._log(f"[ERROR] {label}: '{s}' -- YYMMDD 6자리 숫자로 입력하세요.")
            return False
        try:
            datetime.strptime(s, "%y%m%d")
            return True
        except ValueError:
            self._log(f"[ERROR] {label}: '{s}' -- 존재하지 않는 날짜입니다.")
            return False

    # ── Button state helpers ─────────────────────────────────
    def _set_busy(self, busy: bool):
        state = "disabled" if busy else "normal"
        self.start_btn.config(state=state)
        self.login_btn.config(state=state)
        self.stop_btn.config(state="normal" if busy else "disabled")

    # ── Start / Stop ─────────────────────────────────────────
    def _on_start(self):
        since = self.since_var.get().strip()
        until = self.until_var.get().strip()

        if not self._validate_date(since, "시작일"):
            return
        if not self._validate_date(until, "종료일"):
            return

        self._set_busy(True)
        self.status_var.set("실행 중...")

        threading.Thread(
            target=self._run_pipeline, args=(since, until), daemon=True,
        ).start()

    def _on_stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self._log("\n[사용자에 의해 중지됨]")
            self._finish(success=False)

    # ── Login ────────────────────────────────────────────────
    def _on_login(self):
        self._set_busy(True)
        self.status_var.set("로그인 중...")
        threading.Thread(target=self._run_login, daemon=True).start()

    def _run_login(self):
        # Ensure environment is ready
        if not VENV_PYTHON.exists():
            self._log_section("환경 설정")
            if not self._setup_environment():
                self._finish(success=False)
                return

        self._log_section("X 로그인")
        self._log("브라우저가 열립니다. X(트위터)에 로그인하세요.")
        self._log("로그인 후 이 프로그램으로 돌아와 Enter를 누르면 세션이 저장됩니다.")
        self._log("")

        try:
            self.process = subprocess.Popen(
                [str(VENV_PYTHON), str(MAIN_PY), "--login"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=str(PROJECT_ROOT),
                env=_SUBPROCESS_ENV,
                encoding="utf-8",
                errors="replace",
            )
            for line in self.process.stdout:
                self._log(line.rstrip())
            self.process.wait()
            success = self.process.returncode == 0
        except Exception as e:
            self._log(f"[ERROR] {e}")
            success = False

        if success and SESSION_FILE.exists():
            self._log("\n로그인 완료! 이제 크롤링을 시작할 수 있습니다.")
        else:
            self._log("\n로그인에 실패했습니다. 다시 시도하세요.")

        self._finish(success=success)

    # ── Pipeline ─────────────────────────────────────────────
    def _run_pipeline(self, since: str, until: str):
        self.running = True

        if not VENV_PYTHON.exists():
            self._log_section("환경 설정")
            if not self._setup_environment():
                self._finish(success=False)
                return
        else:
            subprocess.run(
                [str(VENV_PYTHON), "-m", "pip", "install",
                 "-r", str(REQUIREMENTS), "-q"],
                capture_output=True, text=True,
                cwd=str(PROJECT_ROOT),
            )

        args = [
            str(VENV_PYTHON), str(MAIN_PY),
            "--handle", "Marineford_TCG",
            "--max-tweets", "3000",
        ]
        if since:
            args += ["--since", since]
        if until:
            args += ["--until", until]

        since_display = since or "260101"
        until_display = until or "오늘"
        self._log_section(f"크롤링: {since_display} ~ {until_display}")

        try:
            self.process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=str(PROJECT_ROOT),
                env=_SUBPROCESS_ENV,
                encoding="utf-8",
                errors="replace",
            )
            for line in self.process.stdout:
                if not self.running:
                    break
                self._log(line.rstrip())
            self.process.wait()
            success = self.process.returncode == 0
        except Exception as e:
            self._log(f"[ERROR] {e}")
            success = False

        self._finish(success=success)

    def _finish(self, success: bool):
        self.running = False
        self.process = None

        def _update():
            self._set_busy(False)
            if success:
                self.status_var.set("완료")
                self._log("\n수집 완료! output 폴더를 확인하세요.")
            else:
                self.status_var.set("오류 발생")

        self.root.after(0, _update)

    # ── Output folder ────────────────────────────────────────
    def _open_output(self):
        out_dir = PROJECT_ROOT / "output"
        out_dir.mkdir(exist_ok=True)
        os.startfile(str(out_dir))

    # ── Run ──────────────────────────────────────────────────
    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    MarinefordApp().run()
