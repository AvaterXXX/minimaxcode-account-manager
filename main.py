#!/usr/bin/env python3
"""MiniMax Code 账户管理器。"""
from __future__ import annotations

import json
import sys
import threading
import time
import traceback
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog
from typing import Any

import customtkinter as ctk

from manager import (
    AccountProfile,
    MiniMaxAccountManager,
    auth_badge,
    effective_auth_status,
    format_expiry,
)
from quota import format_reset_time, normalize_quota_line, quota_failure_label, split_quota_line
from relay import (
    TaskView,
    choose_relay_tasks,
    decide_relay_many,
    pull_resume_forward,
    read_task,
    relay_prompt,
    task_needs_resume,
)

ctk.set_appearance_mode("light")
ctk.set_default_color_theme("blue")

BG = "#FFFFFF"
BG_SOFT = "#F5F5F5"
BORDER = "#D0D0D0"
LINE = "#E6E6E6"
TEXT = "#1A1A1A"
TEXT_MUTED = "#5C5C5C"
PRIMARY = "#2563EB"
PRIMARY_HOVER = "#1D4ED8"
RELAY = "#C2410C"
RELAY_HOVER = "#9A3412"
DANGER = "#DC2626"
DANGER_BORDER = "#FECACA"
WARN = "#9A5B00"
SELECT_BG = "#F5F8FF"
QUOTA_W = 320
EXPIRY_W = 132
ACTION_W = 168
ROW_H = 64
TIP_SHOW_MS = 350
TIP_HIDE_MS = 80
BUTTON_TIPS = {
    "刷新": "立刻重新查询全部账户的额度。不是当前登录的过期账户会先换访问令牌。",
    "重启应用": "关掉 MiniMax Code 再打开。正在跑的任务会中断。",
    "切换后自动重启": "切换账户后自动关掉并重新打开 MiniMax Code，新登录才会生效。",
    "OAuth 登录": "用浏览器新登一个账户，只加入列表，不替换当前登录。",
    "保存当前": "把 MiniMax Code 里正在使用的登录存进账户库，不切换、不退出。",
    "合并完成项目": (
        "只有点击之后，才会先告诉你读到了哪些任务，再问你要不要合并额度。"
        "MiniMax Code 开着的话，正在运行的任务都会算上。没有正在运行的，就用最近这一条还没做完的。"
        "现在这个账户还有用量的话，这些任务就继续在这个账户上做。"
        "等这个账户的用量用完了，才会自动换到下一个还有用量的账户，并且重新打开 MiniMax Code，让这些任务一起接着做。"
        "保存的账户都没有用量了，就等到有用量恢复再继续。任务都做完了，或者你再点击一次，就停下来。"
    ),
    "导入账户": "从以前导出的快照文件或目录加入一个账户。",
    "重命名": "给选中的账户改一个显示名称，不改登录。",
    "删除账户": "从账户库删掉选中的快照，不退出 MiniMax Code 当前登录。",
    "打开数据目录": "打开 MiniMax Code 的数据目录。",
    "打开账户库": "打开这个工具保存账户快照的目录。",
    "切换": "用这一行的账户替换当前登录。勾了自动重启就会重启 MiniMax Code。",
    "复制": "把这一行的登录快照复制到剪贴板。不要贴到聊天或代码仓库。",
    "导出": "把这一行的登录快照保存成 JSON 文件。",
    "开始登录": "向 MiniMax 申请验证码，并打开无痕浏览器完成登录。",
    "复制验证码": "把验证码复制到剪贴板。",
    "取消": "停止这次登录，不改当前 MiniMax Code。",
}


class HoverTip:
    """悬停说明。同一时间只显示一条，按钮销毁时一起关掉。"""

    def __init__(self, app: ctk.CTk) -> None:
        self.app = app
        self._tip: tk.Toplevel | None = None
        self._after: str | None = None
        self._anchor: Any = None
        self._text = ""
        self.texts: dict[int, str] = {}
        self._showing = False
        self.app.bind("<Deactivate>", self._on_app_deactivate, add="+")

    def _on_app_deactivate(self, _event: Any) -> None:
        if self._showing:
            return
        self.hide_now()

    def attach(self, widget: Any, text: str) -> None:
        self.texts[id(widget)] = text
        widget.bind("<Enter>", lambda _event, item=widget, tip=text: self._schedule_show(item, tip), add="+")
        widget.bind("<Leave>", lambda _event: self._schedule_hide(), add="+")
        widget.bind("<Button-1>", lambda _event: self.hide_now(), add="+")
        widget.bind("<Destroy>", lambda _event, item=widget: self._forget(item), add="+")

    def _cancel(self) -> None:
        token = self._after
        self._after = None
        if token is None:
            return
        try:
            self.app.after_cancel(token)
        except tk.TclError:
            pass

    def _schedule_show(self, widget: Any, text: str) -> None:
        self._cancel()
        if self._tip is not None and self._anchor is widget and self._text == text:
            return
        if self._tip is not None and self._anchor is not widget:
            self._destroy_tip()
        self._anchor = widget
        self._text = text
        try:
            self._after = self.app.after(TIP_SHOW_MS, self._show)
        except tk.TclError:
            self._after = None

    def _schedule_hide(self) -> None:
        self._cancel()
        try:
            self._after = self.app.after(TIP_HIDE_MS, self._hide)
        except tk.TclError:
            self._after = None

    def hide_now(self) -> None:
        self._cancel()
        self._destroy_tip()

    def _forget(self, widget: Any) -> None:
        self.texts.pop(id(widget), None)
        if self._anchor is widget:
            self.hide_now()

    def _pointer_inside(self, widget: Any) -> bool:
        try:
            if widget is None or not int(widget.winfo_exists()):
                return False
            px, py = widget.winfo_pointerxy()
            x = widget.winfo_rootx()
            y = widget.winfo_rooty()
            return x <= px < x + widget.winfo_width() and y <= py < y + widget.winfo_height()
        except tk.TclError:
            return False

    def _destroy_tip(self) -> None:
        tip = self._tip
        self._tip = None
        if tip is None:
            return
        try:
            tip.destroy()
        except tk.TclError:
            pass

    def _hide(self) -> None:
        self._after = None
        if self._anchor is not None and self._pointer_inside(self._anchor):
            return
        if self._tip is not None and self._pointer_inside(self._tip):
            return
        self._destroy_tip()

    def _root_hwnd(self, widget: Any) -> int:
        if sys.platform != "win32":
            return 0
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        return int(user32.GetAncestor(wintypes.HWND(int(widget.winfo_id())), 2))

    def _app_foreground(self) -> bool:
        if sys.platform != "win32":
            try:
                return bool(self.app.winfo_viewable())
            except tk.TclError:
                return False
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        try:
            return int(user32.GetForegroundWindow() or 0) == self._root_hwnd(self.app)
        except (OSError, tk.TclError, ValueError):
            return False

    def _own_and_show(self, tip: tk.Toplevel, x: int, y: int, width: int, height: int) -> None:
        """Stack the tip with this app. A topmost tip stays above other programs."""
        tip.geometry(f"{width}x{height}+{x}+{y}")
        if sys.platform != "win32":
            try:
                tip.transient(self.app)
            except tk.TclError:
                pass
            tip.deiconify()
            return
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.SetWindowLongPtrW.restype = ctypes.c_void_p
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        self._showing = True
        try:
            tip.deiconify()
            tip.update_idletasks()
            # winfo_id() is the inner client. Owner has to be set on the outer window.
            tip_outer = wintypes.HWND(self._root_hwnd(tip))
            user32.SetWindowLongPtrW(tip_outer, -8, ctypes.c_void_p(self._root_hwnd(self.app)))
            shown = user32.SetWindowPos(
                tip_outer,
                wintypes.HWND(0),
                int(x),
                int(y),
                int(width),
                int(height),
                0x0010 | 0x0040,
            )
        finally:
            self._showing = False
        if not shown:
            raise OSError("SetWindowPos failed")

    def _show(self) -> None:
        self._after = None
        if not self._app_foreground():
            return
        widget = self._anchor
        text = self._text
        try:
            if widget is None or not int(widget.winfo_exists()):
                return
            if not self._pointer_inside(widget):
                return
            x = int(widget.winfo_rootx())
            y = int(widget.winfo_rooty() + widget.winfo_height() + 6)
        except tk.TclError:
            return
        self._destroy_tip()
        tip = tk.Toplevel(self.app)
        tip.overrideredirect(True)
        try:
            tip.attributes("-alpha", 0)
        except tk.TclError:
            pass
        tip.withdraw()
        label = tk.Label(
            tip,
            text=text,
            bg="#1A1A1A",
            fg="#FFFFFF",
            font=("Segoe UI", 11),
            justify="left",
            padx=10,
            pady=6,
            wraplength=420,
        )
        label.pack()
        tip.bind("<Enter>", lambda _event: self._cancel(), add="+")
        tip.bind("<Leave>", lambda _event: self._schedule_hide(), add="+")
        label.bind("<Enter>", lambda _event: self._cancel(), add="+")
        label.bind("<Leave>", lambda _event: self._schedule_hide(), add="+")
        tip.update_idletasks()
        width = int(tip.winfo_reqwidth())
        height = int(tip.winfo_reqheight())
        # winfo_screenwidth() is the DPI-logical size. winfo_rootx() and
        # Toplevel geometry are physical pixels, so that width clamps a
        # right-side tip toward the middle of the window.
        origin_x = int(self.app.winfo_vrootx())
        origin_y = int(self.app.winfo_vrooty())
        screen_r = origin_x + int(self.app.winfo_vrootwidth())
        screen_b = origin_y + int(self.app.winfo_vrootheight())
        if x + width > screen_r - 8:
            x = max(origin_x + 8, screen_r - width - 8)
        if x < origin_x + 8:
            x = origin_x + 8
        if y + height > screen_b - 8:
            try:
                y = max(origin_y + 8, int(widget.winfo_rooty()) - height - 6)
            except tk.TclError:
                y = origin_y + 8
        if y < origin_y + 8:
            y = origin_y + 8
        self._tip = tip
        try:
            self._own_and_show(tip, x, y, width, height)
            tip.attributes("-alpha", 1)
        except (tk.TclError, OSError):
            self._destroy_tip()


