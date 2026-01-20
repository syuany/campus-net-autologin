import tkinter as tk
from tkinter import ttk, messagebox
import configparser
import time
import os
import sys
import winreg
import threading
import queue
import requests
import subprocess
import socket
import ctypes
import re
import logging
from datetime import datetime
import shutil
from urllib.parse import quote
from pystray import Icon, MenuItem as item
from PIL import Image, ImageDraw
from pynput import keyboard

# --- 1. 单实例锁 ---
INSTANCE_PORT = 54321
instance_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    instance_socket.bind(("127.0.0.1", INSTANCE_PORT))
except socket.error:
    messagebox.showerror("提示", "程序已经在运行中！\n请检查系统托盘。")
    sys.exit(1)


# --- 2. 基础配置与路径 ---
def init_paths():
    if getattr(sys, "frozen", False):
        resource_path = sys._MEIPASS
        root_path = os.path.dirname(sys.executable)
    else:
        resource_path = os.path.dirname(os.path.abspath(__file__))
        root_path = resource_path

    # 创建日志目录
    log_dir = os.path.join(root_path, "logs")
    os.makedirs(log_dir, exist_ok=True)

    return resource_path, root_path


RESOURCE_PATH, ROOT_PATH = init_paths()
CONFIG_PATH = os.path.join(ROOT_PATH, "config.ini")

# --- 日志配置 ---
LOG_FILE_PATH = os.path.join(ROOT_PATH, "logs", "app.log")
MAX_LOG_LINES = 1000  # 显示的最大行数

# 配置日志记录器
os.makedirs(os.path.dirname(LOG_FILE_PATH), exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE_PATH, encoding="utf-8"),
        # logging.StreamHandler(),  # 保留控制台输出
    ],
)

log_queue = queue.Queue()


