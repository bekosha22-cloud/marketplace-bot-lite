"""Windows supervisor for tg_bot.py. Create watchdog.pause before maintenance."""
import logging
import msvcrt
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("shop_watchdog")


def acquire(path):
    handle = path.open("a+b")
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def supervise(root=ROOT, sleep=time.sleep, launch=subprocess.Popen):
    delay = 5
    while True:
        if (root / "watchdog.pause").exists():
            sleep(5)
            continue
        probe = acquire(root / "bot.lock")
        if probe is None:
            sleep(5)
            continue
        probe.close()
        start = time.monotonic()
        try:
            process = launch([sys.executable, "-u", "tg_bot.py"], cwd=root,
                             creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            log.info("Started bot PID %d", process.pid)
            code = process.wait()
            if time.monotonic() - start >= 120:
                delay = 5
            log.warning("Bot exited code=%s, retry in %ds", code, delay)
        except OSError as exc:
            log.warning("Launch failed (%s), retry in %ds", type(exc).__name__, delay)
        sleep(delay)
        delay = min(60, delay * 2)


if __name__ == "__main__":
    lock = acquire(ROOT / "watchdog.lock")
    if lock is not None:
        with lock:
            handler = RotatingFileHandler(ROOT / "watchdog.log", maxBytes=512000,
                                          backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            log.addHandler(handler)
            log.setLevel(logging.INFO)
            supervise()
