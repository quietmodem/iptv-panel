#!/usr/bin/env python3
"""IPTV 脚本管理面板 v2。

一个容器托管多个 .py 流媒体脚本: 上传/远程拉取、启停、看日志、复制订阅。
v2 修复: 崩溃退避重启、端口健康检查、停止杀进程组、日志追加写+轮转、
密码/密钥走环境变量或本地生成文件、/logs/ 需登录、CSRF、文件名消毒、
重复端口校验、config 原子写。依赖见 requirements.txt, 构建期装入镜像,
不再容器启动时 pip install。
"""
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
import traceback
import urllib.parse
import urllib.request

from flask import Flask, redirect, render_template_string, request, session, url_for

VERSION = "2.2"
# 数据目录: 镜像部署时 PANEL_DATA_DIR=/data (挂载卷), 本地运行默认脚本所在目录
BASE_DIR = os.environ.get("PANEL_DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
os.makedirs(BASE_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
SCRIPTS_DIR = os.path.join(BASE_DIR, "scripts")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(SCRIPTS_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)

MAX_LOG_BYTES = 1024 * 1024          # 单日志上限, 超过轮转保留尾部
MAX_LOG_LINES = 500
BACKOFF = [2, 5, 15, 30, 60]         # 崩溃重启退避 (秒)
HEALTHCHECK = os.environ.get("PANEL_HEALTHCHECK", "1") != "0"
HEALTH_GRACE = 45                    # 启动后宽限秒数, 之后才探端口
HEALTH_FAILS = 3                     # 连续探活失败次数 -> 重启
MAX_UPLOAD = 5 * 1024 * 1024


def _load_or_create_secret(filename: str, env_name: str, gen) -> str:
    """环境变量优先; 否则读本地文件, 没有就生成并保存 (0600)。"""
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    path = os.path.join(BASE_DIR, filename)
    try:
        with open(path, encoding="utf-8") as f:
            val = f.read().strip()
        if val:
            return val
    except OSError:
        pass
    val = gen()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(val + "\n")
    print(f"[panel] 已生成 {env_name}, 保存在 {filename} (请妥善保管)", flush=True)
    return val


# PANEL_PASSWORD=none 表示免登录 (仅限局域网, 切勿公网暴露)
AUTH_DISABLED = os.environ.get("PANEL_PASSWORD", "").strip().lower() in ("none", "off")
AUTH_PASSWORD = "" if AUTH_DISABLED else _load_or_create_secret(
    ".panel_password", "PANEL_PASSWORD", lambda: secrets.token_urlsafe(12))
app = Flask(__name__)
app.secret_key = _load_or_create_secret(
    ".panel_secret", "PANEL_SECRET_KEY", lambda: secrets.token_hex(32))
app.config.update(MAX_CONTENT_LENGTH=MAX_UPLOAD,
                  SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax")

# ------------------------------------------------------------------ 日志

_log_locks: dict = {}
_log_locks_guard = threading.Lock()
_log_counts: dict = {}


def _log_lock(filename: str) -> threading.Lock:
    with _log_locks_guard:
        return _log_locks.setdefault(filename, threading.Lock())


def write_log(filename: str, text: str):
    """追加写; 每 200 行检查一次大小, 超限才轮转 (旧版每行全量重写)。"""
    path = os.path.join(LOGS_DIR, f"{filename}.log")
    with _log_lock(filename):
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(text + "\n")
            n = _log_counts.get(filename, 0) + 1
            _log_counts[filename] = n
            if n % 200 == 0 and os.path.getsize(path) > MAX_LOG_BYTES:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()[-MAX_LOG_LINES:]
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(lines)
                os.replace(tmp, path)
        except OSError:
            pass


# ------------------------------------------------------------------ 配置

_cfg_lock = threading.Lock()


def load_cfg() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cfg(cfg: dict):
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=4, ensure_ascii=False)
    os.replace(tmp, CONFIG_FILE)     # 原子替换, 崩溃不损坏配置


def set_enabled(filename: str, enabled: bool):
    with _cfg_lock:
        cfg = load_cfg()
        if filename in cfg:
            cfg[filename]["enabled"] = enabled
            save_cfg(cfg)


def valid_port(port: str, cfg: dict, exclude: str = "") -> str | None:
    """返回错误信息, None 表示可用。"""
    if not str(port).isdigit() or not (1 <= int(port) <= 65535):
        return "端口必须是 1-65535 的数字"
    for name, info in cfg.items():
        if name != exclude and str(info.get("port")) == str(port):
            return f"端口 {port} 已被 {name} 占用"
    return None


def safe_script_name(name: str) -> str | None:
    name = os.path.basename((name or "").strip())
    if not name.endswith(".py") or name.startswith("."):
        return None
    if not re.fullmatch(r"[\w.\- ]+", name):
        return None
    return name


# ------------------------------------------------------------------ 进程守护

class ScriptState:
    def __init__(self):
        self.proc = None
        self.desired = False          # 期望运行 (手动停止后为 False, 不再拉起)
        self.started_at = 0.0
        self.next_restart = 0.0
        self.backoff_idx = 0
        self.restarts = 0
        self.health_fails = 0
        self.last_health = 0.0
        self.lock = threading.Lock()


_states: dict = {}
_states_guard = threading.Lock()


def state_of(filename: str) -> ScriptState:
    with _states_guard:
        return _states.setdefault(filename, ScriptState())


def _spawn(filename: str, port: str):
    st = state_of(filename)
    script_path = os.path.join(SCRIPTS_DIR, filename)
    if filename == "cmg.py":
        cmd = ["python3", "-u", script_path, "--host", "0.0.0.0",
               "--port", str(port)]
    else:
        cmd = ["python3", "-u", script_path, str(port)]
    write_log(filename, f"=== 启动脚本: {filename} (端口: {port}) ===")
    try:
        p = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
            start_new_session=True)   # 独立进程组, 停止时连子进程一起杀
    except OSError as e:
        write_log(filename, f"=== 启动失败: {e} ===")
        st.proc = None
        st.next_restart = time.time() + BACKOFF[
            min(st.backoff_idx, len(BACKOFF) - 1)]
        st.backoff_idx += 1
        return
    st.proc = p
    st.started_at = time.time()
    st.health_fails = 0
    st.last_health = 0.0

    def reader():
        try:
            for line in p.stdout:
                if line:
                    write_log(filename, line.rstrip("\n"))
        except Exception:
            pass
        p.wait()
        runtime = time.time() - st.started_at
        write_log(filename, f"=== 脚本进程已退出，退出码: {p.returncode} "
                            f"(运行 {int(runtime)}s) ===")
        if runtime > 60:
            st.backoff_idx = 0        # 稳定运行过, 退避清零

    threading.Thread(target=reader, daemon=True).start()


def _kill_group(st: ScriptState, filename: str):
    p = st.proc
    if not p or p.poll() is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        p.terminate()
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        write_log(filename, "=== 进程未响应 SIGTERM, 强杀 ===")
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            p.kill()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def start_script(filename: str):
    cfg = load_cfg()
    if filename not in cfg:
        return
    st = state_of(filename)
    with st.lock:
        st.desired = True
        st.backoff_idx = 0
        st.next_restart = 0.0
        if st.proc and st.proc.poll() is None:
            _kill_group(st, filename)     # 重启语义: 先停旧的
        _spawn(filename, cfg[filename].get("port", "19531"))
    set_enabled(filename, True)


def stop_script(filename: str):
    st = state_of(filename)
    with st.lock:
        st.desired = False
        _kill_group(st, filename)
    set_enabled(filename, False)


def _port_alive(port) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=2):
            return True
    except (OSError, ValueError):
        return False


