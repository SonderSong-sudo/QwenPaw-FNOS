#!/usr/bin/env python3
"""
QwenPaw 飞牛控制台网关
========================
参考 com.dustinky.qwenpaw 控制台模块实现：
在 fnOS 桌面打开应用时，不再进入 QwenPaw 完整聊天界面，
而是展示一个「控制台 + 运行日志」页面。

职责：
1. 通过 Unix Domain Socket 提供控制台静态页面（app/www，侧边栏控制台）
2. 提供服务管理 REST API：
   - GET  /api/status      -> 运行状态（running/pid/startAt/version/authEnabled）
   - GET  /api/config      -> 服务配置（port/working_dir/auth_enabled/access_mode/...）
   - GET  /api/logs        -> 运行日志（默认最近 500 行，剥除 ANSI；?file= 读取指定历史文件）
   - GET  /api/logs_list   -> 日志目录按天归档文件列表（日期/大小/当前标记）
   - GET  /api/logs_download -> 下载日志（?file= 指定历史文件，缺省当前运行日志）
   - POST /api/start       -> 启动 QwenPaw 服务
   - POST /api/stop        -> 停止 QwenPaw 服务
   - POST /api/restart     -> 重启 QwenPaw 服务
   - POST /api/clear_logs  -> 清空当前（当日）运行日志
   - GET  /api/check_update    -> 双层版本检查（内核 PyPI / 应用框架 GitHub Releases）
   - POST /api/action {upgrade}-> 后台 pip 升级内核并自动重启服务
   - GET  /api/upgrade_status  -> 升级进行中状态（结束后返回 exit code）
   - GET  /api/upgrade_logs    -> 升级过程日志
3. 飞牛统一网关（参考 deepseek.harness.fnos 的 proxy.go 设计）：
   - 单端口 HTTP/HTTPS 自适应反代（peek 首字节嗅探 TLS 分流）
   - 反向代理 QwenPaw WebUI 到外部反代端口
   - 访问密码鉴权（SHA256 token Cookie，3 次失败锁定 1 小时）
   - GET/POST /api/gateway -> 读写网关配置（proxy_port/access_password/access_mode/reverse_proxy_url）
"""

import os
import re
import sys
import ssl
import json
import time
import hashlib
import shlex
import signal
import socket
import logging
import argparse
import subprocess
import socketserver
import tarfile
import tempfile
import importlib.util
from http.server import BaseHTTPRequestHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("fngateway")

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
STATUS_CACHE_TTL = 60

# 按天归档日志文件名（cmd/common 侧生成的 daily 文件与此保持一致）
LOG_FILE_PAT = re.compile(r"^qwenpaw-(console|gateway)-(\d{8})\.log$")
# 日志保留时长（与 cmd/common LOG_RETENTION_DAYS 一致）：6 个月
LOG_RETENTION_DAYS = 180

# 应用安装包版本的**兜底常量**：正常运行时不使用——manifest_version() 会直接读与
# fngateway.py 同目录的 manifest（随包自动同步）。仅当 manifest 读不到时用作回落，
# 以及作为 HTTP User-Agent 标识。建议每次改 manifest 时一并更新，避免兜底值失真。
APP_VERSION = "1.1.6"
# 内核更新检查（PyPI 上游 qwenpaw 包；控制台「应用更新」直升内核的数据源）
PYPI_CHECK_URL = "https://pypi.org/pypi/qwenpaw/json"
# 应用框架更新检查（GitHub Releases）。
# 10-15：从分发仓库 yuexps 改指本仓库 SonderSong-sudo——本包由本仓库自行构建，
# 问 yuexps 的 v26.x 版本线永远问不出有用信息（两条线早已分叉；实测
# 26.9.11 > 26.8.74 亦为真，长期误报，且 yuexps 最新 release 内含内核仅 2.2.1、
# 附的是旧包，照提示去装会冲掉本地修复）。
# ⚠️ 下方实际查询代码目前整段注释停用（见 check_update）。若要放开，必须先把
#    本仓库的 release 标签改成规范版本号：现存唯一标签是文件名式
#    `qwenpaw_26.8.74.fpk`，而 version_key 中字母段恒大于数字段，会误判"有新版"。
UPDATE_CHECK_URL = "https://api.github.com/repos/SonderSong-sudo/QwenPaw-FNOS/releases/latest"
UPDATE_CHECK_TTL = 600  # 检查结果缓存 10 分钟

# 读取 venv 内 qwenpaw 内核版本的扫描脚本（get_version 与控制台升级脚本共用，
# 保证「控制台显示的版本」与「升级校验的版本」口径永远一致）。
#
# 为什么不能直接用 importlib.metadata.version("qwenpaw")：
#   环境里常同时存在两份 qwenpaw 元数据——
#     (a) venv/site-packages 里 pip 刚装好的 wheel（新版本）
#     (b) /vol1/@appcenter/<appid>/server 源码树里的 editable 元数据（旧版本，
#         pip 因 RECORD 指向 venv 外而无法卸载）
#   .version() 只返回扫到的第一个，重复分发时按目录/路径顺序命中旧版本 →
#   把「已经装成功的新版本」误判成「版本未变化」。所以统一取**最高版本**。
# 同一坑还会污染 pip 自己的 "Successfully installed" 汇总行（pip 是回扫环境按包名
# 建 map、同名后者覆盖前者），所以那行显示的版本号不能当升级是否成功的证据。
# ⚠️ 本常量会被嵌进升级脚本的 bash 单引号串里，内部只能用双引号，不能出现单引号。
KERNEL_VERSION_SCAN = (
    "\n"
    "import importlib.metadata as m\n"
    "def _k(s):\n"
    "    return [(0, int(p)) if p.isdigit() else (1, p) for p in s.split(\".\")]\n"
    "try:\n"
    "    vs = []\n"
    "    for d in m.distributions():\n"
    "        try:\n"
    "            if (d.metadata.get(\"Name\") or \"\").lower() == \"qwenpaw\":\n"
    "                vs.append(d.version)\n"
    "        except Exception:\n"
    "            pass\n"
    "    v = max(vs, key=_k) if vs else \"\"\n"
    "except Exception:\n"
    "    v = \"\"\n"
    "print(v)\n"
)


def version_key(v: str):
    """版本排序键：数字段按数值比、非数字段按字符串（与 KERNEL_VERSION_SCAN 里的 _k 同款）

    模块级函数（不放类里）：内核升级、PyPI 版本比对、fpk 版本比对三处共用，
    避免"两套比较逻辑各写一份"再次跑偏。
    """
    return [(0, int(seg)) if seg.isdigit() else (1, seg)
            for seg in re.split(r"[._+-]", str(v))]


# 预发布/开发版标记（PEP 440）：alpha/a、beta/b、c/rc、pre/preview、dev。
# 刻意**不含** post/rev/r —— post 修订（如 2.2.2.post1）是正式发布，pip 不带
# --pre 就能安装，不能当预发布挡掉（10-22 实测：挡掉后检查更新永远停在 2.2.2，
# 上游发 post 版本时误报「已是最新版」）。
# (?<![A-Za-z]) 防误伤普通单词里的字母；(?:\d|$) 要求标记后跟数字或结尾——
# 预发布标记常紧贴数字（2.2.1b2、2.2.1rc1），不带号的 1.0a / 2.2.1rc 也要能命中。
_PRE_RELEASE_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:alpha|beta|preview|a|b|c|rc|pre|dev)(?:\d|$)")

# URL userinfo（user:pass@）打码：把含代理凭据的命令写日志/展示前脱敏
# （10-26 安全审计项 #2：此前 upgrade.log 里的 pip 命令带明文 http://user:pass@host）
_URL_USERINFO_RE = re.compile(r"(?<=//)[^/@\s]+@")


def mask_url_creds(s: str) -> str:
    """把 URL 中的 userinfo（如 http://user:pass@host 的 user:pass@）替换为 ***@"""
    return _URL_USERINFO_RE.sub("***@", str(s))

if hasattr(socketserver, "UnixStreamServer"):
    BaseUnixServer = socketserver.UnixStreamServer