# --- 3. 核心业务逻辑 ---
class LoginCore:
    def __init__(self):
        self.config = configparser.ConfigParser()
        self.load_config()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"
            }
        )
        self.reconnect_count = 0
        self.monitoring = True

    def ensure_config_exists(self):
        default_conf = {
            "CAMPUS_NET": {
                "USERNAME": "",
                "PASSWORD": "",
                "CHECK_INTERVAL": "30",
                "DETECT_URL": "http://www.baidu.com",
                "LOGIN_BASE_URL": "http://172.16.0.3:801/eportal/portal/login",
            },
            "DETECT_FLAG": {
                "NOT_LOGGED": "Dr.COM",
                "LOGGED_SUCCESS": "注销",
                "LOGIN_SUCCESS": "success",
            },
            "SYSTEM": {"AUTOSTART": "False"},
            "HOTKEY": {"COMBINATION": "Alt+`"},
        }

        if not os.path.exists(CONFIG_PATH):
            self.config.read_dict(default_conf)
            try:
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    self.config.write(f)
            except Exception as e:
                self.log_message(f"ERROR: 初始化配置失败: {e}")
        else:
            self.config.read(CONFIG_PATH, encoding="utf-8")
            changed = False
            for section, options in default_conf.items():
                if section not in self.config:
                    self.config.add_section(section)
                    changed = True
                for key, val in options.items():
                    if key not in self.config[section]:
                        self.config[section][key] = val
                        changed = True
            if changed:
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    self.config.write(f)

    def load_config(self):
        self.ensure_config_exists()
        self.config.read(CONFIG_PATH, encoding="utf-8")

    def save_config(self, data):
        try:
            self.config["CAMPUS_NET"]["USERNAME"] = data["username"]
            self.config["CAMPUS_NET"]["PASSWORD"] = data["password"]
            self.config["CAMPUS_NET"]["CHECK_INTERVAL"] = str(data["interval"])
            self.config["SYSTEM"]["AUTOSTART"] = str(data["autostart"])
            self.config["HOTKEY"]["COMBINATION"] = data["hotkey_str"]

            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                self.config.write(f)
            self.set_autostart(data["autostart"])
            self.log_message("INFO: 配置已保存")
            return True
        except Exception as e:
            self.log_message(f"ERROR: 保存失败: {e}")
            return False

    def set_autostart(self, enable):
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_SET_VALUE,
            )
            app_path = (
                sys.executable
                if getattr(sys, "frozen", False)
                else os.path.abspath(__file__)
            )
            if enable:
                winreg.SetValueEx(key, "CampusNetAutoLogin", 0, winreg.REG_SZ, app_path)
            else:
                try:
                    winreg.DeleteValue(key, "CampusNetAutoLogin")
                except FileNotFoundError:
                    pass
            winreg.CloseKey(key)
        except Exception as e:
            self.log_message(f"ERROR: 注册表操作失败: {e}")

    def get_wifi_interface_name(self):
        try:
            cmd = "netsh interface show interface"
            result = subprocess.run(
                cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            try:
                output = result.stdout.decode("gbk")
            except:
                output = result.stdout.decode("utf-8", errors="ignore")

            lines = output.split("\n")
            for line in lines:
                if "Wi-Fi" in line or "WLAN" in line or "无线" in line:
                    match = re.search(r"\s+([^\s]+)$", line.strip())
                    if match:
                        return match.group(1)
            return None
        except:
            return None

    def restart_wifi_adapter(self):
        self.log_message("INFO: 正在准备重启网卡脚本...")
        target_name = self.get_wifi_interface_name()

        cmds = []
        cmds.append("@echo off")
        cmds.append("echo [CampusNet] 正在执行网卡重置...")
        if target_name:
            cmds.append(f'netsh interface set interface "{target_name}" admin=disable')
        else:
            cmds.append('netsh interface set interface "Wi-Fi" admin=disable')
        cmds.append("timeout /t 3 /nobreak")
        if target_name:
            cmds.append(f'netsh interface set interface "{target_name}" admin=enable')
        else:
            cmds.append('netsh interface set interface "Wi-Fi" admin=enable')
        cmds.append("timeout /t 4")
        cmds.append("exit")
        cmd_str = " & ".join(cmds)

        try:
            ret = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", "cmd.exe", f'/c "{cmd_str}"', None, 1
            )
            if ret > 32:
                self.log_message("SUCCESS: 已申请管理员权限执行重启")
            else:
                self.log_message(f"ERROR: 权限请求被取消")
        except Exception as e:
            self.log_message(f"ERROR: 无法执行: {e}")

    def check_status(self):
        try:
            url = self.config["CAMPUS_NET"].get("DETECT_URL", "http://www.baidu.com")
            not_logged = self.config["DETECT_FLAG"].get("NOT_LOGGED", "Dr.COM")
            resp = self.session.get(url, timeout=5)
            resp.encoding = "utf-8"
            if not_logged in resp.text:
                return False, "未登录"
            return True, "已在线"
        except Exception as e:
            return False, "连接异常"

    def login(self):
        try:
            user = self.config["CAMPUS_NET"]["USERNAME"]
            pwd = self.config["CAMPUS_NET"]["PASSWORD"]
            base_url = self.config["CAMPUS_NET"]["LOGIN_BASE_URL"]
            success_flag = self.config["DETECT_FLAG"].get("LOGIN_SUCCESS", "success")

            if not user:
                self.log_message("WARNING: 未配置账号，跳过登录")
                return False

            url = f"{base_url}?user_account={quote(user)}&user_password={pwd}"
            self.log_message(f"INFO: 发起登录请求: {user[:3]}***")

            resp = self.session.get(url, timeout=10)
            resp.encoding = "utf-8"

            if success_flag in resp.text:
                self.reconnect_count += 1
                self.log_message(
                    f"SUCCESS: 登录成功! (累计重连: {self.reconnect_count}次)"
                )
                return True
            else:
                self.log_message(f"ERROR: 登录未确认成功")
                return False
        except Exception as e:
            self.log_message(f"ERROR: 登录请求异常: {e}")
            return False

    def log_message(self, message):
        """记录日志消息"""
        # 添加时间戳
        time_str = datetime.now().strftime("%H:%M:%S")
        formatted_msg = f"{time_str} - {message}"

        # 添加到队列
        log_queue.put(formatted_msg)

        # 同时写入日志文件
        level = "INFO"
        if "ERROR" in message:
            level = "ERROR"
        elif "SUCCESS" in message:
            level = "SUCCESS"
        elif "WARNING" in message:
            level = "WARNING"

        logger_method = getattr(logging, level.lower(), logging.info)
        logger_method(message.replace(f"{level}:", "").strip())

    def get_log_file_size(self):
        """获取日志文件大小"""
        try:
            size = os.path.getsize(LOG_FILE_PATH)
            return self.format_bytes(size)
        except FileNotFoundError:
            return "0 B"

    def clear_log_file(self):
        """清空日志文件"""
        try:
            with open(LOG_FILE_PATH, "w", encoding="utf-8") as f:
                f.truncate(0)
            return True
        except Exception as e:
            return False

    def backup_and_clear_log(self):
        """备份并清空日志文件"""
        try:
            backup_path = (
                LOG_FILE_PATH + f".backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            )
            shutil.copy2(LOG_FILE_PATH, backup_path)
            with open(LOG_FILE_PATH, "w", encoding="utf-8") as f:
                f.truncate(0)
            return True, backup_path
        except Exception as e:
            return False, str(e)

    def format_bytes(self, bytes_value):
        """格式化字节大小显示"""
        for unit in ["B", "KB", "MB", "GB"]:
            if bytes_value < 1024.0:
                return f"{bytes_value:.2f} {unit}"
            bytes_value /= 1024.0
        return f"{bytes_value:.2f} TB"


core = LoginCore()


# --- 4. 自定义控件：快捷键录制框 (修正版) ---
class HotkeyRecorder(ttk.Entry):
    def __init__(self, master=None, **kwargs):
        super().__init__(master, **kwargs)
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        self.bind("<KeyPress>", self._on_key_press)
        self.bind("<KeyRelease>", self._on_key_release)

        self.current_keys = set()
        self.last_valid_hotkey = ""
        self.recording = False

    def set_hotkey(self, hotkey_str):
        self.last_valid_hotkey = hotkey_str
        self.delete(0, tk.END)
        self.insert(0, hotkey_str)

    def get_hotkey(self):
        return self.get()

    def _on_focus_in(self, event):
        self.recording = True
        self.current_keys.clear()
        self.delete(0, tk.END)
        self.insert(0, "请按下组合键...")
        self.config(foreground="gray")

    def _on_focus_out(self, event):
        self.recording = False
        current_text = self.get()
        if current_text == "请按下组合键..." or current_text.strip() == "":
            self.delete(0, tk.END)
            self.insert(0, self.last_valid_hotkey)
        else:
            self.last_valid_hotkey = current_text
        self.config(foreground="black")

    def _on_key_press(self, event):
        if not self.recording:
            return "break"

        key = event.keysym

        modifiers_map = {
            "Control_L": "Ctrl",
            "Control_R": "Ctrl",
            "Alt_L": "Alt",
            "Alt_R": "Alt",
            "Shift_L": "Shift",
            "Shift_R": "Shift",
            "Win_L": "Win",
            "Win_R": "Win",
        }

        # 修正：增加 grave 到 ` 的映射
        special_keys_map = {
            "grave": "`",
            "asciitilde": "`",  # 修正 grave 显示
            "quoteleft": "`",
            "quoteright": "'",
            "apostrophe": "'",
            "minus": "-",
            "equal": "=",
            "bracketleft": "[",
            "bracketright": "]",
            "semicolon": ";",
            "period": ".",
            "comma": ",",
            "slash": "/",
            "backslash": "\\",
            "Return": "Enter",
            "space": "Space",
            "Tab": "Tab",
            "Escape": "Esc",
        }

        is_mod = key in modifiers_map

        if is_mod:
            mod_name = modifiers_map[key]
            self.current_keys.add(mod_name)
        else:
            # 普通按键
            if key in special_keys_map:
                key_name = special_keys_map[key]
            elif len(key) == 1:
                key_name = key.upper()
            else:
                key_name = key

            # 清理：只保留修饰键 + 当前功能键
            self.current_keys = {
                k for k in self.current_keys if k in ["Ctrl", "Alt", "Shift", "Win"]
            }
            self.current_keys.add(key_name)

        # 排序: Ctrl -> Alt -> Shift -> Key
        sorted_keys = []
        for mod in ["Ctrl", "Alt", "Shift", "Win"]:
            if mod in self.current_keys:
                sorted_keys.append(mod)

        for k in self.current_keys:
            if k not in ["Ctrl", "Alt", "Shift", "Win"]:
                sorted_keys.append(k)

        combo_str = "+".join(sorted_keys)

        self.config(foreground="black")
        self.delete(0, tk.END)
        self.insert(0, combo_str)

        return "break"

    def _on_key_release(self, event):
        return "break"


# --- 5. GUI 界面 ---
class AppGUI:
    def __init__(self, root, tray_controller, hotkey_mgr):
        self.root = root
        self.tray = tray_controller
        self.hotkey_mgr = hotkey_mgr

        self.root.title("校园网自动登录 v0.7")
        self.root.geometry("480x580")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        x = int((screen_width / 2) - (480 / 2))
        y = int((screen_height / 2) - (580 / 2))
        self.root.geometry(f"480x580+{x}+{y}")

        self.app_running = True
        self.wifi_restarting = False

        self.setup_ui()
        self.update_log_loop()

        self.logic_thread = threading.Thread(target=self.background_loop, daemon=True)
        self.logic_thread.start()

    def setup_ui(self):
        style = ttk.Style()
        style.theme_use("vista")
        style.configure("Status.TLabel", font=("微软雅黑", 11, "bold"))

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=10)

        self.tab_monitor = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_monitor, text="  运行监控  ")
        self.build_monitor_tab()

        self.tab_settings = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_settings, text="  参数设置  ")
        self.build_settings_tab()

        self.load_settings_to_ui()

    def build_monitor_tab(self):
        f_status = ttk.LabelFrame(self.tab_monitor, text=" 当前状态 ", padding=15)
        f_status.pack(fill="x", padx=10, pady=10)

        self.lbl_run_status = ttk.Label(
            f_status, text="● 自动监控中", foreground="green", style="Status.TLabel"
        )
        self.lbl_run_status.pack(side="top", pady=5)

        self.lbl_stats = ttk.Label(
            f_status, text="检测结果: 未知 | 累计重连: 0 次", font=("Consolas", 9)
        )
        self.lbl_stats.pack(side="top", pady=5)

        f_ctrl = ttk.Frame(self.tab_monitor)
        f_ctrl.pack(fill="x", padx=10, pady=5)

        btn_opts = {"fill": "x", "side": "left", "expand": True, "padx": 2}
        ttk.Button(f_ctrl, text="▶ 启动", command=self.start_monitoring).pack(
            **btn_opts
        )
        ttk.Button(f_ctrl, text="⏸ 暂停", command=self.stop_monitoring).pack(**btn_opts)
        ttk.Button(f_ctrl, text="⚡ 检测", command=self.on_manual_check).pack(
            **btn_opts
        )

        # 替换原来的单个按钮布局为框架内左右排列
        button_frame = ttk.Frame(self.tab_monitor)
        button_frame.pack(fill="x", padx=12, pady=5)

        ttk.Button(
            button_frame, text="🛠 重启网卡 (Admin)", command=self.on_reset_wifi
        ).pack(side="left", fill="x", expand=True, padx=(0, 2))

        ttk.Button(button_frame, text="❌ 退出程序", command=self.on_exit_app).pack(
            side="left", fill="x", expand=True, padx=(2, 0)
        )

        f_log = ttk.LabelFrame(self.tab_monitor, text=" 运行日志 ", padding=5)
        f_log.pack(fill="both", expand=True, padx=10, pady=(5, 10))

        self.txt_log = tk.Text(
            f_log,
            height=10,
            state="disabled",
            font=("Consolas", 9),
            wrap="word",
            bg="#fdfdfd",
        )
        self.scrollbar = ttk.Scrollbar(f_log, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=self.scrollbar.set)

        self.txt_log.tag_config("INFO", foreground="black")
        self.txt_log.tag_config("ERROR", foreground="red")
        self.txt_log.tag_config(
            "SUCCESS", foreground="green", font=("Consolas", 9, "bold")
        )
        self.txt_log.tag_config("WARNING", foreground="#FF8C00")

        self.scrollbar.pack(side="right", fill="y")
        self.txt_log.pack(side="left", fill="both", expand=True)

    def build_settings_tab(self):
        container = ttk.Frame(self.tab_settings, padding=20)
        container.pack(fill="both", expand=True)
        grid_kws = {"sticky": "w", "pady": 10}

        # --- 账号设置 ---
        f_account = ttk.LabelFrame(container, text=" 校园网账号 ", padding=15)
        f_account.pack(fill="x", pady=(0, 15))

        ttk.Label(f_account, text="用户名:").grid(row=0, column=0, **grid_kws)
        self.entry_user = ttk.Entry(f_account, width=25)
        self.entry_user.grid(row=0, column=1, padx=5, sticky="e")

        ttk.Label(f_account, text="密   码:").grid(row=1, column=0, **grid_kws)
        self.entry_pwd = ttk.Entry(f_account, show="*", width=25)
        self.entry_pwd.grid(row=1, column=1, padx=5, sticky="e")

        # --- 系统设置 ---
        f_sys = ttk.LabelFrame(container, text=" 系统设置 ", padding=15)
        f_sys.pack(fill="x")

        # 快捷键录制
        ttk.Label(f_sys, text="全局快捷键 (显/隐):").grid(row=0, column=0, **grid_kws)

        self.hotkey_entry = HotkeyRecorder(f_sys, width=20)
        self.hotkey_entry.grid(row=0, column=1, padx=5, sticky="w")
        ttk.Label(f_sys, text="(点击并按下键盘)").grid(
            row=0, column=2, padx=5, sticky="w"
        )

        ttk.Label(f_sys, text="检测间隔(秒):").grid(row=1, column=0, **grid_kws)
        self.spin_interval = ttk.Spinbox(f_sys, from_=5, to=3600, width=10)
        self.spin_interval.grid(row=1, column=1, sticky="w", padx=5)

        self.var_autostart = tk.BooleanVar()
        ttk.Checkbutton(f_sys, text="开机自动启动", variable=self.var_autostart).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=5
        )

        # --- 日志管理 ---
        f_log_manage = ttk.LabelFrame(container, text=" 日志管理 ", padding=15)
        f_log_manage.pack(fill="x", pady=(15, 15))

        # 显示日志文件大小
        self.lbl_log_size = ttk.Label(f_log_manage, text="日志大小: --")
        self.lbl_log_size.grid(row=0, column=0, sticky="w", pady=5)

        # 更新日志大小按钮
        ttk.Button(
            f_log_manage, text="🔄 更新大小", command=self.update_log_size_display
        ).grid(row=0, column=1, padx=10, sticky="w")

        # 清空日志按钮
        ttk.Button(f_log_manage, text="🗑 清空日志", command=self.clear_log_file).grid(
            row=0, column=2, padx=5, sticky="w"
        )

        ttk.Button(
            container, text="💾 保存并应用配置", command=self.save_settings
        ).pack(fill="x", pady=20)

        # 初始化时更新日志大小显示
        self.update_log_size_display()

    def load_settings_to_ui(self):
        core.load_config()
        self.entry_user.delete(0, "end")
        self.entry_user.insert(0, core.config["CAMPUS_NET"].get("USERNAME", ""))
        self.entry_pwd.delete(0, "end")
        self.entry_pwd.insert(0, core.config["CAMPUS_NET"].get("PASSWORD", ""))
        self.spin_interval.set(core.config["CAMPUS_NET"].get("CHECK_INTERVAL", "30"))
        self.var_autostart.set(core.config["SYSTEM"].getboolean("AUTOSTART", False))

        # 加载快捷键字符串
        hk_str = core.config["HOTKEY"].get("COMBINATION", "Alt+`")
        self.hotkey_entry.set_hotkey(hk_str)

    def save_settings(self):
        hotkey_str = self.hotkey_entry.get_hotkey()

        if not hotkey_str or hotkey_str == "请按下组合键...":
            messagebox.showwarning("提示", "快捷键无效")
            return

        data = {
            "username": self.entry_user.get().strip(),
            "password": self.entry_pwd.get().strip(),
            "interval": self.spin_interval.get(),
            "autostart": self.var_autostart.get(),
            "hotkey_str": hotkey_str,
        }

        if core.save_config(data):
            self.hotkey_mgr.update_hotkey(hotkey_str)
            # messagebox.showinfo("成功", "配置已保存，快捷键已更新。")

    # --- 逻辑控制 ---
    def start_monitoring(self):
        if self.wifi_restarting:
            return
        core.monitoring = True
        self.lbl_run_status.config(text="● 自动监控中", foreground="green")
        core.log_message("INFO: 监控已恢复")

    def stop_monitoring(self):
        if self.wifi_restarting:
            return
        core.monitoring = False
        self.lbl_run_status.config(text="● 已暂停监控", foreground="red")
        self.tray.update_icon_color("grey")
        core.log_message("INFO: 监控已暂停")

    def on_reset_wifi(self):
        if messagebox.askyesno("确认重启", "将重置网卡，界面将暂时冻结。是否继续？"):
            self.wifi_restarting = True
            was_monitoring = core.monitoring
            if core.monitoring:
                core.monitoring = False
                self.lbl_run_status.config(text="● 网卡重启中", foreground="orange")

            threading.Thread(
                target=self.restart_wifi_with_restore,
                args=(was_monitoring,),
                daemon=True,
            ).start()

    def restart_wifi_with_restore(self, previous_state):
        core.restart_wifi_adapter()
        time.sleep(8)
        self.wifi_restarting = False
        core.monitoring = previous_state
        if previous_state:
            self.lbl_run_status.config(text="● 自动监控中", foreground="green")
            core.log_message("INFO: 监控已恢复")
        else:
            self.lbl_run_status.config(text="● 已暂停监控", foreground="red")
            core.log_message("INFO: 网卡重启完成")

    def on_manual_check(self):
        core.log_message("INFO: >>> 手动检测 <<<")
        threading.Thread(target=self.run_check_once, args=(True,), daemon=True).start()

    def run_check_once(self, manual=False):
        try:
            is_online, msg = core.check_status()
            self.lbl_stats.config(text=f"状态: {msg} | 重连: {core.reconnect_count}次")

            if manual:
                core.log_message(f"INFO: 检测结果: {msg}")

            if not is_online:
                if manual or core.monitoring:
                    core.log_message(f"WARNING: 离线 ({msg})，正在登录...")
                    self.tray.update_icon_color("red")
                    if core.login():
                        self.tray.update_icon_color("green")
                        self.lbl_stats.config(
                            text=f"状态: 已重连 | 重连: {core.reconnect_count}次"
                        )
                    else:
                        self.tray.update_icon_color("red")
            else:
                if manual:
                    core.log_message(f"INFO: 当前已在线")
                self.tray.update_icon_color("green")
        except Exception as e:
            core.log_message(f"ERROR: 检测流程出错: {e}")

    def background_loop(self):
        while self.app_running:
            try:
                if core.monitoring and not self.wifi_restarting:
                    self.run_check_once(manual=False)
                    try:
                        interval = int(
                            core.config["CAMPUS_NET"].get("CHECK_INTERVAL", 30)
                        )
                    except:
                        interval = 30

                    for _ in range(interval):
                        if (
                            not self.app_running
                            or not core.monitoring
                            or self.wifi_restarting
                        ):
                            break
                        time.sleep(1)
                else:
                    time.sleep(1)
            except Exception as e:
                core.log_message(f"ERROR: 后台循环异常: {e}")
                time.sleep(5)

    def log(self, message):
        self.txt_log.config(state="normal")
        time_str = time.strftime("%H:%M:%S")
        tag = "INFO"
        if "ERROR" in message:
            tag = "ERROR"
        elif "SUCCESS" in message:
            tag = "SUCCESS"
        elif "WARNING" in message:
            tag = "WARNING"

        self.txt_log.insert("end", f"{time_str} - ", "INFO")
        self.txt_log.insert("end", f"{message}\n", tag)
        self.txt_log.see("end")
        self.txt_log.config(state="disabled")

    def update_log_loop(self):
        while not log_queue.empty():
            msg = log_queue.get()
            self.log(msg)

        # 限制显示的行数
        current_line_count = int(self.txt_log.index("end-1c").split(".")[0])
        if current_line_count > MAX_LOG_LINES + 1:
            # 删除最旧的行
            excess_lines = (
                int(self.txt_log.index("end-1c").split(".")[0]) - MAX_LOG_LINES
            )
            self.txt_log.delete("1.0", f"{excess_lines}.0")

        self.root.after(100, self.update_log_loop)

    def update_log_size_display(self):
        """更新日志文件大小显示"""
        size = core.get_log_file_size()
        self.lbl_log_size.config(text=f"日志大小: {size}")

    def clear_log_file(self):
        """清空日志文件"""
        if messagebox.askyesno("确认清空", "确定要清空日志文件吗？此操作不可逆。"):
            success = core.clear_log_file()
            if success:
                messagebox.showinfo("成功", "日志文件已清空")
                self.update_log_size_display()
            else:
                messagebox.showerror("错误", "清空日志文件失败")

    def hide_to_tray(self):
        self.root.withdraw()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_exit_app(self):
        """退出应用程序"""
        if messagebox.askyesno("确认退出", "确定要退出校园网自动登录程序吗？"):
            self.app_running = False
            self.hotkey_mgr.stop_listening()
            self.tray.stop()
            self.root.quit()
            self.root.destroy()
            sys.exit(0)