def _watchdog():
    while True:
        time.sleep(2)
        try:
            cfg = load_cfg()
            now = time.time()
            for filename, info in cfg.items():
                st = state_of(filename)
                with st.lock:
                    if not st.desired:
                        continue
                    alive = st.proc is not None and st.proc.poll() is None
                    if not alive:
                        if st.proc is not None and st.next_restart == 0:
                            # 刚发现退出: 排退避重启 (proc 置空表示已排期)
                            st.restarts += 1
                            wait = BACKOFF[min(st.backoff_idx,
                                               len(BACKOFF) - 1)]
                            st.backoff_idx += 1
                            st.next_restart = now + wait
                            st.proc = None
                            write_log(filename,
                                      f"=== {wait}s 后自动重启 "
                                      f"(第 {st.restarts} 次) ===")
                        elif now >= st.next_restart:
                            st.next_restart = 0
                            _spawn(filename, info.get("port", "19531"))
                        continue
                    # 健康检查: 活着但端口长期无响应 -> 重启
                    if (HEALTHCHECK and now - st.started_at > HEALTH_GRACE
                            and now - st.last_health > 15):
                        st.last_health = now
                        if _port_alive(info.get("port", "19531")):
                            st.health_fails = 0
                        else:
                            st.health_fails += 1
                            write_log(filename,
                                      f"=== 健康检查失败 "
                                      f"({st.health_fails}/{HEALTH_FAILS}): "
                                      f"端口 {info.get('port')} 无响应 ===")
                            if st.health_fails >= HEALTH_FAILS:
                                write_log(filename, "=== 健康检查判定卡死, 重启 ===")
                                _kill_group(st, filename)
                                st.proc = None
                                st.next_restart = now + 2
        except Exception:
            traceback.print_exc()


