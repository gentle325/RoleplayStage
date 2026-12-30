# -*- coding: utf-8 -*-
"""Application entry point: builds the QApplication, the MainWindow and
runs the event loop. `python roleplay_stage.py --selftest` runs the engine
selftest suite instead (no GUI needed)."""

import sys


def _selftest_frozen():
    """`--selftest` inside a frozen (PyInstaller) build.

    A windowed build has no console, so the report would vanish into the
    void; it is buffered and *also* written to `selftest.log` beside the
    executable.  That is what lets the portable folder verify its own bundle
    (Selftest.bat) without shipping a second console build.
    """
    import contextlib
    import io
    import os
    import traceback

    from stage import paths
    from stage.selftest import selftest

    buf = io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            selftest()
    except SystemExit as exc:
        code = 0 if exc.code is None else (
            exc.code if isinstance(exc.code, int) else 1)
    except Exception:
        buf.write("\n" + traceback.format_exc())
        code = 1
    report = buf.getvalue()
    if code == 0 and "SELFTEST PASSED" not in report:
        code = 1                      # a silent/truncated run is not a pass
    try:
        with open(os.path.join(paths.BASE_DIR, "selftest.log"), "w",
                  encoding="utf-8") as fh:
            fh.write(report)
    except OSError:
        pass                          # read-only media: the console still gets it
    stream = sys.stdout
    if stream is not None:
        try:
            stream.write(report)
            stream.flush()
        except Exception:
            pass
    return code


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    if "--selftest" in argv:
        # lazy: both branches pull in PySide6, the GUI branch needs it anyway
        if getattr(sys, "frozen", False):
            return _selftest_frozen()
        from stage.selftest import selftest
        selftest()
        return 0
    from PySide6.QtWidgets import QApplication
    from stage.config import load_config
    from .main_window import MainWindow
    app = QApplication(argv)
    app.setApplicationName("Roleplay Stage")
    app.setOrganizationName("RoleplayStage")
    from .icon import make_window_icon
    app.setWindowIcon(make_window_icon())
    win = MainWindow(load_config())
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