# --- 6. 托盘逻辑 ---
class TrayIcon:
    def __init__(self, toggle_cb, exit_cb):
        self.toggle_cb = toggle_cb
        self.exit_cb = exit_cb
        self.icon = None
        self.has_shown_tip = False

    def create_image(self, color):
        w, h = 64, 64
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((8, 8, 56, 56), fill=color)
        return img

    def update_icon_color(self, color_str):
        if not self.icon:
            return
        colors = {
            "green": (0, 200, 0, 255),
            "red": (220, 0, 0, 255),
            "grey": (100, 100, 100, 255),
            "orange": (255, 165, 0, 255),
        }
        self.icon.icon = self.create_image(colors.get(color_str, (100, 100, 255)))

    def notify(self, title, msg):
        if self.icon:
            self.icon.notify(msg, title)

    def run(self):
        menu = (
            item("显示/隐藏", self.toggle_cb, default=True),
            item("退出", self.exit_cb),
        )
        self.icon = Icon(
            "autologin", self.create_image((100, 100, 255)), "校园网自动登录", menu
        )
        self.icon.run()

    def stop(self):
        if self.icon:
            self.icon.stop()


# --- 7. 全局快捷键监听 ---
class GlobalHotkey:
    def __init__(self, toggle_func):
        self.toggle_func = toggle_func
        self.listener = None
        self.required_modifiers = set()
        self.trigger_key = None
        self.pressed_keys = set()

        self.key_map = {
            "CTRL": {keyboard.Key.ctrl_l, keyboard.Key.ctrl_r, keyboard.Key.ctrl},
            "ALT": {
                keyboard.Key.alt_l,
                keyboard.Key.alt_r,
                keyboard.Key.alt,
                keyboard.Key.alt_gr,
            },
            "SHIFT": {keyboard.Key.shift_l, keyboard.Key.shift_r, keyboard.Key.shift},
            "WIN": {keyboard.Key.cmd, keyboard.Key.cmd_l, keyboard.Key.cmd_r},
        }

    def parse_hotkey_string(self, hk_str):
        parts = [p.upper() for p in hk_str.split("+")]
        self.required_modifiers = set()
        self.trigger_key = None
        for part in parts:
            if part in ["CTRL", "ALT", "SHIFT", "WIN"]:
                self.required_modifiers.add(part)
            else:
                self.trigger_key = part

    def update_hotkey(self, hk_str):
        self.stop_listening()
        self.parse_hotkey_string(hk_str)
        self.start_listening()

    def start_listening(self):
        if not self.trigger_key:
            hk_str = core.config["HOTKEY"].get("COMBINATION", "Alt+`")
            self.parse_hotkey_string(hk_str)

        self.listener = keyboard.Listener(
            on_press=self.on_key_press, on_release=self.on_key_release
        )
        self.listener.start()
        # core.log_message(
        #     f"INFO: 快捷键监听已启动 [{'+'.join(self.required_modifiers)}+{self.trigger_key}]"
        # )

    def on_key_press(self, key):
        self.pressed_keys.add(key)

        mods_satisfied = True
        for req_mod in self.required_modifiers:
            target_set = self.key_map.get(req_mod, set())
            if not target_set.intersection(self.pressed_keys):
                mods_satisfied = False
                break

        if not mods_satisfied:
            return

        is_trigger = False
        try:
            if hasattr(key, "char") and key.char:
                if key.char.upper() == self.trigger_key:
                    is_trigger = True
            elif hasattr(key, "name"):
                if key.name.upper() == self.trigger_key.replace("ENTER", "RETURN"):
                    is_trigger = True
                if self.trigger_key == "`" and key.char == "`":
                    is_trigger = True
        except:
            pass

        if is_trigger:
            self.toggle_func()

    def on_key_release(self, key):
        if key in self.pressed_keys:
            self.pressed_keys.remove(key)

    def stop_listening(self):
        if self.listener:
            self.listener.stop()
            self.listener = None
        self.pressed_keys.clear()


# --- 8. 启动 ---
def main():
    root = tk.Tk()
    root.withdraw()

    def toggle_window():
        if root.state() == "withdrawn":
            gui.show_window()
        else:
            gui.hide_to_tray()

    def on_exit(icon, item):
        gui.app_running = False
        hotkey_manager.stop_listening()
        icon.stop()
        root.after(0, root.destroy)
        sys.exit(0)

    tray = TrayIcon(toggle_window, on_exit)
    hotkey_manager = GlobalHotkey(toggle_window)
    gui = AppGUI(root, tray, hotkey_manager)

    threading.Thread(target=hotkey_manager.start_listening, daemon=True).start()
    threading.Thread(target=tray.run, daemon=True).start()

    if not core.config["CAMPUS_NET"].get("USERNAME"):
        gui.show_window()

    try:
        root.mainloop()
    except KeyboardInterrupt:
        on_exit(None, None)


if __name__ == "__main__":
    main()
