"""«Уведомления Ozon» — маленькая программа для Windows: значок в трее, запуск вместе с Windows.

Раз в 2 минуты спрашивает «Статистику Ozon» (через Tailscale, POST /api/alerts) про резкий рост расхода на рекламу
и показывает новые уведомления уведомлением Windows. В уведомлении — «Открыть Статистику» и «Понятно, скрыть везде»
(открывает /alerts/dismiss «Статистики»: уведомление скрывается и на плашках всех программ).
Одно и то же уведомление показывается один раз; ещё раз — если расход с тех пор вырос в 1,5 раза.

Настройки и что уже показано — %APPDATA%\\Уведомления Ozon\\settings.json. Без сторонних библиотек, кроме значка
в трее (pystray + Pillow). Уведомление Windows — через встроенный PowerShell (WinRT ToastNotification).
"""
import base64
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

APP = "Уведомления Ozon"
VERSION = "1.0.2"
AUMID = "digushok.OzonAlerts"          # имя отправителя уведомлений Windows (регистрируется в HKCU)
DEFAULT_URL = "https://kucha.tailc40790.ts.net:10000"     # «Статистика» через Tailscale (поменять — в меню значка)
POLL_SEC = 120
RENOTIFY_GROWTH = 1.5


# ---------------------------------------------------------------- настройки
def data_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, APP)


def settings_path():
    return os.path.join(data_dir(), "settings.json")


def norm_url(v):
    """«https://https//kucha…:10000/» (вставили адрес поверх «https://») → «https://kucha…:10000»."""
    v = str(v or "").strip()
    m = re.match(r"^(?:\s*(https?)\s*:?/*)+", v, re.I)
    scheme = (m.group(1).lower() if m else "https")
    rest = v[m.end():] if m else v
    rest = rest.strip().strip("/")
    return "%s://%s" % (scheme, rest) if rest else ""


def load_settings():
    try:
        with open(settings_path(), encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s["url"] = norm_url(s.get("url")) or DEFAULT_URL
    s.setdefault("shown", {})            # id уведомления → расход, при котором показали
    return s


def save_settings(s):
    os.makedirs(data_dir(), exist_ok=True)
    tmp = settings_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, settings_path())


# ---------------------------------------------------------------- «Статистика»
def fetch_alerts(url, timeout=20):
    req = urllib.request.Request(url.rstrip("/") + "/api/alerts", data=b"{}",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
        return json.loads(r.read().decode("utf-8")).get("alerts") or []


def to_show(alerts, shown):
    """Какие уведомления показать сейчас: новые или выросшие в RENOTIFY_GROWTH раза с прошлого показа."""
    out = []
    for a in alerts:
        was = shown.get(a.get("id"))
        exp = float(a.get("expense") or 0)
        if was is None or (was > 0 and exp >= was * RENOTIFY_GROWTH):
            out.append(a)
    return out


def forget_old(shown, alerts):
    """Помнить только действующие (сегодня и вчера): «Статистика» отдаёт только их."""
    ids = {a.get("id") for a in alerts}
    return {k: v for k, v in shown.items() if k in ids}


def dismiss_url(url, ids):
    return url.rstrip("/") + "/alerts/dismiss?" + urllib.parse.urlencode([("id", i) for i in ids])


# ---------------------------------------------------------------- уведомление Windows
def toast_xml(alert, url):
    title = "Резкий рост расхода на рекламу"
    body = alert.get("text") or ""
    open_u = url.rstrip("/") + "/"
    return ('<toast activationType="protocol" launch="%s" scenario="reminder">'
            '<visual><binding template="ToastGeneric"><text>%s</text><text>%s</text></binding></visual>'
            '<actions>'
            '<action content="Открыть Статистику" activationType="protocol" arguments="%s"/>'
            '<action content="Понятно, скрыть везде" activationType="protocol" arguments="%s"/>'
            '</actions><audio src="ms-winsoundevent:Notification.Default"/></toast>') % (
        escape(open_u, {'"': "&quot;"}), escape(title), escape(body),
        escape(open_u, {'"': "&quot;"}), escape(dismiss_url(url, [alert.get("id", "")]), {'"': "&quot;"}))


def ps_script(xml, aumid=AUMID):
    xml_b64 = base64.b64encode(xml.encode("utf-8")).decode()
    return ("$ErrorActionPreference='Stop';"
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null;"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null;"
            "$x = New-Object Windows.Data.Xml.Dom.XmlDocument;"
            "$x.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('%s')));"
            "$t = New-Object Windows.UI.Notifications.ToastNotification $x;"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('%s').Show($t)") % (xml_b64, aumid)


def register_aumid(icon_path=None):
    """Имя «Уведомления Ozon» у уведомлений Windows: HKCU\\Software\\Classes\\AppUserModelId\\<AUMID>."""
    import winreg
    k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\AppUserModelId\%s" % AUMID)
    winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, APP)
    if icon_path:
        winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, icon_path)
    winreg.CloseKey(k)


def show_toast(xml):
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand",
           base64.b64encode(ps_script(xml).encode("utf-16-le")).decode()]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    r = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=flags)
    if r.returncode:
        raise RuntimeError(r.stderr.decode("cp866", "replace")[-500:])


# ---------------------------------------------------------------- автозапуск
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_cmd():
    return '"%s"' % os.path.abspath(sys.executable)


