import requests
import configparser
import logging
import time
import os
import sys
import winreg
from threading import Thread, Event
from urllib.parse import quote
from requests.exceptions import ConnectionError, Timeout, RequestException
from flask import Flask, render_template, request, jsonify
from io import StringIO
from pystray import Icon, MenuItem as item
from PIL import Image
from logging.handlers import RotatingFileHandler
import psutil


flask_stop_event = Event()

base_path = (
    sys._MEIPASS
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)


def is_already_running():
    """检查程序是否已经运行"""
    current_pid = os.getpid()
    current_process_name = ""

    if getattr(sys, "frozen", False):
        current_process_name = os.path.basename(sys.executable)
    else:
        return False

    count = 0
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if proc.info["name"] == current_process_name:
                count += 1
                if count > 2:
                    return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return False


if is_already_running():
    print("程序已经在运行中！")
    sys.exit(1)

app = Flask(
    __name__,
    template_folder=os.path.join(base_path, "templates"),
    static_folder=os.path.join(base_path, "static"),
)

config_path = os.path.join(base_path, "config.ini")

config = configparser.ConfigParser()
log_buffer = StringIO()
is_running = True
last_config_mtime = 0
MAX_LOG_BUFFER_SIZE = 1024 * 1024

logging.getLogger("werkzeug").setLevel(logging.WARNING)


def load_config():
    """加载配置文件"""
    global config
    config.read(config_path, encoding="utf-8")
    return config


def init_config_vars():
    """初始化配置变量"""
    global USERNAME, PASSWORD, CHECK_INTERVAL, DETECT_URL, LOGIN_BASE_URL
    global NOT_LOGGED_FLAG, LOGGED_SUCCESS_FLAG, LOGIN_SUCCESS_FLAG, AUTOSTART

    USERNAME = config["CAMPUS_NET"]["USERNAME"]
    PASSWORD = config["CAMPUS_NET"]["PASSWORD"]
    CHECK_INTERVAL = int(config["CAMPUS_NET"]["CHECK_INTERVAL"])
    DETECT_URL = config["CAMPUS_NET"]["DETECT_URL"]
    LOGIN_BASE_URL = config["CAMPUS_NET"]["LOGIN_BASE_URL"]

    NOT_LOGGED_FLAG = config["DETECT_FLAG"]["NOT_LOGGED"]
    LOGGED_SUCCESS_FLAG = config["DETECT_FLAG"]["LOGGED_SUCCESS"]
    LOGIN_SUCCESS_FLAG = config["DETECT_FLAG"]["LOGIN_SUCCESS"]

    AUTOSTART = config.getboolean("SYSTEM", "AUTOSTART")


def reload_config_if_needed():
    """如果配置文件有更新则重新加载"""
    global last_config_mtime

    try:
        current_mtime = os.path.getmtime(config_path)
        if current_mtime != last_config_mtime:
            load_config()
            init_config_vars()
            last_config_mtime = current_mtime
            logger.info("配置文件已更新，重新加载")
            return True
    except Exception as e:
        logger.warning(f"检查配置文件修改时间失败: {str(e)}")
    return False


load_config()
init_config_vars()

log_file = config["CAMPUS_NET"]["LOG_FILE"]
LOG_FILE = os.path.join(base_path, log_file)


class WebLogHandler(logging.Handler):
    """自定义日志处理器，限制缓冲区大小"""

    def emit(self, record):
        msg = self.format(record) + "\n"
        current_size = log_buffer.tell()
        if current_size + len(msg) > MAX_LOG_BUFFER_SIZE:
            log_buffer.seek(0)
            content = log_buffer.read()
            new_content = content[-512000:]
            log_buffer.seek(0)
            log_buffer.truncate()
            log_buffer.write(new_content)
        log_buffer.write(msg)
        log_buffer.seek(0, 2)


file_handler = RotatingFileHandler(
    LOG_FILE,
    encoding="utf-8",
    maxBytes=5 * 1024 * 1024,
    backupCount=3,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        file_handler,
        WebLogHandler(),
    ],
)

logger = logging.getLogger(__name__)


def create_session():
    """创建HTTP会话（保持Cookie）"""
    session = requests.Session()
    session.timeout = 5
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36"
        }
    )
    return session


