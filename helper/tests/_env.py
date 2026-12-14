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
