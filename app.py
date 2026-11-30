from __future__ import annotations

import ctypes
import sys
import traceback

from bili_drop_guard.config import APP_DIR
from bili_drop_guard.gui import main


def _run() -> None:
    try:
        if "--self-test-skynet" in sys.argv:
            from bili_drop_guard.skynet_signer import verify_bundled_signer

            verify_bundled_signer()
            return
        if "--self-test-sponsor-qr" in sys.argv:
            from bili_drop_guard.sponsor import _render_qr_png

            png = _render_qr_png("weixin://wxpay/bizpayurl?pr=packaged-self-test")
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise RuntimeError("Packaged sponsor QR self-test failed")
            return
        if "--self-test-browser-drivers" in sys.argv:
            from bili_drop_guard.cookie_capture import _load_webdriver_class

            for module_name in (
                "selenium.webdriver.chrome.webdriver",
                "selenium.webdriver.edge.webdriver",
            ):
                driver_class = _load_webdriver_class(module_name)
                if driver_class.__name__ != "WebDriver":
                    raise RuntimeError(f"Packaged browser driver self-test failed: {module_name}")
            return
        main()
    except Exception as exc:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        log_path = APP_DIR / "crash.log"
        detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        log_path.write_text(detail, encoding="utf-8")
        from bili_drop_guard.updater import startup_event
        if startup_event():
            # Let the installer restore the previous version on startup failure.
            sys.exit(1)
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                f"程序启动失败，详情已写入：\n{log_path}\n\n{exc}",
                "守望先锋 B 站直播挂宝",
                0x10,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    _run()