def check_login_status(session):
    """检测登录状态：返回True（已登录）/False（未登录）"""
    try:
        response = session.get(DETECT_URL)
        response.encoding = "utf-8"
        html = response.text

        if NOT_LOGGED_FLAG in html:
            logger.info("当前状态：未登录")
            return False
        elif LOGGED_SUCCESS_FLAG in html:
            logger.info("当前状态：已登录")
            return True
        else:
            logger.warning(f"状态检测异常，响应片段：{html[:100]}")
            return False

    except ConnectionError:
        logger.error("状态检测失败：无法连接服务器（可能断网）")
        return False
    except Timeout:
        logger.error("状态检测失败：请求超时")
        return False
    except RequestException as e:
        logger.error(f"状态检测异常：{str(e)}")
        return False


def login(session):
    """执行登录：返回登录结果"""
    try:
        encoded_username = quote(USERNAME)
        login_url = (
            f"{LOGIN_BASE_URL}?user_account={encoded_username}&user_password={PASSWORD}"
        )

        logger.info(f"使用url: {login_url}")
        response = session.get(login_url)
        response.encoding = "utf-8"
        result = response.text

        if LOGIN_SUCCESS_FLAG in result:
            logger.info(f"登录成功！账号：{USERNAME[:6]}****")
            return True
        elif "密码错误" in result or "账号错误" in result:
            logger.error(f"登录失败：账号或密码错误（账号：{USERNAME[:6]}****）")
            return False
        else:
            logger.error(f"登录异常，响应片段：{result[:100]}")
            return False

    except ConnectionError:
        logger.error("登录失败：无法连接登录接口")
        return False
    except Timeout:
        logger.error("登录失败：请求超时")
        return False
    except RequestException as e:
        logger.error(f"登录异常：{str(e)}")
        return False


def set_autostart(enable):
    """设置开机自启状态"""
    try:
        app_name = "CampusNetAutoLogin"
        if getattr(sys, "frozen", False):
            app_path = sys.executable
        else:
            app_path = os.path.abspath(__file__)

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        )

        if enable:
            winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, app_path)
            logger.info("已开启开机自启")
        else:
            try:
                winreg.DeleteValue(key, app_name)
                logger.info("已关闭开机自启")
            except FileNotFoundError:
                pass

        winreg.CloseKey(key)
        return True
    except Exception as e:
        logger.error(f"设置开机自启失败: {str(e)}")
        return False


def init_system_config():
    """初始化系统配置"""
    if not config.has_section("SYSTEM"):
        config.add_section("SYSTEM")

    if not config.has_option("SYSTEM", "AUTOSTART"):
        config.set("SYSTEM", "AUTOSTART", "True")
        with open(config_path, "w", encoding="utf-8") as f:
            config.write(f)
        set_autostart(True)
    else:
        set_autostart(config.getboolean("SYSTEM", "AUTOSTART"))


init_system_config()


def main_loop():
    """主循环，在独立线程中运行"""
    global is_running

    logger.info("=" * 50)
    logger.info("校园网自动登录程序启动")
    logger.info(
        f"检测间隔：{CHECK_INTERVAL}秒 | 账号：{USERNAME[:6]}**** | 开机自启：{'开启' if AUTOSTART else '关闭'}"
    )
    logger.info("=" * 50)

    session = create_session()
    session_last_used = time.time()

    while is_running:
        if time.time() - session_last_used > 1800:
            session = create_session()
            session_last_used = time.time()
            logger.info("会话已重置，避免连接失效")

        reload_config_if_needed()

        if not check_login_status(session):
            logger.info("开始自动登录...")
            login(session)
        time.sleep(CHECK_INTERVAL)

        session_last_used = time.time()


@app.route("/")
def index():
    """前端页面"""
    return render_template("index.html")


@app.route("/get_config")
def get_config():
    """获取当前配置"""
    load_config()
    init_config_vars()
    return jsonify(
        {
            "username": config["CAMPUS_NET"]["USERNAME"],
            "password": config["CAMPUS_NET"]["PASSWORD"],
            "check_interval": config["CAMPUS_NET"]["CHECK_INTERVAL"],
            "detect_url": config["CAMPUS_NET"]["DETECT_URL"],
            "login_base_url": config["CAMPUS_NET"]["LOGIN_BASE_URL"],
            "not_logged_flag": config["DETECT_FLAG"]["NOT_LOGGED"],
            "logged_success_flag": config["DETECT_FLAG"]["LOGGED_SUCCESS"],
            "login_success_flag": config["DETECT_FLAG"]["LOGIN_SUCCESS"],
            "autostart": config.getboolean("SYSTEM", "AUTOSTART"),
        }
    )


