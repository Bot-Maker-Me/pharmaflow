"""Test setup: put helper/ on the path and stand in for Windows-only libraries (pyodbc, pywinauto, flask, ...), so the
helper's own logic runs on any machine, including the build server. Nothing here touches Kroll or the network."""
import os
import sys
import types

HELPER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HELPER not in sys.path:
    sys.path.insert(0, HELPER)

for name in ("pyodbc", "pyautogui", "pyperclip", "flask_cors", "waitress", "win32gui", "win32con", "win32api", "win32process", "pythoncom"):
    sys.modules.setdefault(name, types.ModuleType(name))

try:                                      # the build server has no `requests`; the agent only needs it for network calls
    import requests  # noqa: F401
except ImportError:
    requests = types.ModuleType("requests")
    requests.RequestException = type("RequestException", (Exception,), {})
    requests.Session = object
    sys.modules["requests"] = requests

if "flask" not in sys.modules:
    _app = types.SimpleNamespace(**{k: (lambda *a, **kw: (lambda f: f)) for k in ("route", "get", "post", "errorhandler")},
                                 before_request=lambda f: f, after_request=lambda f: f)
    flask = types.ModuleType("flask")
    flask.Flask = lambda *a, **kw: _app
    flask.jsonify = lambda *a, **kw: (a, kw)
    flask.request = None
    sys.modules["flask"] = flask


def fake_pywinauto(click=None, keys=None):
    """sys.modules entries for pywinauto with a recording mouse/keyboard (use with mock.patch.dict(sys.modules, ...))."""
    mouse = types.SimpleNamespace(click=click or (lambda button, coords: None))
    return {"pywinauto": types.SimpleNamespace(mouse=mouse), "pywinauto.keyboard": types.SimpleNamespace(send_keys=keys or (lambda k, **kw: None))}


class Everywhere:
    """Several modules seen as one: tests patch `k.snapshot` as if the Kroll driver were still one file.

    Reading a name finds it in the first module that has it; setting it sets it in EVERY module that has it (a part
    that did `from kroll_screen import snapshot` holds its own copy of the name, and must see the stand-in too).
    """

    def __init__(self, *names):
        import importlib
        object.__setattr__(self, "_mods", [importlib.import_module(n) for n in names])

    @property
    def __dict__(self):                       # unittest.mock reads target.__dict__ to restore a patched name afterwards
        merged = {}
        for m in reversed(object.__getattribute__(self, "_mods")):
            merged.update(vars(m))
        return merged

    def __getattr__(self, name):
        for m in object.__getattribute__(self, "_mods"):
            if hasattr(m, name):
                return getattr(m, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        hit = [m for m in object.__getattribute__(self, "_mods") if hasattr(m, name)]
        if not hit:
            raise AttributeError(name)
        for m in hit:
            setattr(m, name, value)


KROLL = ("kroll_text", "kroll_screen", "kroll_rx", "kroll_fax", "kroll_driver")
AGENT = ("flow", "agent_base", "agent_store", "agent_images", "agent_kroll", "agent_cloud", "agent_learning", "agent_match", "agent_update")
