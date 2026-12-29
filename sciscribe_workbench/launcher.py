"""Single-click Windows Desktop Launcher for LazyPlotter (zero terminal required!).

When packaged with PyInstaller (--onefile --noconsole) or executed directly:
1. Resolves writable workspace directory beside the EXE (so config/, layouts/, state/, runs/
   persist cleanly next to LazyPlotter.exe!).
2. Starts the local ThreadingHTTPServer on 127.0.0.1:8790 (or next free loopback port).
3. Automatically opens the user's default browser to the LazyPlotter UI.
4. Shows a compact native desktop control card (Open UI / Emergency Stop / Open Data Folder / Exit)
   so the user never sees a black console window and can shut down cleanly with one click!
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path

from sciscribe_workbench.server import create_server


def _resolve_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _pick_free_port(preferred: int = 8790) -> int:
    for port in [preferred] + list(range(preferred + 1, preferred + 20)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def run_desktop_app(*, open_browser: bool = True, headless: bool = False, port_override: int | None = None) -> int:
    base_dir = _resolve_base_dir()
    port = port_override if port_override is not None else _pick_free_port(8790)
    httpd, ctx = create_server(host="127.0.0.1", port=port, base_dir=base_dir)
    actual_port = httpd.server_port
    url = f"http://127.0.0.1:{actual_port}"

    srv_thread = threading.Thread(target=httpd.serve_forever, name="sciscribe-http", daemon=True)
    srv_thread.start()

    if open_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()

    if headless:
        try:
            srv_thread.join()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()
        return 0

    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.title("LazyPlotter v0.7")
    root.geometry("430x260")
    root.resizable(False, False)
    root.configure(bg="#f4f6fa")

    tk.Label(
        root, text="LazyPlotter v0.7", fg="#0f172a", bg="#f4f6fa",
        font=("Microsoft YaHei UI", 13, "bold"),
    ).pack(pady=(14, 2))
    tk.Label(
        root, text="一次标定多次使用 · 随意固定自动纠偏 · PPT 自由排版", fg="#64748b", bg="#f4f6fa",
        font=("Microsoft YaHei UI", 9),
    ).pack(pady=(0, 10))

    info_frame = tk.Frame(root, bg="#ffffff", bd=1, relief="solid", highlightbackground="#e2e8f0")
    info_frame.pack(fill="x", padx=18, pady=4)
    status_var = tk.StringVar(
        value=f"地址: {url}\n串口: {ctx.daemon.transport.name}\n相机: {ctx.camera.label}"
    )
    tk.Label(
        info_frame, textvariable=status_var, justify="left", anchor="w",
        fg="#334155", bg="#ffffff", font=("Consolas", 9), padx=10, pady=8,
    ).pack(fill="x")

    btn_frame = tk.Frame(root, bg="#f4f6fa")
    btn_frame.pack(fill="x", padx=18, pady=(12, 6))

    def on_open_ui() -> None:
        webbrowser.open(url)

    def on_estop() -> None:
        ctx.daemon.trigger_estop("Desktop Launcher ESTOP")
        messagebox.showwarning("已触发急停", "已向串口线程发送暂停指令 '!' 并锁存 ESTOP。\n请确认机械停止后再在界面复位。")

    def on_open_dir() -> None:
        try:
            os.startfile(str(base_dir))  # type: ignore[attr-defined]
        except Exception:
            pass

    def on_quit() -> None:
        try:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()
        finally:
            root.destroy()

    tk.Button(
        btn_frame, text="🌐 打开工作台界面", command=on_open_ui,
        bg="#4f46e5", fg="#ffffff", activebackground="#4338ca", relief="flat",
        font=("Microsoft YaHei UI", 9, "bold"), pady=6,
    ).pack(side="left", expand=True, fill="x", padx=(0, 4))

    tk.Button(
        btn_frame, text="⛔ 急停 (!)", command=on_estop,
        bg="#e11d48", fg="#ffffff", activebackground="#be123c", relief="flat",
        font=("Microsoft YaHei UI", 9, "bold"), pady=6,
    ).pack(side="left", expand=True, fill="x", padx=4)

    btn_frame2 = tk.Frame(root, bg="#f4f6fa")
    btn_frame2.pack(fill="x", padx=18, pady=(2, 10))

    tk.Button(
        btn_frame2, text="📂 打开配置/排版目录", command=on_open_dir,
        bg="#ffffff", fg="#334155", relief="solid", bd=1, font=("Microsoft YaHei UI", 9), pady=5,
    ).pack(side="left", expand=True, fill="x", padx=(0, 4))

    tk.Button(
        btn_frame2, text="安全退出服务", command=on_quit,
        bg="#e2e8f0", fg="#1e293b", relief="flat", font=("Microsoft YaHei UI", 9), pady=5,
    ).pack(side="left", expand=True, fill="x", padx=(4, 0))

    root.protocol("WM_DELETE_WINDOW", on_quit)
    root.mainloop()
    return 0


def main() -> int:
    headless = "--headless" in sys.argv
    no_browser = "--no-browser" in sys.argv
    port_override = None
    for i, a in enumerate(sys.argv):
        if a == "--port-http" and i + 1 < len(sys.argv):
            port_override = int(sys.argv[i + 1])
    return run_desktop_app(open_browser=not no_browser, headless=headless, port_override=port_override)


if __name__ == "__main__":
    raise SystemExit(main())
