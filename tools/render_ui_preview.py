from __future__ import annotations

import time
import sys
from pathlib import Path

from PIL import ImageGrab

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bili_drop_guard.config import DEFAULT_ROOM_ID
from bili_drop_guard.gui import App


def main() -> None:
    out = Path("docs/ui-redesign-preview.png").resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    app = App(preview_mode=True)
    app.geometry("1492x1000+0+0")
    app.attributes("-topmost", True)
    app.update_idletasks()
    app.update()

    # 标注预览必须脱敏：真实软件仍会读取本地配置，这里只清掉效果图里的个人数据。
    app.room_var.set(DEFAULT_ROOM_ID)
    app.watch_threads_var.set(1)
    app.auto_claim_var.set(False)
    app._refresh_auto_claim_button()
    app.started_at = None
    app._set_status("未运行")
    if hasattr(app, "status_hint_var"):
        app.status_hint_var.set("")
    if hasattr(app, "room_status_var"):
        app.room_status_var.set(f"直播间：{DEFAULT_ROOM_ID}")
    if hasattr(app, "room_hint_var"):
        app.room_hint_var.set(app._room_hint_text(DEFAULT_ROOM_ID))
    if hasattr(app, "task_id_status_var"):
        app.task_id_status_var.set("任务 ID：按直播间自动获取")
    if hasattr(app, "credential_status_var"):
        app.credential_status_var.set("凭据：未填写")
    if hasattr(app, "elapsed_status_var"):
        app.elapsed_status_var.set("计时：未开始")
    if hasattr(app, "reward_status_var"):
        app.reward_status_var.set("领奖：未开始")
    if hasattr(app, "progress_ring"):
        app.progress_ring.set_state(text="待启动", caption="点开始挂宝", value=0.0)
    if hasattr(app, "progress_title_var"):
        app.progress_title_var.set("未开始")
    if hasattr(app, "progress_detail_var"):
        app.progress_detail_var.set("开始后显示观看分钟数")
    if hasattr(app, "reward_title_var"):
        app.reward_title_var.set("待检查")
    if hasattr(app, "reward_detail_var"):
        app.reward_detail_var.set("开始后显示可领取次数")
    if hasattr(app, "backend_start_var"):
        app.backend_start_var.set("启动后更新")
    if hasattr(app, "backend_elapsed_var"):
        app.backend_elapsed_var.set("启动后更新")
    if hasattr(app, "backend_next_var"):
        app.backend_next_var.set("启动后更新")
    if hasattr(app, "backend_network_var"):
        app.backend_network_var.set("未启动")
    if hasattr(app, "cookie_validation_var"):
        app.cookie_validation_var.set("Cookie 未验证")

    if hasattr(app, "cookie_text"):
        app.cookie_text.configure(state="normal")
        app.cookie_text.delete("1.0", "end")
    if hasattr(app, "_refresh_cookie_placeholder"):
        app._refresh_cookie_placeholder()
    app._refresh_backend_summary()
    app._refresh_summary_bar()
    if hasattr(app, "progress_events"):
        app.progress_events.clear()
        app.progress_snapshot = ""
        app._sync_progress_visual("等待任务检查。开始挂宝后，这里会显示本次可挂任务、剩余分钟和领取状态。")
        app._render_progress_text()
    if hasattr(app, "log_text"):
        app.log_text.configure(state="normal")
        app.log_text.delete("1.0", "end")
        app.log_text.configure(state="disabled")
    if hasattr(app, "log_scrollbar"):
        app.log_scrollbar.grid_remove()
    if hasattr(app, "log_empty_canvas"):
        app.log_empty_canvas.place(relx=0, rely=0, relwidth=1, relheight=1)
        app._draw_log_empty_skeleton()
    if hasattr(app, "log_empty_label"):
        app.log_empty_label.place(relx=0.5, rely=0.45, anchor="center")
    if hasattr(app, "log_empty_detail_label"):
        app.log_empty_detail_label.place(relx=0.5, rely=0.5, anchor="center")

    app.deiconify()
    app.update_idletasks()
    app.update()
    app.lift()
    app.focus_force()
    time.sleep(0.8)
    app.update_idletasks()
    app.update()

    x, y = app.winfo_rootx(), app.winfo_rooty()
    w, h = app.winfo_width(), app.winfo_height()
    ImageGrab.grab((x, y, x + w, y + h)).save(out)
    print(out)
    print(f"{w}x{h}")
    app.destroy()


if __name__ == "__main__":
    main()
