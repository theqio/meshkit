# -*- coding: utf-8 -*-
"""MeshKitBridge ACT Extension (IronPython 2.7 / CPython 3 兼容，完整支持中文路径与中文版 ANSYS)

ANSYS Mechanical 原生自动桥接扩展：
  - Mechanical 启动并加载本扩展时，on_mech_init 自动触发
  - 延迟 1.5 秒在 UI Dispatcher 线程幂等加载 app/bridge_agent.py
  - 完整兼容中文 Windows 用户名、中文安装路径、中文版 ANSYS UI 以及 IronPython 2.7 / CPython 3
"""
import codecs
import os
import sys
import tempfile
import time
import traceback

_LOG_PATH = os.path.join(tempfile.gettempdir(), "meshkit_mech_addin.log")
_BRIDGE_NS = {}
_INIT_TIMERS = []
_WEB_URL = u"http://127.0.0.1:8765/"


def _log(msg):
    try:
        line = u"%s [pid=%d] %s\r\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), msg)
        f = codecs.open(_LOG_PATH, "a", encoding="utf-8")
        try:
            f.write(line)
        finally:
            f.close()
    except Exception:
        pass


def _exec_py_file(path, ns):
    """兼容 IronPython 2.7、CPython 3 与中文文件路径的安全脚本执行器（替代不兼容 Py3/中文的 execfile）"""
    f = open(path, "rb")
    try:
        raw = f.read()
    finally:
        f.close()
    if raw.startswith(codecs.BOM_UTF8):
        raw = raw[len(codecs.BOM_UTF8):]
    code = compile(raw, "bridge_agent.py", "exec")
    exec(code, ns)


def _set_env_safe(key, val):
    """支持 Unicode 路径写入环境变量（避免 IronPython 2.7 下 os.environ[k]=str(u) 报 UnicodeEncodeError）"""
    try:
        import System
        System.Environment.SetEnvironmentVariable(key, val)
        return
    except Exception:
        pass
    try:
        os.environ[key] = val
    except Exception:
        try:
            os.environ[key] = val.encode(sys.getfilesystemencoding() or "mbcs", "ignore")
        except Exception:
            pass


def _resolve_root():
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        rp = os.path.join(here, "meshkit_root.txt")
        if os.path.isfile(rp):
            f = codecs.open(rp, "r", encoding="utf-8-sig")
            try:
                cand = (f.read() or u"").strip()
            finally:
                f.close()
            if cand and os.path.isfile(os.path.join(cand, "app", "bridge_agent.py")):
                return cand
    except Exception:
        pass
    try:
        env = os.environ.get("MESHKIT_ROOT")
        if env and os.path.isfile(os.path.join(env, "app", "bridge_agent.py")):
            return env
    except Exception:
        pass
    cands = []
    try:
        local_app = os.environ.get("LOCALAPPDATA") or u""
        if local_app:
            cands.append(os.path.join(local_app, "MeshKit AI"))
        home = os.path.expanduser("~")
        if home:
            cands.append(os.path.join(home, ".gemini", "antigravity", "scratch", "meshkit"))
    except Exception:
        pass
    cands.extend([r"D:\ai\meshkit", os.getcwd()])
    for cand in cands:
        try:
            if cand and os.path.isfile(os.path.join(cand, "app", "bridge_agent.py")):
                return cand
        except Exception:
            pass
    return u""


def _load_bridge(force_reload=False):
    """在 Mechanical UI 线程中幂等加载/热重载 bridge_agent.py"""
    try:
        if (not force_reload) and _BRIDGE_NS.get("_keep"):
            _log(u"bridge already running, skip duplicate load")
            return True
        root = _resolve_root()
        if not root:
            _log(u"ERROR: cannot locate MESHKIT_ROOT / bridge_agent.py")
            return False
        agent = os.path.join(root, "app", "bridge_agent.py")
        _set_env_safe("MESHKIT_ROOT", root)
        _BRIDGE_NS["__name__"] = "__main__"
        _BRIDGE_NS["__file__"] = agent
        _BRIDGE_NS["MESHKIT_ROOT_OVERRIDE"] = root
        if "ExtAPI" in globals():
            _BRIDGE_NS["ExtAPI"] = globals()["ExtAPI"]
        _log(u"loading bridge_agent.py from %s (force=%s, py=%s)" % (
            agent, force_reload, sys.version.split()[0]))
        _exec_py_file(agent, _BRIDGE_NS)
        try:
            setattr(sys, "_meshkit_bridge_ns", _BRIDGE_NS)
            if _BRIDGE_NS.get("_keep"):
                setattr(sys, "_meshkit_timers", _BRIDGE_NS.get("_keep"))
        except Exception:
            pass
        _log(u"bridge_agent.py loaded, version=%s, timers=%d" % (
            _BRIDGE_NS.get("AGENT_VERSION", u"?"),
            len(_BRIDGE_NS.get("_keep") or [])))
        return True
    except Exception:
        _log(u"load failed:\n" + traceback.format_exc())
        return False


def on_mech_init(context):
    """Mechanical 扩展初始化回调：延迟 1.5s 在 UI 线程自动启动桥接"""
    _log(u"on_mech_init triggered (py=%s)" % sys.version.split()[0])
    try:
        import clr
        try:
            clr.AddReference("WindowsBase")
        except Exception:
            pass
        from System.Windows.Threading import Dispatcher
        from System.Timers import Timer as SysTimer
        from System import Action

        ui_disp = Dispatcher.CurrentDispatcher

        def _do_start():
            _load_bridge(force_reload=False)

        act = Action(_do_start)

        def _on_tick(sender, args):
            try:
                sender.Stop()
                sender.Dispose()
            except Exception:
                pass
            try:
                ui_disp.BeginInvoke(act)
            except Exception:
                _log(u"BeginInvoke failed:\n" + traceback.format_exc())

        t = SysTimer()
        t.Interval = 1500.0
        t.AutoReset = False
        t.Elapsed += _on_tick
        t.Start()
        _INIT_TIMERS.append(t)
        _log(u"scheduled deferred bridge start (1.5s)")
    except Exception:
        _log(u"deferred timer unavailable, fallback direct load:\n" + traceback.format_exc())
        _load_bridge(force_reload=False)


def on_click_connect(analysis):
    """工具栏「重载桥接」按钮：热重载最新版 bridge_agent.py"""
    _log(u"toolbar Reconnect clicked")
    _load_bridge(force_reload=True)


def on_click_open_web(analysis):
    """工具栏「打开控制台」按钮"""
    try:
        import webbrowser
        webbrowser.open("http://127.0.0.1:8765/")
    except Exception:
        try:
            os.startfile("http://127.0.0.1:8765/")
        except Exception:
            _log(u"open web failed:\n" + traceback.format_exc())