def autostart_get():
    """Включён ли автозапуск именно этого файла (после переименования или переноса .exe путь был бы старым)."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            v = winreg.QueryValueEx(k, APP)[0]
    except OSError:
        return False
    return os.path.normcase(str(v).strip('" ')) == os.path.normcase(autostart_cmd().strip('"'))


def startup_disabled():
    """Отключён ли автозапуск в «Диспетчер задач → Автозагрузка» (там своя отметка, первый байт 3 — выключено)."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run") as k:
            v = winreg.QueryValueEx(k, APP)[0]
            return bool(v) and v[0] % 2 == 1
    except OSError:
        return False


def startup_enable():
    """Снять отметку «Отключено» из Диспетчера задач — пользователь сам включил галочку в меню."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run", 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, APP, 0, winreg.REG_BINARY, b"\x02" + b"\x00" * 11)
    except OSError:
        pass


def autostart_set(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, APP)
            except OSError:
                pass


# ---------------------------------------------------------------- программа
class Notifier:
    def __init__(self):
        self.s = load_settings()
        self.status = "Запуск…"
        self.icon = None
        self.stop = threading.Event()
        self.wake = threading.Event()

    def log(self, msg):
        try:
            os.makedirs(data_dir(), exist_ok=True)
            with open(os.path.join(data_dir(), "log.txt"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        except OSError:
            pass

    def set_status(self, msg):
        self.status = msg
        if self.icon:
            self.icon.title = "%s — %s" % (APP, msg)[:120]
            try:
                self.icon.update_menu()
            except Exception:
                pass

    def check(self):
        url = self.s["url"]
        if not url:
            self.set_status("не указан адрес «Статистики» — правая кнопка → «Адрес «Статистики»…»")
            return
        try:
            alerts = fetch_alerts(url)
        except Exception as e:
            self.set_status("нет связи со «Статистикой» (%s)" % type(e).__name__)
            self.log("опрос %s: %s" % (url, e))
            return
        new = to_show(alerts, self.s["shown"])
        for a in new:
            try:
                show_toast(toast_xml(a, url))
                self.s["shown"][a["id"]] = float(a.get("expense") or 0)
            except Exception as e:
                self.log("уведомление не показано: %s" % e)
        self.s["shown"] = forget_old(self.s["shown"], alerts)
        save_settings(self.s)
        self.set_status("проверено %s, уведомлений: %d" % (time.strftime("%H:%M"), len(alerts)))

    def loop(self):
        while not self.stop.is_set():
            self.check()
            self.wake.wait(POLL_SEC)
            self.wake.clear()

    # --- меню значка
    def ask_url(self, *_):
        try:
            import tkinter
            from tkinter import simpledialog
            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            v = simpledialog.askstring(APP, "Адрес «Статистики Ozon» — как в браузере,\nнапример https://<компьютер>.<сеть>.ts.net:10000",
                                       initialvalue=self.s["url"], parent=root)
            root.destroy()
        except Exception as e:
            self.log("окно адреса: %s" % e)
            return
        if v and norm_url(v):
            self.s["url"] = norm_url(v)
            save_settings(self.s)
            self.wake.set()

    def test_toast(self, *_):
        try:
            show_toast(toast_xml({"id": "test", "text": "Проверка: уведомления Windows работают. "
                                  "Так будет выглядеть сообщение о скачке расхода."}, self.s["url"]))
        except Exception as e:
            self.log("тест: %s" % e)

    def open_stat(self, *_):
        if self.s["url"]:
            os.startfile(self.s["url"].rstrip("/") + "/")

    def toggle_autostart(self, *_):
        on = not (autostart_get() and not startup_disabled())
        autostart_set(on)
        if on:
            startup_enable()
        self.s["autostart"] = on
        save_settings(self.s)

    def quit(self, *_):
        self.stop.set()
        self.wake.set()
        self.icon.stop()

    def run(self):
        import pystray
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((2, 2, 62, 62), 14, fill=(8, 121, 96))
        for x, h in ((14, 16), (28, 28), (42, 40)):
            d.rectangle((x, 52 - h, x + 9, 52), fill=(255, 255, 255))
        try:
            ico = os.path.join(data_dir(), "icon.png")
            os.makedirs(data_dir(), exist_ok=True)
            img.save(ico)
            register_aumid(ico)
        except Exception as e:
            self.log("регистрация имени уведомлений: %s" % e)
        # каждый запуск — автозапуск на этот самый файл (его могли переименовать или перенести), пока не выключен в меню
        if self.s.get("autostart", True):
            try:
                autostart_set(True)
            except Exception as e:
                self.log("автозапуск: %s" % e)
        M = pystray.MenuItem
        menu = pystray.Menu(
            M(lambda _: self.status, None, enabled=False),
            M("Открыть «Статистику Ozon»", self.open_stat, default=True),
            M("Проверить сейчас", lambda *_: self.wake.set()),
            M("Тестовое уведомление", self.test_toast),
            M("Адрес «Статистики»…", self.ask_url),
            M("Запускать вместе с Windows", self.toggle_autostart,
              checked=lambda _: autostart_get() and not startup_disabled()),
            M("Выход", self.quit))
        self.icon = pystray.Icon("ozon_alerts", img, APP, menu)
        threading.Thread(target=self.loop, daemon=True).start()
        self.icon.run()


def single_instance():
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\OzonAlertsNotifier")
    return ctypes.windll.kernel32.GetLastError() != 183      # ERROR_ALREADY_EXISTS


if __name__ == "__main__":
    if single_instance():
        Notifier().run()