else:
    class BaseUnixServer(socketserver.TCPServer):
        address_family = getattr(socket, "AF_UNIX", socket.AF_INET)

        def server_bind(self):
            self.socket.bind(self.server_address)
            self.server_address = self.socket.getsockname()


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, BaseUnixServer):
    """Unix Domain Socket HTTP 服务"""

    daemon_threads = True

    def __init__(self, socket_path: str, prefix: str, www_dir: str, cfg: dict):
        self.socket_path = socket_path
        self.prefix = prefix.rstrip("/")
        self.www_dir = www_dir
        self.cfg = cfg
        self._status_cache = None
        self._status_cache_ts = 0.0

        # 飞牛统一网关配置（data_dir/gateway.json）
        self.gateway_cfg = GatewayConfig(cfg.get("data_dir", ""))
        self._proxy_server = None
        self._proxy_thread = None
        self._update_cache = None
        self._update_cache_ts = 0.0
        self._manifest_version_cache = ""

        if os.path.exists(socket_path):
            try:
                os.unlink(socket_path)
            except Exception:
                pass

        super().__init__(socket_path, FnGatewayHandler)

        try:
            os.chmod(socket_path, 0o666)
        except Exception:
            pass

    # ---------------- 服务状态 ----------------

    def read_pid(self) -> str:
        pid_file = self.cfg.get("pid_file", "")
        try:
            with open(pid_file, encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""

    def process_alive(self, pid: str) -> bool:
        if not pid or not pid.isdigit():
            return False
        try:
            os.kill(int(pid), 0)
        except (OSError, ProcessLookupError, PermissionError):
            return False
        # 防 pid 复用误判：核对 cmdline 确属 qwenpaw（读不到 /proc 或 cmdline 为
        # 空（僵尸）时退回 kill -0 语义）
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                argv = f.read().decode("utf-8", "replace")
        except OSError:
            return True
        if not argv:
            return True
        return "qwenpaw" in argv

    def _kill_process_tree(self, pid_str: str, sig: int) -> None:
        """按进程组杀进程（start_new_session 使 bash 为组长，子进程同组），
        回退单进程 kill。pid 文件记录的 bash 在 Linux 上可能 fork 而非 exec
        最终命令，单杀 bash 会把 python 内核留成孤儿——停止按钮"没作用"的根因。"""
        try:
            pid = int(pid_str)
        except (TypeError, ValueError):
            return
        try:
            pgid = os.getpgid(pid)
        except OSError:
            pgid = None
        try:
            if pgid is not None and pgid == pid:
                os.killpg(pgid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            pass

    def _kill_orphan_kernels(self, timeout: float = 3.0) -> list:
        """兜底清理孤儿内核进程：扫描 /proc，杀掉 cmdline 为
        `python -m qwenpaw app --port <本服务端口>` 但不在 pid 文件里的进程。
        场景：旧版本"停止"单杀 bash 留下的孤儿、升级中断遗留等（自愈）。"""
        port = str(self.cfg.get("port", "2277"))
        me = os.getpid()
        recorded = set()
        try:
            recorded.add(int(self.read_pid()))
        except (TypeError, ValueError):
            pass
        killed = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return killed
        for name in entries:
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == me or pid in recorded:
                continue
            try:
                with open("/proc/%d/cmdline" % pid, "rb") as f:
                    argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\x00") if a]
            except OSError:
                continue
            if "-m" not in argv or "qwenpaw" not in argv or "app" not in argv:
                continue
            try:
                i = argv.index("--port")
                if i + 1 >= len(argv) or argv[i + 1] != port:
                    continue
            except ValueError:
                continue
            for s in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, s)
                except OSError:
                    break
                deadline = time.time() + timeout
                alive = False
                while time.time() < deadline:
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        alive = False
                        break
                    alive = True
                    time.sleep(0.2)
                if not alive:
                    break
            killed.append(str(pid))
        return killed

    def get_version(self) -> str:
        """从 venv 中读取 qwenpaw 版本（带 60s 缓存）"""
        now = time.time()
        if self._status_cache is not None and (now - self._status_cache_ts) < STATUS_CACHE_TTL:
            return self._status_cache

        version = "未知"
        venv_python = os.path.join(self.cfg.get("venv", ""), "bin", "python3")
        if os.path.exists(venv_python):
            try:
                # 不用 m.version('qwenpaw')：多版本元数据并存时会读到旧版本
                # （26.8.71 实测显示 2.2.0 而内核实际 2.2.1）。统一走
                # KERNEL_VERSION_SCAN（取最高版本），与升级校验同口径。
                result = subprocess.run(
                    [venv_python, "-c", KERNEL_VERSION_SCAN],
                    capture_output=True, text=True, timeout=15,
                )
                version = result.stdout.strip() or "未知"
            except Exception as e:
                logger.warning(f"读取版本失败: {e}")

        self._status_cache = version
        self._status_cache_ts = now
        return version

    def auth_enabled(self) -> bool:
        """内核认证是否启用（与 cmd/common 顶部的 QWENPAW_AUTH_ENABLED 一致）。

        QW-022：兜底值必须是 false——cmd/common 按设计导出 false（或未导出），
        此前的 "true" 兜底会让控制台「服务信息」把免密态误报成「已启用/安全」。
        """
        raw = os.environ.get("QWENPAW_AUTH_ENABLED", "false")
        return raw.strip().lower() in ("true", "1", "yes", "on")

    def working_dir(self) -> str:
        """QwenPaw 工作目录（与 cmd/common 保持一致）"""
        data_dir = self.cfg.get("data_dir", "")
        return os.environ.get("QWENPAW_WORKING_DIR", os.path.join(data_dir, ".qwenpaw"))

    def status(self) -> dict:
        running = False
        pid = ""
        start_at = None

        pid = self.read_pid()
        if self.process_alive(pid):
            running = True
            try:
                start_at = int(os.path.getmtime(self.cfg.get("pid_file", "")))
            except Exception:
                start_at = None
        else:
            pid = ""

        return {
            "success": True,
            "running": running,
            "pid": pid,
            "startAt": start_at,
            "version": self.get_version(),
            "authEnabled": self.auth_enabled(),
        }

    def config(self) -> dict:
        """控制台概览页所需的服务配置信息"""
        return {
            "success": True,
            "port": self.cfg.get("port", "2277"),
            "working_dir": self.working_dir(),
            "data_dir": self.cfg.get("data_dir", ""),
            "auth_enabled": self.auth_enabled(),
            # 飞牛统一网关（供「打开 QwenPaw」按钮按 access_mode 联动）
            "access_mode": self.gateway_cfg.get("access_mode"),
            "reverse_proxy_url": self.gateway_cfg.get("reverse_proxy_url"),
            "proxy_port": self.gateway_cfg.get("proxy_port"),
        }

    # ---------------- 飞牛统一网关（反代端口 + 密码鉴权） ----------------

    def qw_auth_required(self) -> bool:
        """QwenPaw 账号认证开关（默认关闭 = 网关免密登录）。

        读取 gateway_cfg 的 qw_auth_required：
        - True  = 经飞牛网关访问 WebUI 也需输入 QwenPaw 账号密码
                 （auth/status 原样透传，不启用网关信任模式）；
        - False（默认）= 飞牛已登录即免密（QW-020 网关信任模式）。
        配置对象缺失或异常时回退默认 False。
        """
        gw = getattr(self, "gateway_cfg", None)
        if gw is None:
            return False
        try:
            return bool(gw.get("qw_auth_required", False))
        except Exception:
            return False

    def qw_auth_config(self) -> dict:
        """GET /api/qw_auth：QwenPaw 账号认证开关状态"""
        return {
            "success": True,
            "qw_auth_required": self.qw_auth_required(),
            "auth_enabled": self.auth_enabled(),
        }

    def save_qw_auth_config(self, data: dict) -> dict:
        """POST /api/qw_auth：设置 QwenPaw 账号认证开关（qw_auth_required）。

        True = 网关访问也需账号密码；False（默认）= 飞牛已登录即免密。
        仅影响网关路径的 auth/status 改写，内核鉴权、局域网直连、
        反代端口访问密码均不受影响。
        """
        required = bool(data.get("qw_auth_required", False))
        self.gateway_cfg.set("qw_auth_required", required)
        self.gateway_cfg.save()
        logger.info("QwenPaw 账号认证开关 -> %s", "开启（需账号密码）" if required else "关闭（飞牛已登录即免密）")
        return {
            "success": True,
            "message": "QwenPaw 账号认证已%s" % ("开启" if required else "关闭"),
            "qw_auth_required": required,
        }

    def gateway_config(self) -> dict:
        """GET /api/gateway：返回网关配置（密码不回传明文，仅返回是否已设置）"""
        gw = self.gateway_cfg
        np = gw.get("network_proxy") or {}
        return {
            "success": True,
            "proxy_port": gw.get("proxy_port"),
            "password_set": gw.password_set(),
            "access_mode": gw.get("access_mode"),
            "reverse_proxy_url": gw.get("reverse_proxy_url"),
            "proxy_running": self.proxy_running(),
            "internal_port": self.cfg.get("port", "2277"),
            "manifest_version": self.manifest_version(),
            "runtime_version": self.get_version(),
            "network_proxy": {
                "enabled": bool(np.get("enabled")),
                "type": np.get("type", "http"),
                "host": np.get("host", ""),
                "port": np.get("port", 0),
                "username": np.get("username", ""),
                "password_set": bool(np.get("password")),
            },
        }

    def save_gateway_config(self, data: dict) -> dict:
        """POST /api/gateway：校验并保存网关配置；端口变化时动态重启反代监听"""
        try:
            port = int(data.get("proxy_port", 0))
        except (TypeError, ValueError):
            return {"success": False, "message": "反代端口无效"}
        if not (1 <= port <= 65535):
            return {"success": False, "message": "反代端口必须在 1-65535 之间"}

        mode = str(data.get("access_mode", "fngateway")).strip()
        if mode not in ("fngateway", "port", "custom"):
            return {"success": False, "message": "打开方式无效"}

        url = str(data.get("reverse_proxy_url", "")).strip()
        if mode == "custom" and not url:
            return {"success": False, "message": "选择自定义地址时必须填写外部访问地址"}
        if url and not (url.startswith("http://") or url.startswith("https://")):
            return {"success": False, "message": "外部访问地址需以 http:// 或 https:// 开头"}

        # 网络代理（参考 DHS 应用设置的 network_proxy 模块）
        np_data = data.get("network_proxy")
        if isinstance(np_data, dict):
            try:
                np_port = int(np_data.get("port", 0) or 0)
            except (TypeError, ValueError):
                np_port = 0
            np_type = str(np_data.get("type", "http")).strip().lower()
            if np_type not in ("http", "https", "socks5"):
                np_type = "http"
            np_cur = dict(self.gateway_cfg.get("network_proxy") or {})
            new_np = {
                "enabled": bool(np_data.get("enabled")),
                "type": np_type,
                "host": str(np_data.get("host", "")).strip(),
                "port": np_port,
                "username": str(np_data.get("username", "")).strip(),
                "password": np_cur.get("password", ""),  # 默认保留旧密码
            }
            if "password" in np_data:
                pwd_field = str(np_data.get("password", ""))
                new_np["password"] = pwd_field  # 显式传空则清除
            if new_np["enabled"] and (not new_np["host"] or not (1 <= new_np["port"] <= 65535)):
                return {"success": False, "message": "启用网络代理时必须填写主机和有效端口"}
            self.gateway_cfg.set("network_proxy", new_np)

        old_port = self.gateway_cfg.get("proxy_port")
        self.gateway_cfg.set("proxy_port", port)
        # 密码仅在显式携带字段时更新（应用设置页保存代理时省略该字段，避免误清已设密码）
        if "access_password" in data:
            self.gateway_cfg.set("access_password", str(data.get("access_password", "")))
        self.gateway_cfg.set("access_mode", mode)
        self.gateway_cfg.set("reverse_proxy_url", url)
        self.gateway_cfg.save()

        if int(port) != int(old_port):
            self.start_proxy()

        return {
            "success": True,
            "message": "网关设置已保存",
            "proxy_running": self.proxy_running(),
        }

    def proxy_running(self) -> bool:
        t = getattr(self, "_proxy_thread", None)
        return t is not None and t.is_alive()

    def start_proxy(self):
        """启动单端口 HTTP/HTTPS 自适应反代监听"""
        self.stop_proxy()
        gw = self.gateway_cfg
        try:
            port = int(gw.get("proxy_port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not (1 <= port <= 65535):
            logger.warning("飞牛统一网关: 反代端口无效(%r)，跳过启动", gw.get("proxy_port"))
            return

        try:
            internal_port = int(self.cfg.get("port", "2277"))
        except (TypeError, ValueError):
            internal_port = 2277

        srv = DualProtocolProxyServer(
            ("0.0.0.0", port),
            ProxyRequestHandler,
            gw,
            internal_port,
            self.cfg.get("data_dir", ""),
        )
        srv._active = True
        t = threading.Thread(target=self._proxy_loop, args=(srv,), daemon=True)
        t.start()
        self._proxy_server = srv
        self._proxy_thread = t
        logger.info("飞牛统一网关已启动: 反代端口=%d (HTTP/HTTPS 自适应, 目标 127.0.0.1:%d)", port, internal_port)

    def _proxy_loop(self, srv):
        try:
            while getattr(srv, "_active", False):
                try:
                    srv.handle_request()
                except OSError:
                    break
                except Exception as e:
                    logger.debug("代理请求处理异常: %s", e)
        finally:
            try:
                srv.server_close()
            except Exception:
                pass

    def stop_proxy(self):
        s = getattr(self, "_proxy_server", None)
        if s is not None:
            s._active = False
            try:
                s.socket.close()
            except Exception:
                pass
            t = getattr(self, "_proxy_thread", None)
            if t is not None and t.is_alive():
                t.join(timeout=3)
        self._proxy_server = None
        self._proxy_thread = None

    # ---------------- 日志 ----------------

    def _tail_lines(self, path: str, lines: int) -> list:
        """读取文件末尾 N 行，剥除 ANSI 颜色码"""
        result = []
        if not path or not os.path.exists(path):
            return result
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                all_lines = f.readlines()
                tailed = all_lines[-lines:] if len(all_lines) > lines else all_lines
            for line in tailed:
                stripped = ANSI_ESCAPE.sub("", line.rstrip("\n"))
                if stripped.strip():
                    result.append({"level": "info", "time": "", "message": stripped})
        except Exception as e:
            logger.error(f"读取日志失败: {e}")
        return result

    def read_log_tail(self, lines: int = 500, path: str = None) -> list:
        """读取日志文件末尾 N 行（默认当前运行日志），剥除 ANSI 颜色码"""
        return self._tail_lines(path or self._resolve_live_log("log_file"), lines)

    def _log_banner(self, text: str, anchor: bool = False) -> None:
        """向运行日志写入操作横幅（═ 分隔条），把零散内核日志按控制台操作分段。

        默认写 live 文件（与日志页读取路径一致）；anchor=True 时写锚点路径——
        启动类横幅先于新内核 stdout 落在当天文件，横幅后紧跟内核启动日志。
        失败静默：横幅是锦上添花，绝不影响操作本身。
        """
        path = self.cfg.get("log_file", "") if anchor else self._resolve_live_log("log_file")
        if not path:
            return
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            bar = "═" * 24
            with open(path, "a", encoding="utf-8", errors="ignore") as f:
                f.write("%s %s · %s %s\n" % (bar, text, stamp, bar))
        except Exception:
            pass

    def _resolve_live_log(self, key: str) -> str:
        """解析「实际仍在被写入」的运行日志文件路径。

        锚点（info.log 软链）由 cmd 生命周期脚本换天重链，而内核 stdout fd 锚定
        启动当天文件——服务连续运行跨天时两者会分裂（fd 仍写启动日文件，锚点
        指向新的空/悬空文件），表现为日志页清空后一直「暂无日志」。

        锚点目标近期（10 分钟内）有写入则直接用之；否则回退归档目录中最近
        修改的同类日志文件（即内核 fd 实际所写）。
        """
        path = self.cfg.get(key, "")
        if not path:
            return path
        real = os.path.realpath(path)
        live = 0.0
        try:
            if os.path.isfile(real):
                live = os.path.getmtime(real)
                if time.time() - live < 600:
                    return real
        except OSError:
            pass
        m = LOG_FILE_PAT.match(os.path.basename(real))
        if not m:
            return real
        kind, logs_dir = m.group(1), os.path.dirname(real)
        try:
            best, best_mtime = "", -1.0
            for name in os.listdir(logs_dir):
                mm = LOG_FILE_PAT.match(name)
                if not mm or mm.group(1) != kind:
                    continue
                p = os.path.join(logs_dir, name)
                try:
                    mt = os.path.getmtime(p)
                except OSError:
                    continue
                if mt > best_mtime:
                    best, best_mtime = p, mt
            if best and best_mtime > live:
                return best
        except OSError:
            pass
        return real

    def _logs_dir(self) -> str:
        """日志归档目录：与 cmd/common 的 ${TRIM_PKGVAR}/logs 对齐

        log_file 配置是 info.log 锚点（符号链接 -> logs/qwenpaw-console-YYYYMMDD.log），
        realpath 后即落在归档目录；锚点异常（旧版平铺布局）时回退 dirname/logs。
        """
        log_file = self.cfg.get("log_file", "")
        real = os.path.realpath(log_file) if log_file else ""
        if real and LOG_FILE_PAT.match(os.path.basename(real)):
            return os.path.dirname(real)
        return os.path.join(os.path.dirname(os.path.abspath(log_file or ".")), "logs")

    def _resolve_history_path(self, name: str):
        """按白名单解析归档目录内的历史日志文件（防目录穿越/非法文件名）

        仅接受 logs/ 下的 qwenpaw-(console|gateway)-YYYYMMDD.log；文件不存在返回 None。
        """
        if not name:
            return None
        m = LOG_FILE_PAT.match(os.path.basename(str(name)))
        if not m:
            return None
        p = os.path.join(self._logs_dir(), m.group(0))
        return p if os.path.isfile(p) else None

    def _cleanup_old_logs(self):
        """清理归档目录中超过 6 个月的日志文件（与 cmd/common cleanup_old_logs 一致）"""
        logs_dir = self._logs_dir()
        if not os.path.isdir(logs_dir):
            return
        cutoff = time.time() - LOG_RETENTION_DAYS * 86400
        try:
            for name in os.listdir(logs_dir):
                if not LOG_FILE_PAT.match(name):
                    continue
                p = os.path.join(logs_dir, name)
                try:
                    if os.path.getmtime(p) < cutoff:
                        os.remove(p)
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"清理过期日志失败: {e}")

    def list_log_files(self) -> dict:
        """GET /api/logs_list：返回归档目录的按天日志文件列表（按日期倒序）"""
        self._cleanup_old_logs()
        logs_dir = self._logs_dir()
        current = set()
        for key in ("log_file", "gateway_log"):
            p = self._resolve_live_log(key)
            if p:
                current.add(os.path.basename(p))
        files = []
        try:
            names = os.listdir(logs_dir) if os.path.isdir(logs_dir) else []
        except Exception as e:
            logger.error(f"读取日志目录失败 {logs_dir}: {e}")
            names = []
        for name in names:
            m = LOG_FILE_PAT.match(name)
            if not m:
                continue
            p = os.path.join(logs_dir, name)
            try:
                st = os.stat(p)
            except Exception:
                continue
            files.append({
                "name": name,
                "kind": "gateway" if m.group(1) == "gateway" else "console",
                "date": m.group(2),
                "size": st.st_size,
                "mtime": int(st.st_mtime),
                "current": name in current,
            })
        files.sort(key=lambda f: (f["date"], f["name"]), reverse=True)
        return {
            "success": True,
            "dir": logs_dir,
            "retention_days": LOG_RETENTION_DAYS,
            "files": files,
        }

    # ---------------- 服务控制 ----------------

    def build_service_command(self) -> str:
        """构造 QwenPaw 启动命令（与 cmd/common 保持一致）"""
        venv_python = os.path.join(self.cfg.get("venv", ""), "bin", "python3")
        port = self.cfg.get("port", "2277")
        data_dir = self.cfg.get("data_dir", "")

        env_home = os.environ.get("HOME", data_dir)
        working_dir = os.environ.get("QWENPAW_WORKING_DIR", os.path.join(data_dir, ".qwenpaw"))
        # QW-022（26.8.71 用户实测「手机 App 打开应用弹 QwenPaw 登录页」根因）：
        # 这里曾硬编码 ``.get(..., "true")`` 兜底并在缺失时回落到 admin/admin，
        # 而 fngateway 由 cmd/common 拉起、cmd/common 只做 unset 不导出，于是
        # 每走「控制台启动/重启」或「应用更新」这条路，内核都被显式注入
        # QWENPAW_AUTH_ENABLED=true + admin/admin —— 内核认证被重新打开。
        # 网关路径因 _patch_auth_status 改写 enabled 仍显免密（所以只在这条路上
        # 看不出问题），但手机 App / 桌面图标按 port 直连内核端口时不经过网关，
        # auth/status 原样返回 enabled:true → 弹登录页。
        # 现与设计对齐：环境里没有该开关就不注入（=认证关闭）；需要内核级认证时
        # 在 cmd/common 顶部导出，此处原样透传。
        auth_enabled = os.environ.get("QWENPAW_AUTH_ENABLED", "").strip()
        auth_user = os.environ.get("QWENPAW_AUTH_USERNAME", "").strip()
        auth_pass = os.environ.get("QWENPAW_AUTH_PASSWORD", "").strip()
        node_path = os.environ.get("PATH", "")

        # exec：bash 以内核进程自替换，pid 文件记录的就是内核 pid，
        # 停止时 kill 该 pid 即直接命中内核（对齐 com.dustinky.qwenpaw 的行为），
        # 避免"杀掉 bash 留下内核孤儿/内核优雅关闭期间误判"的歧义
        # ⚠️ 所有插值必须 shlex.quote：AUTH_USERNAME/PASSWORD 来自使用者经
        # 控制台「环境变量」设置的任意字符串，裸拼进 bash -c 会被当 shell
        # 语法解释（值里带 ; $() 反引号即可执行任意命令，10-26 安全审计项 #3）。
        exports = [
            f"export HOME={shlex.quote(env_home)}",
            f"export QWENPAW_WORKING_DIR={shlex.quote(working_dir)}",
            # 内核 2.3.0 起 import qwenpaw 时就要在「passwd home/.qwenpaw/
            # dependency-environments」建依赖协调目录；fnOS 应用账号的
            # /home/<user> 不存在或不可写 → import 即 RuntimeError 拒绝启动
            # （2026-11-12 实测：升级 2.3.0 后整应用起不来，错误码
            # DEPENDENCY_STATE_ROOT_UNAVAILABLE；HOME 救不了，passwd home 优先）。
            # 显式指到内核自己的工作目录（服务用户必可写，绝对路径满足内核校验）。
            f"export QWENPAW_DEPENDENCY_STATE_DIR={shlex.quote(os.path.join(working_dir, 'dependency-environments'))}",
        ]
        if auth_enabled:
            exports.append(f"export QWENPAW_AUTH_ENABLED={shlex.quote(auth_enabled)}")
            if auth_user:
                exports.append(f"export QWENPAW_AUTH_USERNAME={shlex.quote(auth_user)}")
            if auth_pass:
                exports.append(f"export QWENPAW_AUTH_PASSWORD={shlex.quote(auth_pass)}")
        exports.append(f"export PATH={shlex.quote(node_path)}")
        cmd = (
            " && ".join(exports)
            + f" && exec {shlex.quote(venv_python)} -m qwenpaw app"
              f" --host 0.0.0.0 --port {shlex.quote(str(port))}"
        )
        proxy_env = self.proxy_env()
        if proxy_env:
            cmd = proxy_env + " && " + cmd
        return cmd

    def start_service(self, banner: bool = True) -> dict:
        if self.process_alive(self.read_pid()):
            return {"success": True, "message": "QwenPaw 已在运行"}

        # 兜底：清理孤儿内核，避免其占用服务端口导致新实例启动失败
        orphans = self._kill_orphan_kernels()
        if orphans:
            time.sleep(1)

        log_file = self.cfg.get("log_file", "")
        pid_file = self.cfg.get("pid_file", "")
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # 横幅写锚点（新内核 stdout 将重定向到锚点），横幅后紧跟内核启动日志
        if banner:
            self._log_banner("服务启动", anchor=True)

        cmd = self.build_service_command()
        try:
            with open(log_file, "ab") as log_f:
                proc = subprocess.Popen(
                    ["bash", "-c", cmd],
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            with open(pid_file, "w", encoding="utf-8") as f:
                f.write(str(proc.pid))

            time.sleep(2)
            if self.process_alive(str(proc.pid)):
                return {"success": True, "message": "QwenPaw 启动成功"}
            return {"success": False, "message": "QwenPaw 启动失败，请查看日志"}
        except Exception as e:
            logger.error(f"启动服务失败: {e}")
            return {"success": False, "message": f"启动失败: {e}"}

    def _port_in_use(self, timeout: float = 1.0) -> bool:
        """内核服务端口是否有进程监听（停止是否彻底以端口释放为准）"""
        try:
            port = int(str(self.cfg.get("port", "2277")))
        except (TypeError, ValueError):
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout):
                return True
        except OSError:
            return False

    def stop_service(self, banner: bool = True) -> dict:
        pid = self.read_pid()
        pid_file = self.cfg.get("pid_file", "")

        if self.process_alive(pid):
            if banner:
                # 横幅写 live 文件（被停内核 fd 实际所写），紧跟其最后的日志
                self._log_banner("服务停止")
            # 按进程组杀：启动命令经 bash 链式构造，单杀可能留下子进程
            self._kill_process_tree(pid, signal.SIGTERM)

            count = 0
            # 内核（uvicorn）优雅关闭可能需要数秒，必须等它真正退出
            while self.process_alive(pid) and count < 15:
                time.sleep(1)
                count += 1

            if self.process_alive(pid):
                self._kill_process_tree(pid, signal.SIGKILL)
                time.sleep(1)

        # 兜底：清理孤儿内核（旧版本单杀 bash / 升级中断遗留）
        self._kill_orphan_kernels()

        # 端口释放校验：端口仍被占用说明内核还活着（可能未被 pid 覆盖），继续清理
        wait = 0
        while self._port_in_use() and wait < 10:
            self._kill_orphan_kernels()
            time.sleep(1)
            wait += 1

        try:
            os.remove(pid_file)
        except Exception:
            pass
        if self._port_in_use():
            return {"success": False, "message": "停止失败：服务端口仍被占用，请查看日志或手动处理"}
        return {"success": True, "message": "QwenPaw 已停止"}

    def restart_service(self) -> dict:
        # 一次操作一条横幅（停止+启动由本方法内部消化，不重复打点）
        self._log_banner("服务重启", anchor=True)
        self.stop_service(banner=False)
        return self.start_service(banner=False)

    def clear_logs(self) -> dict:
        """清空当前运行日志与网关日志；历史按天文件不受影响

        经 _resolve_live_log 定位「实际仍在写入」的文件（锚点可能与内核 fd
        分裂——fd 仍写启动日文件而锚点已切新日期），对真实文件 truncate，
        O_APPEND 下一次追加从 0 继续，不会出现空洞。顺带执行过期日志清理。
        """
        for key in ("log_file", "gateway_log"):
            path = self._resolve_live_log(key)
            if path:
                try:
                    open(path, "w").close()
                except Exception:
                    pass
        self._cleanup_old_logs()
        return {"success": True, "message": "日志已清空"}

    # ---------------- 版本升级 ----------------

    def manifest_version(self) -> str:
        """当前安装包（fpk）版本：优先读与本文件同目录的 manifest，读不到才回落 APP_VERSION

        此前只返回硬编码常量，改版本号时容易漏改——实测已漂移到 26.8.56 而包实际是
        26.8.71，导致控制台「应用框架版本」显示错误，且与 GitHub Releases 的比对一直
        误报「框架有新版」。改为随包自动读取（结果进程内缓存）。
        """
        if self._manifest_version_cache:
            return self._manifest_version_cache
        ver = ""
        try:
            mf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "manifest")
            with open(mf, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.match(r"\s*version\s*=\s*(\S+)", line)
                    if m:
                        ver = m.group(1).strip()
                        break
        except Exception as e:
            logger.debug("读取 manifest 版本失败: %s" % e)
        self._manifest_version_cache = ver or APP_VERSION
        return self._manifest_version_cache

    def _build_update_opener(self):
        """按网关 network_proxy 配置构造 urllib opener（GitHub 访问常需代理）"""
        import urllib.request
        proxy = self.gateway_cfg.get("network_proxy") or {}
        if proxy.get("enabled") and proxy.get("host") and proxy.get("port"):
            userinfo = ""
            if proxy.get("username"):
                userinfo = urllib.parse.quote(str(proxy["username"]), safe="")
                if proxy.get("password"):
                    userinfo += ":" + urllib.parse.quote(str(proxy["password"]), safe="")
                userinfo += "@"
            url = "%s://%s%s:%s" % (proxy.get("type", "http"), userinfo, proxy["host"], proxy["port"])
            handler = urllib.request.ProxyHandler({"http": url, "https": url})
        else:
            handler = urllib.request.ProxyHandler({})
        return urllib.request.build_opener(handler)

    def _pypi_latest(self, stable_only: bool = True):
        """查询 PyPI 上 qwenpaw 内核最新版本（失败返回 None，不抛异常）

        stable_only：优先返回最新**正式版**。PyPI 的 info.version 语义是「最近一次
        上传的版本」，预发布（2.2.1b2 之类）也会算进去，而 pip 不带 --pre 不会安装
        预发布——直接用它就会出现「检查更新说有新版、点升级却装不上」的假更新。
        故改为在 releases 里挑最高正式版；一个正式版都没有时回落 info.version。
        """
        try:
            import urllib.request
            req = urllib.request.Request(
                PYPI_CHECK_URL,
                headers={"User-Agent": "QwenPaw-FNOS/" + APP_VERSION},
            )
            with self._build_update_opener().open(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            raw = str((data.get("info") or {}).get("version") or "").strip()
            if not stable_only:
                return raw or None
            finals = []
            for v, files in (data.get("releases") or {}).items():
                if not self._is_final_version(v):
                    continue
                if files and all(f.get("yanked") for f in files):
                    continue                      # 全部文件被撤下的版本不算
                finals.append(v)
            if finals:
                return max(finals, key=self._ver_key)
            return raw or None
        except Exception as e:
            logger.warning("查询 PyPI 内核最新版本失败: %s" % e)
            return None

    @staticmethod
    def _is_final_version(v: str) -> bool:
        """正式版判定（PEP 440 语义）：只挡预发布/开发版，**放行 post 修订**

        - 挡（pip 不带 --pre 装不上，算进来就是「说有新版、点升级装不上」）：
          2.2.1b2 / 2.2.1.beta2 / 2.2.1rc1 / 1.0a1 / 2.3.0.dev1 / 2.2.2.post1.dev0；
        - 放行（正式发布，pip 可直装）：2.2.2、2.2.2.post1、2.2.2.post2。
          旧逻辑「版本串里出现字母即非正式版」把 post1 也挡了，导致检查更新
          永远停在 2.2.2、误报「已是最新版」（10-22 实测）；
        - 本地构建标记（+local）先行剥离，不影响判定。
        """
        base = str(v).split("+")[0].strip()
        return bool(base) and not _PRE_RELEASE_RE.search(base)

    def check_update(self, force: bool = False) -> dict:
        """GET /api/check_update：双层版本检查（带缓存与失败降级）

        - 内核层（venv 里的 qwenpaw 包 vs PyPI 最新）：「应用更新」按钮可直接升级；
        - 应用框架层（fpk 安装包 APP_VERSION vs GitHub Releases）：
          只能经 fnOS 应用中心安装新版 .fpk，此处仅提示，失败也不影响内核层结果。
        """
        now = time.time()
        if not force and self._update_cache is not None and (now - self._update_cache_ts) < UPDATE_CHECK_TTL:
            return dict(self._update_cache)

        runtime_version = self.get_version()
        runtime_latest = self._pypi_latest()
        runtime_update = bool(
            runtime_latest
            and runtime_version != "未知"
            and self._version_gt(runtime_latest, runtime_version)
        )

        result = {
            "success": True,
            "current_version": self.manifest_version(),
            "runtime_version": runtime_version,
            "runtime_latest_version": runtime_latest,
            "runtime_update_available": runtime_update,
            "runtime_url": "https://pypi.org/project/qwenpaw/",
            "latest_version": None,
            "release_url": "",
            "release_name": "",
            "shell_update_available": False,
            # 兼容旧字段：任一层有更新即视为有更新
            "update_available": runtime_update,
            "message": "",
            "error": None,
        }

        # 应用框架（fpk）检查：GitHub Releases。
        # 10-15 整段停用：本包由本仓库自行构建，外部 release 线不代表本地实际
        # 内容，问出来的提示只会误导（详见 UPDATE_CHECK_URL 处注释）。内核层
        # （PyPI）检查不受影响，仍正常工作。恢复方法：取消下面 try/except 整段
        # 注释，并先按 UPDATE_CHECK_URL 处说明把 release 标签改成规范版本号。
        shell_error = None
        # try:
        #     import urllib.request
        #     req = urllib.request.Request(
        #         UPDATE_CHECK_URL,
        #         headers={
        #             "User-Agent": "QwenPaw-FNOS/" + APP_VERSION,
        #             "Accept": "application/vnd.github+json",
        #         },
        #     )
        #     with self._build_update_opener().open(req, timeout=10) as resp:
        #         data = json.loads(resp.read().decode("utf-8", "replace"))
        #     tag = str(data.get("tag_name") or "").lstrip("v")
        #     latest = tag or None
        #     result["latest_version"] = latest
        #     result["release_url"] = data.get("html_url") or ""
        #     result["release_name"] = data.get("name") or tag
        #     cur = self.manifest_version()
        #     if latest and self._version_gt(latest, cur):
        #         result["shell_update_available"] = True
        # except Exception as e:
        #     shell_error = str(e)

        # 组装提示文案
        parts = []
        if runtime_update:
            parts.append(
                "发现 QwenPaw 内核新版本 v%s（当前 v%s），点击「更新」直接升级"
                % (runtime_latest, runtime_version)
            )
        elif runtime_latest is None:
            parts.append(
                "QwenPaw 内核版本检查失败（当前 v%s），请确认 NAS 可访问 PyPI，或在「应用设置」中配置网络代理"
                % runtime_version
            )
        else:
            parts.append("QwenPaw 内核已是最新版本（v%s）" % runtime_version)
        # 框架层提示随上方检查一并停用（这两个分支在检查停用后永远走不到，
        # 注释掉以免留下"看着能走其实走不到"的死分支）。
        # if result["shell_update_available"]:
        #     parts.append(
        #         "应用框架有新版 v%s（当前 v%s），可在 fnOS 应用中心安装新版 .fpk（数据与配置保留）"
        #         % (result["latest_version"], result["current_version"])
        #     )
        # elif shell_error:
        #     parts.append("应用框架版本检查失败（GitHub 访问异常）")
        result["message"] = "；".join(parts)

        self._update_cache = result
        self._update_cache_ts = now
        return result

    @staticmethod
    def _ver_key(v: str):
        """版本排序键（见模块级 version_key；保留此名兼容既有调用）"""
        return version_key(v)

    @staticmethod
    def _version_gt(a: str, b: str) -> bool:
        """'26.8.31' > '26.8.28'（数字段按数值比较）"""
        return version_key(a) > version_key(b)

    # ---------------- 内核直接升级（参考 com.dustinky.qwenpaw 控制台升级模块） ----------------

    def _upgrade_paths(self) -> tuple:
        """升级相关文件路径（与 PID 文件同目录，即 TRIM_PKGVAR）"""
        var_dir = os.path.dirname(self.cfg.get("pid_file", "")) or "/tmp"
        return (
            os.path.join(var_dir, "upgrade.log"),     # 升级过程日志
            os.path.join(var_dir, "upgrade.pid"),     # 升级后台进程 PID
            os.path.join(var_dir, "upgrade.lock"),    # 并发锁目录
            os.path.join(var_dir, "upgrade.result"),  # 升级结果（exit code）
        )

    def upgrade_running(self) -> bool:
        """升级后台进程是否存活；顺便清理上次升级残留（PID 文件 / 锁目录）"""
        _log, up_pid, up_lock, _result = self._upgrade_paths()
        pid = ""
        try:
            with open(up_pid, encoding="utf-8") as f:
                pid = f.read().strip()
        except OSError:
            pid = ""
        if pid and self.process_alive(pid):
            return True
        if os.path.exists(up_pid) or os.path.exists(up_lock):
            try:
                os.remove(up_pid)
            except OSError:
                pass
            try:
                os.rmdir(up_lock)
            except OSError:
                pass
        return False

    def _pip_mirror_args(self) -> str:
        """内核直升 pip 的镜像参数：读取安装向导落盘的选择（TRIM_PKGVAR/data/pypi_mirror），
        缺省清华源。official 返回空串（直连 PyPI）。"""
        mirrors = {
            "tsinghua": "https://pypi.tuna.tsinghua.edu.cn/simple",
            "aliyun": "https://mirrors.aliyun.com/pypi/simple/",
            "ustc": "https://pypi.mirrors.ustc.edu.cn/simple/",
        }
        mirror = self._read_pypi_mirror()
        # official 必须显式 -i 官方：不能省略 -i——依赖安装阶段 pip config set 写入的
        # global.index-url（服务用户 pip.conf）会在无 -i 时成为主源，导致「官方源」
        # 实际仍走镜像（26.8.70 实测：无 -i 时 Looking in indexes 仍是清华+阿里）
        if mirror == "official":
            return "-i https://pypi.org/simple"
        url = mirrors.get(mirror, mirrors["tsinghua"])
        return ("-i %s" % url) if url else ""

    PYPI_MIRROR_CHOICES = ("official", "tsinghua", "aliyun", "ustc")

    def _read_pypi_mirror(self) -> str:
        """读 data/pypi_mirror 原始值；缺失/非法值回落 tsinghua（与 _pip_mirror_args 缺省一致）"""
        var_dir = os.path.dirname(self.cfg.get("pid_file", "")) or "/tmp"
        try:
            with open(os.path.join(var_dir, "data", "pypi_mirror"), encoding="utf-8") as f:
                mirror = f.read().strip().lower()
        except OSError:
            mirror = ""
        return mirror if mirror in self.PYPI_MIRROR_CHOICES else "tsinghua"

    def pypi_mirror_config(self) -> dict:
        """GET /api/pypi_mirror：当前内核直升 PyPI 安装源（供应用设置模块展示）"""
        return {"success": True, "mirror": self._read_pypi_mirror()}

    def save_pypi_mirror(self, data: dict) -> dict:
        """POST /api/pypi_mirror {mirror}：切换内核直升 PyPI 安装源（应用设置模块）。

        写 data/pypi_mirror 供 _pip_mirror_args 读取。注意：cmd/common 在应用
        配置/生命周期回调时会按安装向导的 qwenpaw_pypi_mirror 重写此文件，
        控制台切换后若被重置，需在 fnOS 应用中心的应用设置里同步修改向导值。
        """
        mirror = str(data.get("mirror", "")).strip().lower()
        if mirror not in self.PYPI_MIRROR_CHOICES:
            return {"success": False, "message": "无效的安装源（可选 official/tsinghua/aliyun/ustc）"}
        var_dir = os.path.dirname(self.cfg.get("pid_file", "")) or "/tmp"
        data_dir = os.path.join(var_dir, "data")
        try:
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, "pypi_mirror"), "w", encoding="utf-8") as f:
                f.write(mirror)
        except OSError as e:
            logger.error("写入 PyPI 安装源失败: %s" % e)
            return {"success": False, "message": "写入失败：%s" % e}
        logger.info("PyPI 安装源已切换为 %s", mirror)
        return {"success": True, "mirror": mirror}

    def _build_upgrade_script(self, venv_python: str, pid_file: str, log_file: str,
                              up_log: str, up_pid: str, up_result: str, start_cmd: str,
                              old_ver: str = "", target_ver: str = "") -> str:
        """构造后台升级脚本：pip 升级内核（服务保持运行）-> 成功才停止并重启（自包含，页面关闭也不中断）。

        全流程都在脚本里、HTTP 请求立即返回（对齐 com.dustinky.qwenpaw：升级请求只负责
        拉起后台脚本）。此前停止服务是在请求线程里同步做的（最长约 26s：优雅等待 15s +
        端口校验 10s），请求迟迟不返回，前端 40s 超时后弹「升级请求失败」并复位按钮，
        而此时内核已停止、pip 仍在后台跑——用户看到的就是「更新过程中闪退」。

        顺序（先 pip 后停服）：升级期间服务照常运行、控制台不掉线；pip 失败时服务
        完全不受影响、无需重开控制台再点一次，直接重试即可。只有 pip 成功才做一次
        「停止 -> 启动」换新内核——这个重启不可省（内核必须重启才能加载新代码），
        但从"两次断连"压缩为"成功路径上的一次"。
        权衡：pip 替换 site-packages 时运行中内核若恰好首次 import 被替换的模块，
        理论上可能报错——窗口仅在 pip 落盘的几秒内，且内核模块在启动时基本加载完毕，
        实际风险远小于旧顺序"每次升级必断连 + 失败也重启"的体验损耗。
        """
        port = str(self.cfg.get("port", "2277"))
        cur_pid = self.read_pid()

        # 升级脚本各关键节点把横幅回写运行日志（与 python 侧 _log_banner 同样式），
        # 让运行日志页能按「升级开始/完成/失败」分段浏览内核日志
        bar = "═" * 24

        def script_banner(text: str) -> str:
            return ('echo "' + bar + ' ' + text
                    + ' · $(date \'+%Y-%m-%d %H:%M:%S\') ' + bar
                    + '" >> "' + log_file + '"\n')

        s = ""
        s += ': > "' + up_log + '"\n'
        s += 'echo "=== QwenPaw 内核升级开始 ===" >> "' + up_log + '"\n'
        s += 'echo "时间: $(date \'+%Y-%m-%d %H:%M:%S\')" >> "' + up_log + '"\n'
        s += 'echo "" >> "' + up_log + '"\n'

        # --- 工具函数：残留内核清理 / 端口探测 ---
        s += (
            '# 清理残留内核进程（旧版单杀 bash 留下的孤儿、升级中断遗留等）：\n'
            '# 扫 /proc 按内核命令特征匹配，不依赖 pkill/procps\n'
            'sweep_kernels() {\n'
            '  local p pid cmd\n'
            '  for p in /proc/[0-9]*; do\n'
            '    pid="${p#/proc/}"\n'
            '    [ "$pid" = "$$" ] && continue\n'
            '    [ -r "$p/cmdline" ] || continue\n'
            '    cmd=$(tr \'\\0\' \' \' < "$p/cmdline" 2>/dev/null) || continue\n'
            '    case "$cmd" in\n'
            '      *"-m qwenpaw app"*"--port ' + port + '"*)\n'
            '        echo "  清理残留内核进程 $pid" >> "' + up_log + '"\n'
            '        kill -TERM "$pid" 2>/dev/null\n'
            '        sleep 1\n'
            '        kill -KILL "$pid" 2>/dev/null\n'
            '        ;;\n'
            '    esac\n'
            '  done\n'
            '}\n'
            'port_busy() { (exec 3<>"/dev/tcp/127.0.0.1/' + port + '") 2>/dev/null; }\n'
            '\n'
        )

        # --- 1) pip 升级（服务保持运行，控制台不掉线） ---
        # pip 下载通道：向导镜像 + 已配置的网络代理（此前裸连 PyPI，检查更新能过
        # 但下载必挂的坑——检查走 _build_update_opener 代理，pip 却没注入）
        pip_env = self.proxy_env()
        if pip_env:
            pip_env += " && "
        # 钉住目标版本：不钉的话 pip 会自行解析到安装源上的"最新版"，源滞后时就
        # 静默装回当前版本（退出码 0、无任何报错），"点了升级却什么都没发生"。
        # 钉住后要么装到目标版本，要么明确报 No matching distribution 让用户看到。
        # target_ver 会拼进 bash 命令，先过一遍白名单校验防注入；不合法则退化为不钉版本。
        req = "qwenpaw"
        if target_ver and re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", target_ver):
            req = "qwenpaw==" + target_ver
        pip_cmd = ("PYTHONUNBUFFERED=1 %s\"%s\" -m pip install --upgrade --no-input %s %s"
                   % (pip_env, venv_python, req, self._pip_mirror_args()))
        s += 'echo "[1/3] 正在升级 QwenPaw 内核（服务保持运行）..." >> "' + up_log + '"\n'
        # 写日志前打码 URL 里的代理凭据（真实执行的 pip_cmd 不变，仅展示脱敏）
        s += 'echo "$ ' + mask_url_creds(pip_cmd).replace('"', '') + '" >> "' + up_log + '"\n'
        s += pip_cmd + ' >> "' + up_log + '" 2>&1\n'
        s += 'rc=$?\n'
        s += 'echo "" >> "' + up_log + '"\n'
        s += 'if [ $rc -ne 0 ]; then\n'
        s += ('  echo "=== 内核升级失败 (exit code: $rc)，服务保持运行未受影响，'
              '可排查后直接重试 ===" >> "' + up_log + '"\n')
        s += '  ' + script_banner("内核升级失败（pip 退出码 $rc），服务未受影响")
        s += '  echo "$rc" > "' + up_result + '"\n'
        s += '  rm -f "' + up_pid + '"\n'
        s += '  exit 0\n'
        s += 'fi\n'
        s += 'echo "" >> "' + up_log + '"\n'

        # --- 1.5) 校验内核版本真的变了（假成功防御） ---
        # 三种"看似成功实则没升级"的情形都要挡住，且不重启（服务零扰动）：
        #   a) 所选安装源尚未同步新版本，pip 解析到的还是当前版本；
        #   b) 环境里存在同名旧元数据，版本读取被劫持（见 KERNEL_VERSION_SCAN 注释）；
        #   c) pip 输出 "Successfully installed <旧版本>" —— 那行是回扫环境按名
        #      覆盖的结果，重复分发时显示旧版本号，**不能**据此判断升级失败。
        # 因此统一用 KERNEL_VERSION_SCAN（取全部 qwenpaw 分发的最高版本）读版本。
        s += ('new_ver=$("%s" -c \'' % venv_python) + KERNEL_VERSION_SCAN + '\' 2>/dev/null)\n'
        if old_ver:
            s += 'if [ "$new_ver" = "' + old_ver + '" ]; then\n'
            s += ('  echo "=== pip 退出码为 0 但内核版本未变化（仍为 v' + old_ver +
                  '），服务未重启 ===" >> "' + up_log + '"\n')
            s += ('  echo "  可能原因：所选 PyPI 安装源尚未同步新版本（可在应用设置改用官方源），'
                  '或上游确无更新" >> "' + up_log + '"\n')
            s += ('  echo "  提示：pip 输出的 Successfully installed 版本号来自环境回扫，'
                  '存在同名旧分发包时会显示旧版本，不作为判断依据" >> "' + up_log + '"\n')
            s += '  ' + script_banner("内核升级中止：版本未变化（仍为 v" + old_ver + "），服务未重启")
            s += '  echo 4 > "' + up_result + '"\n'
            s += '  rm -f "' + up_pid + '"\n'
            s += '  exit 0\n'
            s += 'fi\n'
        s += 'echo "  内核版本：v' + (old_ver or "未知") + ' -> ${new_ver:-未知}" >> "' + up_log + '"\n'
        s += 'echo "=== 内核升级成功 ===" >> "' + up_log + '"\n'
        s += 'echo "" >> "' + up_log + '"\n'

        # --- 2) 停止服务（pip 成功后才执行，等内核真正退出 + 端口释放校验） ---
        s += 'echo "[2/3] 正在停止 QwenPaw 服务..." >> "' + up_log + '"\n'
        if cur_pid:
            s += (
                'kill -TERM "' + cur_pid + '" 2>/dev/null\n'
                'i=0\n'
                'while kill -0 "' + cur_pid + '" 2>/dev/null && [ $i -lt 15 ]; do i=$((i+1)); sleep 1; done\n'
                'if kill -0 "' + cur_pid + '" 2>/dev/null; then\n'
                '  echo "  优雅停止超时，强制结束进程" >> "' + up_log + '"\n'
                '  kill -KILL "' + cur_pid + '" 2>/dev/null\n'
                '  sleep 1\n'
                'fi\n'
            )
        else:
            s += 'echo "  未记录到运行中的进程，跳过停止" >> "' + up_log + '"\n'
        s += (
            'sweep_kernels\n'
            'i=0\n'
            'while port_busy && [ $i -lt 10 ]; do\n'
            '  i=$((i+1))\n'
            '  echo "  端口 ' + port + ' 仍被占用，继续清理（$i/10）" >> "' + up_log + '"\n'
            '  sweep_kernels\n'
            '  sleep 1\n'
            'done\n'
            'rm -f "' + pid_file + '"\n'
            'echo "  服务已停止" >> "' + up_log + '"\n'
            'echo "" >> "' + up_log + '"\n'
        )

        # --- 3) 启动服务 ---
        s += 'echo "[3/3] 正在启动 QwenPaw 服务..." >> "' + up_log + '"\n'
        # 重启横幅写运行日志（新内核 stdout 亦重定向至此），横幅后紧跟启动日志
        s += script_banner("内核升级完成（v" + (old_ver or "未知")
                           + " -> ${new_ver:-未知}），正在重启服务")
        # start_cmd 嵌入外层单引号包裹的 bash -c：对单引号做 '\'' 转义防御
        # （proxy 密码经 quote 不会产生单引号，但 HOME/PATH 等环境值不设防）
        start_cmd_esc = start_cmd.replace("'", "'\\''")
        # echo $$ 由内层 bash 在 exec 之前写出：exec 后 pid 不变，记录的即内核 pid。
        # 不能用 $!——setsid 在调用方已是组长时会 fork，记录到的是 setsid 包装进程，
        # 导致 pid 文件与真实内核错位（停止失效、状态显示已停止）。
        # setsid 让内核成为新会话/组长（与 start_service 的 start_new_session 对齐）；
        # 极简环境可能没有 setsid，降级为直接后台启动。
        # 注意：start_cmd 以 export 开头、末尾自带 exec，这里只能在前面追加写 pid
        # 的语句，不能加 exec 前缀（exec export ... 非法，会导致内核根本没起来）
        s += ('if command -v setsid >/dev/null 2>&1; then\n'
              '  setsid bash -c \'echo $$ > "' + pid_file + '"; ' + start_cmd_esc + '\''
              ' >> "' + log_file + '" 2>&1 &\n'
              'else\n'
              '  bash -c \'echo $$ > "' + pid_file + '"; ' + start_cmd_esc + '\''
              ' >> "' + log_file + '" 2>&1 &\n'
              'fi\n')
        # 启动确认：轮询等端口监听（最多 30s），pid 死亡提前判定失败。
        # 此前只 sleep 2 就写结果：新内核若启动即崩（pip 连带升级依赖不兼容 /
        # 新版 CLI 变化 / 配置迁移问题），脚本已报「升级完成」而内核已死——
        # 用户看到的「升级后闪退」，且升级日志里看不到崩溃原因（内核 stdout
        # 在运行日志而非升级日志）。现在：端口监听=成功；失败时 dump 内核
        # 日志尾部进升级日志，结果如实报失败（rc=3）。
        s += (
            'up_ok=0\n'
            'i=0\n'
            'while [ $i -lt 30 ]; do\n'
            '  if port_busy; then up_ok=1; break; fi\n'
            '  new_pid=$(cat "' + pid_file + '" 2>/dev/null)\n'
            '  if [ -n "$new_pid" ] && ! kill -0 "$new_pid" 2>/dev/null; then\n'
            '    echo "  内核进程 $new_pid 已退出（启动失败）" >> "' + up_log + '"\n'
            '    break\n'
            '  fi\n'
            '  i=$((i+1))\n'
            '  sleep 1\n'
            'done\n'
            'if [ "$up_ok" = "1" ]; then\n'
            '  echo "  内核已监听端口 ' + port + '（pid: $(cat "' + pid_file + '" 2>/dev/null)）" >> "' + up_log + '"\n'
            '  echo "=== 内核启动成功 ===" >> "' + up_log + '"\n'
            'else\n'
            '  echo "=== 内核启动失败：端口 ' + port + ' 未监听，运行日志尾部如下 ===" >> "' + up_log + '"\n'
            '  tail -n 40 "' + log_file + '" >> "' + up_log + '" 2>/dev/null\n'
            + script_banner("内核升级失败：新内核未能启动，服务已停止")
            + '  rc=3\n'
            'fi\n'
            'echo "" >> "' + up_log + '"\n'
        )
        s += 'echo "$rc" > "' + up_result + '"\n'
        s += 'rm -f "' + up_pid + '"\n'
        return s

    def start_upgrade(self) -> dict:
        """POST /api/action {action:'upgrade'}：后台 pip 升级内核并自动重启服务"""
        if self.upgrade_running():
            return {"success": False, "message": "升级正在进行中，请稍候"}

        up_log, up_pid, up_lock, up_result = self._upgrade_paths()
        try:
            os.mkdir(up_lock)
        except OSError:
            return {"success": False, "message": "升级正在进行中，请稍候"}

        try:
            venv_python = os.path.join(self.cfg.get("venv", ""), "bin", "python3")
            if not os.path.exists(venv_python):
                return {"success": False, "message": "未找到 Python 虚拟环境，无法升级"}

            # 预检：PyPI 可达且内核已最新时直接拒绝，避免无谓的重启
            runtime_version = self.get_version()
            latest = self._pypi_latest()
            if (latest and runtime_version != "未知"
                    and not self._version_gt(latest, runtime_version)):
                return {
                    "success": False,
                    "message": "QwenPaw 内核已是最新版本（v%s），无需升级" % runtime_version,
                    "runtime_version": runtime_version,
                    "runtime_latest_version": latest,
                }

            log_file = self.cfg.get("log_file", "")
            pid_file = self.cfg.get("pid_file", "")
            start_cmd = self.build_service_command()

            # 触发横幅写入运行日志：升级过程跨 upgrade.log 与运行日志两个文件，
            # 在运行日志里先立一块界碑，后续脚本各阶段也会回写横幅
            goal = ("，目标 v%s" % latest) if latest else ""
            self._log_banner("内核升级开始（当前 v%s%s）" % (runtime_version, goal), anchor=True)

            # 注意：整个「pip 升级 -> 停止 -> 启动」链路都在后台脚本里执行
            # （pip 在前、服务保持运行，成功才重启），这里只负责派发。
            script = self._build_upgrade_script(
                venv_python, pid_file, log_file, up_log, up_pid, up_result, start_cmd,
                old_ver=runtime_version, target_ver=latest or "",
            )
            # 脚本落盘为文件执行：避免 bash -c 整段脚本作为 cmdline、内嵌内核
            # 启动命令特征被 _kill_orphan_kernels 误判为孤儿内核而误杀
            script_path = os.path.join(os.path.dirname(up_log), "upgrade.sh")
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(script)
            try:
                # 0o600 而非 0o755：脚本内嵌 start_cmd，含代理 URL 与内核认证密码等
                # 敏感值，只允许应用用户/根读取（10-26 安全审计项 #2）
                os.chmod(script_path, 0o600)
            except OSError:
                pass

            # 清理上次结果文件
            try:
                os.remove(up_result)
            except OSError:
                pass

            proc = subprocess.Popen(
                ["bash", script_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            with open(up_pid, "w", encoding="utf-8") as f:
                f.write(str(proc.pid))
            return {
                "success": True,
                "message": "内核升级已开始，升级期间请勿关闭页面",
                "pid": proc.pid,
            }
        except Exception as e:
            logger.error(f"启动内核升级失败: {e}")
            return {"success": False, "message": f"启动升级失败: {e}"}
        finally:
            # Popen 失败或预检拒绝时释放锁；成功时锁留给 upgrade_running 存活检测后清理
            if not os.path.exists(up_pid):
                try:
                    os.rmdir(up_lock)
                except OSError:
                    pass

    def upgrade_status(self) -> dict:
        """GET /api/upgrade_status：升级中返回 upgrading=true；结束后首次查询返回结果并消费"""
        if self.upgrade_running():
            return {"success": True, "upgrading": True}

        _log, _pid, _lock, up_result = self._upgrade_paths()
        exit_code = None
        if os.path.exists(up_result):
            try:
                with open(up_result, encoding="utf-8") as f:
                    exit_code = int(f.read().strip() or "-1")
            except Exception:
                exit_code = -1
            try:
                os.remove(up_result)
            except OSError:
                pass
            # 版本缓存失效，让状态页立即反映新版本
            self._status_cache = None

        if exit_code is None:
            return {"success": True, "upgrading": False, "finished": False}

        if exit_code == 0:
            new_version = self.get_version()
            return {
                "success": True,
                "upgrading": False,
                "finished": True,
                "exit_code": 0,
                "new_version": new_version,
                "message": "QwenPaw 内核升级完成（v%s），服务已重启" % new_version,
            }
        if exit_code == 4:
            return {
                "success": False,
                "upgrading": False,
                "finished": True,
                "exit_code": 4,
                "new_version": None,
                "message": "PyPI 镜像尚未同步新版本，内核未升级（服务未重启）。可稍后重试，或在安装向导中改用官方源",
            }
        return {
            "success": True,
            "upgrading": False,
            "finished": True,
            "exit_code": exit_code,
            "new_version": None,
            "message": "QwenPaw 内核升级失败（exit %s），请查看升级日志" % exit_code,
        }

    def upgrade_logs(self) -> dict:
        """GET /api/upgrade_logs：返回升级日志末尾 500 行"""
        up_log, _pid, _lock, _result = self._upgrade_paths()
        return {"success": True, "logs": self._tail_lines(up_log, 500)}

    # ---------------- 重置密码 / 重置运行环境 ----------------

    def reset_password(self, data: dict) -> dict:
        """POST /api/gateway/reset_password：重置网关访问密码

        已设置密码时必须校验当前密码（防止外网控制台被恶意改密）；
        未设置密码时可直接设置新密码。密码变更后旧会话 Cookie 自动失效。
        """
        new_pwd = str(data.get("new_password", ""))
        confirm = str(data.get("confirm_password", ""))
        if not new_pwd:
            return {"success": False, "message": "请输入新密码"}
        if len(new_pwd) < 4:
            return {"success": False, "message": "密码长度至少 4 位"}
        if new_pwd != confirm:
            return {"success": False, "message": "两次输入的密码不一致"}

        cur = str(self.gateway_cfg.get("access_password") or "")
        if cur:
            old = str(data.get("current_password", ""))
            if not old:
                return {"success": False, "message": "已设置访问密码，请输入当前密码以确认重置"}
            if old != cur:
                return {"success": False, "message": "当前密码不正确"}

        self.gateway_cfg.set("access_password", new_pwd)
        self.gateway_cfg.save()
        return {"success": True, "message": "访问密码已重置，旧会话将全部失效"}

    def reset_runtime(self) -> dict:
        """POST /api/action {action:'reset'}：重置运行环境（停止 -> 清日志 -> 启动）"""
        self.stop_service()
        self.clear_logs()
        time.sleep(1)
        return self.start_service()

    # ---------------- 备份与恢复（参考 com.dustinky.qwenpaw 控制台） ----------------

    def working_base(self) -> str:
        """备份基目录：.qwenpaw 工作目录与 .qwenpaw.secret 密钥目录的共同父目录"""
        data_dir = self.cfg.get("data_dir", "")
        wd = self.working_dir()
        if wd and os.path.dirname(wd) and os.path.dirname(wd) != wd:
            return os.path.dirname(wd)
        return data_dir

    def secret_dir(self) -> str:
        """QwenPaw 密钥目录（内核 SECRET_DIR = WORKING_DIR + '.secret'）"""
        return self.working_dir().rstrip("/\\") + ".secret"

    def create_backup(self) -> dict:
        """打包工作目录 + 密钥目录为 tar.gz（返回临时文件信息，由请求方发送后清理）"""
        base = self.working_base()
        work = self.working_dir()
        secret = self.secret_dir()
        if not work or not os.path.isdir(work):
            return {"success": False, "message": "工作目录不存在，无法备份"}
        if not secret or not os.path.isdir(secret):
            return {"success": False, "message": "密钥目录不存在，无法备份"}

        name = "qwenpaw-backup-%s.tar.gz" % time.strftime("%Y%m%d-%H%M%S")
        tmp = os.path.join(tempfile.gettempdir(), name)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            with tarfile.open(tmp, "w:gz") as tf:
                tf.add(work, arcname=os.path.basename(work.rstrip("/\\")))
                tf.add(secret, arcname=os.path.basename(secret.rstrip("/\\")))
            size = os.path.getsize(tmp)
            if size <= 0:
                return {"success": False, "message": "打包失败，文件为空"}
        except Exception as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return {"success": False, "message": "打包失败，请检查磁盘空间和权限（%s）" % e}
        return {"success": True, "file": tmp, "name": name, "size": size}

    def reset_auth(self) -> dict:
        """POST /api/reset_auth：删除 auth.json 重置 QwenPaw 登录认证

        内核认证状态以 auth.json 为准且启动时加载，删除后需重启服务，
        下次进入 QwenPaw 将重新进入账号密码初始化向导。
        """
        auth_file = os.path.join(self.secret_dir(), "auth.json")
        if not os.path.isfile(auth_file):
            return {"success": True, "message": "未找到认证文件，无需重置"}
        try:
            os.remove(auth_file)
        except Exception as e:
            return {"success": False, "message": "删除认证文件失败：%s" % e}
        # 重启服务让内核立即重新进入初始化向导
        self.stop_service()
        time.sleep(1)
        self.start_service()
        return {"success": True, "message": "认证已重置，服务已重启，下次进入 QwenPaw 将重新设置账号密码"}

    # ---------------- 网络代理 ----------------

    def proxy_env(self) -> str:
        """按网关 network_proxy 配置生成环境变量导出语句（注入 QwenPaw 出站请求）"""
        proxy = self.gateway_cfg.get("network_proxy") or {}
        if not (proxy.get("enabled") and proxy.get("host") and proxy.get("port")):
            return ""
        host = str(proxy["host"])
        port = proxy["port"]
        userinfo = ""
        if proxy.get("username"):
            userinfo = urllib.parse.quote(str(proxy["username"]), safe="")
            if proxy.get("password"):
                userinfo += ":" + urllib.parse.quote(str(proxy["password"]), safe="")
            userinfo += "@"
        no_proxy = "export NO_PROXY=127.0.0.1,localhost,::1 && export no_proxy=127.0.0.1,localhost,::1"
        if str(proxy.get("type", "http")).lower() == "socks5":
            url = "socks5://%s%s:%s" % (userinfo, host, port)
            return "export ALL_PROXY=%s && export all_proxy=%s && %s" % (url, url, no_proxy)
        url = "http://%s%s:%s" % (userinfo, host, port)
        return (
            "export HTTP_PROXY=%s && export http_proxy=%s && "
            "export HTTPS_PROXY=%s && export https_proxy=%s && %s"
        ) % (url, url, url, url, no_proxy)


class FnGatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        logger.info(f"{self.command} {self.path} - {format % args}")

    def do_GET(self): self.handle_request()

    def do_POST(self): self.handle_request()

    def do_HEAD(self): self.handle_request()

    def do_DELETE(self): self.handle_request()

    def do_PUT(self): self.handle_request()

    def do_PATCH(self): self.handle_request()

    def handle_request(self):
        prefix = self.server.prefix
        full = self.strip_prefix(self.path, prefix)  # 保留 query
        req_path = full.split("?", 1)[0]

        # 统一网关子路径：/qwenpaw/ -> 反代 QwenPaw WebUI（含 HTML 桥接改写）
        if req_path == "/qwenpaw":
            self.send_response(302)
            self.send_header("Location", prefix + "/qwenpaw/")
            self.end_headers()
            return
        if req_path.startswith("/qwenpaw/"):
            self.proxy_qwenpaw(full)
            return

        if req_path.startswith("/api/"):
            self.handle_api(req_path)
            return

        self.handle_static(req_path)

    @staticmethod
    def strip_prefix(path: str, prefix: str) -> str:
        if prefix and (path == prefix or path.startswith(prefix + "/")):
            path = path[len(prefix):]
            if not path.startswith("/"):
                path = "/" + path
        return path or "/"

    # ---------------- API ----------------

    def handle_api(self, path: str):
        server = self.server
        action = path[len("/api/"):].strip("/").replace("/", "_")
        method = self.command

        if action == "status":
            self.send_json(server.status())
            return

        if action == "config":
            self.send_json(server.config())
            return

        if action == "gateway":
            if method == "POST":
                body = self.read_body()
                try:
                    data = json.loads(body) if body else {}
                except Exception:
                    self.send_json({"success": False, "message": "请求体不是合法的 JSON"})
                    return
                self.send_json(server.save_gateway_config(data))
            else:
                self.send_json(server.gateway_config())
            return

        if action == "logs":
            lines = 500
            fname = None
            try:
                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                for kv in query.split("&"):
                    if not kv:
                        continue
                    k, _, v = kv.partition("=")
                    if k == "lines":
                        lines = int(v)
                    elif k == "file":
                        # 归档文件名均为 ASCII（qwenpaw-console-YYYYMMDD.log），无需 unquote
                        fname = v
            except Exception:
                pass
            if fname:
                path = server._resolve_history_path(fname)
                if not path:
                    self.send_json({"success": False, "message": "日志文件不存在或不允许访问"})
                    return
            else:
                path = None
            logs = server.read_log_tail(max(50, min(lines, 2000)), path=path)
            self.send_json({"success": True, "logs": logs})
            return

        if action == "logs_list":
            self.send_json(server.list_log_files())
            return

        if action == "check_update":
            full_path = self.path or ""
            force = ("force=1" in full_path) or ("force=true" in full_path.lower())
            self.send_json(server.check_update(force=force))
            return

        if action == "upgrade_status":
            self.send_json(server.upgrade_status())
            return

        if action == "upgrade_logs":
            self.send_json(server.upgrade_logs())
            return

        if action == "backup_download":
            self.handle_backup_download()
            return

        if action == "logs_download":
            fname = None
            try:
                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                for kv in query.split("&"):
                    if kv.startswith("file="):
                        fname = kv.split("=", 1)[1]
            except Exception:
                pass
            self.handle_logs_download(fname)
            return

        if action == "qw_auth":
            # 注意必须位于下方 method != "POST" 全局闸门之前：GET 也要能进来
            if method == "POST":
                body = self.read_body()
                try:
                    data = json.loads(body) if body else {}
                except Exception:
                    self.send_json({"success": False, "message": "请求体不是合法的 JSON"})
                    return
                self.send_json(server.save_qw_auth_config(data))
            else:
                self.send_json(server.qw_auth_config())
            return

        if action == "pypi_mirror":
            # 同 qw_auth：GET 分支必须在 POST 全局闸门之前
            if method == "POST":
                body = self.read_body()
                try:
                    data = json.loads(body) if body else {}
                except Exception:
                    self.send_json({"success": False, "message": "请求体不是合法的 JSON"})
                    return
                self.send_json(server.save_pypi_mirror(data))
            else:
                self.send_json(server.pypi_mirror_config())
            return

        if method != "POST":
            self.send_json({"success": False, "message": "仅支持 POST 请求"})
            return

        if action == "reset_password":
            body = self.read_body()
            try:
                data = json.loads(body) if body else {}
            except Exception:
                self.send_json({"success": False, "message": "请求体不是合法的 JSON"})
                return
            self.send_json(server.reset_password(data))
            return

        if action == "reset_auth":
            self.send_json(server.reset_auth())
            return

        if action == "action":
            body = self.read_body()
            try:
                data = json.loads(body) if body else {}
            except Exception:
                data = {}
            act = str(data.get("action", "")).strip()
            if act == "upgrade":
                self.send_json(server.start_upgrade())
            elif act == "reset":
                self.send_json(server.reset_runtime())
            elif act in ("restart", "repair"):
                self.send_json(server.restart_service())
            else:
                self.send_json({"success": False, "message": "未知操作: %s" % act})
            return

        if action == "start":
            self.send_json(server.start_service())
        elif action == "stop":
            self.send_json(server.stop_service())
        elif action == "restart":
            self.send_json(server.restart_service())
        elif action == "clear_logs":
            self.send_json(server.clear_logs())
        else:
            self.send_json({"success": False, "message": "无效的操作"})

    def send_json(self, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def handle_backup_download(self):
        """GET /api/backup_download：流式返回 tar.gz 备份附件，发送完清理临时文件"""
        info = self.server.create_backup()
        if not info.get("success"):
            self.send_json(info)
            return
        fp = info["file"]
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % info["name"])
            self.send_header("Content-Length", str(info.get("size", 0)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(fp, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                os.remove(fp)
            except Exception:
                pass

    def handle_logs_download(self, file_name: str = None):
        """GET /api/logs_download?file=<归档文件名>：下载历史日志附件（剥除 ANSI 纯文本）

        不传 file 时下载当前运行日志（info.log 锚点实际指向的当日文件）。
        参考 dhs 的 GET /logs/download：前端 window.open 打开即触发下载。
        日志文件由内核持续追加写入，读取后原地保留不清除。
        """
        if file_name:
            path = self.server._resolve_history_path(file_name)
            if not path:
                self.send_json({"success": False, "message": "日志文件不存在或不允许访问"})
                return
            disp = os.path.basename(path)
        else:
            path = self.server._resolve_live_log("log_file")
            if not path or not os.path.exists(path):
                self.send_json({"success": False, "message": "日志文件不存在"})
                return
            disp = os.path.basename(path)
            if not LOG_FILE_PAT.match(disp):
                disp = "qwenpaw-console-%s.log" % time.strftime("%Y%m%d-%H%M%S")
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                raw = f.read()
        except Exception as e:
            logger.error(f"读取日志文件失败 {path}: {e}")
            self.send_json({"success": False, "message": "读取日志失败"})
            return
        body = ANSI_ESCAPE.sub("", raw).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % disp)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def read_body(self) -> bytes:
        """读取请求体（按 Content-Length）"""
        try:
            clen = int(self.headers.get("Content-Length", "0") or "0")
        except (TypeError, ValueError):
            clen = 0
        if clen <= 0:
            return b""
        return self.rfile.read(clen)

    # ---------------- 静态文件 ----------------

    def handle_static(self, path: str):
        www_dir = self.server.www_dir
        if path == "/" or path == "":
            path = "/index.html"

        rel = path.lstrip("/")
        if not rel or ".." in rel:
            self.send_error(400, "Bad Request")
            return

        target = os.path.normpath(os.path.join(www_dir, rel))
        if not target.startswith(os.path.normpath(www_dir)):
            self.send_error(403, "Forbidden")
            return

        if not os.path.isfile(target):
            self.send_error(404, "Not Found")
            return

        ext = os.path.splitext(target)[1].lower()
        mime_map = {
            ".html": "text/html; charset=utf-8",
            ".htm": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".woff": "font/woff",
            ".woff2": "font/woff2",
            ".ttf": "font/ttf",
            ".txt": "text/plain; charset=utf-8",
            ".log": "text/plain; charset=utf-8",
        }
        content_type = mime_map.get(ext, "application/octet-stream")

        try:
            with open(target, "rb") as f:
                body = f.read()
        except Exception as e:
            logger.error(f"读取静态文件失败 {target}: {e}")
            self.send_error(500, "Internal Server Error")
            return

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---------------- 统一网关子路径反代（/qwenpaw/） ----------------

    def proxy_qwenpaw(self, full_path: str):
        """把 /qwenpaw/* 子路径反代到 QwenPaw 内部端口。

        参考 deepseek.harness.fnos 的 fngateway.go 实现：
        - 请求头伪装同源（Host/Origin/Sec-Fetch-Site）
        - 响应 HTML 改写绝对资源路径 + 注入桥接脚本（fetch/XHR/WebSocket/EventSource）
        - Set-Cookie 作用域从根路径改写为子路径
        - SSE / 无长度响应 chunked 流式；WebSocket 升级后裸双向透传
        """
        server = self.server
        try:
            internal_port = int(server.cfg.get("port", "2277"))
        except (TypeError, ValueError):
            internal_port = 2277
        upstream = full_path[len("/qwenpaw"):] or "/"
        if not upstream.startswith("/"):
            upstream = "/" + upstream

        body = self.read_body()
        conn = http.client.HTTPConnection("127.0.0.1", internal_port, timeout=60)
        try:
            conn.putrequest(self.command, upstream, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", "127.0.0.1:%d" % internal_port)
            qw_token = None   # QW-019：X-Qwenpaw-Token -> Authorization 翻译
            qw_auth = None
            for k, v in self.headers.items():
                kl = k.lower()
                if kl in HOP_BY_HOP or kl == "host":
                    continue
                if kl in CLIENT_IP_HEADERS:
                    # QW-021：剥离客户端 IP 头，避免内核按真实公网 IP 判鉴权 → 401
                    continue
                if kl == "x-qwenpaw-token":
                    # QW-019：网关模式下 JS 把 qwenpaw Bearer 藏在此头（fnOS 网关见
                    # Authorization 即拦 invalid token），转发上游时翻译回标准头
                    qw_token = v
                    continue
                if kl == "authorization":
                    qw_auth = v
                    continue
                if kl == "origin":
                    conn.putheader("Origin", "http://127.0.0.1:%d" % internal_port)
                    continue
                if kl == "sec-fetch-site":
                    conn.putheader("Sec-Fetch-Site", "same-origin")
                    continue
                if kl == "accept-encoding":
                    # 禁用压缩，便于对 HTML 做注入改写
                    conn.putheader("Accept-Encoding", "identity")
                    continue
                if kl == "content-length":
                    continue
                conn.putheader(k, v)
            if qw_token:
                conn.putheader("Authorization", "Bearer %s" % qw_token)
            elif qw_auth:
                conn.putheader("Authorization", qw_auth)
            if body:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body if body else None)

            resp = conn.getresponse()
            status, reason = resp.status, resp.reason
            rh = resp.getheaders()
            rh_dict = {k.lower(): v for k, v in rh}

            out = ["HTTP/1.1 %d %s" % (status, reason)]
            for k, v in rh:
                kl = k.lower()
                if kl in HOP_BY_HOP or kl == "content-length":
                    continue
                if kl == "set-cookie":
                    # 把根路径 Cookie 作用域改写为子路径，避免污染其他应用
                    v = re.sub(r";\s*Path=/(?=[,;\s]|$)", "; Path=/qwenpaw/", v, flags=re.IGNORECASE)
                if kl == "content-security-policy" or kl == "content-security-policy-report-only":
                    # 移除 CSP：注入的内联桥接脚本需放行，参考 DHS 适配
                    continue
                if kl == "location" and v.startswith("/") and not v.startswith("/qwenpaw"):
                    # 内部绝对路径重定向 -> 补子路径前缀，防止跳回 NAS 根路径 404
                    v = "/qwenpaw" + v
                out.append("%s: %s" % (k, v))

            # WebSocket 升级 -> 双向裸转发
            if status == 101:
                out.append("Connection: Upgrade")
                self._write_head_raw(out)
                self._tunnel_raw(conn, resp)
                return

            ct = rh_dict.get("content-type", "")
            is_html = "text/html" in ct.lower()
            is_js = "javascript" in ct.lower()
            is_css = "text/css" in ct.lower()
            has_cl = "content-length" in rh_dict
            is_stream = (not has_cl) or ("text/event-stream" in ct)

            if is_stream and not (is_html or is_css):
                # SSE / 无长度响应 -> chunked 流式转发（HTML/CSS 需整体改写，先缓冲）
                out.append("Transfer-Encoding: chunked")
                out.append("Connection: close")
                self._write_head_raw(out)
                self.wfile.flush()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(("%x\r\n" % len(chunk)).encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                payload = resp.read()
                if is_html:
                    payload = self._adapt_qwenpaw_html(payload)
                elif is_js:
                    payload = self._patch_qwenpaw_js(payload)
                elif is_css:
                    payload = self._adapt_qwenpaw_css(payload)
                elif upstream == "/api/auth/status" and "json" in ct.lower() and not self.server.qw_auth_required():
                    # QW-020：网关信任模式——fnOS 统一网关已做登录校验（未登录
                    # 请求根本到不了这里），故把内核 auth/status 的 enabled 改写
                    # 为 false，前端即跳过 QwenPaw 登录页直接进入主界面。
                    # 控制台「登录认证」开关 qw_auth_required=true 时透传不改写
                    # （网关访问也需账号密码），默认 false = 免密。
                    # 安全性：仅网关路径生效；内核 API 对回环来源本就白名单豁免
                    # （security.allow_no_auth_hosts 默认含 127.0.0.1）。注：26.8.70
                    # 起内核认证本身也已整体关闭（见 cmd/common 顶部 QW-022），
                    # 此改写现在是双保险兼「网关信任模式」语义表达。
                    payload = self._patch_auth_status(payload)
                if status == 200 and upstream.startswith("/assets/") and re.search(
                        r"-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]{2,5}(?:\.(?:br|gz))?$",
                        upstream):
                    # QW-024：内容寻址资产显式声明永久缓存。此前无任何 Cache-Control，
                    # 浏览器每次进页面都要给每个 chunk 发条件请求重新验证，几十个请求
                    # 各走一趟 FN Connect 隧道，是外网 502 风暴的放大器之一。
                    # 只给 200 加：404 按 RFC 是可缓存的，若一起贴 immutable，
                    # 升级窗口里一次偶发 404 会被浏览器钉住一年，反而造出"永久加载失败"。
                    out = [h for h in out if not h.lower().startswith("cache-control:")]
                    out.append("Cache-Control: public, max-age=31536000, immutable")
                out.append("Content-Length: %d" % len(payload))
                # QW-024：不再无条件写 Connection: close。本 handler 的
                # protocol_version 已是 HTTP/1.1（见 FnGatewayHandler 定义处），且此处
                # 必发准确 Content-Length，BaseHTTPRequestHandler 会自行维持 keep-alive；
                # 浏览器一次导航的几十个 chunk 因此可复用少数几条连接。
                # 仅对 HTTP/1.0 请求保留关闭语义（1.0 无 keep-alive）。
                if (self.request_version or "") == "HTTP/1.0":
                    out.append("Connection: close")
                self._write_head_raw(out)
                self.wfile.write(payload)
                self.wfile.flush()
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _patch_auth_status(payload: bytes) -> bytes:
        """QW-020 网关信任模式：把内核 /api/auth/status 的 enabled 改写为 false。

        前端启动时调 /api/auth/status，enabled=true 且无本地 token 即弹登录页。
        走 fnOS 网关路径的请求已通过飞牛登录校验，这里把 enabled 改写为 false
        让前端跳过登录直接进入。仅本方法所在的网关模式代理生效；内核对回环
        来源的 API 本就白名单豁免，非回环直连仍强制鉴权，权限面不变。
        """
        global _QWENPAW_AUTHSTATUS_LOGGED
        patched, n = re.subn(rb'"enabled"\s*:\s*true', b'"enabled":false', payload, count=1)
        if n and not _QWENPAW_AUTHSTATUS_LOGGED:
            _QWENPAW_AUTHSTATUS_LOGGED = True
            logger.info("QwenPaw 网关信任模式：/api/auth/status enabled=true -> false（fnOS 已登录，免 QwenPaw 登录）")
        return patched if n else payload

    def _patch_qwenpaw_js(self, payload: bytes) -> bytes:
        """给上游 JS 打网关适配补丁（按顺序全部尝试，互不影响）：

        1) basename 推断函数（n6/Po）：只认 /console 前缀，挂在 fnOS 网关子路径
           （/app/<appid>/qwenpaw/）下无法识别 -> 路由全失配、主内容空白。
           优先返回网关注入的 window.__QWENPAW_BASENAME__（桥接脚本注入）。
        2) 鉴权头迁移（QW-019）：fnOS 网关拦截带 Authorization 的请求返回
           "invalid token"（详见 QWENPAW_AUTH_ANCHOR 注释）。网关模式下把
           Bearer 挪到 X-Qwenpaw-Token，由 proxy_qwenpaw 翻译回 Authorization。
        3) agents 响应防御：响应体异常时不把 store agents 置 undefined 白屏。
        4) 整页跳转调用点改写：location.href/assign/replace、window.open 的实参包
           window.__QWENPAW_NAV__(...)，防 /login 等无前缀绝对路径打出网关根 404。
        """
        global _QWENPAW_PATCH_WARNED
        try:
            js = payload.decode("utf-8", "replace")
        except Exception:
            return payload

        # ---- 1) basename 补丁 ----
        # 快速锚点：v2.1.0 (n6) 与 v2.2.0 (Po) 两种已知形态，命中即秒替，避免大正则
        _bn_hit = False
        for _anchor, _args in (
            (QWENPAW_BASENAME_ANCHOR, ("n6", "i", "i", "i", "c8e")),
            ('function Po(e){return/^\\/console(?:\\/|$)/.test(e)?uv:void 0}', ("Po", "e", "e", "e", "uv")),
        ):
            if _anchor in js:
                js = js.replace(_anchor, QWENPAW_BASENAME_PATCH_V2 % _args, 1)
                _bn_hit = True
                break
        if not _bn_hit:
            # v2.3.0 起上游换了实现（react-router 的 n6/Po 已不存在）：
            #   function lP(e){const t="/console".replace(/^\/+|\/+$/g,"");return t?`/${t}`:""}
            #   const Ri=lP();  function or(e){return Ri&&(e===Ri||e.startsWith(`${Ri}/`))?Ri:void 0}
            # 直接替换「字面量表达式」本身：与 minified 函数名/常量名完全无关，
            # 全量产物实测仅此 1 处，上游再改标识符也不会失效（2026-11-12 实锤白屏）。
            if QWENPAW_BASENAME_V23_ANCHOR in js:
                js = js.replace(QWENPAW_BASENAME_V23_ANCHOR,
                                QWENPAW_BASENAME_V23_PATCH, 1)
                _bn_hit = True
                logger.info("QwenPaw basename 补丁：命中 2.3.0 新形态（字面量表达式）")
        if not _bn_hit:
            # 上游换构建导致 minified 标识符变化时，用泛化正则匹配（函数名/形参/
            # 前缀字面量/常量名全通配），上游任意一版均可命中。
            m = QWENPAW_BASENAME_RE.search(js)
            if m:
                fn, param, prefix, const = m.group(1), m.group(2), m.group(3), m.group(4)
                patched = (
                    'function %s(%s){var b=window.__QWENPAW_BASENAME__;'
                    'if(b&&%s.indexOf(b)===0)return b;'
                    'return/^%s(?:\\/|$)/.test(%s)?%s:void 0}'
                    % (fn, param, param, prefix, param, const)
                )
                logger.info("QwenPaw basename 补丁：精确 anchor 未命中，改用泛化正则 (fn=%s, param=%s, prefix=%s, const=%s)", fn, param, prefix, const)
                js = js[:m.start()] + patched + js[m.end():]
                _bn_hit = True

        # v2.3.1（2026-12 实测）：上游把默认前缀 "/console" 放在 basename 归一化函数
        # 的 || 兜底里，旧的字面量锚点 `"/console".replace(...)` 不命中（前面还有
        # `((e==null?void 0:e.trim())||`）。直接改写这个兜底表达式，使编译常量
        # T=V(...) 直接得到网关注入前缀；随后仍独立尝试改写 getRouterBasename
        # （v()），两者都命中时路由与基于 T 的其它路径计算都会落到网关前缀。
        mdef = QWENPAW_BASENAME_DEFAULT_RE_V23.search(js)
        if mdef:
            var = mdef.group(1)
            patched = QWENPAW_BASENAME_DEFAULT_PATCH_V23 % (var, var)
            js = js[:mdef.start()] + patched + js[mdef.end():]
            _bn_hit = True
            logger.info(
                "QwenPaw basename 补丁：命中 v2.3.x 编译常量默认值形态 (var=%s)",
                var,
            )

        # v2.3.x getRouterBasename 推断函数（`${T}/` startsWith 形态）。始终尝试，
        # 与上面的常量补丁相互独立：上游若只改其中一处仍能覆盖。
        m3 = QWENPAW_BASENAME_RE_V23.search(js)
        if m3:
            fn, param, const = m3.group(1), m3.group(2), m3.group(3)
            patched = QWENPAW_BASENAME_PATCH_V23 % (fn, param, param, const, param, const, param, const, const)
            logger.info("QwenPaw basename 补丁：命中 v2.3.x getRouterBasename 形态 (fn=%s, param=%s, const=%s)", fn, param, const)
            js = js[:m3.start()] + patched + js[m3.end():]
            _bn_hit = True

        # 若上游把编译常量直接写成 `const T="/console"`（与归一化函数不同），
        # 仅在确认存在 v2.3.x getRouterBasename 形态后再改写该字面量，避免误伤
        # 其它 bundle 里的普通 "/console" 字符串。
        if m3:
            mlit = QWENPAW_BASENAME_CONST_LITERAL_RE_V23.search(js)
            if mlit:
                var = mlit.group(2)
                patched = '%s(window.__QWENPAW_BASENAME__||"/console")' % mlit.group(1)
                js = js[:mlit.start()] + patched + js[mlit.end():]
                _bn_hit = True
                logger.info(
                    "QwenPaw basename 补丁：命中 v2.3.x 编译常量直接字面量形态 (const=%s)",
                    var,
                )

        if not _bn_hit:
            # 都没命中：可能是上游改了实现。静默跳过会导致主内容空白且极难排查，故告警。
            if not _QWENPAW_PATCH_WARNED:
                _QWENPAW_PATCH_WARNED = True
                logger.warning(
                    "QwenPaw basename 补丁未命中（%d 字节 JS）：未找到 n6、2.3.x 默认常量（T=/console）或 getRouterBasename 推断函数。"
                    "上游可能已改动实现，WebUI 挂在网关子路径下可能出现主内容空白，请重新核对上游产物。",
                    len(payload),
                )

        # ---- 2) 鉴权头迁移补丁（QW-019）----
        if QWENPAW_AUTH_ANCHOR in js:
            js = js.replace(QWENPAW_AUTH_ANCHOR, QWENPAW_AUTH_PATCH, 1)
        else:
            m2 = QWENPAW_AUTH_RE.search(js)
            if m2:
                tok, hdr = m2.group(1), m2.group(2)
                rep = (
                    '%s&&(window.__QWENPAW_BASENAME__?'
                    '(%s["X-Qwenpaw-Token"]=%s):'
                    '(%s.Authorization=`Bearer ${%s}`))' % (tok, hdr, tok, hdr, tok)
                )
                logger.info("QwenPaw 鉴权头补丁：精确 anchor 未命中，改用泛化正则 (tok=%s, hdr=%s)", tok, hdr)
                js = js[:m2.start()] + rep + js[m2.end():]
            else:
                # v2.3.0+：headers 对象字面量属性形态，全局替换（一个 bundle 里有多处）
                n23 = [0]
                def _auth_rep_v23(mm):
                    n23[0] += 1
                    t = mm.group(1)
                    return ('...(window.__QWENPAW_BASENAME__?'
                            '{"X-Qwenpaw-Token":%s}:'
                            '{Authorization:`Bearer ${%s}`})' % (t, t))
                js2 = QWENPAW_AUTH_RE_V23.sub(_auth_rep_v23, js)
                if n23[0]:
                    logger.info("QwenPaw 鉴权头补丁：命中 v2.3.x 对象字面量形态，改写 %d 处", n23[0])
                    js = js2

        # ---- 3) agents 响应防御补丁 ----
        if QWENPAW_AGENTS_ANCHOR in js:
            js = js.replace(QWENPAW_AGENTS_ANCHOR, QWENPAW_AGENTS_PATCH, 1)

        # ---- 4) 整页跳转调用点改写（网关子路径逃逸根治）----
        # 401/登出/管理守卫场景上游用 location.href="/login"、location.assign(...)、
        # location.replace(...) 整页跳转，不经过 pushState，桥接脚本拦不住；
        # 无前缀路径直接打到 fnOS 网关根路径 404（「页面加载失败」）。
        js, _nav_n = _patch_nav_calls(js)

        return js.encode("utf-8", "replace")

    def _adapt_qwenpaw_html(self, payload: bytes) -> bytes:
        """改写 QwenPaw 前端 HTML：绝对资源路径 -> 相对路径 + 注入 <base href> + 网关桥接脚本"""
        try:
            html = payload.decode("utf-8", "replace")
        except Exception:
            return payload
        # 网关子路径基准（注入到桥接脚本，替代运行时依赖 location.pathname 推算）：
        # 外部访问形如 <NAS>:5666/app/qwenpaw_yuexps/qwenpaw/，SPA 路由 pushState 一旦脱前缀，
        # location.pathname 就不再可靠，必须由网关侧把正确基准钉死。
        gw_base = (self.server.prefix or "") + "/qwenpaw"
        # 静态资源属性（src/href/poster/action）的 "/xxx" -> "./xxx"（相对 <base href> 解析）
        html = re.sub(r'(\b(?:src|href|poster|action)\s*=\s*["\'])/', r"\1./", html)
        bridge = QWENPAW_BRIDGE_SCRIPT.replace("__GW_BASE__", gw_base)
        m = re.search(r"<head[^>]*>", html, re.IGNORECASE)
        if m:
            head_end = m.end()
            # <base href> 必须在 head 内其它 URL 引用元素之前（规范要求），故插在 head 最前
            base_tag = '<base href="%s/" />' % gw_base
            html = html[:head_end] + base_tag + bridge + html[head_end:]
        else:
            html = '<base href="%s/" />' % gw_base + bridge + html
        return html.encode("utf-8", "replace")

    def _adapt_qwenpaw_css(self, payload: bytes) -> bytes:
        """改写 QwenPaw 前端 CSS：绝对 url(/...) -> url(<网关前缀>/...)。

        CSS 里的 url() 相对**样式表自身 URL** 解析（不受 <base href> 影响）。样式表经
        网关拿到的是 /app/<appid>/qwenpaw/assets/xxx.css，故 ./ 前缀会再落到 assets/
        下变成 assets/assets/（实测踩过）。这里直接补成**带前缀的绝对路径**，与样式表
        所在层级无关：/assets/x -> /app/<appid>/qwenpaw/assets/x。
        上游 61 处 url(/assets/*.woff2|ttf|png)（KaTeX 字体、codicon 图标、登录页背景图）
        否则全部打到 fnOS 网关根 404，表现为字体静默回落、图标缺失。
        """
        try:
            css = payload.decode("utf-8", "replace")
        except Exception:
            return payload
        gw_base = (self.server.prefix or "") + "/qwenpaw"

        def _fix_url(m):
            q1, path, q2 = m.group(1) or "", m.group(2), m.group(3) or ""
            # 已带网关前缀 / 协议相对(//cdn) / 非绝对路径 -> 不动
            if path.startswith(gw_base + "/") or path == gw_base:
                return m.group(0)
            return "url(%s%s%s%s)" % (q1, gw_base, path, q2)

        # url(/xxx) / url("/xxx") / url('/xxx')；// 协议相对路径排除（(?!\/)）
        css = re.sub(r'url\(\s*(["\']?)(/(?!\/)[^\s)"\']*)\s*(["\']?)\s*\)', _fix_url, css)
        # @import "/xxx.css" 形式（只补前缀，保留原引号）
        css = re.sub(r'(@import\s+["\'])(?=/(?!/))',
                     lambda m: m.group(1) + gw_base, css)
        return css.encode("utf-8", "replace")

    def _write_head_raw(self, lines):
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        self.wfile.write(head)
        self.wfile.flush()

    def _tunnel_raw(self, conn, resp):
        """WebSocket 升级后双向透传（client <-> 后端 TCP 裸转发）"""
        backend = conn.sock

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except Exception:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        t1 = threading.Thread(target=pump, args=(self.connection, backend), daemon=True)
        t2 = threading.Thread(target=pump, args=(backend, self.connection), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()


def parse_listen_address(addr: str):
    """兼容旧参数（已不再使用反向代理，仅解析保留）"""
    clean_addr = addr.replace("http://", "").replace("https://", "").strip().rstrip("/")
    if ":" in clean_addr:
        parts = clean_addr.split(":")
        host = parts[0] if parts[0] else "127.0.0.1"
        port = int(parts[1])
        return host, port
    return "127.0.0.1", int(clean_addr)


# =====================================================================
# 飞牛统一网关
# 单端口 HTTP/HTTPS 自适应反代 + 外部自定义地址 + 访问密码鉴权
# 参考 deepseek.harness.fnos (dhs) 的 proxy.go / fngateway.go 设计，
# 用 Python 标准库实现（Go 的 cmux 连接嗅探 -> socket.MSG_PEEK 首字节判断）
# =====================================================================

import threading  # noqa: E402
import urllib.parse  # noqa: E402
import http.client  # noqa: E402

GATEWAY_CFG_FILE = "gateway.json"
AUTH_COOKIE = "qwenpaw_gateway_session"
AUTH_LOGIN_PATH = "/_qwenpaw_auth"
AUTH_MAX_ATTEMPTS = 3
AUTH_LOCKOUT_SEC = 3600  # 3 次失败锁定 1 小时
AUTH_SALT = "qwenpaw_gateway_salt:"

HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
})

# QW-021：转发上游时剥离的客户端 IP 头。
# 内核 uvicorn 默认信任来自回环对端的 X-Forwarded-For / X-Real-IP / Forwarded，
# 会把链路里注入的真实客户端 IP（如外网 FN Connect 中转层写入的公网 IP）当成来源 IP；
# 于是内核 security.allow_no_auth_hosts（默认仅 127.0.0.1/::1）失配 → API 401 →
# 前端被踢回 QwenPaw 登录页（局域网链路本就不带这些头，故只有外网复现）。
# 剥离后内核始终按回环对端对待，与局域网行为一致；fngateway 自己的访问日志不受影响。
CLIENT_IP_HEADERS = frozenset({"x-forwarded-for", "x-real-ip", "forwarded"})

# 上游 QwenPaw WebUI 的 basename 推断函数（react-router v7）：
#   function n6(i){return/^\/console(?:\/|$)/.test(i)?c8e:void 0}   // c8e === "/console"
# 它只认 /console 一种子路径前缀，挂在 fnOS 统一网关子路径下时返回 undefined，
# 导致 basename 退化为 "/"、路由全部失配、主内容 <Outlet /> 空白（侧边栏正常）。
# 实测：Bse("/app/<appid>/qwenpaw/sessions") 修复前原样返回带前缀路径（失配），
# 修复后返回 "/sessions"（命中）。网关注入 window.__QWENPAW_BASENAME__ 后，
# 由下面的补丁让 n6() 优先返回它。
QWENPAW_BASENAME_ANCHOR = r'function n6(i){return/^\/console(?:\/|$)/.test(i)?c8e:void 0}'
QWENPAW_BASENAME_PATCH = (
    r'function n6(i){var b=window.__QWENPAW_BASENAME__;'
    r'if(b&&i.indexOf(b)===0)return b;'
    r'return/^\/console(?:\/|$)/.test(i)?c8e:void 0}'
)
# 参数化版本（v2.1.0 n6 / v2.2.0 Po 两种快速锚点共用）：
# %s 顺序 = 函数名, 形参, 形参(indexOf用), 形参(test用), 前缀常量名
QWENPAW_BASENAME_PATCH_V2 = (
    'function %s(%s){var b=window.__QWENPAW_BASENAME__;'
    'if(b&&%s.indexOf(b)===0)return b;'
    'return/^\\/console(?:\\/|$)/.test(%s)?%s:void 0}'
)
# v2.3.0（2026-11-12 实锤）：上游不再用 n6/Po 推断，改成先算常量再比较：
#   function lP(e){const t="/console".replace(/^\/+|\/+$/g,"");return t?`/${t}`:""}
#   const Ri=lP();  function or(e){return Ri&&(e===Ri||e.startsWith(`${Ri}/`))?Ri:void 0}
# 补丁打在「"/console".replace(...)」这个字面量表达式上（全产物仅 1 处）：
# 有注入值就用注入值，没有就退回 /console —— 与 minified 标识符无关，最抗上游改版。
QWENPAW_BASENAME_V23_ANCHOR = '"/console".replace(/^\\/+|\\/+$/g,"")'
QWENPAW_BASENAME_V23_PATCH = '(window.__QWENPAW_BASENAME__||"/console").replace(/^\\/+|\\/+$/g,"")'
# 兜底正则：上游重新构建后 minified 标识符会变，必须全部泛化，做到"上游任意一版都能命中"，
# 不能他们每改一版构建我们就追一次锚点。实测产物形态（两个版本同构，仅标识符不同）：
#   v2.1.0: function n6(i){return/^\/console(?:\/|$)/.test(i)?c8e:void 0}
#   v2.2.0: function Po(e){return/^\/console(?:\/|$)/.test(e)?uv:void 0}
# 因此捕获组覆盖：函数名 / 形参名（反向引用保证 .test(形参) 一致）/
# 前缀字面量（\/ + 路径段，未来上游若换 "/console" 为其它前缀也能命中）/ 返回常量名。
# 注意：被匹配的目标是一段 JS 源码文本，里面的 (?: \/ | $ ) 都是**字面字符**，
# 必须逐个转义（\| 和 \$）；若把 "|" 留作 alternation 运算符，整条正则会被切开，
# 常量名捕获组将落到分支外而永远为 None。
QWENPAW_BASENAME_RE = re.compile(
    r'function\s+(\w+)\((\w+)\)\{return/\^(\\/[\w.-]+)\(\?:\\/\|\$\)/\.test\(\2\)\?(\w+):void\s*0\}'
)

# ---- v2.3.0+ 新机制（2026-11 起，2.3.1 实测）----
# 上游把 basename 推断从内联函数换成独立模块，编译后形态（ThemeContext-*.js）：
#   function V(e){const t=((e==null?void 0:e.trim())||"/console").replace(/^\/+|\/+$/g,"");return t?`/${t}`:""}
#   var C;const T=V(((C=I)==null?void 0:C.basename)??void 0),y="osPawAppId";
#   function v(e){return T&&(e===T||e.startsWith(`${T}/`))?T:void 0}   // ← getRouterBasename
# T 是编译期常量 "/console"（VITE_CONSOLE_BASENAME 默认），fnOS 网关子路径
# /app/<appid>/qwenpaw/ 既不等于也不以 /console/ 开头 -> v() 返回 undefined ->
# BrowserRouter basename=undefined -> 路由全失配 -> 主内容空白（侧边栏正常）。
# 补丁目标同旧版：让 v() 优先返回网关注入的 window.__QWENPAW_BASENAME__。
# 捕获组：函数名 / 形参 / 常量名（模板字符串 `${T}/` 结构固定），全部泛化。
QWENPAW_BASENAME_RE_V23 = re.compile(
    r'function\s+(\w+)\((\w+)\)\{return\s+(\w+)&&\(\2===\3\|\|\2\.startsWith\(`\$\{\3\}/`\)\)\?\3:void\s*0\}'
)
QWENPAW_BASENAME_PATCH_V23 = (
    'function %s(%s){var b=window.__QWENPAW_BASENAME__;'
    'if(b&&%s.indexOf(b)===0)return b;'
    'return %s&&(%s===%s||%s.startsWith(`${%s}/`))?%s:void 0}'
)
# v2.3.1 实测（ThemeContext-*.js）：默认前缀藏在 basename 归一化函数的 ||
# 兜底里，而不是独立字面量表达式：
#   function V(e){const t=((e==null?void 0:e.trim())||"/console").replace(/^\/+|\/+$/g,"");...}
#   const T=V(((C=I)==null?void 0:C.basename)??void 0)
# 直接替换兜底值，让 T 得到 window.__QWENPAW_BASENAME__（无注入时退回 /console）。
# 形参名泛化；只匹配 `((VAR==null?void 0:VAR.trim())||"/console")` 这一结构。
QWENPAW_BASENAME_DEFAULT_RE_V23 = re.compile(
    r'\(\((\w+)==null\?void 0:\1\.trim\(\)\)\|\|"/console"\)'
)
QWENPAW_BASENAME_DEFAULT_PATCH_V23 = (
    '((%s==null?void 0:%s.trim())||(window.__QWENPAW_BASENAME__||"/console"))'
)
# 兼容编译常量被内联为 `const T="/console"` 的构建形态；仅在命中 v2.3.x
# getRouterBasename 的 bundle 中尝试，避免误伤其它 "/console" 字符串。
QWENPAW_BASENAME_CONST_LITERAL_RE_V23 = re.compile(
    r'((?:const|let|var)\s+(\w+)\s*=\s*)"/console"'
)
# 同一进程内只告警一次，避免每个 JS 请求都刷日志
_QWENPAW_PATCH_WARNED = False

# QW-020：auth/status 改写只告警/记录一次，避免前端高频轮询刷日志
_QWENPAW_AUTHSTATUS_LOGGED = False

# fnOS 统一网关 Authorization 拦截（2026-09 系统更新后实证，QW-019）：
# 携带 `Authorization: Bearer <未知token>` 的 /app/<appid>/ 请求会被 fnOS nginx
# 拿该 token 当自己的会话校验，识别不了就返回 200 + "invalid token"（13B 纯文本）。
# QwenPaw WebUI 登录后所有 API 请求都带自己的 Bearer -> 全军覆没：
# /api/agents 拿到纯文本 -> store agents=undefined -> 白屏；
# /api/frontend_plugin 拿到纯文本 -> 插件加载失败（Module not found: Chat）。
# A/B 实证：同一 URL，无 Authorization 返回正常 JSON，带即 invalid token。
# 修法：网关模式下 JS 把 Bearer 挪到自定义头 X-Qwenpaw-Token（fnOS 不认识、直接放行），
# fngateway 反代上游时再翻译回 Authorization，内核鉴权完全不受影响。
QWENPAW_AUTH_ANCHOR = 't&&(e.Authorization=`Bearer ${t}`)'
QWENPAW_AUTH_PATCH = (
    't&&(window.__QWENPAW_BASENAME__?'
    '(e["X-Qwenpaw-Token"]=t):'
    '(e.Authorization=`Bearer ${t}`))'
)
# 兜底正则：token 变量 / headers 变量全泛化（不要求同名，上游重构也能命中）
QWENPAW_AUTH_RE = re.compile(r'(\w+)&&\((\w+)\.Authorization=`Bearer \$\{(\w+)\}`\)')
# v2.3.0+ 新形态（2.3.1 ConsoleApp-*.js 实测）：Bearer 藏在 fetch 的 headers
# 对象字面量属性里，不再是 headers 变量的赋值：
#   fetch(zt("/auth/verify"),{headers:{Authorization:`Bearer ${Co()}`}})
#   fetch(zt(e),{...t,headers:{"Content-Type":"application/json",Authorization:`Bearer ${n}`,...}})
# 旧锚点/正则都不命中。补丁用对象展开语法，网关模式改发 X-Qwenpaw-Token（裸 token，
# proxy 会补 Bearer），非网关模式原样保留 Authorization。token 表达式可能是变量名
# 或 Co() 这类调用，都要捕获。
QWENPAW_AUTH_RE_V23 = re.compile(r'Authorization:`Bearer \$\{(\w+(?:\(\))?)\}`')
# 防御性加固：/agents 响应体异常（网关层行为再变、返回非 JSON 等）时不把 store
# agents 置 undefined 导致全 UI 白屏，改为空数组走正常"加载失败/空列表"路径。
QWENPAW_AGENTS_ANCHOR = 'then(a=>{e({agents:a.agents})})'
QWENPAW_AGENTS_PATCH = 'then(a=>{e({agents:Array.isArray(a.agents)?a.agents:[]})})'

# ---- 整页跳转调用点改写（网关子路径逃逸根治，2026-10-10 实测定谳）----
# 上游在 401/登出/管理页守卫等场景用【整页跳转】而非 SPA 路由：
#   window.location.href="/login" / window.location.assign("/login")
#   window.location.replace(ro(window.location.pathname,"/hub/admin")) ...
# 这些不经过 history.pushState，桥接脚本的 pushState 拦截覆盖不到；/login 这类
# 无前缀绝对路径会直接打到 fnOS 网关根路径 -> 404 -> fnOS「页面加载失败」错误页
# （用户切页面偶发的正是这个）。修法：把这类调用点的实参包一层
# window.__QWENPAW_NAV__(...)（桥接脚本定义，无前缀同源绝对路径补前缀、幂等），
# 与根路径部署时的行为对齐。
_NAV_WRAP = "window.__QWENPAW_NAV__("
# location.href= 赋值。排除：== 比较（href==/href===）、iframe 等他人 window 的
# location（Rt.location.href= / s.location.href=）—— 只认裸 location 与
# window./document. 前缀。
_NAV_HREF_RE = re.compile(
    r'(?:(?<![.\w])|(?<=window\.)|(?<=document\.))location\.href=(?!=)')
# location.assign/replace 与 window.open（同样排除他人 window；window.open 前不能是属性访问）
_NAV_CALL_RE = re.compile(
    r'(?:(?<![.\w])|(?<=window\.)|(?<=document\.))location\.(?:assign|replace)\('
    r'|(?<![.\w])window\.open\(')


_NAV_KEYWORD_BEFORE_RE = re.compile(
    r"\b(return|typeof|case|in|of|new|delete|void|do|else|yield|await)$")


def _skip_regex_literal(js: str, i: int) -> int:
    """js[i] 是正则字面量的起始 '/'，返回其结束下标（不含，含 flags）。"""
    n = len(js)
    j = i + 1
    in_cls = False
    while j < n:
        c = js[j]
        if c == "\\":
            j += 2
            continue
        if c == "\n":                  # 未闭合就换行 -> 其实不是正则，按除法处理
            return i + 1
        if c == "[":
            in_cls = True
        elif c == "]":
            in_cls = False
        elif c == "/" and not in_cls:
            j += 1
            while j < n and (js[j].isalpha()):
                j += 1
            return j
        j += 1
    return n


def _mask_strings(js: str) -> bytearray:
    """标记字符串/模板/注释/正则字面量区段（这些区段里的匹配一律忽略）。

    ⚠️ 正则字面量必须识别：minified 代码里大量 /...['"].../ 形态的正则，
    若把其中的引号当字符串起点，会吞掉后面大段真实代码，导致补丁漏包。
    用「前一个有效字符」启发式区分除法与正则（表达式位置后 / 是正则）。
    """
    mask = bytearray(len(js))
    i, n = 0, len(js)
    last_sig = ""                       # 上一个代码区有效字符（跳过空白）
    while i < n:
        c = js[i]
        if c in "'\"`":
            q = c
            j = i + 1
            while j < n:
                if js[j] == "\\":
                    j += 2
                    continue
                if js[j] == q:
                    j += 1
                    break
                j += 1
            j = min(j, n)
            mask[i:j] = b"\x01" * (j - i)
            i = j
            last_sig = '"'              # 字符串是"值"，其后 / 是除法
            continue
        if c == "/" and i + 1 < n and js[i + 1] == "/":
            j = js.find("\n", i)
            j = n if j < 0 else j
            mask[i:j] = b"\x01" * (j - i)
            i = j
            continue
        if c == "/" and i + 1 < n and js[i + 1] == "*":
            j = js.find("*/", i + 2)
            j = n if j < 0 else j + 2
            mask[i:j] = b"\x01" * (j - i)
            i = j
            continue
        if c == "/":
            prev = last_sig
            after_value = (prev.isalnum() or prev in '")]}"_$')   # 值之后是除法
            after_kw = _NAV_KEYWORD_BEFORE_RE.search(js[max(0, i - 12):i]) is not None
            is_re = (not after_value) or after_kw
            if is_re:
                j = _skip_regex_literal(js, i)
                if j > i + 1:          # 确实按正则消费了
                    mask[i:j] = b"\x01" * (j - i)
                    i = j
                    last_sig = "/"     # 正则也是"值"
                    continue
        if not c.isspace():
            last_sig = c
        i += 1
    return mask


def _scan_expr_end(js: str, i: int) -> int:
    """从 i 扫到一个 JS 表达式的结束位置（返回下标，不含）。

    括号/方括号/花括号配平，字符串与模板字面量整体跳过；深度归零后遇 ; , ) ] } 停。
    用于 location.href= 的右值与 assign/replace/open 的第一个实参。
    """
    depth = 0
    n = len(js)
    while i < n:
        c = js[i]
        if c in "'\"`":
            q = c
            i += 1
            while i < n:
                if js[i] == "\\":
                    i += 2
                    continue
                if js[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i
            depth -= 1
        elif depth == 0 and c in ";,":
            return i
        i += 1
    return n


def _patch_nav_calls(js: str):
    """把整页跳转调用点的实参包一层 window.__QWENPAW_NAV__(...)。

    - location.href=X        -> location.href=window.__QWENPAW_NAV__(X)
    - location.assign(X)     -> location.assign(window.__QWENPAW_NAV__(X))
    - location.replace(X)    -> location.replace(window.__QWENPAW_NAV__(X))
    - window.open(X,...)     -> window.open(window.__QWENPAW_NAV__(X),...)  只包第一个实参
    返回 (改写后 js, 改写处数)。幂等：已包裹的实参跳过。
    """
    try:
        mask = _mask_strings(js)
        edits = []
        for m in _NAV_HREF_RE.finditer(js):
            if mask[m.start()]:
                continue
            pos = m.end()
            if js.startswith(_NAV_WRAP, pos):
                continue
            end = _scan_expr_end(js, pos)
            if end <= pos:
                continue
            edits.append((pos, end))
        for m in _NAV_CALL_RE.finditer(js):
            if mask[m.start()]:
                continue
            pos = m.end()          # 恰好是 '(' 之后
            if js.startswith(_NAV_WRAP, pos):
                continue
            end = _scan_expr_end(js, pos)
            # ')' = 只有一个实参；',' = 多实参，只包第一个（window.open(u, t, f) 常见）
            if end <= pos or end >= len(js) or js[end] not in "),":
                continue           # 空实参/异常形态不动
            edits.append((pos, end))
        if not edits:
            return js, 0
        out = js
        for pos, end in sorted(set(edits), reverse=True):
            out = out[:pos] + _NAV_WRAP + out[pos:end] + ")" + out[end:]
        return out, len(set(edits))
    except Exception:
        return js, 0               # 补丁失败不阻断代理，退回原文


# 统一网关子路径反代时注入前端页面的桥接脚本（参考 DHS fnGatewayBridgeScript）：
# 把 SPA 发出的同源绝对路径请求（/api/... 等）自动补全网关子路径前缀，
# 并改写 WebSocket/EventSource 的同源路径。静态资源由 HTML 改写为相对路径。
QWENPAW_BRIDGE_SCRIPT = r"""<script>
(function(){
  // 网关侧注入的子路径基准（如 /app/qwenpaw_yuexps/qwenpaw）。
  // 优先用注入值：SPA 路由脱前缀后 location.pathname 不可靠，必须由网关钉死。
  var B = "__GW_BASE__" || location.pathname.replace(/\/+$/,'');
  // 网关注入：应用子路径 basename（如 /app/qwenpaw_yuexps/qwenpaw）。
  // 上游 QwenPaw WebUI（react-router v7）用 n6(pathname) 推断 basename，但其正则只认
  // /console 一种前缀；fnOS 网关路径 /app/<appid>/qwenpaw/ 无法被识别 -> basename 退化为
  // "/" -> 路由 /、/sessions 等全部失配 -> <Outlet /> 渲染空（侧边栏在、主内容空白）。
  // 注意：不能依赖 location.pathname 现算 —— SPA 路由脱前缀后它已不可靠，必须由网关钉死。
  try { window.__QWENPAW_BASENAME__ = B; } catch(_) {}
  // randomUUID polyfill：HTTP 局域网（非安全上下文）下 crypto.randomUUID 不可用，
  // 参考 DHS 适配文档（randomUUID is not a function），纯 JS 实现 RFC4122 v4 兜底
  try {
    if (window.crypto && !window.crypto.randomUUID) {
      window.crypto.randomUUID = function () {
        var b = new Uint8Array(16);
        var g = window.crypto.getRandomValues || window.crypto.webkitGetRandomValues;
        g.call(window.crypto, b);
        b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
        var h = [];
        for (var i = 0; i < 16; i++) h.push((b[i] < 16 ? '0' : '') + b[i].toString(16));
        return h[0]+h[1]+h[2]+h[3]+'-'+h[4]+h[5]+'-'+h[6]+h[7]+'-'+h[8]+h[9]+'-'+h[10]+h[11]+h[12]+h[13]+h[14]+h[15];
      };
    }
  } catch(_) {}
  // 站内 http(s) 绝对 URL -> 补子路径前缀（仅同源，跨域原样放行）
  function fix(u){
    if (typeof u !== 'string' || !u) return u;
    if (u.charAt(0) === '/') {
      if (u.indexOf(B) === 0) return u;  // 已带前缀（如 location.pathname 拼接），幂等
      return B + u;
    }
    if (!/^https?:/i.test(u)) return u;
    try {
      var x = new URL(u);
      if (x.origin !== location.origin) return u;
      if (x.pathname.indexOf(B) === 0) return u;
      return x.origin + B + x.pathname + x.search + x.hash;
    } catch(e) { return u; }
  }
  if (window.fetch) {
    var of = window.fetch.bind(window);
    window.fetch = function(input, init){
      if (typeof input === 'string') { input = fix(input); }
      else if (input && typeof input === 'object' && typeof input.url === 'string') {
        try { input = new Request(fix(input.url), input); } catch(e){}
      }
      return of(input, init);
    };
  }
  // 整页跳转兜底：上游 401/登出/管理页守卫会 location.href="/login"、
  // location.assign(...) 直接整页跳绝对路径——不经过 pushState，上面的拦截覆盖
  // 不到；无前缀路径会打到 fnOS 网关根路径 404（表现为「页面加载失败」）。
  // bundle 侧补丁把这类调用点的实参包成本函数：无前缀同源绝对路径补前缀，幂等。
  window.__QWENPAW_NAV__ = function(u){
    try {
      if (typeof u !== 'string' || !u) return u;
      if (u.charAt(0) === '/') return (u.indexOf(B) === 0) ? u : B + u;
      if (/^https?:/i.test(u)) {
        var x = new URL(u);
        if (x.origin === location.origin && x.pathname.indexOf(B) !== 0)
          return x.origin + B + x.pathname + x.search + x.hash;
      }
      return u;
    } catch(e) { return u; }
  };
  // 站内绝对路径「资源/导航」兜底（网关子路径部署）：上游 JSX 与依赖里写死的 "/xxx"
  // 会打到 fnOS 网关根 -> 404，典型三例：
  //   <img src="/qwenpaw.png">            图标裂图
  //   new Worker("/assets/*.worker.js")   Monaco 编辑器 worker 挂掉
  //   <a href="/xxx"> / <form action="/xxx">  点击即整页跳转脱前缀
  // 在「属性赋值 / setAttribute / Worker 构造」三个入口统一补前缀；
  // data:、blob:、mailto:、#hash、相对路径、跨域一律原样放行。
  try {
    var RES_TAGS = /^(A|AREA|IMG|SCRIPT|LINK|IFRAME|SOURCE|VIDEO|AUDIO|EMBED|FORM)$/;
    var RES_ATTRS = { src: 1, href: 1, action: 1, poster: 1 };
    function wrapProp(Ctor, prop){
      try {
        var d = Object.getOwnPropertyDescriptor(Ctor.prototype, prop);
        if (!d || !d.set || !d.get) return;
        Object.defineProperty(Ctor.prototype, prop, {
          configurable: true, enumerable: d.enumerable,
          get: function(){ return d.get.call(this); },
          set: function(v){ return d.set.call(this, fix(v)); }
        });
      } catch(e) {}
    }
    if (window.HTMLAnchorElement)   wrapProp(HTMLAnchorElement, 'href');
    if (window.HTMLAreaElement)     wrapProp(HTMLAreaElement, 'href');
    if (window.HTMLImageElement)    wrapProp(HTMLImageElement, 'src');
    if (window.HTMLScriptElement)   wrapProp(HTMLScriptElement, 'src');
    if (window.HTMLLinkElement)     wrapProp(HTMLLinkElement, 'href');
    if (window.HTMLIFrameElement)   wrapProp(HTMLIFrameElement, 'src');
    if (window.HTMLSourceElement)   wrapProp(HTMLSourceElement, 'src');
    if (window.HTMLVideoElement)    wrapProp(HTMLVideoElement, 'poster');
    if (window.HTMLFormElement)     wrapProp(HTMLFormElement, 'action');
    if (window.Element) {
      var _setAttr = Element.prototype.setAttribute;
      Element.prototype.setAttribute = function(n, v){
        if (typeof v === 'string' && RES_ATTRS[n] && RES_TAGS.test(this.tagName)) v = fix(v);
        return _setAttr.call(this, n, v);
      };
    }
    function wrapCtor(name, key){
      var O = window[name];
      if (!O) return;
      window[name] = function(u, o){
        try { u = fix(typeof u === 'string' ? u : String(u)); } catch(e) {}
        return new O(u, o);
      };
      window[name].prototype = O.prototype;
    }
    wrapCtor('Worker');
    wrapCtor('SharedWorker');
  } catch(_) {}
  // SPA 路由（React Router v7 等）通过 history.pushState/replaceState 跳转。
  // basename 正确后上游自身会写出带前缀的 URL（basename + to），此处补前缀仅作兜底：
  // 保证 URL 不脱出 fnOS 统一网关（否则 favicon、刷新、子路由 fallback 全部 404）。
  // 幂等：已带前缀的 URL 不重复补。
  try {
    var _push = history.pushState, _replace = history.replaceState;
    history.pushState = function(st, t, u){
      if (typeof u === 'string' && u.charAt(0) === '/' && u.indexOf(B) !== 0) u = B + u;
      return _push.call(this, st, t, u);
    };
    history.replaceState = function(st, t, u){
      if (typeof u === 'string' && u.charAt(0) === '/' && u.indexOf(B) !== 0) u = B + u;
      return _replace.call(this, st, t, u);
    };
  } catch(_) {}
  if (window.XMLHttpRequest) {
    var ox = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(m, u){
      var a = arguments; a[1] = fix(u);
      return ox.apply(this, a);
    };
  }
  if (window.EventSource) {
    var OE = window.EventSource;
    window.EventSource = function(u, c){ return new OE(fix(u), c); };
    window.EventSource.prototype = OE.prototype;
    window.EventSource.CONNECTING = OE.CONNECTING;
    window.EventSource.OPEN = OE.OPEN;
    window.EventSource.CLOSED = OE.CLOSED;
  }
  if (window.WebSocket) {
    var OW = window.WebSocket;
    window.WebSocket = function(u, p){
      if (typeof u === 'string') {
        if (u.charAt(0) === '/') {
          // 站内相对路径：https 页面走 wss，http 页面走 ws
          u = (location.protocol === 'https:' ? 'wss:' : 'ws:') + '//' + location.host + fix(u);
        } else {
          // 显式同源绝对地址（如 ws://<NAS>:5667/xxx）：补前缀；跨域/外部 OneBot 原样放行
          try {
            var wu = new URL(u, location.href);
            var pg = new URL(location.href);
            var pagePort = pg.port || (pg.protocol === 'https:' ? '443' : '80');
            var wsPort = wu.port || (wu.protocol === 'wss:' ? '443' : '80');
            if ((wu.protocol === 'ws:' || wu.protocol === 'wss:') &&
                wu.hostname === pg.hostname && wsPort === pagePort &&
                wu.pathname.indexOf(B) !== 0) {
              wu.pathname = B + wu.pathname;
              u = wu.toString();
            }
          } catch(_) {}
        }
      }
      return (p === undefined) ? new OW(u) : new OW(u, p);
    };
    window.WebSocket.prototype = OW.prototype;
    window.WebSocket.CONNECTING = OW.CONNECTING;
    window.WebSocket.OPEN = OW.OPEN;
    window.WebSocket.CLOSING = OW.CLOSING;
    window.WebSocket.CLOSED = OW.CLOSED;
  }
  // DOM 属性 setter 拦截：JS 直接设置的 /xxx 资源路径（如 img.src = "/creator-logo.png"）。
  // 浏览器对属性赋值走 origin root，不受 HTML 属性正则改写覆盖，必须在 setter 层补前缀。
  // 覆盖：<img>/<script>/<link>/<a>/<source>/<video>/<audio> 的 src/href/poster/action，
  // 以及 element.setAttribute('src'|'href'|...) 兜底（部分代码绕过 property setter）。
  try {
    (function(){
        var P = ['src','href','poster','action'];
        function patch(proto){
          if (!proto) return;
          P.forEach(function(p){
            var d = Object.getOwnPropertyDescriptor(proto, p);
            if (!d || !d.set || !d.configurable) return;
            Object.defineProperty(proto, p, {
              get: d.get, set: function(v){
                if (typeof v === 'string' && v.charAt(0) === '/' && v.indexOf(B) !== 0) v = B + v;
                d.set.call(this, v);
              }, configurable: true, enumerable: d.enumerable
            });
          });
        }
        patch(window.HTMLImageElement && HTMLImageElement.prototype);
        patch(window.HTMLScriptElement && HTMLScriptElement.prototype);
        patch(window.HTMLLinkElement && HTMLLinkElement.prototype);
        patch(window.HTMLAnchorElement && HTMLAnchorElement.prototype);
        patch(window.HTMLSourceElement && HTMLSourceElement.prototype);
        patch(window.HTMLMediaElement && HTMLMediaElement.prototype);
        // 拦截 setAttribute('src'|'href'|..., '/foo')：部分代码绕过 property setter
        if (window.Element && !Element.prototype.__qwenpaw_patched) {
          var osa = Element.prototype.setAttribute;
          Element.prototype.setAttribute = function(n, v){
            if (typeof v === 'string' && P.indexOf(n) !== -1 &&
                v.charAt(0) === '/' && v.indexOf(B) !== 0) v = B + v;
            return osa.call(this, n, v);
          };
          Element.prototype.__qwenpaw_patched = true;
        }
        // 拦截 element.style.backgroundImage = "url('/foo')" 的内联样式绝对路径
        try {
          var ob = Object.getOwnPropertyDescriptor(CSSStyleDeclaration.prototype, 'backgroundImage');
          if (ob && ob.set && ob.configurable) {
            Object.defineProperty(CSSStyleDeclaration.prototype, 'backgroundImage', {
              get: ob.get, set: function(v){
                if (typeof v === 'string' && v.indexOf('url(') !== -1) {
                  // 捕获包含前导 / 的整段路径，避免 B 与 / 直接拼接缺分隔符
                  v = v.replace(/url\(\s*(['"]?)(\/[^'"\s)]+)\1\s*\)/g,
                    function(_, q, pth){
                      if (pth.indexOf(B) === 0) return 'url(' + q + pth + q + ')';
                      return 'url(' + q + B + pth + q + ')';
                    });
                }
                ob.set.call(this, v);
              }, configurable: true, enumerable: ob.enumerable
            });
          }
        } catch(_) {}
      })();
  } catch(_) {}
})();
</script>"""

# 内置兜底自签名证书（openssl 不可用 / 生成失败时回退；有效期 10 年）
FALLBACK_CERT = """-----BEGIN CERTIFICATE-----
MIIDHTCCAgWgAwIBAgIUCknZzBOJL2CSh8IvmwYZbdmfOJswDQYJKoZIhvcNAQEL
BQAwHjEcMBoGA1UEAwwTUXdlblBhdy1OQVMtR2F0ZXdheTAeFw0yNjA4MzEwNzA2
MzVaFw0zNjA4MjgwNzA2MzVaMB4xHDAaBgNVBAMME1F3ZW5QYXctTkFTLUdhdGV3
YXkwggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAwggEKAoIBAQC6a8fX6tXYNGZdtTFc
QhRDlPnJ4b1FbFvuf90FXuTk0jgyzqu70fLTC827LEqt+UCfdOcVKQNnR3UygBFj
Vud/WYU377tQg86d9S85cN63Vvd1VmjEuB0A7fjSiBJr+fouFBXgf4kYvlI1wKiI
RJl5fIpc9VkUK1+wTpcKBJbrx1LQvmxcy1VLOzAYATQIRItZT+Akpoh2fmQ/Qt/M
nC5ch53ysQ1vhbfPvkdjHNSGPgFMUajvRvqudjQYIhNTw0sAsEX02Z9yvuowLBxF
bm8HBCqTMQ4W82OoP79CSgjLoB9jLkGXzpRvE/GM6wo1d5CjWKa+PbSbnWW+yLc8
7g0bAgMBAAGjUzBRMB0GA1UdDgQWBBSqmi5KOaWMC73Xuy7C98qotxN4ejAfBgNV
HSMEGDAWgBSqmi5KOaWMC73Xuy7C98qotxN4ejAPBgNVHRMBAf8EBTADAQH/MA0G
CSqGSIb3DQEBCwUAA4IBAQAk+6V9aJoG0UjMZnu0xtgNfc9i7ips33wUMFJbyYt8
Zo1QQDxJ/oTfPTWGamRstvkPF+zGM1+Rlbbc8cvaUTNwbA/wvCiJxWA8wkYTC5va
FTLuK4mvDFshnvF8C41A6iX8HqgpUsYYoIx18G7JQZZLLjD4ZAjp/4qAJGkn+oJ1
b8rcpIqSnGWEwi3FCSx/18XizJTFTdNHJ30dSwtakuV2HD/awKT1Iepo3FQNXgMl
JQ9wBhi+GZYcYFJl5ZMbdbkdbpqoSIirWLXpuz8FJe0LGEoYRMcr21LDc9XYEkuG
37td7yob4qCv8YECM7GmjIqeXzbtfOoSRzqFI7E7ySdk
-----END CERTIFICATE-----
"""
FALLBACK_KEY = """-----BEGIN PRIVATE KEY-----
MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC6a8fX6tXYNGZd
tTFcQhRDlPnJ4b1FbFvuf90FXuTk0jgyzqu70fLTC827LEqt+UCfdOcVKQNnR3Uy
gBFjVud/WYU377tQg86d9S85cN63Vvd1VmjEuB0A7fjSiBJr+fouFBXgf4kYvlI1
wKiIRJl5fIpc9VkUK1+wTpcKBJbrx1LQvmxcy1VLOzAYATQIRItZT+Akpoh2fmQ/
Qt/MnC5ch53ysQ1vhbfPvkdjHNSGPgFMUajvRvqudjQYIhNTw0sAsEX02Z9yvuow
LBxFbm8HBCqTMQ4W82OoP79CSgjLoB9jLkGXzpRvE/GM6wo1d5CjWKa+PbSbnWW+
yLc87g0bAgMBAAECggEAVU9TcczGtZ0tJz7u6sBWk6LOOIO0YNu4qkkbNQT7DHfj
PeT0FAx86fWh3UDkn/7Lgu01fqp5Iz9BM64FxwcTA2VNII71kl/vIrv8M3YihZYn
wiub4EI9C5rbXkTk4ULRKVsJs+XJMGiQKIcU2N9DuKO0kdu5OxCqRn2AgxYclqKl
mTGfpC5uWwDhONjrn81CqyDzwFf0EciZJsdaDQveoFjObN1K9mV1lh+di5Aega/w
CKUB3R2I7fPjH14aJTu3zAZohgTagnpUlwN9EL5ML2sD+YitAQrFA3bzv0wzfzRx
LPq+yi+S7yIrRRbtRA1a12QvTHAATZ5WAJ8OKmeBYQKBgQDetYbuoFtYnnhOYdJe
GBylJKYI2HchsbpJTRDkOm0t74b0Wj0nnCUylrH5mWU8tg3vDF6ytgljCzYQMGxI
4O43k/jo6+iVA3z93GehvzW7hg6COMa/dtKwFgw4gsst7LwVOK6w+xg2qNykbyDR
rAtFjplCLe511ecqfom4M9i+6wKBgQDWSZuB9FjQ5inDTPOEB7C3kiBNnHExTVFM
TCI35jqLhC6wocSODcJKagIbNhVMqjUx+QYjO3k9o70YuI5RA5otjiQdU/F4uVvl
tX6I6fF4Qi9XAF1T9nzAhs5fy+7Js5a1tVF26UJYbL3tCL0dfspgdzNN69QveH/N
ITe1WYc+kQKBgQC0vpZXrAT2kwYIdxOIEgGNdYTawPNOgTMysjz3PQPGuBLK1UG0
l+EIgYzHiVrEPuxoCZ4BZAOSQlMKKIJ5UzOCH7FvN6Z26XHThcEFYG13V4EG5pVG
ZmTvS7V3V48WIn8yqeH8+IvaMImBWj9Ea2BqfySatTRGpecKcc/LkyhhKQKBgQCK
YLQkQndMRyV28e1bOGAc2yczFzBdZxF11MBQGsN5rt07wOsd1LK/vR8pFU7B2DRL
1gTpoZFUhbUqDpwQouPgQSb/LWME06YNe5t/rJr7TrolU53xB35eEW+ZmybTZ76O
Ds3RnSXz1hz7waXmMydbDf66dezqzsSw4Z+I44ybkQKBgHRy+pJvljv1mmzIrM6r
1jxBBGpcboR0991h+E4VymYhh5QWcW0ZLbltafRJCSvNEu8hJldSucmwJWIMDnB5
nBnJTRRFwGz+pJN+h8P03ORCR+o98Iq7CWk6B+0ubhu3x56vZt66TNJ5PG86nFH/
YBctkKs1Ap4OVzrPWvIuNtt1
-----END PRIVATE KEY-----
"""


def auth_token(pwd: str) -> str:
    """访问密码 -> 会话 token（SHA256）"""
    return hashlib.sha256((AUTH_SALT + pwd).encode("utf-8")).hexdigest()


class AuthTracker:
    """按客户端 IP 记录密码失败次数与锁定时间"""

    def __init__(self):
        self._locks = {}
        self._mu = threading.Lock()

    def _purge(self, ip):
        rec = self._locks.get(ip)
        if rec and rec["lock_until"] and time.time() >= rec["lock_until"]:
            self._locks.pop(ip, None)
            return None
        return rec

    def check(self, ip):
        """返回 (locked, remain_seconds, attempts_left)"""
        with self._mu:
            rec = self._purge(ip)
            if rec and rec["failed"] >= AUTH_MAX_ATTEMPTS:
                return True, max(0, rec["lock_until"] - time.time()), 0
            return False, 0, AUTH_MAX_ATTEMPTS - (rec["failed"] if rec else 0)

    def fail(self, ip):
        """记录一次失败；返回 (locked_now, remain_seconds, attempts_left)"""
        with self._mu:
            rec = self._purge(ip)
            if not rec:
                rec = {"failed": 0, "lock_until": 0}
                self._locks[ip] = rec
            rec["failed"] += 1
            if rec["failed"] >= AUTH_MAX_ATTEMPTS:
                rec["lock_until"] = time.time() + AUTH_LOCKOUT_SEC
                return True, AUTH_LOCKOUT_SEC, 0
            return False, 0, AUTH_MAX_ATTEMPTS - rec["failed"]

    def success(self, ip):
        with self._mu:
            self._locks.pop(ip, None)


class GatewayConfig:
    """飞牛统一网关配置，持久化于 {data_dir}/gateway.json"""

    DEFAULTS = {
        "proxy_port": 2280,
        "access_password": "",
        "access_mode": "fngateway",      # fngateway | port | custom
        "reverse_proxy_url": "",
        "network_proxy": {"enabled": False, "type": "http", "host": "", "port": 0, "username": "", "password": ""},
    }

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, GATEWAY_CFG_FILE) if data_dir else ""
        self._data = dict(self.DEFAULTS)
        self.load()

    def load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in self.DEFAULTS:
                    if k in data:
                        self._data[k] = data[k]
        except Exception as e:
            logger.warning("读取网关配置失败: %s", e)

    def save(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception as e:
            logger.error("保存网关配置失败: %s", e)

    def get(self, key, default=None):
        return self._data.get(key, self.DEFAULTS.get(key, default))

    def set(self, key, value):
        self._data[key] = value

    def password_set(self) -> bool:
        return bool(self.get("access_password"))


def ensure_cert(data_dir: str):
    """确保 HTTPS 证书存在：优先 openssl 现生成，失败回退内置证书"""
    if not data_dir:
        return None, None
    cert_dir = os.path.join(data_dir, "certs")
    cert_file = os.path.join(cert_dir, "server.pem")
    key_file = os.path.join(cert_dir, "server-key.pem")
    if os.path.exists(cert_file) and os.path.exists(key_file):
        return cert_file, key_file
    try:
        os.makedirs(cert_dir, exist_ok=True)
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048",
             "-keyout", key_file, "-out", cert_file, "-days", "3650", "-nodes",
             "-subj", "/CN=QwenPaw-NAS-Gateway"],
            check=True, capture_output=True, timeout=30,
        )
        logger.info("已生成 HTTPS 自签名证书: %s", cert_file)
        return cert_file, key_file
    except Exception as e:
        logger.warning("openssl 生成证书失败，回退内置证书: %s", e)
        try:
            with open(cert_file, "w", encoding="utf-8") as f:
                f.write(FALLBACK_CERT)
            with open(key_file, "w", encoding="utf-8") as f:
                f.write(FALLBACK_KEY)
            return cert_file, key_file
        except Exception as e2:
            logger.error("写入内置证书失败: %s", e2)
            return None, None


class DualProtocolProxyServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """单端口 HTTP/HTTPS 自适应反代监听。

    通过 peek 连接首字节区分 TLS ClientHello(0x16) 与明文 HTTP，
    等价于 Go 版用 cmux 做的连接嗅探分流。
    """

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, gateway: GatewayConfig, internal_port: int, data_dir: str):
        self.gateway = gateway
        self.internal_port = internal_port
        self.auth_tracker = AuthTracker()
        self._ssl_ctx = self._build_ssl_ctx(data_dir)
        super().__init__(addr, handler)

    @staticmethod
    def _build_ssl_ctx(data_dir: str):
        cert_file, key_file = ensure_cert(data_dir)
        if not cert_file:
            return None
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert_file, key_file)
            return ctx
        except Exception as e:
            logger.warning("加载 HTTPS 证书失败，反代端口仅支持 HTTP: %s", e)
            return None

    def get_request(self):
        sock, addr = self.socket.accept()
        try:
            sock.settimeout(10)
            first = sock.recv(1, socket.MSG_PEEK)
            if first == b"\x16" and self._ssl_ctx is not None:
                try:
                    ssl_sock = self._ssl_ctx.wrap_socket(sock, server_side=True)
                    ssl_sock.settimeout(None)
                    return ssl_sock, addr
                except Exception as e:
                    logger.debug("TLS 握手失败: %s", e)
                    try:
                        sock.close()
                    except Exception:
                        pass
                    raise ConnectionError("tls handshake failed")
            sock.settimeout(None)
            return sock, addr
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise


LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>QwenPaw · 访问验证</title>
<style>
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
body{min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f4f6fb;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif;
color:#1e293b;padding:16px}
.card{background:#fff;border-radius:16px;padding:32px 28px;width:100%;max-width:350px;
border:1px solid #e2e8f0;box-shadow:0 4px 12px rgba(0,0,0,.03)}
.logo{width:48px;height:48px;background:#f0f5ff;border-radius:14px;border:1px solid #e0eaff;
display:flex;align-items:center;justify-content:center;margin:0 auto 14px;
font-size:22px;font-weight:800;color:#1669ff}
h1{text-align:center;font-size:17px;font-weight:600;color:#0f172a;margin-bottom:4px}
.sub{text-align:center;font-size:12px;color:#64748b;margin-bottom:20px}
input{width:100%;padding:10px 12px;border:1px solid #e2e8f0;border-radius:8px;font-size:13px;
outline:none;background:#f8fafc;color:#0f172a}
input:focus{border-color:#1669ff;background:#fff}
button{width:100%;margin-top:12px;padding:9px 12px;background:#1669ff;color:#fff;border:none;
border-radius:8px;font-size:13px;font-weight:500;cursor:pointer}
button:hover:not(:disabled){background:#3b82f6}
button:disabled{background:#94a3b8;cursor:not-allowed}
.err{margin-top:12px;font-size:12px;color:#ef4444;background:#fef2f2;border:1px solid #fee2e2;
padding:8px 10px;border-radius:8px;display:none;line-height:1.4}
.foot{text-align:center;font-size:11px;color:#94a3b8;margin-top:18px}
</style>
</head>
<body>
<div class="card">
  <div class="logo">Q</div>
  <h1>QwenPaw 访问验证</h1>
  <p class="sub">该入口已启用访问密码保护</p>
  <input id="pwd" type="password" placeholder="请输入访问密码" autocomplete="current-password">
  <div id="err" class="err"></div>
  <button id="btn" type="button">验证并进入</button>
  <p class="foot">QwenPaw 飞牛统一网关</p>
</div>
<script>
(function(){
  var pwd=document.getElementById('pwd'),err=document.getElementById('err'),btn=document.getElementById('btn');
  function submit(){
    if(btn.disabled)return;
    btn.disabled=true;btn.textContent='验证中...';
    fetch('/_qwenpaw_auth',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({password:pwd.value})})
    .then(function(r){return r.json();})
    .then(function(d){
      if(d&&d.code===0){location.href='/';return;}
      err.style.display='block';err.textContent=(d&&d.message)||'密码错误';
      btn.disabled=false;btn.textContent='验证并进入';pwd.select();
    }).catch(function(){
      err.style.display='block';err.textContent='网络错误，请重试';
      btn.disabled=false;btn.textContent='验证并进入';
    });
  }
  btn.addEventListener('click',submit);
  pwd.addEventListener('keydown',function(e){if(e.key==='Enter')submit();});
  pwd.focus();
})();
</script>
</body>
</html>
"""


class ProxyRequestHandler(socketserver.BaseRequestHandler):
    """反代请求处理器：读取请求头 -> 密码鉴权 -> 反代到内部端口"""

    max_line = 65536

    def setup(self):
        self.rfile = self.request.makefile("rb")
        self.wfile = self.request.makefile("wb")
        self._tunneled = False

    def finish(self):
        try:
            if not self._tunneled:
                self.wfile.flush()
            self.rfile.close()
            self.wfile.close()
        except Exception:
            pass
        try:
            self.request.close()
        except Exception:
            pass

    def handle(self):
        try:
            request_line = self.rfile.readline(self.max_line)
            if not request_line:
                return
            parts = request_line.decode("latin-1", "replace").strip().split()
            if len(parts) < 2:
                return
            method, raw_path = parts[0], parts[1]
            headers = {}
            while True:
                line = self.rfile.readline(self.max_line)
                if not line or line in (b"\r\n", b"\n"):
                    break
                k, _, v = line.decode("latin-1", "replace").partition(":")
                headers[k.strip().lower()] = v.strip()

            body = b""
            try:
                clen = int(headers.get("content-length", "0") or "0")
            except (TypeError, ValueError):
                clen = 0
            if clen > 0:
                body = self.rfile.read(clen)

            if not self.handle_auth(method, raw_path, headers, body):
                return
            self.proxy(method, raw_path, headers, body)
        except Exception as e:
            logger.debug("反代请求处理异常: %s", e)

    # ---------------- 密码鉴权 ----------------

    def handle_auth(self, method, path, headers, body) -> bool:
        pwd = self.server.gateway.get("access_password")
        if not pwd:
            return True
        if path == AUTH_LOGIN_PATH or path.startswith(AUTH_LOGIN_PATH + "/"):
            self.serve_login(method, headers, body)
            return False
        if self._is_authed(headers, pwd):
            return True
        accept = headers.get("accept", "")
        if "application/json" in accept:
            self._send_json(401, {"code": 401, "message": "未授权，请先通过访问验证"})
        else:
            self._send_redirect(AUTH_LOGIN_PATH)
        return False

    def _is_authed(self, headers, pwd) -> bool:
        token = auth_token(pwd)
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == AUTH_COOKIE and (v == token or v == pwd):
                return True
        return False

    def serve_login(self, method, headers, body):
        ip = self.client_address[0]
        tracker = self.server.auth_tracker
        locked, remain, attempts = tracker.check(ip)

        if method == "POST":
            if locked:
                self._send_login_deny("密码错误次数过多，已锁定约 %d 分钟，请稍后再试" % (int(remain // 60) + 1), 429)
                return
            ctype = headers.get("content-type", "")
            input_pwd = ""
            if "json" in ctype:
                try:
                    input_pwd = json.loads(body or b"{}").get("password", "")
                except Exception:
                    input_pwd = ""
            else:
                try:
                    params = urllib.parse.parse_qs((body or b"").decode("utf-8", "replace"))
                    input_pwd = (params.get("password") or [""])[0]
                except Exception:
                    input_pwd = ""
            if input_pwd == self.server.gateway.get("access_password"):
                tracker.success(ip)
                token = auth_token(self.server.gateway.get("access_password"))
                self._send_login_ok(token, headers)
            else:
                locked_now, _, left = tracker.fail(ip)
                if locked_now:
                    self._send_login_deny("密码错误次数过多，已锁定 1 小时，请稍后再试", 429)
                else:
                    self._send_login_deny("密码错误，还可尝试 %d 次" % left, 400)
            return

        self._send_login_page()

    def _send_login_ok(self, token, headers):
        set_cookie = _make_cookie(token)
        accept = headers.get("accept", "")
        if "application/json" in accept:
            # JSON 登录同样下发 Set-Cookie，前端 fetch 后跳转 / 即可自动携带
            self._send_json(
                200,
                {"code": 0, "message": "success", "token": token, "redirect": "/"},
                extra_headers=[("Set-Cookie", set_cookie)],
            )
            return
        body = ("<html><body><script>location.href='/';</script></body></html>").encode("utf-8")
        self._write_raw(
            302,
            [("Location", "/"), ("Set-Cookie", set_cookie), ("Content-Length", str(len(body)))],
            body,
        )

    def _send_login_deny(self, message, status):
        self._send_json(status, {"code": status, "message": message})

    def _send_login_page(self):
        body = LOGIN_PAGE_HTML.encode("utf-8")
        self._write_raw(
            200,
            [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")],
            body,
        )

    # ---------------- 反代转发 ----------------

    def proxy(self, method, path, headers, body):
        internal_port = self.server.internal_port
        conn = http.client.HTTPConnection("127.0.0.1", internal_port, timeout=60)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", "127.0.0.1:%d" % internal_port)
            qw_token = None   # QW-019：X-Qwenpaw-Token -> Authorization 翻译
            qw_auth = None
            for k, v in headers.items():
                kl = k.lower()
                if kl in HOP_BY_HOP or kl == "host":
                    continue
                if kl in CLIENT_IP_HEADERS:
                    # QW-021：同 proxy_qwenpaw，剥离客户端 IP 头
                    continue
                if kl == "x-qwenpaw-token":
                    # QW-019：同 proxy_qwenpaw，网关模式下 Bearer 藏此头，上游翻译回标准头
                    qw_token = v
                    continue
                if kl == "authorization":
                    qw_auth = v
                    continue
                if kl == "origin":
                    conn.putheader("Origin", "http://127.0.0.1:%d" % internal_port)
                    continue
                if kl == "sec-fetch-site":
                    conn.putheader("Sec-Fetch-Site", "same-origin")
                    continue
                if kl == "content-length":
                    continue
                conn.putheader(k, v)
            if qw_token:
                conn.putheader("Authorization", "Bearer %s" % qw_token)
            elif qw_auth:
                conn.putheader("Authorization", qw_auth)
            if body:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body if body else None)

            resp = conn.getresponse()
            status, reason = resp.status, resp.reason
            rh = resp.getheaders()
            rh_dict = {k.lower(): v for k, v in rh}

            out = ["HTTP/1.1 %d %s" % (status, reason)]
            for k, v in rh:
                kl = k.lower()
                if kl in HOP_BY_HOP or kl == "content-length":
                    continue
                out.append("%s: %s" % (k, v))

            # WebSocket 升级 -> 双向裸转发
            if status == 101:
                out.append("Connection: Upgrade")
                self.wfile.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
                self.wfile.flush()
                self._tunnel(conn, resp)
                return

            has_cl = "content-length" in rh_dict
            ct = rh_dict.get("content-type", "")
            is_stream = (not has_cl) or ("text/event-stream" in ct)

            if is_stream:
                # SSE / 无长度响应 -> chunked 流式转发
                out.append("Transfer-Encoding: chunked")
                out.append("Connection: close")
                self.wfile.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
                self.wfile.flush()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(("%x\r\n" % len(chunk)).encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                payload = resp.read()
                out.append("Content-Length: %d" % len(payload))
                out.append("Connection: close")
                self.wfile.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + payload)
                self.wfile.flush()
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _tunnel(self, conn, resp):
        """WebSocket 升级后双向透传"""
        self._tunneled = True
        backend = conn.sock

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except Exception:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        t1 = threading.Thread(target=pump, args=(self.request, backend), daemon=True)
        t2 = threading.Thread(target=pump, args=(backend, self.request), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    # ---------------- 基础写响应 ----------------

    def _write_raw(self, status, headers, body: bytes):
        lines = ["HTTP/1.1 %d %s" % (status, _HTTP_REASONS.get(status, ""))]
        for k, v in headers:
            lines.append("%s: %s" % (k, v))
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        try:
            self.wfile.write(head + body)
            self.wfile.flush()
        except Exception:
            pass

    def _send_redirect(self, location):
        body = ("<html><body><a href='%s'>继续</a></body></html>" % location).encode("utf-8")
        self._write_raw(
            302,
            [("Location", location), ("Content-Length", str(len(body)))],
            body,
        )

    def _send_json(self, status, data, extra_headers=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        self._write_raw(status, headers, body)


_HTTP_REASONS = {
    200: "OK", 302: "Found", 400: "Bad Request", 401: "Unauthorized",
    403: "Forbidden", 404: "Not Found", 429: "Too Many Requests", 500: "Internal Server Error",
}


def _make_cookie(token: str) -> str:
    import datetime as _dt
    exp = _dt.datetime.utcnow() + _dt.timedelta(days=30)
    return (
        "%s=%s; Path=/; Max-Age=2592000; Expires=%s; HttpOnly; SameSite=Lax"
        % (AUTH_COOKIE, token, exp.strftime("%a, %d %b %Y %H:%M:%S GMT"))
    )


def main():
    parser = argparse.ArgumentParser(description="QwenPaw 飞牛控制台网关")
    parser.add_argument("--socket", type=str, required=True, help="Unix Domain Socket 监听路径")
    parser.add_argument("--prefix", type=str, required=True, help="飞牛网关路由前缀")
    parser.add_argument("--www-dir", type=str, default="", help="控制台静态文件目录（默认脚本同级的 www）")
    parser.add_argument("--port", type=str, default="2277", help="QwenPaw WebUI 端口")
    parser.add_argument("--log-file", type=str, default="", help="QwenPaw 运行日志路径")
    parser.add_argument("--gateway-log", type=str, default="", help="网关自身日志路径")
    parser.add_argument("--pid-file", type=str, default="", help="PID 文件路径")
    parser.add_argument("--venv", type=str, default="", help="Python 虚拟环境目录")
    parser.add_argument("--data-dir", type=str, default="", help="HOME 数据目录")
    parser.add_argument("--listen", type=str, default="", help="(兼容旧参数，已弃用)")
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    www_dir = args.www_dir or os.path.join(script_dir, "www")

    cfg = {
        "port": args.port,
        "log_file": args.log_file,
        "gateway_log": args.gateway_log,
        "pid_file": args.pid_file,
        "venv": args.venv,
        "data_dir": args.data_dir,
    }

    def cleanup():
        if os.path.exists(args.socket):
            try:
                os.unlink(args.socket)
            except Exception:
                pass

    def sig_handler(*_):
        sys.exit(0)

    import atexit
    atexit.register(cleanup)
    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    server = ThreadingUnixHTTPServer(args.socket, args.prefix, www_dir, cfg)
    server.start_proxy()
    logger.info(f"控制台网关已启动: [{args.socket}] 前缀={args.prefix} 静态目录={www_dir}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop_proxy()
        cleanup()
        logger.info("控制台网关已停止并清理套接字")


if __name__ == "__main__":
    main()