@app.route("/clear_logs")
def clear_logs():
    """清空日志缓冲区和日志文件"""
    try:
        log_buffer.seek(0)
        log_buffer.truncate()
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.truncate()
        logger.info("日志已清空")
        return jsonify({"status": "success", "message": "日志清空成功"})
    except Exception as e:
        logger.error(f"清空日志失败: {str(e)}")
        return jsonify({"status": "error", "message": f"清空失败: {str(e)}"})


@app.route("/save_config", methods=["POST"])
def save_config():
    """保存配置"""
    try:
        data = request.json

        old_autostart = config.getboolean("SYSTEM", "AUTOSTART", fallback=False)

        config["CAMPUS_NET"].update(
            {
                "USERNAME": data["username"],
                "PASSWORD": data["password"],
                "CHECK_INTERVAL": str(data["check_interval"]),
                "DETECT_URL": data["detect_url"],
                "LOGIN_BASE_URL": data["login_base_url"],
            }
        )

        config["DETECT_FLAG"].update(
            {
                "NOT_LOGGED": data["not_logged_flag"],
                "LOGGED_SUCCESS": data["logged_success_flag"],
                "LOGIN_SUCCESS": data["login_success_flag"],
            }
        )

        new_autostart = data.get("autostart", True)
        config["SYSTEM"]["AUTOSTART"] = str(new_autostart).lower()

        if old_autostart != new_autostart:
            set_autostart(new_autostart)

        with open(config_path, "w", encoding="utf-8") as f:
            config.write(f)

        logger.info("配置已更新")
        return jsonify({"status": "success", "message": "配置保存成功"})
    except Exception as e:
        logger.error(f"保存配置失败: {str(e)}")
        return jsonify({"status": "error", "message": f"保存失败: {str(e)}"})


@app.route("/get_logs")
def get_logs():
    """获取日志内容"""
    log_buffer.seek(0)
    logs = log_buffer.read()
    return jsonify({"logs": logs})


@app.route("/get_status")
def get_status():
    """获取程序状态"""
    session = create_session()
    status = check_login_status(session)
    return jsonify(
        {
            "running": is_running,
            "login_status": status,
            "check_interval": CHECK_INTERVAL,
            "username": USERNAME[:6] + "****",
            "autostart": AUTOSTART,
        }
    )


@app.route("/shutdown", methods=["POST"])
def shutdown():
    """关闭程序"""
    try:

        def shutdown_server():
            global is_running
            is_running = False
            flask_stop_event.set()
            logger.info("程序正在关闭...")

        # 在新线程中关闭服务器，避免self-referencing
        Thread(target=shutdown_server).start()

        return jsonify({"status": "success", "message": "程序正在退出..."})
    except Exception as e:
        logger.error(f"关闭程序时出错: {str(e)}")
        return jsonify({"status": "error", "message": f"关闭失败: {str(e)}"})


def show_web_interface():
    """打开浏览器显示Web界面"""
    import webbrowser

    webbrowser.open("http://127.0.0.1:5000")


def stop_program(icon, item):
    """停止程序并退出"""
    global is_running
    is_running = False
    flask_stop_event.set()
    icon.stop()
    logger.info("程序已退出")


def create_tray_icon():
    """创建系统托盘图标和菜单"""
    icon_path = os.path.join(base_path, "static", "icon.ico")
    try:
        image = Image.open(icon_path)
    except:
        image = Image.new("RGB", (64, 64), color="blue")

    menu = (item("显示界面", show_web_interface), item("退出程序", stop_program))

    icon = Icon("校园网自动登录", image, "校园网自动登录", menu)
    return icon


def run_flask():
    """在线程中启动Flask服务"""
    from werkzeug.serving import make_server

    class FlaskServer:
        def __init__(self, app):
            self.server = make_server("0.0.0.0", 5000, app)
            self.ctx = app.app_context()
            self.ctx.push()

        def run(self):
            self.server.serve_forever()

        def shutdown(self):
            self.server.shutdown()

    server = FlaskServer(app)
    flask_thread = Thread(target=server.run, daemon=True)
    flask_thread.start()
    flask_stop_event.wait()
    server.shutdown()
    flask_thread.join()


if __name__ == "__main__":
    try:
        main_thread = Thread(target=main_loop, daemon=True)
        main_thread.start()

        flask_thread = Thread(target=run_flask, daemon=True)
        flask_thread.start()

        show_web_interface()

        logger.info("程序已最小化到系统托盘，右键图标可操作")
        tray_icon = create_tray_icon()
        tray_icon.run()

        main_thread.join()
        flask_thread.join()

    except Exception as e:
        logger.critical(f"程序启动失败：{str(e)}", exc_info=True)