def build_prompt_card(
    parent: tk.Misc,
    title: str,
    body: str,
    on_close: Any,
    *,
    confirm: str | None = None,
    items: tuple[tuple[str, str], ...] = (),
    ask: str = "",
    detail: str = "",
    more: int = 0,
) -> ctk.CTkFrame:
    """窗口中间的白卡片。样式跟右侧操作按钮同一套，不用系统提示框。"""
    shell = ctk.CTkFrame(parent, fg_color="#E6E6E6", corner_radius=6)
    card = ctk.CTkFrame(
        shell,
        fg_color=BG,
        corner_radius=4,
        border_width=1,
        border_color=BORDER,
    )
    card.pack(padx=(0, 2), pady=(0, 3))
    width_lock = tk.Frame(card, height=1, width=460, bg=BG, borderwidth=0, highlightthickness=0)
    width_lock.pack(fill="x")
    width_lock.pack_propagate(False)

    title_font = ctk.CTkFont(family="Segoe UI", size=16, weight="bold")
    body_font = ctk.CTkFont(family="Segoe UI", size=13)
    note_font = ctk.CTkFont(family="Segoe UI", size=12)
    ctk.CTkLabel(
        card,
        text=title,
        font=title_font,
        text_color=TEXT,
        anchor="w",
    ).pack(fill="x", padx=16, pady=(16, 6))
    ctk.CTkLabel(
        card,
        text=body,
        font=body_font,
        text_color=TEXT,
        anchor="w",
        justify="left",
        wraplength=428,
    ).pack(fill="x", padx=16, pady=(0, 10))

    shown = items[:12]
    if shown:
        if len(shown) > 4:
            box: Any = ctk.CTkScrollableFrame(card, fg_color=BG, height=168, corner_radius=0)
        else:
            box = ctk.CTkFrame(card, fg_color="transparent")
        box.pack(fill="x", padx=16, pady=(0, 8))
        for task_title, note in shown:
            row = ctk.CTkFrame(box, fg_color=BG_SOFT, corner_radius=4)
            row.pack(fill="x", pady=(0, 6))
            ctk.CTkLabel(
                row,
                text=task_title,
                font=body_font,
                text_color=TEXT,
                anchor="w",
                justify="left",
                wraplength=400,
            ).pack(fill="x", padx=10, pady=(8, 0))
            ctk.CTkLabel(
                row,
                text=note,
                font=note_font,
                text_color=TEXT_MUTED,
                anchor="w",
            ).pack(fill="x", padx=10, pady=(0, 8))
    if more > 0:
        ctk.CTkLabel(
            card,
            text=f"还有 {more} 个，确定之后也会一起接着做。",
            font=note_font,
            text_color=TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(0, 8))
    if ask:
        ctk.CTkLabel(
            card,
            text=ask,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=TEXT,
            anchor="w",
            justify="left",
            wraplength=428,
        ).pack(fill="x", padx=16, pady=(2, 4))
    if detail:
        ctk.CTkLabel(
            card,
            text=detail,
            font=note_font,
            text_color=TEXT_MUTED,
            anchor="w",
            justify="left",
            wraplength=428,
        ).pack(fill="x", padx=16, pady=(0, 8))

    buttons = ctk.CTkFrame(card, fg_color="transparent")
    buttons.pack(fill="x", padx=16, pady=(4, 16))
    if confirm:
        yes = ctk.CTkButton(
            buttons,
            text=confirm,
            width=96,
            height=32,
            corner_radius=4,
            fg_color=RELAY,
            hover_color=RELAY_HOVER,
            text_color="#FFFFFF",
            font=body_font,
            command=lambda: on_close(True),
        )
        yes.pack(side="right")
        ctk.CTkButton(
            buttons,
            text="先不合并",
            width=96,
            height=32,
            corner_radius=4,
            fg_color="#FFFFFF",
            hover_color="#F3F3F3",
            text_color=TEXT,
            border_width=1,
            border_color=BORDER,
            font=body_font,
            command=lambda: on_close(False),
        ).pack(side="right", padx=(0, 8))
    else:
        yes = ctk.CTkButton(
            buttons,
            text="知道了",
            width=96,
            height=32,
            corner_radius=4,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            text_color="#FFFFFF",
            font=body_font,
            command=lambda: on_close(True),
        )
        yes.pack(side="right")

    shell.update_idletasks()
    parent_height = parent.winfo_height()
    if parent_height > 160 and shell.winfo_reqheight() + 32 >= parent_height:
        shell.place(relx=0.5, y=12, anchor="n")
    else:
        shell.place(relx=0.5, rely=0.46, anchor="center")
    shell.lift()

    def on_escape(_event: Any) -> str:
        on_close(False)
        return "break"

    def on_return(_event: Any) -> str:
        if confirm is None:
            on_close(True)
        return "break"

    shell.bind("<Escape>", on_escape)
    shell.bind("<Return>", on_return)
    try:
        yes.focus_set()
    except tk.TclError:
        pass
    return shell


def present_prompt_card(
    parent: tk.Misc,
    title: str,
    body: str,
    *,
    confirm: str | None = None,
    items: tuple[tuple[str, str], ...] = (),
    ask: str = "",
    detail: str = "",
    more: int = 0,
) -> bool:
    accepted = {"value": False}
    holder: dict[str, Any] = {}

    def close(ok: bool) -> None:
        accepted["value"] = ok
        shell = holder.get("shell")
        if shell is None:
            return
        try:
            shell.grab_release()
        except tk.TclError:
            pass
        try:
            if shell.winfo_exists():
                shell.destroy()
        except tk.TclError:
            pass

    shell = build_prompt_card(
        parent,
        title,
        body,
        close,
        confirm=confirm,
        items=items,
        ask=ask,
        detail=detail,
        more=more,
    )
    holder["shell"] = shell
    try:
        parent.update_idletasks()
        shell.grab_set()
        parent.wait_window(shell)
    except tk.TclError:
        return False
    return bool(accepted["value"])


class MiniMaxAccountApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        self.title("MiniMax Code 账户管理器")
        self._app_icon: tk.PhotoImage | None = None
        self._set_window_icon()
        self.geometry("1120x620")
        self.minsize(1080, 540)
        self.configure(fg_color=BG)

        self.mgr = MiniMaxAccountManager()
        self._hover = HoverTip(self)
        self._notice: ctk.CTkFrame | None = None
        self._notice_after: str | None = None
        self._content: ctk.CTkFrame | None = None
        self._busy = False
        self._relay_stop = threading.Event()
        self._relay_thread: threading.Thread | None = None
        self._relay_ids: list[str] = []
        self._relay_button: ctk.CTkButton | None = None
        self._selected_id: str | None = None
        self._cards: dict[str, dict[str, Any]] = {}
        self._activation_path: Path | None = None
        self._activation_token = ""

        self._build_ui()
        self.refresh_ui()
        self.after(150, self._startup_sync)

    def _set_window_icon(self) -> None:
        assets = Path(__file__).resolve().parent / "assets"
        png_path = assets / "app_icon.png"
        ico_path = assets / "app_icon.ico"
        try:
            if png_path.exists():
                self._app_icon = tk.PhotoImage(file=str(png_path))
                self.iconphoto(True, self._app_icon)
            if sys.platform == "win32" and ico_path.exists():
                self.iconbitmap(str(ico_path))
        except (OSError, tk.TclError):
            self._app_icon = None

    def start_activation_listener(self, path: Path) -> None:
        self._activation_path = Path(path)
        self._activation_token = ""
        self.after(200, self._poll_activation_request)

    def _poll_activation_request(self) -> None:
        if not self._activation_path:
            return
        from atomic_io import read_activation_token

        token = read_activation_token(self._activation_path)
        if token and token != self._activation_token:
            self._activation_token = token
            self.restore_window()
        try:
            self.after(250, self._poll_activation_request)
        except tk.TclError:
            pass

    def restore_window(self) -> None:
        try:
            if self.state() in ("iconic", "withdrawn"):
                self.state("normal")
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(120, lambda: self.attributes("-topmost", False))
            self.focus_force()
            if sys.platform == "win32":
                from windows_app import activate_window_by_title

                activate_window_by_title()
        except (AttributeError, tk.TclError):
            pass

    def _font(self, size: int, weight: str = "normal") -> ctk.CTkFont:
        return ctk.CTkFont(family="Segoe UI", size=size, weight=weight)

    def _build_ui(self) -> None:
        head = ctk.CTkFrame(self, fg_color=BG, corner_radius=0, height=46)
        head.pack(fill="x")
        head.pack_propagate(False)
        ctk.CTkLabel(
            head,
            text="MiniMax Code 账户管理",
            font=self._font(16, "bold"),
            text_color=TEXT,
        ).pack(side="left", padx=(16, 0))
        self.lbl_live = ctk.CTkLabel(
            head,
            text="当前：",
            font=self._font(12),
            text_color=TEXT_MUTED,
        )
        self.lbl_live.pack(side="left", padx=(12, 0))
        refresh_btn = ctk.CTkButton(
            head,
            text="刷新",
            width=64,
            height=28,
            corner_radius=4,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            text_color="#FFFFFF",
            font=self._font(12),
            command=self.refresh_quotas,
        )
        refresh_btn.pack(side="right", padx=(8, 16))
        self._attach_tip(refresh_btn, "刷新")
        restart_btn = ctk.CTkButton(
            head,
            text="重启应用",
            width=84,
            height=28,
            corner_radius=4,
            fg_color=BG,
            hover_color=BG_SOFT,
            text_color=TEXT,
            border_width=1,
            border_color=BORDER,
            font=self._font(12),
            command=self.restart_only,
        )
        restart_btn.pack(side="right")
        self._attach_tip(restart_btn, "重启应用")

        sub = ctk.CTkFrame(self, fg_color=BG, corner_radius=0, height=52)
        sub.pack(fill="x")
        sub.pack_propagate(False)
        self.lbl_status = ctk.CTkLabel(
            sub,
            text="",
            font=self._font(12),
            text_color=PRIMARY,
            anchor="w",
            justify="left",
            wraplength=820,
        )
        self.lbl_status.pack(side="left", padx=(16, 8))
        self.chk_restart = ctk.CTkCheckBox(
            sub,
            text="切换后自动重启",
            font=self._font(12),
            text_color=TEXT,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=2,
            command=self._on_toggle_restart,
        )
        self.chk_restart.pack(side="right", padx=(0, 16))
        self._attach_tip(self.chk_restart, "切换后自动重启")
        if self.mgr.config.auto_restart:
            self.chk_restart.select()
        else:
            self.chk_restart.deselect()

        content = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        content.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        self._content = content

        side = ctk.CTkFrame(
            content,
            width=188,
            fg_color=BG,
            corner_radius=4,
            border_width=1,
            border_color=BORDER,
        )
        side.pack(side="right", fill="y", padx=(10, 0))
        side.pack_propagate(False)
        ctk.CTkLabel(
            side,
            text="操作",
            font=self._font(13, "bold"),
            text_color=TEXT,
        ).pack(anchor="w", padx=12, pady=(10, 6))
        actions = ctk.CTkFrame(side, fg_color="transparent")
        actions.pack(fill="x", padx=8)
        self._side_btn(actions, "OAuth 登录", self.start_oauth_login, primary=True)
        self._side_btn(actions, "保存当前", self.save_current, primary=True)
        self._relay_button = self._side_btn(
            actions,
            "合并完成项目",
            self.toggle_project_relay,
            relay=True,
        )
        import_btn = self._side_btn(actions, "导入账户", lambda: None)
        import_btn.configure(command=lambda button=import_btn: self._show_import_menu(button))
        self._side_btn(actions, "重命名", self.rename_selected)
        self._side_btn(actions, "删除账户", self.delete_selected, danger=True)
        self._side_btn(actions, "打开数据目录", self.open_data_dir)
        self._side_btn(actions, "打开账户库", self.open_store_dir)
        ctk.CTkLabel(
            side,
            text="OAuth 登录只新增账户。\n切换才会替换当前登录。",
            justify="left",
            font=self._font(12),
            text_color=TEXT_MUTED,
        ).pack(anchor="w", padx=12, pady=(8, 8))

        list_card = ctk.CTkFrame(
            content,
            fg_color=BG,
            corner_radius=4,
            border_width=1,
            border_color=BORDER,
        )
        list_card.pack(side="left", fill="both", expand=True)
        columns = ctk.CTkFrame(list_card, fg_color=BG, corner_radius=0, height=28)
        columns.pack(fill="x")
        columns.pack_propagate(False)
        gutter = ctk.CTkFrame(columns, width=16, height=8, fg_color="transparent", corner_radius=0)
        gutter.pack(side="right")
        gutter.pack_propagate(False)
        self._header_slot(columns, ACTION_W, "切换 / 复制 / 导出", anchor="e")
        self._header_slot(columns, EXPIRY_W, "令牌到期")
        self._header_slot(columns, QUOTA_W, "额度", anchor="center")
        self.lbl_head = ctk.CTkLabel(
            columns,
            text="账户 / 地区 / 状态",
            font=self._font(12),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.lbl_head.pack(side="left", padx=(12, 0))
        ctk.CTkFrame(list_card, height=1, fg_color=LINE, corner_radius=0).pack(fill="x")
        self.scroll = ctk.CTkScrollableFrame(
            list_card,
            fg_color=BG,
            corner_radius=0,
            border_width=0,
        )
        self.scroll.pack(fill="both", expand=True)

        self.lbl_path = ctk.CTkLabel(
            self,
            text="",
            font=self._font(12),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.lbl_path.pack(fill="x", padx=16, pady=(0, 10))

    def _header_slot(self, parent: Any, width: int, text: str, anchor: str = "w") -> None:
        slot = ctk.CTkFrame(parent, fg_color="transparent", width=width, height=22, corner_radius=0)
        slot.pack(side="right", padx=(0, 4))
        slot.pack_propagate(False)
        ctk.CTkLabel(
            slot,
            text=text,
            font=self._font(12),
            text_color=TEXT_MUTED,
            anchor=anchor,
        ).pack(fill="x", anchor=anchor)

    def _side_btn(
        self,
        parent: Any,
        text: str,
        command: Any,
        danger: bool = False,
        primary: bool = False,
        relay: bool = False,
    ) -> ctk.CTkButton:
        if primary:
            fg_color, hover, text_color, border, border_color = PRIMARY, PRIMARY_HOVER, "#FFFFFF", 0, PRIMARY
        elif relay:
            fg_color, hover, text_color, border, border_color = RELAY, RELAY_HOVER, "#FFFFFF", 0, RELAY
        elif danger:
            fg_color, hover, text_color, border, border_color = "#FFFFFF", "#FEF2F2", DANGER, 1, DANGER_BORDER
        else:
            fg_color, hover, text_color, border, border_color = "#FFFFFF", "#F3F3F3", TEXT, 1, BORDER
        button = ctk.CTkButton(
            parent,
            text=text,
            height=32,
            anchor="center",
            corner_radius=4,
            fg_color=fg_color,
            hover_color=hover,
            text_color=text_color,
            border_width=border,
            border_color=border_color,
            font=self._font(13),
            command=command,
        )
        button.pack(fill="x", pady=(0, 6))
        self._attach_tip(button, text)
        return button

    def _attach_tip(self, widget: Any, key: str) -> None:
        tip = BUTTON_TIPS.get(key)
        if tip:
            self._hover.attach(widget, tip)

    def _show_import_menu(self, anchor: Any) -> None:
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="导入快照 JSON", command=self.import_bundle_file)
        menu.add_command(label="导入快照目录", command=self.import_directory)
        try:
            menu.tk_popup(anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height())
        finally:
            menu.grab_release()

    def _profile_windows(self, profile: AccountProfile) -> list[dict[str, Any]]:
        if profile.quota_windows:
            return profile.quota_windows
        return split_quota_line(profile.quota_line)

    def _hour_week(self, profile: AccountProfile) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        hour = None
        week = None
        for item in self._profile_windows(profile):
            label = str(item.get("label") or "")
            if "周" in label:
                week = item
            elif hour is None:
                hour = item
            elif week is None:
                week = item
        return hour, week

    def _quota_segments(self, profile: AccountProfile) -> list[tuple[str, str]]:
        hour, week = self._hour_week(profile)
        if hour is None and week is None:
            label = quota_failure_label(profile.quota_error, profile.expires_at_ms)
            if label == "未查询":
                color = TEXT_MUTED
            elif label == "已过期":
                color = WARN
            else:
                color = DANGER
            return [(label, color)]

        def piece(item: dict[str, Any], *, hour_window: bool) -> tuple[str, str]:
            label = "5小时" if hour_window else str(item.get("label") or "额度")
            if item.get("unlimited"):
                return f"{label}不限", TEXT_MUTED
            shown = item.get("shown")
            if shown is None:
                return f"{label}—", TEXT_MUTED
            if int(shown) <= 0:
                return f"{label}已用尽", DANGER
            return f"{label}剩 {int(shown)}%", PRIMARY

        segments = [piece(item, hour_window=item is hour) for item in (hour, week) if item]
        hour_used_up = bool(
            hour
            and not hour.get("unlimited")
            and hour.get("shown") is not None
            and int(hour.get("shown") or 0) <= 0
        )
        if hour_used_up:
            return [(" · ".join(text for text, _color in segments), DANGER)]
        return segments

    def _quota_times(self, profile: AccountProfile) -> str:
        hour, week = self._hour_week(profile)
        parts: list[str] = []
        for item in (hour, week):
            if not item:
                continue
            reset = item.get("resets_at_ms")
            if not reset:
                continue
            label = "5小时" if item is hour else str(item.get("label") or "额度")
            parts.append(f"{label} {format_reset_time(int(reset))}")
        return " · ".join(parts)

    def _show_notice(self, text: str) -> None:
        """顶部一条说明，3 秒后自己关掉。不挡鼠标，也不等用户点确定。"""
        if self._notice_after:
            try:
                self.after_cancel(self._notice_after)
            except tk.TclError:
                pass
            self._notice_after = None
        if self._notice is not None:
            try:
                self._notice.destroy()
            except tk.TclError:
                pass
            self._notice = None
        if self._content is None:
            return
        bar = ctk.CTkFrame(self, fg_color="#EFF6FF", corner_radius=0, height=34)
        bar.pack(fill="x", before=self._content)
        bar.pack_propagate(False)
        ctk.CTkLabel(
            bar,
            text=text,
            font=self._font(13),
            text_color=PRIMARY,
        ).pack(expand=True)
        self._notice = bar
        try:
            self._notice_after = self.after(3000, self._dismiss_notice)
        except tk.TclError:
            self._notice_after = None

    def _dismiss_notice(self) -> None:
        self._notice_after = None
        bar = self._notice
        self._notice = None
        if bar is None:
            return
        try:
            if bar.winfo_exists():
                bar.destroy()
        except tk.TclError:
            pass

    def set_status(self, text: str, ok: bool = True) -> None:
        self.lbl_status.configure(text=text, text_color=PRIMARY if ok else DANGER)

    def set_busy(self, busy: bool, message: str = "") -> None:
        self._busy = busy
        if message:
            self.set_status(message)

    def _on_toggle_restart(self) -> None:
        self.mgr.config.auto_restart = bool(self.chk_restart.get())
        self.mgr.save_config()

    def _startup_sync(self) -> None:
        def work() -> None:
            try:
                self.mgr.sync_live_into_store()
            except Exception:
                pass

            def apply() -> None:
                self.refresh_ui()
                self._show_runtime_status()

            try:
                self.after(0, apply)
            except tk.TclError:
                return
            self._refresh_quotas_sync()

        threading.Thread(target=work, daemon=True).start()

    def _show_runtime_status(self) -> None:
        running = "运行中" if self.mgr.is_app_running() else "未运行"
        active = self.mgr.detect_active_match()
        extra = ""
        if active and active.quota_line:
            extra = " · " + normalize_quota_line(active.quota_line)
        elif active and active.quota_error:
            extra = " · " + active.quota_error
        self.set_status(f"{running}{extra}", ok=not (active and active.quota_error and not active.quota_line))

    def refresh_quotas(self) -> None:
        if self._busy:
            return
        self.refresh_ui()
        self.set_status("正在查询额度…")

        def work() -> None:
            self._refresh_quotas_sync()

        threading.Thread(target=work, daemon=True).start()

    def _refresh_quotas_sync(self) -> None:
        for profile in list(self.mgr.list_profiles()):
            try:
                self.mgr.refresh_profile_quota(profile.id)
            except Exception:
                pass

        def apply() -> None:
            self.refresh_ui()
            self._show_runtime_status()

        try:
            self.after(0, apply)
        except tk.TclError:
            pass

    def refresh_ui(self) -> None:
        self._render_list()
        self.lbl_path.configure(
            text=f"数据目录: {self.mgr.data_dir}    |    账户库: {self.mgr.store_dir}"
        )

    def _render_list(self) -> None:
        for child in self.scroll.winfo_children():
            child.destroy()
        self._cards = {}
        live = self.mgr.detect_active_match()
        self.lbl_live.configure(text=f"当前：{live.display_title()}" if live else "当前：未登录")
        profiles = sorted(
            self.mgr.list_profiles(),
            key=lambda item: item.last_used_at or item.updated_at or item.created_at,
            reverse=True,
        )
        live_id = live.id if live else None
        self.lbl_head.configure(text=f"账户 / 地区 / 状态 · {len(profiles)} 个")
        if not profiles:
            empty = ctk.CTkFrame(self.scroll, fg_color="transparent")
            empty.pack(fill="x", pady=40)
            ctk.CTkLabel(
                empty,
                text="还没有保存任何账户",
                font=ctk.CTkFont(size=15, weight="bold"),
                text_color=TEXT,
            ).pack()
            ctk.CTkLabel(
                empty,
                text="先在 MiniMax Code 登录，再点右侧「保存当前」",
                font=ctk.CTkFont(size=12),
                text_color=TEXT_MUTED,
            ).pack(pady=(6, 0))
            self._selected_id = None
            return

        if self._selected_id not in {item.id for item in profiles}:
            self._selected_id = live_id or profiles[0].id

        for profile in profiles:
            self._add_card(profile, is_live=profile.id == live_id)

    def _add_card(self, profile: AccountProfile, *, is_live: bool) -> None:
        selected = profile.id == self._selected_id
        wrap = ctk.CTkFrame(self.scroll, fg_color=BG, corner_radius=0)
        wrap.pack(fill="x")
        row = ctk.CTkFrame(
            wrap,
            fg_color=SELECT_BG if selected else BG,
            corner_radius=0,
            height=ROW_H,
        )
        row.pack(fill="x")
        row.pack_propagate(False)
        bar = ctk.CTkFrame(
            row,
            width=3,
            fg_color=PRIMARY if selected else BG,
            corner_radius=0,
        )
        bar.pack(side="left", fill="y")
        bar.pack_propagate(False)
        self._cards[profile.id] = {"row": row, "bar": bar}

        actions = ctk.CTkFrame(row, fg_color="transparent", width=ACTION_W, height=ROW_H, corner_radius=0)
        actions.pack(side="right", padx=(0, 8))
        actions.pack_propagate(False)
        action_row = ctk.CTkFrame(actions, fg_color="transparent")
        action_row.pack(side="right", expand=True)
        self._row_btn(action_row, "导出", lambda pid=profile.id: self.export_profile(pid))
        self._row_btn(action_row, "复制", lambda pid=profile.id: self.copy_profile(pid))
        self._row_btn(action_row, "切换", lambda pid=profile.id: self.switch_to(pid), primary=True)

        expiry = ctk.CTkFrame(row, fg_color="transparent", width=EXPIRY_W, height=ROW_H, corner_radius=0)
        expiry.pack(side="right", padx=(0, 4))
        expiry.pack_propagate(False)
        ctk.CTkLabel(
            expiry,
            text=format_expiry(profile.expires_at_ms),
            font=self._font(12),
            text_color=TEXT,
            anchor="w",
        ).pack(expand=True, anchor="w")

        quota = ctk.CTkFrame(row, fg_color="transparent", width=QUOTA_W, height=ROW_H, corner_radius=0)
        quota.pack(side="right", padx=(0, 4))
        quota.pack_propagate(False)
        block = ctk.CTkFrame(quota, fg_color="transparent")
        block.pack(expand=True)
        line = ctk.CTkFrame(block, fg_color="transparent")
        line.pack()
        segments = self._quota_segments(profile)
        for index, (text, color) in enumerate(segments):
            if index:
                ctk.CTkLabel(
                    line,
                    text=" · ",
                    font=self._font(12, "bold"),
                    text_color=TEXT_MUTED,
                ).pack(side="left")
            ctk.CTkLabel(
                line,
                text=text,
                font=self._font(12, "bold"),
                text_color=color,
            ).pack(side="left")
        times = self._quota_times(profile)
        if times:
            ctk.CTkLabel(
                block,
                text=times,
                font=self._font(11),
                text_color=TEXT_MUTED,
            ).pack(pady=(2, 0))

        if is_live:
            badge_text, badge_color = "当前", PRIMARY
        else:
            badge_text, kind = auth_badge(
                effective_auth_status(profile.auth_status, profile.expires_at_ms)
            )
            badge_color = {"warn": WARN, "bad": DANGER}.get(kind, TEXT_MUTED)
        identity = ctk.CTkFrame(row, fg_color="transparent")
        identity.pack(side="left", fill="both", expand=True, padx=(10, 8), pady=8)
        top = ctk.CTkFrame(identity, fg_color="transparent")
        top.pack(anchor="w", fill="x")
        ctk.CTkLabel(
            top,
            text=profile.display_title(),
            font=self._font(13, "bold"),
            text_color=TEXT,
            anchor="w",
        ).pack(side="left")
        ctk.CTkLabel(
            top,
            text=badge_text,
            font=self._font(12),
            text_color=badge_color,
            anchor="w",
        ).pack(side="left", padx=(8, 0))
        ctk.CTkLabel(
            identity,
            text=profile.subtitle(),
            font=self._font(12),
            text_color=TEXT_MUTED,
            anchor="w",
        ).pack(anchor="w")
        ctk.CTkFrame(wrap, height=1, fg_color=LINE, corner_radius=0).pack(fill="x")

        def select(_event: Any = None, pid: str = profile.id) -> None:
            self._selected_id = pid
            self._paint_selection()

        def switch(_event: Any = None, pid: str = profile.id) -> None:
            self._selected_id = pid
            self.switch_to(pid)

        def bind_clicks(widget: Any) -> None:
            if isinstance(widget, ctk.CTkButton):
                return
            widget.bind("<Button-1>", select)
            widget.bind("<Double-Button-1>", switch)
            for child in widget.winfo_children():
                bind_clicks(child)

        bind_clicks(wrap)

    def _paint_selection(self) -> None:
        for pid, parts in self._cards.items():
            selected = pid == self._selected_id
            parts["row"].configure(fg_color=SELECT_BG if selected else BG)
            parts["bar"].configure(fg_color=PRIMARY if selected else BG)

    def _row_btn(self, parent: Any, text: str, command: Any, primary: bool = False) -> None:
        if primary:
            fg_color, hover, text_color, border, border_color = PRIMARY, PRIMARY_HOVER, "#FFFFFF", 0, PRIMARY
        else:
            fg_color, hover, text_color, border, border_color = "#FFFFFF", "#F3F3F3", TEXT, 1, BORDER
        button = ctk.CTkButton(
            parent,
            text=text,
            width=52,
            height=26,
            corner_radius=4,
            fg_color=fg_color,
            hover_color=hover,
            text_color=text_color,
            border_width=border,
            border_color=border_color,
            font=self._font(12),
            command=command,
        )
        button.pack(side="right", padx=(4, 0))
        self._attach_tip(button, text)

    def _selected(self) -> AccountProfile | None:
        if not self._selected_id:
            messagebox.showwarning("提示", "请先选中一个账户")
            return None
        profile = self.mgr.get_profile(self._selected_id)
        if profile is None:
            messagebox.showwarning("提示", "请先选中一个账户")
        return profile

    def start_oauth_login(self) -> None:
        if self._busy:
            return
        OAuthLoginDialog(self)

    def save_current(self) -> None:
        if self._busy:
            return
        name = simpledialog.askstring(
            "保存当前账户",
            "账户名称。留空则使用当前用户名。",
            parent=self,
        )
        if name is None:
            return
        try:
            profile = self.mgr.save_current(name=name.strip() or None)
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))
            self.set_status("保存失败", ok=False)
            return
        self._selected_id = profile.id
        self.refresh_ui()
        self.set_status(f"已保存：{profile.display_title()}")

    def import_bundle_file(self) -> None:
        path = filedialog.askopenfilename(
            title="选择账户快照",
            filetypes=[("JSON", "*.json"), ("全部文件", "*.*")],
        )
        if not path:
            return
        try:
            bundle = json.loads(Path(path).read_text(encoding="utf-8"))
            profile = self.mgr.import_bundle(bundle)
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))
            self.set_status("导入失败", ok=False)
            return
        self._selected_id = profile.id
        self.refresh_ui()
        self.set_status(f"已导入：{profile.display_title()}")

    def import_directory(self) -> None:
        path = filedialog.askdirectory(title="选择包含登录文件的目录")
        if not path:
            return
        try:
            profile = self.mgr.import_directory(path)
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))
            self.set_status("导入失败", ok=False)
            return
        self._selected_id = profile.id
        self.refresh_ui()
        self.set_status(f"已导入：{profile.display_title()}")

    def rename_selected(self) -> None:
        profile = self._selected()
        if not profile:
            return
        name = simpledialog.askstring("重命名", "新的账户名称", initialvalue=profile.name, parent=self)
        if not name:
            return
        try:
            renamed = self.mgr.rename(profile.id, name)
        except Exception as exc:
            messagebox.showerror("重命名失败", str(exc))
            return
        self.refresh_ui()
        self.set_status(f"已重命名：{renamed.display_title()}")

    def delete_selected(self) -> None:
        profile = self._selected()
        if not profile:
            return
        if not messagebox.askyesno(
            "删除账户",
            f"删除账户库里的「{profile.display_title()}」？\n\n这只删除本机快照，不会退出 MiniMax Code 的当前登录。",
        ):
            return
        try:
            self.mgr.delete_profile(profile.id)
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc))
            return
        self._selected_id = None
        self.refresh_ui()
        self.set_status(f"已删除：{profile.display_title()}")

    def copy_profile(self, profile_id: str) -> None:
        try:
            bundle = self.mgr.export_bundle(profile_id)
            text = json.dumps(bundle, ensure_ascii=False, indent=2)
        except Exception as exc:
            messagebox.showerror("复制失败", str(exc))
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        profile = self.mgr.get_profile(profile_id)
        title = profile.display_title() if profile else profile_id
        self.set_status(f"已复制 {title} 的登录快照。不要粘贴到聊天或代码仓库。")

    def export_profile(self, profile_id: str) -> None:
        profile = self.mgr.get_profile(profile_id)
        if not profile:
            return
        path = filedialog.asksaveasfilename(
            title="导出账户快照",
            initialfile=f"{profile.display_title()}.json",
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
        )
        if not path:
            return
        try:
            self.mgr.export_to(profile_id, path)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))
            return
        self.set_status(f"已导出到 {path}")

    def _relay_running(self) -> bool:
        return self._relay_thread is not None and self._relay_thread.is_alive()

    def _set_relay_button(self, running: bool) -> None:
        button = self._relay_button
        if button is None:
            return
        if running:
            button.configure(
                text="停止合并",
                fg_color="#FFFFFF",
                hover_color="#FEF2F2",
                text_color=DANGER,
                border_width=1,
                border_color=DANGER_BORDER,
            )
            return
        button.configure(
            text="合并完成项目",
            fg_color=RELAY,
            hover_color=RELAY_HOVER,
            text_color="#FFFFFF",
            border_width=0,
            border_color=RELAY,
        )

    def _runtime_db(self) -> Path:
        return self.mgr.data_dir / "v2" / "sqlite" / "runtime-state.sqlite"

    def _task_label(self, titles: list[str]) -> str:
        clean = [(title or "").strip() or "未命名任务" for title in titles]
        if not clean:
            return "这些任务"
        if len(clean) == 1:
            return f"「{clean[0]}」"
        head = clean[:3]
        body = "、".join(f"「{name}」" for name in head)
        if len(clean) > 3:
            return f"{body}等一共 {len(clean)} 个任务"
        return body

    def toggle_project_relay(self) -> None:
        if self._relay_running():
            self._relay_stop.set()
            self.set_status("好，马上停下。要是这一次换账户已经开始了，就等这次换完再停。")
            return
        if self._busy:
            return
        app_running = self.mgr.is_app_running()
        try:
            chosen = choose_relay_tasks(self._runtime_db(), app_running=app_running)
        except Exception as exc:
            detail = f"读取任务的时候出错了。{exc}"
            self.set_status(detail, ok=False)
            present_prompt_card(self, "合并完成项目", detail)
            return
        if not chosen:
            detail = (
                "我看了一下，现在没有还在做的任务。\n"
                "MiniMax Code 里也没有正在运行的项目，所以先不合并额度。"
            )
            self.set_status(detail.replace("\n", ""))
            present_prompt_card(self, "合并完成项目", detail)
            return
        prompt = relay_prompt(chosen, app_running=app_running)
        if not present_prompt_card(
            self,
            "合并完成项目",
            prompt.intro,
            confirm="合并额度",
            items=prompt.items,
            ask=prompt.ask,
            detail=prompt.detail,
            more=prompt.more,
        ):
            self.set_status("好，先不合并。你要开始的时候，再点击一次橙色的「合并完成项目」。")
            return
        self._relay_ids = [task.session_id for task in chosen]
        label = self._task_label([task.title for task in chosen])
        self._relay_stop = threading.Event()
        self._relay_thread = threading.Thread(
            target=self._relay_worker,
            name="quota-relay",
            daemon=True,
        )
        self._relay_thread.start()
        self._set_relay_button(True)
        self.set_status(f"持续监控{label}，当账户限额后，会自动切换其他账户。")

    def _relay_end(self, text: str, *, ok: bool = True) -> None:
        self._relay_stop.set()
        self._set_relay_button(False)
        self.set_status(text, ok=ok)
        self.refresh_ui()

    def _relay_worker(self) -> None:
        stop = self._relay_stop
        db_path = self._runtime_db()
        watched = list(self._relay_ids)
        try:
            if not watched:
                self.after(
                    0,
                    lambda: self._relay_end(
                        "我看了一下，现在没有还在做、又卡在用量上的任务，所以没有换账户。",
                        ok=False,
                    ),
                )
                return
            known_titles = {session_id: "未命名任务" for session_id in watched}
            last_seen: dict[str, TaskView] = {}
            switched_at: int | None = None
            quiet_since: float | None = None
            told_holding = False
            told_missing = False
            while not stop.is_set():
                for profile in self.mgr.list_profiles():
                    if stop.is_set():
                        break
                    try:
                        self.mgr.refresh_profile_quota(profile.id)
                    except Exception:
                        continue
                if stop.is_set():
                    break
                self.after(0, self.refresh_ui)
                fresh = []
                for session_id in watched:
                    latest = read_task(db_path, session_id)
                    if latest is None:
                        latest = last_seen.get(session_id)
                    if latest is None:
                        continue
                    last_seen[session_id] = latest
                    fresh.append(latest)
                    if (latest.title or "").strip():
                        known_titles[session_id] = latest.title.strip()
                if not fresh:
                    if not told_missing:
                        told_missing = True
                        self.after(
                            0,
                            lambda: self.set_status("这会儿没有读到这些任务，我过一会儿再看一次。"),
                        )
                    stop.wait(20)
                    continue
                told_missing = False
                open_tasks = [task for task in fresh if task_needs_resume(task)]
                open_titles = [task.title for task in open_tasks]
                all_titles = [known_titles[session_id] for session_id in watched]
                label = self._task_label(open_titles or all_titles)
                many = len(open_titles) > 1 if open_titles else len(all_titles) > 1
                current = self.mgr.detect_active_match()
                current_id = current.id if current else (self.mgr.config.active_id or "")
                region = current.region if current else ""
                now_ms = int(time.time() * 1000)
                decision = decide_relay_many(
                    fresh,
                    self.mgr.list_profiles(),
                    current_id,
                    region,
                    now_ms,
                    switched_at_ms=switched_at,
                )
                if decision.action == "done":
                    if quiet_since is None:
                        quiet_since = time.monotonic()
                        done_look = (
                            f"{label}这一轮看起来已经做完了。我再等一会儿，看看还会不会接着写。"
                            if many
                            else f"{label}这一轮看起来已经做完了。我再等一会儿，看看它还会不会接着写。"
                        )
                        self.after(0, lambda text=done_look: self.set_status(text))
                    elif time.monotonic() - quiet_since >= 45:
                        done_stop = (
                            f"{label}这一轮都已经做完了，合并就停在这里。之后要再自动换账户，你再点击一次橙色的「合并完成项目」就行。"
                            if many
                            else f"{label}这一轮已经做完了，合并就停在这里。之后要再自动换账户，你再点击一次橙色的「合并完成项目」就行。"
                        )
                        self.after(0, lambda text=done_stop: self._relay_end(text))
                        return
                    stop.wait(20)
                    continue
                quiet_since = None
                if decision.action == "stuck":
                    reason = decision.reason or "合并先停在这里。"
                    self.after(0, lambda text=reason: self._relay_end(text, ok=False))
                    return
                if decision.action == "switch" and decision.profile_id:
                    profile = self.mgr.get_profile(decision.profile_id)
                    name = profile.display_title() if profile else "下一个账户"
                    if many:
                        switching = (
                            f"{label}还有没做完的，现在这个账户的用量已经用完了。"
                            f"正在换到{name}，MiniMax Code 会关掉，然后再打开，换好之后这些任务会一起接着做。"
                        )
                    else:
                        switching = (
                            f"{label}还没做完，现在这个账户的用量已经用完了。"
                            f"正在换到{name}，MiniMax Code 会关掉，然后再打开。"
                        )
                    self.after(0, lambda text=switching: self.set_status(text))
                    resumed = {"ok": False, "any": False}

                    def before_launch(
                        flag: dict[str, bool] = resumed,
                        ids: tuple[str, ...] = tuple(watched),
                    ) -> None:
                        moment = int(time.time() * 1000)
                        results: list[bool] = []
                        for session_id in ids:
                            latest = read_task(db_path, session_id)
                            if latest is None or not task_needs_resume(latest):
                                continue
                            try:
                                results.append(pull_resume_forward(db_path, session_id, moment))
                            except Exception:
                                results.append(False)
                        flag["any"] = any(results)
                        flag["ok"] = bool(results) and all(results)

                    try:
                        result = self.mgr.switch_to(
                            decision.profile_id,
                            restart=True,
                            before_launch=before_launch,
                        )
                    except Exception as exc:
                        detail = str(exc)
                        self.after(
                            0,
                            lambda text=detail: self._relay_end(
                                f"这次换账户没有完成，合并已经停了。{text}",
                                ok=False,
                            ),
                        )
                        return
                    restart_info = result.get("restart") or {}
                    if restart_info.get("restarted") and not restart_info.get("launched"):
                        self.after(
                            0,
                            lambda: self._relay_end(
                                "账户已经换好了，可是 MiniMax Code 没有打开。合并先停在这里，你手动打开 MiniMax Code 就行。",
                                ok=False,
                            ),
                        )
                        return
                    switched_at = int(time.time() * 1000)
                    told_holding = False
                    if resumed["ok"]:
                        notice = f"已经换到{name}了。MiniMax Code 重新打开之后，会接着做{label}。"
                    elif resumed["any"]:
                        notice = (
                            f"已经换到{name}了。有的任务会一打开就接着做，"
                            "有的没有预约继续。停住的话，你在对话框里告诉它继续就行。"
                        )
                    elif many:
                        notice = (
                            f"已经换到{name}了。这些任务没有自己预约继续。"
                            "重新打开之后要是停住了，你在对话框里告诉它继续就行。"
                        )
                    else:
                        notice = (
                            f"已经换到{name}了。这个任务没有自己预约继续。"
                            "重新打开之后要是停住了，你在 MiniMax Code 的对话框里告诉它继续就行。"
                        )
                    self.after(0, lambda text=notice: self.set_status(text))
                    self.after(0, self.refresh_ui)
                    stop.wait(20)
                    continue
                if decision.action == "wait":
                    when = format_reset_time(decision.wait_until_ms, now_ms)
                    if many:
                        waiting = (
                            f"保存下来的账户现在都没有用量了。{label}先停一停，等到{when}有用量恢复了，再换过去一起继续做。"
                        )
                    else:
                        waiting = (
                            f"保存下来的账户现在都没有用量了。{label}先停一停，等到{when}有用量恢复了，再换过去继续做。"
                        )
                    self.after(0, lambda text=waiting: self.set_status(text))
                    stop.wait(20)
                    continue
                if decision.action == "holding":
                    if not told_holding:
                        told_holding = True
                        if many:
                            holding = (
                                f"刚刚已经换过账户了，正在等这些任务自己接着做：{label}。"
                                "要是 MiniMax Code 的窗口里停住了，你在对话框里告诉它继续就行。"
                            )
                        else:
                            holding = (
                                f"刚刚已经换过账户了，正在等{label}自己接着做。"
                                "要是 MiniMax Code 的窗口里停住了，你在对话框里告诉它继续就行。"
                            )
                        self.after(0, lambda text=holding: self.set_status(text))
                    stop.wait(20)
                    continue
                told_holding = False
                watching = f"持续监控{label}，当账户限额后，会自动切换其他账户。"
                self.after(0, lambda text=watching: self.set_status(text))
                stop.wait(20)
            self.after(
                0,
                lambda: self._relay_end(
                    "合并已经停了。之后要再自动换账户，你再点击一次橙色的「合并完成项目」就行。"
                ),
            )
        except Exception as exc:
            detail = str(exc)
            self.after(0, lambda text=detail: self._relay_end(f"合并停了。{text}", ok=False))

    def switch_to(self, profile_id: str) -> None:
        if self._busy:
            return
        if self._relay_running():
            messagebox.showinfo("合并进行中", "合并还在进行。你要手动换账户的话，先点击右边的「停止合并」。")
            return
        profile = self.mgr.get_profile(profile_id)
        if not profile:
            messagebox.showerror("错误", "账户不存在")
            return
        match = self.mgr.detect_active_match()
        if match and match.id == profile_id:
            if not messagebox.askyesno(
                "已是当前账户",
                "这个账户已经是当前登录。\n仍要写入登录文件并按设置重启 MiniMax Code 吗？",
            ):
                return
        restart = bool(self.chk_restart.get())
        tip = (
            f"即将切换到：\n\n"
            f"  {profile.display_title()}\n"
            f"  {profile.subtitle()}\n\n"
        )
        if restart:
            tip += "会先结束 MiniMax Code，写入该账户的登录文件，然后重新打开。\n进行中的对话可能中断。是否继续？"
        else:
            tip += "这次不会自动重启。请完全退出并重新打开 MiniMax Code 后生效。\n是否继续？"
        if not messagebox.askyesno("确认切换", tip):
            return

        self.set_busy(True, "正在切换…")

        def work() -> None:
            try:
                result = self.mgr.switch_to(profile_id, restart=restart)
                self.after(0, lambda: self._on_switch_done(result, None))
            except Exception as exc:
                detail = f"{exc}\n\n{traceback.format_exc()}"
                self.after(0, lambda: self._on_switch_done(None, detail))

        threading.Thread(target=work, daemon=True).start()

    def _on_switch_done(self, result: dict[str, Any] | None, err: str | None) -> None:
        self.set_busy(False)
        if err:
            self.set_status("切换失败", ok=False)
            messagebox.showerror("切换失败", err)
            self.refresh_ui()
            return
        assert result is not None
        profile: AccountProfile = result["profile"]
        restart_info = result.get("restart") or {}
        self._selected_id = profile.id
        self.refresh_ui()
        if restart_info.get("restarted") and not restart_info.get("launched"):
            launch = restart_info.get("launch") or {}
            detail = f"已切换到 {profile.display_title()}。进程已结束，请手动打开 MiniMax Code"
            if launch.get("error"):
                detail += f"\n{launch['error']}"
            self.set_status("请手动打开 MiniMax Code", ok=False)
            messagebox.showerror("切换完成", detail)
            return
        if restart_info.get("restarted"):
            notice = f"已切换到 {profile.display_title()}。MiniMax Code 即将重启"
        else:
            notice = f"已切换到 {profile.display_title()}。重新打开 MiniMax Code 后生效"
        self.set_status(notice)
        self._show_notice(notice)

    def restart_only(self) -> None:
        if self._busy:
            return
        if self._relay_running():
            messagebox.showinfo("合并进行中", "合并还在进行。你要手动重启 MiniMax Code 的话，先点击右边的「停止合并」。")
            return
        if not messagebox.askyesno("重启 MiniMax Code", "结束并重新打开 MiniMax Code？"):
            return
        self.set_busy(True, "正在重启…")

        def work() -> None:
            try:
                info = self.mgr.restart_app()
                self.after(0, lambda: self._on_restart_done(info, None))
            except Exception as exc:
                self.after(0, lambda: self._on_restart_done(None, str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _on_restart_done(self, info: dict[str, Any] | None, err: str | None) -> None:
        self.set_busy(False)
        if err or not info or not info.get("launched"):
            detail = err or ((info or {}).get("launch") or {}).get("error") or "重启没有完成"
            self.set_status("重启失败", ok=False)
            messagebox.showerror("重启失败", str(detail))
            return
        self.set_status("MiniMax Code 已重启")

    def open_data_dir(self) -> None:
        self._open_path(self.mgr.data_dir)

    def open_store_dir(self) -> None:
        self._open_path(self.mgr.store_dir)

    @staticmethod
    def _open_path(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                import os

                os.startfile(path)  # type: ignore[attr-defined]
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(path)])
        except OSError as exc:
            messagebox.showerror("打开失败", str(exc))


class OAuthLoginDialog(ctk.CTkToplevel):
    """设备码登录。成功后只把新账户放进账户库。"""

    def __init__(self, master: MiniMaxAccountApp) -> None:
        super().__init__(master)
        self.master_app = master
        self.title("OAuth 登录")
        self.geometry("460x390")
        self.resizable(False, False)
        self.configure(fg_color=BG)
        self._cancel = threading.Event()
        self._login = None
        self._region = tk.StringVar(value="cn")

        ctk.CTkLabel(
            self,
            text="登录一个新的 MiniMax 账户",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT,
        ).pack(anchor="w", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            self,
            text="会打开无痕浏览器。当前 MiniMax Code 的登录不会被替换，\n成功后这个账户只出现在列表里。",
            justify="left",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MUTED,
        ).pack(anchor="w", padx=16, pady=(0, 8))

        region_row = ctk.CTkFrame(self, fg_color="transparent")
        region_row.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkRadioButton(
            region_row,
            text="中国大陆",
            variable=self._region,
            value="cn",
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            text_color=TEXT,
        ).pack(side="left")
        ctk.CTkRadioButton(
            region_row,
            text="Global",
            variable=self._region,
            value="en",
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            text_color=TEXT,
        ).pack(side="left", padx=(16, 0))

        self.lbl_code = ctk.CTkLabel(
            self,
            text="验证码会出现在这里",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=TEXT,
        )
        self.lbl_code.pack(anchor="w", padx=16, pady=(4, 4))
        self.entry_url = ctk.CTkEntry(self, height=32)
        self.entry_url.pack(fill="x", padx=16, pady=(0, 6))
        self.entry_url.insert(0, "授权链接")
        self.entry_url.configure(state="disabled")
        self.lbl_progress = ctk.CTkLabel(
            self,
            text="选择地区后点开始登录。",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MUTED,
            anchor="w",
            justify="left",
        )
        self.lbl_progress.pack(fill="x", padx=16, pady=(0, 8))

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(fill="x", padx=16, pady=(0, 14))
        self.btn_start = ctk.CTkButton(
            buttons,
            text="开始登录",
            width=96,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            command=self._start,
        )
        self.btn_start.pack(side="left")
        self.master_app._attach_tip(self.btn_start, "开始登录")
        self.btn_copy = ctk.CTkButton(
            buttons,
            text="复制验证码",
            width=96,
            fg_color=BG_SOFT,
            hover_color=BORDER,
            text_color=TEXT,
            border_width=1,
            border_color=BORDER,
            command=self._copy_code,
        )
        self.btn_copy.pack(side="left", padx=(8, 0))
        self.master_app._attach_tip(self.btn_copy, "复制验证码")
        cancel_btn = ctk.CTkButton(
            buttons,
            text="取消",
            width=72,
            fg_color=BG_SOFT,
            hover_color=BORDER,
            text_color=TEXT,
            border_width=1,
            border_color=BORDER,
            command=self._cancel_login,
        )
        cancel_btn.pack(side="right")
        self.master_app._attach_tip(cancel_btn, "取消")
        self.protocol("WM_DELETE_WINDOW", self._cancel_login)
        self.transient(master)
        self.after(50, self.lift)

    def _post(self, callback: Any) -> None:
        try:
            self.after(0, callback)
        except tk.TclError:
            pass

    def _set_progress(self, text: str) -> None:
        self.lbl_progress.configure(text=text)

    def _set_regions_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for child in self.winfo_children():
            if not isinstance(child, ctk.CTkFrame):
                continue
            for item in child.winfo_children():
                if isinstance(item, ctk.CTkRadioButton):
                    item.configure(state=state)

    def _start(self) -> None:
        if self.master_app._busy:
            return
        self.btn_start.configure(state="disabled")
        self._set_regions_enabled(False)
        region = self._region.get()
        self.master_app.set_busy(True, "OAuth 登录中…")
        self._set_progress("正在向 MiniMax 申请验证码…")

        def work() -> None:
            from oauth_login import (
                OAuthError,
                fetch_account_identity,
                poll_device_login,
                snapshot_files,
                start_device_login,
            )

            try:
                login = start_device_login(region)
                self._post(lambda item=login: self._show_login(item))
                grant = poll_device_login(login, self._cancel.is_set)
                if self._cancel.is_set():
                    return
                identity: dict[str, str] = {}
                identity_note = ""
                try:
                    identity = fetch_account_identity(grant["access_token"], login.region)
                except OAuthError:
                    identity_note = "没有取到用户名，账户已按令牌保存。"
                if self._cancel.is_set():
                    return
                files = snapshot_files(self.master_app.mgr.data_dir, login.region, grant, identity or None)
                name = identity.get("user_name") or identity.get("real_user_id") or "OAuth 账户"
                profile = self.master_app.mgr.import_files(files, name=name)
                try:
                    profile = self.master_app.mgr.refresh_profile_quota(profile.id)
                except Exception:
                    pass
                self._post(lambda item=profile, note=identity_note: self._finish(item, note))
            except OAuthError as exc:
                self._post(lambda message=str(exc): self._fail(message))
            except Exception as exc:
                self._post(lambda message=str(exc)[:120]: self._fail(message or "登录失败"))

        threading.Thread(target=work, daemon=True).start()

    def _show_login(self, login: Any) -> None:
        if not self.winfo_exists():
            return
        self._login = login
        self.lbl_code.configure(text=login.user_code)
        self.entry_url.configure(state="normal")
        self.entry_url.delete(0, "end")
        self.entry_url.insert(0, login.verification_url or "授权链接没有通过域名检查，没有自动打开")
        self.entry_url.configure(state="disabled")
        if not login.verification_url:
            self._set_progress("请在 MiniMax 登录页输入上面的验证码。")
            return
        try:
            from oauth_login import open_private_browser

            browser = open_private_browser(login.verification_url)
            self._set_progress(f"已用 {browser} 无痕窗口打开。在浏览器里确认登录，完成后这里会自动保存。")
        except Exception as exc:
            self._set_progress(f"{exc}。验证码也可以复制到浏览器。")

    def _copy_code(self) -> None:
        code = self._login.user_code if self._login else ""
        if not code:
            return
        self.clipboard_clear()
        self.clipboard_append(code)
        self._set_progress("验证码已复制。")

    def _finish(self, profile: AccountProfile, note: str) -> None:
        self.master_app.set_busy(False)
        if not self.winfo_exists():
            return
        self.master_app._selected_id = profile.id
        self.master_app.refresh_ui()
        message = f"已添加：{profile.display_title()}"
        if note:
            message += " · " + note
        self.master_app.set_status(message)
        self.destroy()

    def _fail(self, message: str) -> None:
        self.master_app.set_busy(False)
        if not self.winfo_exists():
            return
        self.master_app.set_status(message, ok=False)
        self._set_progress(message)
        self.btn_start.configure(state="normal", text="重试")
        self._set_regions_enabled(True)

    def _cancel_login(self) -> None:
        self._cancel.set()
        self.master_app.set_busy(False)
        self.master_app.set_status("OAuth 登录已取消")
        self.destroy()


def main() -> None:
    app_dir = Path(__file__).resolve().parent
    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))

    from atomic_io import SingleInstanceLock, signal_activation
    from manager import default_store_dir
    from windows_app import activate_window_by_title, set_process_app_identity

    set_process_app_identity()
    store_dir = default_store_dir()
    activation_path = store_dir / "activate.request"
    lock = SingleInstanceLock(store_dir / "app.lock")
    if not lock.acquire(blocking=False):
        try:
            signal_activation(activation_path)
        except OSError:
            pass
        activate_window_by_title()
        return

    try:
        app = MiniMaxAccountApp()
        app.start_activation_listener(activation_path)

        def _on_exit() -> None:
            try:
                lock.release()
            except Exception:
                pass
            app.destroy()

        app.protocol("WM_DELETE_WINDOW", _on_exit)
        app.mainloop()
    finally:
        try:
            lock.release()
        except Exception:
            pass


if __name__ == "__main__":
    main()