def script_status(filename: str) -> tuple[str, str]:
    """(徽章文字, bootstrap 颜色)"""
    st = state_of(filename)
    alive = st.proc is not None and st.proc.poll() is None
    if alive:
        if st.health_fails:
            return "端口无响应", "warning"
        return "运行中", "success"
    if st.desired:
        left = int(st.next_restart - time.time())
        return (f"等待重启 {left}s" if left > 0 else "重启中"), "warning"
    return "已停止", "danger"

# ------------------------------------------------------------------ Web

def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


@app.before_request
def require_auth():
    if request.endpoint in ("login", "static"):
        return None
    if not AUTH_DISABLED and not session.get("logged_in"):
        return redirect(url_for("login"))
    if request.method == "POST":
        if not secrets.compare_digest(request.form.get("csrf", ""),
                                      session.get("csrf", "")):
            return "CSRF 校验失败, 请刷新页面重试", 400
    return None


def _alert(msg: str):
    return (f"<script>alert({json.dumps(msg, ensure_ascii=False)});"
            f"window.location='/';</script>")


LOGIN_HTML = """
<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>登录 - IPTV 管理中心</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
<style>body{background:#f4f6f9;display:flex;align-items:center;justify-content:center;height:100vh}
.login-card{width:100%;max-width:400px;padding:30px;border-radius:12px;background:#fff;box-shadow:0 4px 15px rgba(0,0,0,.08)}</style>
</head><body><div class="login-card">
<h3 class="text-center mb-4 text-primary fw-bold">📺 IPTV 管理中心</h3>
{% if error %}<div class="alert alert-danger py-2 text-center">{{ error }}</div>{% endif %}
<form method="post"><div class="mb-3">
<label class="form-label">请输入管理密码</label>
<input type="password" name="password" class="form-control" required autofocus></div>
<button class="btn btn-primary w-100 py-2 fw-bold">立即登录</button></form>
</div></body></html>
"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if AUTH_DISABLED:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if secrets.compare_digest(request.form.get("password", ""),
                                  AUTH_PASSWORD):
            session.clear()
            session["logged_in"] = True
            csrf_token()
            return redirect(url_for("index"))
        error = "密码错误，请重新输入！"
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


INDEX_HTML = """
<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>IPTV 播放源管理中心</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
<style>.card{border-radius:12px;border:none;box-shadow:0 4px 6px rgba(0,0,0,.05);margin-bottom:20px}
.url-box{background:#e9ecef;padding:6px 10px;border-radius:6px;font-family:monospace;font-size:13px;color:#d63384;word-break:break-all;margin-top:8px}
pre{background:#1e1e1e;color:#00ff66;padding:15px;border-radius:8px;height:450px;overflow-y:scroll;font-size:13px}
td,th{vertical-align:middle}</style>
<script>
function copyUrl(url){
  if(navigator.clipboard&&window.isSecureContext){
    navigator.clipboard.writeText(url).then(()=>alert("✅ 播放列表地址已复制！\\n\\n"+url));
  }else{let t=document.createElement("textarea");t.value=url;document.body.appendChild(t);
    t.select();try{document.execCommand('copy');alert("✅ 已复制！\\n\\n"+url);}catch(e){alert("复制失败");}
    document.body.removeChild(t);}}
let currentLogFile='',logTimer=null;
function viewLogs(filename){
  currentLogFile=filename;
  new bootstrap.Modal(document.getElementById('logModal')).show();
  document.getElementById('modalTitle').innerText=filename+" - 运行与崩溃日志";
  function fetchLog(){fetch('/logs/'+encodeURIComponent(filename)).then(r=>r.text()).then(d=>{
    let pre=document.getElementById('logContent');pre.innerText=d;pre.scrollTop=pre.scrollHeight;});}
  fetchLog();if(logTimer)clearInterval(logTimer);logTimer=setInterval(fetchLog,2000);}
function clearCurrentLog(){
  if(!currentLogFile||!confirm("确定要清空该脚本的当前日志吗？"))return;
  let fd=new FormData();fd.append('csrf','{{ csrf }}');
  fetch('/clear_log/'+encodeURIComponent(currentLogFile),{method:'POST',body:fd})
    .then(()=>document.getElementById('logContent').innerText="日志已清空...");}
function stopLogTimer(){if(logTimer)clearInterval(logTimer);}
</script></head><body>
<nav class="navbar navbar-dark bg-primary shadow-sm mb-4"><div class="container">
<a class="navbar-brand fw-bold" href="#">📺 IPTV 播放源管理中心 <small>v{{ version }}</small></a>
<a href="/logout" class="btn btn-outline-light btn-sm">退出登录</a></div></nav>
<div class="container">
<div class="row">
<div class="col-md-6"><div class="card p-4">
<h5 class="mb-3 text-secondary">📥 本地上传脚本 (.py)</h5>
<form action="/upload" method="post" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{{ csrf }}">
<input class="form-control mb-3" type="file" name="file" accept=".py" required>
<button class="btn btn-success w-100">确认上传</button></form></div></div>
<div class="col-md-6"><div class="card p-4">
<h5 class="mb-3 text-secondary">🌐 远程 URL 在线拉取脚本</h5>
<form action="/download_url" method="post">
<input type="hidden" name="csrf" value="{{ csrf }}">
<input class="form-control mb-3" type="url" name="url" placeholder="请输入 .py 文件的直链网址" required>
<button class="btn btn-primary w-100">从远程下载并配置</button></form></div></div>
</div>
<div class="card p-4"><h5 class="mb-3 text-secondary">⚙️ 脚本配置与订阅获取</h5>
<div class="table-responsive"><table class="table table-hover text-center">
<thead class="table-light"><tr><th>文件名</th><th>显示别名</th><th>映射端口</th>
<th>路由后缀</th><th>当前状态</th><th>操作</th><th>获取订阅</th></tr></thead>
<tbody>
{% for filename, info in config.items() %}
<tr>
<form action="/update/{{ filename }}" method="post">
<input type="hidden" name="csrf" value="{{ csrf }}">
<td class="text-secondary fw-bold">{{ filename }}</td>
<td><input class="form-control text-center" name="alias" value="{{ info.alias }}"></td>
<td><input type="number" class="form-control text-center" name="port" value="{{ info.port }}"></td>
<td><input class="form-control text-center" name="path" value="{{ info.path }}"></td>
<td><span class="badge bg-{{ status[filename][1] }} py-2 px-3">{{ status[filename][0] }}</span>
{% if restarts[filename] %}<div class="small text-muted">重启 {{ restarts[filename] }} 次</div>{% endif %}</td>
<td><button class="btn btn-sm btn-primary mb-1">保存</button></td>
</form>
<td>
<form action="/start/{{ filename }}" method="post" class="d-inline">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn btn-sm btn-outline-success mb-1">启动</button></form>
<form action="/stop/{{ filename }}" method="post" class="d-inline">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn btn-sm btn-outline-danger mb-1">停止</button></form>
<button class="btn btn-sm btn-outline-dark mb-1" onclick="viewLogs('{{ filename }}')">看日志</button>
<form action="/delete/{{ filename }}" method="post" class="d-inline"
      onsubmit="return confirm('确定要删除吗？')">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn btn-sm btn-link text-muted text-decoration-none">删除</button></form>
</td>
<td class="text-start">
{% set final_url = "http://" ~ host_ip ~ ":" ~ info.port ~ info.path %}
<button onclick="copyUrl('{{ final_url }}')" class="btn btn-sm btn-warning fw-bold w-100">📋 复制播放列表</button>
<div class="url-box">{{ final_url }}</div></td>
</tr>
{% endfor %}
{% if not config %}<tr><td colspan="7" class="text-muted py-4">暂无脚本, 请在上方添加 (.py)</td></tr>{% endif %}
</tbody></table></div></div></div>
<div class="modal fade" id="logModal" tabindex="-1" data-bs-backdrop="static">
<div class="modal-dialog modal-lg"><div class="modal-content">
<div class="modal-header"><h5 class="modal-title" id="modalTitle">连接日志</h5>
<button type="button" class="btn-close" data-bs-dismiss="modal" onclick="stopLogTimer()"></button></div>
<div class="modal-body bg-dark"><pre id="logContent">正在加载日志...</pre></div>
<div class="modal-footer d-flex justify-content-between">
<button class="btn btn-outline-danger btn-sm" onclick="clearCurrentLog()">🗑️ 清空当前日志</button>
<button class="btn btn-secondary btn-sm" data-bs-dismiss="modal" onclick="stopLogTimer()">关闭</button>
</div></div></div></div>
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
</body></html>
"""


@app.route("/")
def index():
    cfg = load_cfg()
    status = {k: script_status(k) for k in cfg}
    restarts = {k: state_of(k).restarts for k in cfg}
    return render_template_string(
        INDEX_HTML, config=cfg, status=status, restarts=restarts,
        host_ip=request.host.split(":")[0], csrf=csrf_token(),
        version=VERSION)


@app.route("/logs/<filename>")
def get_log(filename):
    name = safe_script_name(filename)
    if not name:
        return "bad filename", 400
    path = os.path.join(LOGS_DIR, f"{name}.log")
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    return "暂无日志记录..."


@app.route("/clear_log/<filename>", methods=["POST"])
def clear_log(filename):
    name = safe_script_name(filename)
    if not name:
        return {"status": "error"}, 400
    with _log_lock(name):
        open(os.path.join(LOGS_DIR, f"{name}.log"), "w").close()
    return {"status": "success"}


def process_uploaded_script(filename: str, filepath: str) -> str | None:
    """登记配置并启动。返回错误信息或 None。"""
    with _cfg_lock:
        cfg = load_cfg()
        if filename not in cfg:
            port = "19531"
            try:
                with open(filepath, encoding="utf-8", errors="ignore") as f:
                    m = re.search(
                        r"(?:default|DEFAULT_PORT|PORT|port)\s*[=:]?\s*(\d{4,5})",
                        f.read())
                    if m:
                        port = m.group(1)
            except OSError:
                pass
            err = valid_port(port, cfg)
            if err:                    # 端口被占: 自动找下一个空闲端口
                used = {str(i.get("port")) for i in cfg.values()}
                port = next(str(p) for p in range(19531, 19631)
                            if str(p) not in used)
            cfg[filename] = {
                "alias": filename[:-3], "port": port,
                "path": "/list.m3u" if filename == "cmg.py" else "/all.m3u",
                "enabled": True}
            save_cfg(cfg)
    start_script(filename)
    return None


@app.route("/upload", methods=["POST"])
def upload():
    file = request.files.get("file")
    name = safe_script_name(file.filename) if file else None
    if not name:
        return _alert("❌ 请上传正确的 .py 文件！")
    filepath = os.path.join(SCRIPTS_DIR, name)
    file.save(filepath)
    process_uploaded_script(name, filepath)
    return _alert(f"✅ 本地脚本 {name} 上传并加载成功！")


@app.route("/download_url", methods=["POST"])
def download_url():
    url = (request.form.get("url") or "").strip()
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        return _alert("❌ 只支持 http/https 直链")
    name = safe_script_name(
        urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]))
    if not name:
        name = "script_online.py"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=15) as resp:  # 默认验证 SSL
            content = resp.read(MAX_UPLOAD + 1)
        if len(content) > MAX_UPLOAD:
            return _alert("❌ 脚本文件超过 5MB, 已拒绝")
        filepath = os.path.join(SCRIPTS_DIR, name)
        with open(filepath, "wb") as f:
            f.write(content)
        process_uploaded_script(name, filepath)
        return _alert(f"✅ 远程脚本 {name} 拉取并自动加载成功！")
    except Exception as e:
        return _alert(f"❌ 远程拉取异常: {e}\n这通常是容器内无法解析该域名, 或网络不通。")


@app.route("/update/<filename>", methods=["POST"])
def update(filename):
    name = safe_script_name(filename)
    if not name:
        return _alert("❌ 文件名不合法")
    with _cfg_lock:
        cfg = load_cfg()
        if name not in cfg:
            return _alert("❌ 脚本不存在")
        err = valid_port(request.form.get("port", ""), cfg, exclude=name)
        if err:
            return _alert(f"❌ {err}")
        cfg[name]["alias"] = request.form.get("alias", "")
        cfg[name]["port"] = request.form.get("port", "")
        cfg[name]["path"] = request.form.get("path", "/all.m3u")
        save_cfg(cfg)
    if state_of(name).desired:
        start_script(name)             # 运行中改配置 -> 按新端口重启
    return redirect(url_for("index"))


@app.route("/start/<filename>", methods=["POST"])
def start(filename):
    name = safe_script_name(filename)
    if name:
        start_script(name)
    return redirect(url_for("index"))


@app.route("/stop/<filename>", methods=["POST"])
def stop(filename):
    name = safe_script_name(filename)
    if name:
        stop_script(name)
    return redirect(url_for("index"))


@app.route("/delete/<filename>", methods=["POST"])
def delete(filename):
    name = safe_script_name(filename)
    if not name:
        return redirect(url_for("index"))
    stop_script(name)
    with _cfg_lock:
        cfg = load_cfg()
        cfg.pop(name, None)
        save_cfg(cfg)
    for p in (os.path.join(SCRIPTS_DIR, name),
              os.path.join(LOGS_DIR, f"{name}.log")):
        try:
            os.remove(p)
        except OSError:
            pass
    return redirect(url_for("index"))


if __name__ == "__main__":
    cfg = load_cfg()
    for filename, info in cfg.items():
        if info.get("enabled", True):  # 旧配置无 enabled 字段 = 开机启动
            state_of(filename).desired = True
    threading.Thread(target=_watchdog, daemon=True).start()
    port = int(os.environ.get("PANEL_PORT", "8999"))
    print(f"[panel] iptv-panel v{VERSION} 监听 {port}, "
          f"健康检查 {'开' if HEALTHCHECK else '关'}", flush=True)
    app.run(host="0.0.0.0", port=port)
