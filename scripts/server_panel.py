"""로컬 서버 관리 창 (개발용).

AI 서버(8000 가짜 카카오 / 8001 실제 카카오), 장소·루트 테스트 페이지(8090), 시간표 인식 페이지(8091)를
버튼으로 켜고 끈다. (이 PC는 Windows가 TCP 5263~5762를 예약해 두어 예전 5500 포트는 열리지 않는다.)
실행: scripts\\server_panel.bat 더블클릭, 또는 .venv\\Scripts\\python -m scripts.server_panel

- 로그는 레포 폴더의 *.log 파일에 쌓인다 (gitignore 됨).
- "끄기"는 그 포트를 쓰고 있는 프로세스를 끈다. 이 창 밖에서 띄운 서버도 끌 수 있다.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tkinter as tk
import urllib.request
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

REPO = Path(__file__).resolve().parent.parent
VENV_PY = REPO / ".venv" / "Scripts" / "python.exe"
TEST_WEB = Path(os.environ.get("SAI_TEST_WEB", r"C:\dev\test web"))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

AI_SERVERS = {
    8000: {"label": "AI 서버 8000 (가짜 카카오)", "kakao": "mock"},
    8001: {"label": "AI 서버 8001 (실제 카카오)", "kakao": "real"},
}
TEST_PORT = 8090
TIMETABLE_PORT = 8091  # 시간표 인식 페이지 (같은 serve.py, timetable.html을 연다)

# 이 창에서 띄운 프로세스 (아직 포트를 열기 전, 켜는 중일 때도 끌 수 있게)
LAUNCHED: dict[int, subprocess.Popen] = {}


# ------------------------------------------------------------ 포트·프로세스 도구


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def pids_on_port(port: int) -> set[int]:
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                         creationflags=NO_WINDOW).stdout
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == "LISTENING" and re.search(rf"[:.]{port}$", parts[1]):
            pids.add(int(parts[4]))
    return pids


def kill_port(port: int) -> int:
    pids = pids_on_port(port)
    proc = LAUNCHED.pop(port, None)
    if proc is not None and proc.poll() is None:
        pids.add(proc.pid)
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
    return len(pids)


def health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ai/v1/health", timeout=0.8) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - 꺼져 있거나 준비 중
        return None


def start_ai(port: int) -> None:
    env = dict(os.environ)
    env["KAKAO_CLIENT"] = AI_SERVERS[port]["kakao"]
    log = open(REPO / f"uvicorn-{port}.log", "ab")
    LAUNCHED[port] = subprocess.Popen(
        [str(VENV_PY), "-m", "uvicorn", "app.main:app", "--port", str(port)],
        cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
    )


def start_test_page(target_port: int, page_port: int = TEST_PORT) -> None:
    log = open(REPO / f"serve-{page_port}.log", "ab")
    LAUNCHED[page_port] = subprocess.Popen(
        [str(VENV_PY), "serve.py", "--port", str(page_port), "--target", f"http://127.0.0.1:{target_port}"],
        cwd=TEST_WEB, stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
    )


# ------------------------------------------------------------ 화면


class Panel(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("사이 AI 서버 관리")
        self.resizable(False, False)
        self.status_vars: dict[int, tk.StringVar] = {}
        self.test_target = tk.IntVar(value=8001)
        self.test_current_target: int | None = None
        self.timetable_target: int | None = None

        frm = ttk.Frame(self, padding=12)
        frm.grid()

        ttk.Label(frm, text="AI 서버", font=("", 10, "bold")).grid(row=0, column=0, sticky="w", pady=(0, 4))
        row = 1
        for port, info in AI_SERVERS.items():
            ttk.Label(frm, text=info["label"], width=26).grid(row=row, column=0, sticky="w")
            var = tk.StringVar(value="확인 중…")
            self.status_vars[port] = var
            ttk.Label(frm, textvariable=var, width=22).grid(row=row, column=1, sticky="w")
            ttk.Button(frm, text="켜기", command=lambda p=port: self.on_start_ai(p)).grid(row=row, column=2, padx=2)
            ttk.Button(frm, text="끄기", command=lambda p=port: self.on_stop(p)).grid(row=row, column=3, padx=2)
            ttk.Button(frm, text="문서", command=lambda p=port: webbrowser.open(f"http://127.0.0.1:{p}/docs")).grid(row=row, column=4, padx=2)
            row += 1

        ttk.Separator(frm).grid(row=row, column=0, columnspan=5, sticky="ew", pady=8)
        row += 1
        ttk.Label(frm, text=f"테스트 페이지 ({TEST_PORT})", font=("", 10, "bold")).grid(row=row, column=0, sticky="w")
        row += 1
        pick = ttk.Frame(frm)
        pick.grid(row=row, column=0, columnspan=2, sticky="w")
        ttk.Label(pick, text="연결할 AI 서버: ").pack(side="left")
        for port in AI_SERVERS:
            ttk.Radiobutton(pick, text=str(port), value=port, variable=self.test_target).pack(side="left")
        var = tk.StringVar(value="확인 중…")
        self.status_vars[TEST_PORT] = var
        row += 1
        ttk.Label(frm, textvariable=var, width=48).grid(row=row, column=0, columnspan=2, sticky="w")
        ttk.Button(frm, text="켜기/바꾸기", command=self.on_start_test).grid(row=row, column=2, padx=2)
        ttk.Button(frm, text="끄기", command=lambda: self.on_stop(TEST_PORT)).grid(row=row, column=3, padx=2)
        ttk.Button(frm, text="열기", command=lambda: webbrowser.open(f"http://127.0.0.1:{TEST_PORT}")).grid(row=row, column=4, padx=2)

        row += 1
        ttk.Separator(frm).grid(row=row, column=0, columnspan=5, sticky="ew", pady=8)
        row += 1
        ttk.Label(frm, text=f"시간표 인식 페이지 ({TIMETABLE_PORT})", font=("", 10, "bold")).grid(row=row, column=0, sticky="w")
        row += 1
        var = tk.StringVar(value="확인 중…")
        self.status_vars[TIMETABLE_PORT] = var
        ttk.Label(frm, textvariable=var, width=48).grid(row=row, column=0, columnspan=2, sticky="w")
        ttk.Button(frm, text="켜기", command=self.on_start_timetable).grid(row=row, column=2, padx=2)
        ttk.Button(frm, text="끄기", command=lambda: self.on_stop(TIMETABLE_PORT)).grid(row=row, column=3, padx=2)
        ttk.Button(frm, text="열기", command=lambda: webbrowser.open(f"http://127.0.0.1:{TIMETABLE_PORT}/timetable.html")).grid(row=row, column=4, padx=2)
        row += 1
        ttk.Label(frm, text="시간표 인식은 카카오를 안 써서 AI 서버 8000에 붙어요 (8000이 꺼져 있으면 8001)",
                  foreground="#6b7280").grid(row=row, column=0, columnspan=5, sticky="w")

        row += 1
        ttk.Separator(frm).grid(row=row, column=0, columnspan=5, sticky="ew", pady=8)
        row += 1
        ttk.Button(frm, text="전부 끄기", command=self.on_stop_all).grid(row=row, column=0, sticky="w")
        ttk.Label(frm, text="실제 카카오(8001)는 하루 무료 한도가 있어요", foreground="#a15c00").grid(row=row, column=1, columnspan=4, sticky="e")

        self.refresh()

    # ---- 동작
    def on_start_ai(self, port: int) -> None:
        if port_open(port):
            messagebox.showinfo("이미 켜져 있음", f"{port} 포트가 이미 켜져 있어요.")
            return
        if not VENV_PY.exists():
            messagebox.showerror("가상환경 없음", f"{VENV_PY} 가 없어요.")
            return
        start_ai(port)
        self.status_vars[port].set("켜는 중…")

    def on_start_test(self) -> None:
        if not (TEST_WEB / "serve.py").exists():
            messagebox.showerror("테스트 페이지 없음", f"{TEST_WEB}\\serve.py 가 없어요.")
            return
        target = self.test_target.get()
        if port_open(TEST_PORT):
            kill_port(TEST_PORT)
            self.after(800, lambda: self._launch_test(target))
        else:
            self._launch_test(target)
        if not port_open(target):
            messagebox.showwarning("AI 서버 꺼짐", f"연결할 AI 서버 {target}이 꺼져 있어요. 위에서 켜 주세요.")

    def on_start_timetable(self) -> None:
        if not (TEST_WEB / "timetable.html").exists():
            messagebox.showerror("시간표 페이지 없음", f"{TEST_WEB / 'timetable.html'} 이 없어요.")
            return
        if port_open(TIMETABLE_PORT):
            messagebox.showinfo("이미 켜져 있음", f"{TIMETABLE_PORT} 포트가 이미 켜져 있어요.")
            return
        target = 8000 if port_open(8000) or not port_open(8001) else 8001
        start_test_page(target, TIMETABLE_PORT)
        self.timetable_target = target
        self.status_vars[TIMETABLE_PORT].set("켜는 중…")
        if not port_open(target):
            messagebox.showwarning("AI 서버 꺼짐", f"AI 서버 {target}이 꺼져 있어요. 위에서 켜 주세요.")

    def _launch_test(self, target: int) -> None:
        start_test_page(target)
        self.test_current_target = target
        self.status_vars[TEST_PORT].set("켜는 중…")

    def on_stop(self, port: int) -> None:
        n = kill_port(port)
        self.status_vars[port].set("끄는 중…" if n else "꺼짐")
        if port == TEST_PORT:
            self.test_current_target = None
        if port == TIMETABLE_PORT:
            self.timetable_target = None

    def on_stop_all(self) -> None:
        for port in [TEST_PORT, TIMETABLE_PORT, *AI_SERVERS]:
            self.on_stop(port)

    # ---- 상태 표시 (2초마다)
    def refresh(self) -> None:
        for port in AI_SERVERS:
            if not port_open(port):
                starting = port in LAUNCHED and LAUNCHED[port].poll() is None
                self.status_vars[port].set("● 켜는 중…" if starting else "● 꺼짐")
                continue
            h = health(port)
            if h is None:
                self.status_vars[port].set("● 켜짐 (응답 대기)")
            else:
                self.status_vars[port].set(f"● 켜짐 · 장소 {h.get('placeCount')}곳 · {h.get('kakaoClient', '?')}")
        if port_open(TEST_PORT):
            h = health(TEST_PORT)  # 테스트 페이지는 /ai/v1/* 를 AI 서버로 넘김
            mode = h.get("kakaoClient") if h else None
            target = f"{self.test_current_target}" if self.test_current_target else "알 수 없음(밖에서 켬)"
            self.status_vars[TEST_PORT].set(
                f"● 켜짐 → AI {target}" + (f" · 카카오 {mode}" if mode else " · 연결된 AI 서버 꺼짐")
            )
        else:
            self.status_vars[TEST_PORT].set("● 꺼짐")
        if port_open(TIMETABLE_PORT):
            h = health(TIMETABLE_PORT)
            target = self.timetable_target or "알 수 없음(밖에서 켬)"
            self.status_vars[TIMETABLE_PORT].set(f"● 켜짐 → AI {target}" + ("" if h else " · 연결된 AI 서버 꺼짐"))
        else:
            self.status_vars[TIMETABLE_PORT].set("● 꺼짐")
        self.after(2000, self.refresh)


def main() -> None:
    if sys.platform != "win32":
        print("윈도우용 도구예요.")
    Panel().mainloop()


if __name__ == "__main__":
    main()
