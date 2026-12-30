# 蓝牙管理核心模块 负责与 BlueZ D-Bus 服务交互 提供蓝牙控制器与设备的全生命周期管理:适配器发现/上电/可发现可配对控制 设备扫描配对连接断开删除信任阻塞 蓝牙音频环境就绪检测与自动修复(PipeWire/WirePlumber) USB 蓝牙适配器三级复位恢复(sysfs复位->USB重枚举->模块重载) 已连接设备音频端点激活与保活 通过 D-Bus 与 org.bluez 通信 使用 _discovery_lock 串行化所有扫描入口规避 BlueZ 单适配器同一时刻仅允许一个 Discovery 会话的限制

import os
import re
import time
import shlex
import shutil
import threading
import logging

# dbus 为可降级依赖:python3-dbus 缺失/装错 Python 环境时,顶层硬 import 会让整个
# FastAPI 应用启动即崩溃(app.py->lifecycle->bluetooth_manager->import dbus),
# 连"缺少依赖"的提示 UI 都起不来。故此处容错导入:缺失时 HAS_DBUS=False,
# 蓝牙相关运行时入口被调用才抛 CommandError(由上层 try/except 兜底记 warning),
# 应用主体(音频/视频/Web/依赖检测面板)仍可正常启动并明确提示需安装 python3-dbus。
try:
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
    HAS_DBUS = True
except ImportError as _e:
    dbus = None
    DBusGMainLoop = None
    HAS_DBUS = False
    logging.getLogger('PipeBridge').error(
        f"python3-dbus 不可用({_e}),蓝牙功能将被禁用;请安装 python3-dbus 后重启应用"
    )

from utils import run_command, pw_dump, start_pw_service, _pw_socket_exists, _mac_from_path
import config
import platform_paths
from bluetooth_extras import AutoReconnectManager
from system_manager import get_wp_config_manager
from exceptions import DeviceNotFoundError, CommandError, InvalidParamError, PairingNeedPinError

logger = logging.getLogger('PipeBridge')

# BlueZ D-Bus 服务名与各接口常量
BLUEZ_SERVICE = 'org.bluez'
BLUEZ_IFACE_ADAPTER = 'org.bluez.Adapter1'
BLUEZ_IFACE_DEVICE = 'org.bluez.Device1'
BLUEZ_IFACE_AGENT_MANAGER = 'org.bluez.AgentManager1'
BLUEZ_IFACE_AGENT = 'org.bluez.Agent1'
DBUS_PROP_IFACE = 'org.freedesktop.DBus.Properties'
BLUEZ_IFACE_BATTERY = 'org.bluez.Battery1'

# 蓝牙 UUID 短码到设备类型的映射表
_DEVICE_TYPE_UUIDS = {
    '110B': 'audio-headphones', '110A': 'audio-headphones',
    '110C': 'audio-headphones', '110D': 'audio-headphones', '110E': 'audio-headphones',
    '1203': 'audio-speakers',
    '1108': 'audio-headset', '111E': 'audio-headset', '111F': 'audio-headset',
    '1112': 'audio-headset',
    '1116': 'audio-video',
    '1124': 'input-keyboard', '1125': 'input-keyboard', '1126': 'input-mouse',
    '1120': 'input-keyboard', '1122': 'input-mouse', '1123': 'input-joystick',
    '1104': 'phone', '1105': 'phone', '1111': 'phone',
    '184E': 'le-audio', '184F': 'le-audio', '1850': 'le-audio',
}

# 蓝牙 Appearance 值到可读名称的映射表（GATT 外观特性）
_BT_APPEARANCE = {
    0x0400: '通用音频', 0x0401: '可穿戴耳机', 0x0402: '手持耳机',
    0x0403: '耳机', 0x0404: '便携音箱', 0x0405: '书架音箱',
    0x0406: '广播音箱', 0x0407: 'Soundbar', 0x0408: '有源音箱',
    0x0409: '智能音箱', 0x040A: '扩展低音',
    0x040B: 'Soundbar 前置', 0x040C: 'Soundbar 后置',
    0x0410: '助听器-左耳', 0x0411: '助听器-右耳', 0x0412: '助听器-双耳',
    0x0340: '通用遥控', 0x0341: '遥控', 0x0342: '游戏手柄',
    0x0343: '电视遥控', 0x0344: '传感器遥控',
    0x0180: '通用键盘', 0x0181: '键盘', 0x0182: '小键盘',
    0x0190: '通用鼠标', 0x0191: '鼠标', 0x0192: '轨迹球',
    0x03C0: '通用手表', 0x03C1: '手表', 0x03C2: '怀表',
    0x03C3: '智能手环', 0x03C4: '智能戒指',
    0x07C0: '通用显示器', 0x07C1: '显示器',
    0x0700: '通用电话', 0x0701: '手机', 0x0702: '无绳电话',
    0x0703: '智能手机',
    0x0540: '心率传感器', 0x0580: '血压计', 0x0900: '通用标签',
    0x0941: 'LE Audio 耳机', 0x0942: 'LE Audio 音箱',
    0x0943: 'LE Audio 助听器',
}

# 蓝牙厂商 ID 到厂商名称的映射表
_BT_MANUFACTURER = {
    0x0001: 'Ericsson', 0x0002: 'Nokia', 0x0003: 'Intel', 0x0004: 'IBM',
    0x0005: 'Toshiba', 0x0006: '3Com', 0x0007: 'Microsoft', 0x0008: 'Lucent',
    0x0009: 'Motorola', 0x000A: 'Infineon', 0x000B: 'Cambridge Silicon Radio',
    0x000D: 'Texas Instruments', 0x000E: 'Ceva', 0x000F: 'Broadcom',
    0x0010: 'RTL', 0x0011: 'Widcomm', 0x0012: 'Zeevo', 0x0013: 'Atmel',
    0x0015: 'Qualcomm', 0x0017: 'Marvell', 0x0018: 'Integrated System Solution',
    0x0019: 'SiRF', 0x001A: 'Tzero', 0x001B: 'Samsung', 0x001D: 'Apple',
    0x001E: 'Staccato', 0x001F: 'Option N.V.', 0x0020: 'Maxim',
    0x0023: 'Nordic Semiconductor', 0x0024: 'Panasonic', 0x0025: 'Gennum',
    0x003D: 'Realtek', 0x003F: 'MediaTek', 0x0059: 'Cypress',
    0x006B: 'Huawei', 0x0075: 'Samsung', 0x0087: 'Actions',
    0x00A9: 'Zhuhai Jieli', 0x011B: 'Bose', 0x012D: 'Sony',
    0x0145: 'JBL', 0x0198: 'Harman', 0x01A7: 'Logitech',
    0x023D: 'Xiaomi', 0x02C7: 'Sennheiser', 0x05F1: 'Jabra',
    0x0817: 'Anker', 0x09D6: 'Edifier',
    0x0159: 'Razer', 0x050F: 'Vivo', 0x05DC: 'Oppo',
    0x071F: 'Realme', 0x09FF: 'OnePlus', 0x0B76: 'Soundcore',
    0x0D37: 'Baseus', 0x0B05: 'ASUS', 0x0489: 'Foxconn',
    0x0078: 'Zhongxing', 0x0291: 'Lenovo', 0x0411: 'Hisense',
    0x00E5: 'TCL', 0x0B3E: 'QCY', 0x0035: 'Silicon Labs',
    0x0259: 'Amlogic', 0x0A6C: 'Rokid', 0x0C0E: 'Honor',
}

# 模块级全局状态：D-Bus 总线、自动重连管理器、各并发互斥锁
_bus = None
_bus_lock = threading.Lock()
_auto_reconnect_manager = None
_reconnect_lock = threading.Lock()
_connecting_devices_lock = {}   # mac -> [threading.Lock, 引用计数(持有+等待中的线程数)]
_connecting_lock = threading.Lock()
_wpc = get_wp_config_manager()
_pairing_lock = threading.Lock()
# 全局连接序列化锁: 蓝牙控制器同一时刻只能成功建立一条 ACL 链路。
# per-MAC 锁只阻止同一 MAC 的并发连接,不同 MAC 仍可同时调用 device.Connect(),
# 控制器在建立第一条链路期间无法分配 socket 给第二条 → br-connection-create-socket。
# 此锁确保所有 MAC 的 device.Connect() 调用串行化执行,前一个连接完成后再发起下一个。
_global_connect_lock = threading.Lock()
_discovery_lock = threading.Lock()
# 适配器上电/USB 复位互斥锁+冷却窗口 _power_on_adapter 被连接/重连/保活/启动等 7 处并发调用 其失败兜底路径会执行 USB authorized 复位/btusb unbind/rmmod/modprobe 等重枚举操作 多线程并发或短时间高频触发会导致内核 USB reset/firmware load 报错及 HCI 反复 down/up 跳线 用全局锁串行化整个上电流程并用冷却窗口抑制高频复位
_power_lock = threading.RLock()
_last_reset_time = 0.0
_RESET_COOLDOWN_S = 30.0
# get_bluetooth_status 后台自动上电的冷却时间戳(status 被 SSE 检测 1s/前端 200ms 高频调用)
_last_auto_power_at = 0.0

def _acquire_device_lock(mac):
    # per-MAC 锁 + 引用计数：等待锁的线程同样计入，最后一个使用者释放时才清理字典条目。
    # 若仅在 finally 中"字典仍指向该锁则删除"，存在竞态窗口：A 持锁执行、B 阻塞等锁时
    # A 先删除条目，C 随即为同一 MAC 创建新锁并立即执行，B 唤醒后与 C 双锁并行，
    # 同 MAC 连接/断开的竞态保护失效。条目结构: [lock, 持有+等待线程数]。
    with _connecting_lock:
        entry = _connecting_devices_lock.get(mac)
        if entry is None:
            entry = [threading.Lock(), 0]
            _connecting_devices_lock[mac] = entry
        entry[1] += 1
        return entry

def _release_device_lock(mac, entry):
    with _connecting_lock:
        if _connecting_devices_lock.get(mac) is not entry:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            del _connecting_devices_lock[mac]

def _extract_bt_uuid_short(uuid_str):
    # 从完整蓝牙 UUID 中提取 4 位短码 基础 UUID 为 0000XXXX-0000-1000-8000-00805F9B34FB 其中 XXXX 即短码 兼容完整与已截短 UUID 输入 无法识别时返回原始去连字符字符串
    s = str(uuid_str).upper().replace('-', '')
    if len(s) == 32 and s[8:] == '00001000800000805F9B34FB':
        return s[4:8]
    if len(s) >= 8:
        return s[:4].lstrip('0') or '0'
    return s

# 标识音频类设备的 Appearance 值集合
_AUDIO_APPEARANCES = {
    0x0400, 0x0401, 0x0402, 0x0403, 0x0404, 0x0405, 0x0406, 0x0407,
    0x0408, 0x0409, 0x040A, 0x040B, 0x040C,
    0x0410, 0x0411, 0x0412,
    0x0941, 0x0942, 0x0943,
}

# 标识音频类设备的 UUID 短码集合
_AUDIO_UUID_SHORTS = {
    '1108', '110A', '110B', '110C', '110D', '110E',
    '1112', '1116', '111E', '111F', '1203',
    '184E', '184F', '1850',
}

_A2DP_SOURCE_UUID = '110A'
_A2DP_SINK_UUID = '110B'

# 设备 Appearance 值分类集合，用于类型推断
_PHONE_APPEARANCE_RANGE = range(0x0700, 0x0710)
_KEYBOARD_APPEARANCES = {0x0180, 0x0181, 0x0182}
_MOUSE_APPEARANCES = {0x0190, 0x0191, 0x0192}
_GAMEPAD_APPEARANCES = {0x0340, 0x0341, 0x0342, 0x0343, 0x0344}

def _guess_type_from_uuids(uuids):
    # 根据设备支持的 UUID 列表推断设备类型 按优先级匹配(输入设备>音频设备>电话) 命中即返回 无匹配返回 None
    priority = ['input-keyboard', 'input-mouse', 'input-joystick', 'audio-headset', 'audio-headphones',
                'audio-speakers', 'audio-video', 'le-audio', 'phone']
    matched = {_DEVICE_TYPE_UUIDS.get(_extract_bt_uuid_short(u)) for u in uuids}
    for t in priority:
        if t in matched:
            return t
    return None

def _is_manual_power_off():
    # 判断蓝牙电源是否被用户手动关闭 已手动关闭返回 True
    return not config.get_bt_power_enabled()

def _get_system_bus():
    # 获取(必要时初始化)系统 D-Bus 总线单例 初始化时挂载 GLib 主循环使 D-Bus Agent 回调可被正常派发 无法连接时抛 DBusException
    # 全程在 _bus_lock 内完成 检查-初始化-返回 确保线程安全
    # 门卫:python3-dbus 缺失(HAS_DBUS=False)时,所有 D-Bus 操作均经此单一入口,
    # 在此抛 CommandError 即可让全部蓝牙运行时函数被上层 try/except 兜底,不致崩溃。
    if not HAS_DBUS:
        raise CommandError("蓝牙功能不可用:缺少 python3-dbus,请安装后重启应用")
    global _bus
    with _bus_lock:
        if _bus is not None:
            # 验证已有总线连接是否仍然有效（dbus-daemon 重启等场景会导致失效）
            # GetNameOwner 是 org.freedesktop.DBus 接口的方法，不能直接在 SystemBus 对象上调用
            try:
                dbus_iface = dbus.Interface(
                    _bus.get_object('org.freedesktop.DBus', '/org/freedesktop/DBus'),
                    'org.freedesktop.DBus'
                )
                dbus_iface.GetNameOwner('org.freedesktop.DBus')
                return _bus
            except dbus.exceptions.DBusException:
                logger.warning("系统 D-Bus 总线连接已失效，尝试重新初始化")
                _bus = None
        # 初始化新总线连接
        DBusGMainLoop(set_as_default=True)
        _bus = dbus.SystemBus()
        from bluetooth_agent import _ensure_glib_loop
        _ensure_glib_loop()
        return _bus

def _get_object(path):
    # 获取 BlueZ 服务的 D-Bus 对象代理 path 为对象路径(如 /org/bluez/hci0) 总线不可用时抛 DBusException
    bus = _get_system_bus()
    if bus is None:
        raise dbus.exceptions.DBusException("无法连接到系统D-Bus")
    return bus.get_object(BLUEZ_SERVICE, path)

def _get_properties(interface, path):
    # 读取指定 BlueZ 对象某接口的全部属性 返回属性字典
    return _get_object(path).GetAll(interface, dbus_interface=DBUS_PROP_IFACE)

def _get_property(interface, path, prop_name):
    # 读取指定 BlueZ 对象某接口的单个属性 返回属性值
    return _get_object(path).Get(interface, prop_name, dbus_interface=DBUS_PROP_IFACE)

def _to_dbus_variant(value):
    # Properties.Set 第三参数的 D-Bus 签名必须为 'v'(variant)。
    # dbus-python 依赖代理对象内省结果自动包装 variant;当内省失败
    # (bluetoothd 忙碌/刚重启/名称未就绪的瞬间)会退化为按值的原生类型
    # 序列化,产生 "ssb"/"sss" 等错误签名,被总线以
    # UnknownMethod: Method "Set" with signature "ssb" doesn't exist 拒绝。
    # 该错误曾连锁触发"软复位→USB 复位→深层恢复",导致配对成功瞬间
    # bluetoothd 被重启、已连设备全部断开、适配器重枚举为 hci1。
    # 显式提升 variant_level=1 使签名恒为 "ssv",不再依赖内省结果。
    # dbus-python 没有 dbus.Variant 类型；已包装的值通过 variant_level 识别。
    # 不能使用 isinstance(value, dbus.Variant)，否则在 dbus-python 环境会直接
    # 抛 AttributeError: module 'dbus' has no attribute 'Variant'。
    if hasattr(value, 'variant_level'):
        if getattr(value, 'variant_level', 0) > 0:
            return value
        # 同类型副本,提升为 variant 层级 1
        return type(value)(value, variant_level=1)
    if isinstance(value, bool):
        return dbus.Boolean(value, variant_level=1)
    if isinstance(value, int):
        return dbus.UInt32(value, variant_level=1)
    if isinstance(value, float):
        return dbus.Double(value, variant_level=1)
    if isinstance(value, str):
        return dbus.String(value, variant_level=1)
    return value

def _set_property(interface, path, prop_name, value):
    # 设置指定 BlueZ 对象某接口的单个属性 value 需用 dbus.* 类型包装
    # 值统一经 _to_dbus_variant 提升为 variant(签名恒为 "ssv")后调用
    return _get_object(path).Set(interface, prop_name, _to_dbus_variant(value), dbus_interface=DBUS_PROP_IFACE)

_mo_cache = None
_mo_cache_time = 0
_MO_CACHE_TTL = 2.0

def _get_managed_objects():
    global _mo_cache, _mo_cache_time
    now = time.time()
    if _mo_cache is not None and (now - _mo_cache_time) < _MO_CACHE_TTL:
        return _mo_cache
    bus = _get_system_bus()
    if bus is None:
        return {}
    try:
        _mo_cache = _get_object('/').GetManagedObjects(
            dbus_interface='org.freedesktop.DBus.ObjectManager'
        )
        _mo_cache_time = now
        return _mo_cache
    except dbus.exceptions.DBusException as e:
        logger.debug(f"GetManagedObjects 失败: {e}")
        return {}

def _find_adapter_path():
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_ADAPTER in ifaces:
                return path
    except dbus.exceptions.DBusException as e:
        logger.debug(f"查找适配器失败: {e}")
    return None

def _find_adapter_path_for_controller(ctrl_name):
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_ADAPTER in ifaces and path.endswith(ctrl_name):
                return path
    except dbus.exceptions.DBusException as e:
        logger.debug(f"查找适配器路径失败: {e}")
    return None

def _find_all_adapter_paths():
    paths = []
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_ADAPTER in ifaces:
                paths.append(path)
    except dbus.exceptions.DBusException as e:
        logger.debug(f"查找适配器失败: {e}")
    return paths

def _find_device_path(mac):
    dev_name = 'dev_' + mac.replace(':', '_').replace('-', '_').upper()
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_DEVICE in ifaces and path.endswith('/' + dev_name):
                return path
    except dbus.exceptions.DBusException as e:
        logger.debug(f"查找设备路径失败: {e}")
    return None

_bt_start_fail_time = 0
_BT_START_RETRY_INTERVAL = 60

def _ensure_bluetoothd():
    global _bt_start_fail_time
    status = run_command(f"{platform_paths.CMD_SYSTEMCTL} is-active bluetooth 2>/dev/null")
    if "active" not in status["stdout"]:
        now = time.time()
        if now - _bt_start_fail_time < _BT_START_RETRY_INTERVAL:
            return False
        run_command(f"{platform_paths.CMD_SYSTEMCTL} start bluetooth 2>/dev/null")
        time.sleep(1)
        status = run_command(f"{platform_paths.CMD_SYSTEMCTL} is-active bluetooth 2>/dev/null")
        if "active" not in status["stdout"]:
            logger.error("蓝牙服务启动失败")
            _bt_start_fail_time = now
            return False
        # 服务由停止转为运行(bluetoothd 可能经历过重启),Agent 注册已随
        # 进程丢失,必须重新注册,否则配对/入站连接授权无人应答
        _reensure_agent()
    return True

def _try_usb_reset_adapter():
    if _reset_bluetooth_usb_devices_sysfs():
        return True

    adapter = _find_adapter_path()
    if adapter:
        try:
            vendor_id = str(_get_property(BLUEZ_IFACE_ADAPTER, adapter, 'VendorID'))
            product_id = str(_get_property(BLUEZ_IFACE_ADAPTER, adapter, 'ProductID'))
            if vendor_id and product_id:
                vendor_hex = f"{int(vendor_id):04x}"
                product_hex = f"{int(product_id):04x}"
                if _reset_usb_device_by_match(vendor_hex, product_hex):
                    return True
        except dbus.exceptions.DBusException as e:
            logger.debug(f"USB 设备匹配重置失败: {e}")

    if _reset_usb_device_by_match(keyword='bluetooth'):
        return True
    if _reset_usb_device_by_match(keyword='bt'):
        return True

    return False

def _reset_bluetooth_usb_devices_sysfs() -> bool:
    btusb_devices = _find_devices_by_btusb_driver()
    for dev_path in btusb_devices:
        if _reset_usb_device_by_sysfs_path(dev_path):
            return True

    base = '/sys/bus/usb/devices'
    try:
        dev_names = os.listdir(base)
    except OSError:
        return False

    for dev_name in dev_names:
        dev_path = os.path.join(base, dev_name)
        if _is_bluetooth_device_by_usb_class(dev_path):
            if _reset_usb_device_by_sysfs_path(dev_path):
                return True

    return False

def _find_devices_by_btusb_driver() -> list:
    driver_path = '/sys/bus/usb/drivers/btusb'
    devices = []
    try:
        entries = os.listdir(driver_path)
    except OSError:
        return devices

    for entry in entries:
        if entry in ('bind', 'unbind', 'module', 'uevent'):
            continue
        if ':' in entry:
            parent_name = entry.split(':')[0]
            parent_path = os.path.join('/sys/bus/usb/devices', parent_name)
            if os.path.exists(parent_path) and parent_path not in devices:
                devices.append(parent_path)
    return devices

def _is_bluetooth_device_by_usb_class(dev_path: str) -> bool:
    dev_class_file = os.path.join(dev_path, 'bDeviceClass')
    if os.path.exists(dev_class_file):
        try:
            with open(dev_class_file, 'r') as f:
                dev_class = f.read().strip()
            if dev_class.lower() == 'e0':
                return True
        except (IOError, OSError):
            pass

    try:
        entries = os.listdir(dev_path)
    except OSError:
        return False

    for entry in entries:
        if ':' not in entry:
            continue
        iface_path = os.path.join(dev_path, entry)
        iface_class_file = os.path.join(iface_path, 'bInterfaceClass')
        if not os.path.exists(iface_class_file):
            continue
        try:
            with open(iface_class_file, 'r') as f:
                iface_class = f.read().strip()
            if iface_class.lower() == 'e0':
                return True
        except (IOError, OSError):
            continue

    return False

def _write_sysfs(path: str, value: str) -> bool:
    """以 Python 原生 open() 写入 sysfs 文件，避免 shell=True 命令注入风险。

    返回 True 表示写入成功，False 表示失败。所有异常降级为 DEBUG 日志，
    因为 sysfs 写入失败在分级恢复流程中由上层兜底处理。
    """
    try:
        with open(path, 'w') as f:
            f.write(value)
        return True
    except (IOError, OSError) as e:
        logger.debug(f"写入 sysfs 失败: {path} = {value}, 错误: {e}")
        return False

def _reset_usb_device_by_sysfs_path(dev_path: str) -> bool:
    auth_file = os.path.join(dev_path, 'authorized')
    if not os.path.exists(auth_file):
        return False
    product_name = ''
    try:
        with open(os.path.join(dev_path, 'product'), 'r') as f:
            product_name = f.read().strip()
    except (IOError, OSError):
        pass
    _write_sysfs(auth_file, '0')
    time.sleep(1)
    _write_sysfs(auth_file, '1')
    time.sleep(2)
    logger.debug(f"已通过 sysfs 复位蓝牙 USB 设备: {dev_path} ({product_name})")
    return True

def _deep_reset_bluetooth_adapter() -> bool:
    logger.warning("USB 复位无效，执行深层恢复：unbind + rmmod + USB 复位 + modprobe")

    btusb_interfaces = _find_btusb_interfaces()
    usb_device_path = None
    if btusb_interfaces:
        for iface in btusb_interfaces:
            parent_name = iface.split(':')[0]
            usb_device_path = os.path.join('/sys/bus/usb/devices', parent_name)
            logger.debug(f"找到 btusb 接口: {iface}, 父设备: {usb_device_path}")

    run_command(f"{platform_paths.CMD_SYSTEMCTL} stop bluetooth", timeout=10)
    time.sleep(2)

    for iface in btusb_interfaces:
        iface_path = os.path.join('/sys/bus/usb/drivers/btusb', iface)
        if not os.path.exists(iface_path):
            logger.debug(f"btusb 接口已不存在，跳过 unbind: {iface}")
            continue
        unbind_ok = _write_sysfs('/sys/bus/usb/drivers/btusb/unbind', iface)
        if unbind_ok:
            logger.debug(f"已 unbind btusb 接口: {iface}")
        else:
            logger.warning(f"unbind btusb 接口失败: {iface}")
    time.sleep(1)

    rmmod_btusb = run_command("rmmod btusb", timeout=5)
    if rmmod_btusb['success']:
        logger.debug("btusb 模块已卸载")
    else:
        logger.warning(f"rmmod btusb 失败: {rmmod_btusb.get('stderr', '').strip()}")

    # rmmod bluetooth 前先卸载依赖它的上层模块 否则会因 Module is in use 失败 bnep/rfcomm 常被已建立的 PAN 网络/串口连接占用而无法普通卸载 失败时尝试强制卸载(rmmod -f)再重试一次 仍失败也不阻断 最终由后续 USB authorized 复位兜底重新枚举设备
    for dep_mod in ('rfcomm', 'bnep', 'btrtl', 'btmtk', 'btintel', 'btbcm'):
        dep_check = run_command(f"lsmod | grep -c '^{dep_mod} '", timeout=3)
        if dep_check['stdout'] and dep_check['stdout'].strip() != '0':
            dep_rm = run_command(f"rmmod {dep_mod}", timeout=5)
            if dep_rm['success']:
                logger.debug(f"依赖模块已卸载: {dep_mod}")
            else:
                # in-use 场景强制卸载重试；其余失败忽略，交由 USB 复位兜底
                dep_rm_f = run_command(f"rmmod -f {dep_mod}", timeout=5)
                if dep_rm_f['success']:
                    logger.debug(f"依赖模块已强制卸载: {dep_mod}")
                else:
                    logger.debug(
                        f"卸载依赖模块 {dep_mod} 失败(忽略，将由 USB 复位兜底): "
                        f"{dep_rm.get('stderr', '').strip()}")

    rmmod_bt = run_command("rmmod bluetooth", timeout=5)
    if rmmod_bt['success']:
        logger.debug("bluetooth 模块已卸载")
    else:
        # 上层模块(如 bnep)未能卸载时此处必然失败 但不影响恢复结果 后续 USB authorized 复位会强制设备重新枚举 降级为 DEBUG 避免误导性告警
        logger.debug(
            f"rmmod bluetooth 失败(预期，将由 USB 复位兜底): {rmmod_bt.get('stderr', '').strip()}")
    time.sleep(1)

    if usb_device_path and os.path.exists(usb_device_path):
        auth_file = os.path.join(usb_device_path, 'authorized')
        if os.path.exists(auth_file):
            _write_sysfs(auth_file, '0')
            time.sleep(2)
            _write_sysfs(auth_file, '1')
            time.sleep(2)
            logger.debug(f"已执行 USB authorized 复位: {usb_device_path}")

    modprobe_bt = run_command("modprobe bluetooth", timeout=5)
    if modprobe_bt['success']:
        logger.debug("bluetooth 模块已加载")
    else:
        logger.warning(f"modprobe bluetooth 失败: {modprobe_bt.get('stderr', '').strip()}")
    time.sleep(0.5)
    modprobe_btusb = run_command("modprobe btusb", timeout=5)
    if modprobe_btusb['success']:
        logger.debug("btusb 模块已加载")
    else:
        logger.warning(f"modprobe btusb 失败: {modprobe_btusb.get('stderr', '').strip()}")

    if not _wait_for_any_hci_ready(timeout=15):
        logger.warning("等待 hci 适配器初始化超时，继续尝试启动 bluetooth 服务")

    run_command(f"{platform_paths.CMD_SYSTEMCTL} start bluetooth", timeout=10)

    if not _wait_for_bluez_adapter(timeout=10):
        logger.warning("BlueZ 未识别适配器，重启 bluetooth 服务触发重新扫描")
        run_command(f"{platform_paths.CMD_SYSTEMCTL} restart bluetooth", timeout=10)
        _wait_for_bluez_adapter(timeout=8)

    adapter = _find_adapter_path()
    if adapter:
        if _set_adapter_powered(adapter):
            logger.debug("深层恢复成功：btusb 模块重载后适配器已上电")
            # 深层恢复重启了 bluetoothd,Agent 注册被清空,必须重新注册
            _reensure_agent()
            return True
        logger.warning("深层恢复后适配器上电失败(含重试)")
    else:
        logger.warning("深层恢复后 BlueZ 仍未识别适配器")

    return False

def _find_btusb_interfaces() -> list:
    driver_path = '/sys/bus/usb/drivers/btusb'
    interfaces = []
    try:
        entries = os.listdir(driver_path)
    except OSError:
        return interfaces

    for entry in entries:
        if entry in ('bind', 'unbind', 'module', 'uevent'):
            continue
        if ':' in entry:
            interfaces.append(entry)
    return interfaces

def _wait_for_any_hci_ready(timeout: float = 15.0) -> bool:
    # 等待任意 hci 适配器进入 UP 状态 USB 复位/模块重载后 hci 编号可能漂移(hci0->hci1->hci2) 故不硬编码 hci0 需遍历 hciconfig 全量输出识别任意可用适配器
    # hciconfig/hcitool 已从 BlueZ 5.65+ 发行包移除(改由 bluetoothctl/D-Bus 提供)：
    # 缺失时 hciconfig 输出恒空，原逻辑会空转满 15s 超时。降级为 D-Bus 等待
    # BlueZ 重新枚举出适配器(与后续 _wait_for_bluez_adapter 同口径)。
    if shutil.which(platform_paths.CMD_HCICONFIG) is None:
        logger.debug(f"{platform_paths.CMD_HCICONFIG} 不可用(BlueZ 5.65+ 已移除)，改用 D-Bus 等待适配器就绪")
        return _wait_for_bluez_adapter(timeout)
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = run_command(f"{platform_paths.CMD_HCICONFIG} 2>/dev/null", timeout=2)
        out = result['stdout'] or ''
        # 逐个适配器块解析：出现 hciN 且同块存在 UP 即视为就绪
        blocks = re.split(r'(?=^hci\d+:)', out, flags=re.MULTILINE)
        for block in blocks:
            m = re.match(r'^(hci\d+):', block)
            if m and 'UP' in block:
                logger.debug(f"{m.group(1)} 已就绪（UP 状态）")
                return True
        time.sleep(1)
    return False

def _wait_for_bluez_adapter(timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _find_adapter_path():
            logger.debug("BlueZ 已识别适配器")
            return True
        time.sleep(1)
    return False

def _reset_usb_device_by_match(vendor_hex: str = '', product_hex: str = '', keyword: str = '') -> bool:
    result = run_command("lsusb 2>/dev/null", timeout=3)
    if not result['stdout']:
        return False

    for line in result['stdout'].split('\n'):
        line_lower = line.lower()
        matched = False
        if vendor_hex and product_hex:
            if vendor_hex.lower() in line_lower and product_hex.lower() in line_lower:
                matched = True
        elif keyword:
            if keyword in line_lower:
                matched = True
        if not matched:
            continue

        match = re.search(r'Bus\s+(\d+)\s+Device\s+(\d+):', line)
        if not match:
            continue
        bus, dev = match.group(1), match.group(2)
        find_result = run_command(
            f"find /sys/bus/usb/devices/ -maxdepth 1 -name '{bus}-{dev}*'",
            timeout=3
        )
        if not find_result['stdout']:
            continue
        dev_path = find_result['stdout'].strip().split('\n')[0]
        auth_file = f"{dev_path}/authorized"
        run_command(f"echo 0 > {auth_file}", timeout=5)
        time.sleep(1)
        run_command(f"echo 1 > {auth_file}", timeout=5)
        time.sleep(2)
        logger.debug(f"已尝试 USB 蓝牙适配器复位: bus={bus} dev={dev} line={line.strip()}")
        return True
    return False

def _reensure_agent():
    # bluetoothd 重启(软复位/深层恢复/外部启动)会清空本应用注册的 Agent
    # (bluezd 内存态丢失)。Agent 缺失时,未受信设备入站连接(A2DP/AVDTP 等)
    # 的 AuthorizeService 请求无人应答而被 BlueZ 拒绝——表现为"手机已连接
    # 却注册不了音频设备"。故任何服务重启路径恢复后必须强制重新注册。
    # force=True 跳过 ensure_agent 的乐观短路检测——Introspect 成功并不代表
    # Agent 注册仍在(bluetoothd 重启后 /org/bluez 仍可 Introspect)。
    try:
        import bluetooth_agent
        if bluetooth_agent.ensure_agent(force=True):
            logger.info("bluetoothd 重启后已重新注册蓝牙 Agent")
    except Exception as e:
        logger.debug(f"bluetoothd 重启后重新注册 Agent 失败: {e}")

def _set_adapter_powered(adapter, attempts=5, delay=1.5):
    # 带重试的适配器上电。bluetoothd 刚启动/忙碌时 Set Powered 可能瞬时返回
    # org.bluez.Error.Busy(初始化未完成),短暂重试即可恢复;不应据此判定
    # "无法上电"而升级到 USB 复位/rmmod 深层恢复造成 HCI 重枚举。
    last_err = None
    for i in range(attempts):
        try:
            _set_property(BLUEZ_IFACE_ADAPTER, adapter, 'Powered', dbus.Boolean(True))
            time.sleep(0.5)
            if _get_property(BLUEZ_IFACE_ADAPTER, adapter, 'Powered'):
                return True
        except dbus.exceptions.DBusException as e:
            last_err = e
            logger.debug(f"设置 Powered=True 失败(第 {i + 1}/{attempts} 次): {e}")
            time.sleep(delay)
    if last_err is not None:
        logger.warning(f"适配器上电失败(已重试 {attempts} 次): {last_err}")
    return False

def _soft_restart_bluetoothd() -> bool:
    # 分级恢复的第一档(代价最低)：仅重启 bluetooth 服务，不动 USB/内核模块。
    # 绝大多数"适配器已在但 BlueZ 侧异常/Powered 置位失败"都能被服务重启修复，
    # 避免直接跳到 USB reset / rmmod-modprobe 重枚举，从根源减少 HCI 反复 down/up 跳线。
    # 成功返回 True(适配器已识别并成功 Powered=True)，否则 False 交由上层升级到 USB 复位。
    logger.debug("执行软复位：重启 bluetooth 服务(不触发 USB/内核模块复位)...")
    run_command(f"{platform_paths.CMD_SYSTEMCTL} restart bluetooth", timeout=10)
    if not _wait_for_bluez_adapter(timeout=8):
        logger.warning("软复位后 BlueZ 仍未识别适配器，需升级复位手段")
        return False
    adapter = _find_adapter_path()
    if not adapter:
        return False
    if not _set_adapter_powered(adapter):
        logger.warning("软复位后适配器上电失败(含重试)")
        return False
    logger.debug("软复位成功：适配器已识别并上电")
    # 服务重启清空了 Agent 注册,必须重新注册,否则入站连接授权无人应答
    _reensure_agent()
    return True

def _reset_in_cooldown():
    # 判断是否处于 USB 复位冷却窗口内 冷却期内跳过复位 避免高频重枚举导致 HCI 跳线/内核报错
    now = time.time()
    if now - _last_reset_time < _RESET_COOLDOWN_S:
        remain = _RESET_COOLDOWN_S - (now - _last_reset_time)
        logger.warning(f"USB 复位处于冷却窗口内(剩余 {remain:.0f}s)，跳过本次复位以避免 HCI 跳线")
        return True
    return False

def _power_on_adapter():
    # 全局串行化 并发的连接/重连/保活/启动路径不得同时执行上电与复位流程 否则多线程并发操作 USB authorized/btusb unbind/rmmod 会引发内核报错与 HCI 抖动
    with _power_lock:
        return _power_on_adapter_locked()

def _power_on_adapter_locked():
    global _last_reset_time
    adapter = _find_adapter_path()
    if not adapter:
        logger.warning("适配器上电失败: 未找到适配器路径，先尝试软复位(重启服务)...")
        # 分级恢复第一档：软复位。适配器硬件多半仍在，只是 BlueZ 未识别，重启服务即可恢复，
        # 不消耗 USB 复位冷却额度，也不触发内核模块重枚举。
        if _soft_restart_bluetoothd():
            return True
        logger.warning("软复位未恢复适配器，升级到 USB 复位...")
        if _reset_in_cooldown():
            return False
        _last_reset_time = time.time()
        if _try_usb_reset_adapter():
            time.sleep(3)
            adapter = _find_adapter_path()
            if adapter:
                # USB 复位后适配器可能被重枚举(编号漂移),此处已重解析路径;
                # 上电走带重试助手,避免 bluetoothd 初始化未完成时的瞬时 Busy
                # 被误判为失败而继续升级到深层恢复
                if _set_adapter_powered(adapter):
                    logger.debug("USB 复位后适配器成功识别并上电")
                    return True
            else:
                logger.warning("USB 复位后 BlueZ 仍未识别适配器")
        return _deep_reset_bluetooth_adapter()
    try:
        # 快速路径:适配器已上电直接返回。配对成功后/连接入口/保活都会高频
        # 调用本函数,若无条件重设 Powered,一次 D-Bus 抖动(内省失败/瞬时
        # 错误)即触发"软复位→USB 复位→深层恢复"级联——重启 bluetoothd 断开
        # 全部已连设备并重枚举 HCI(曾导致配对成功瞬间音箱被断、hci0→hci1)。
        if _get_property(BLUEZ_IFACE_ADAPTER, adapter, 'Powered'):
            return True
    except dbus.exceptions.DBusException as e:
        logger.debug(f"读取适配器 Powered 状态失败(继续尝试上电): {e}")
    if _set_adapter_powered(adapter):
        return True

    try:
        rfkill = run_command("rfkill list 2>/dev/null", timeout=3)
        if rfkill['stdout']:
            logger.warning(f"rfkill 状态: {rfkill['stdout'][:300]}")
        hciconfig = run_command(f"{platform_paths.CMD_HCICONFIG} -a 2>/dev/null", timeout=3)
        if hciconfig['stdout']:
            logger.warning(f"hciconfig 状态: {hciconfig['stdout'][:300]}")
        dmesg = run_command("dmesg 2>/dev/null | grep -iE 'bluetooth|firmware|btusb|hci' | tail -10", timeout=3)
        if dmesg['stdout']:
            logger.warning(f"内核蓝牙日志: {dmesg['stdout'][:500]}")
    except Exception as e:
        logger.debug(f"读取内核蓝牙日志失败: {e}")

    logger.debug("适配器在位但无法上电，先尝试软复位(重启服务)...")
    # 分级恢复第一档：适配器已被 BlueZ 识别但 Powered 置位失败，通常是 bluetoothd 内部状态异常，
    # 重启服务即可修复，避免直接 USB 复位/深层重枚举造成 HCI 反复跳线。
    if _soft_restart_bluetoothd():
        return True

    logger.debug("软复位未恢复，尝试通过 USB 复位恢复蓝牙适配器...")
    if _reset_in_cooldown():
        return False
    _last_reset_time = time.time()
    if _try_usb_reset_adapter():
        time.sleep(2)
        # USB 复位后适配器可能被重枚举为不同 hci 编号(如 hci0→hci1),
        # 必须重新解析路径;在旧路径上 Set Powered 会误判失败并继续升级复位
        adapter = _find_adapter_path() or adapter
        if _set_adapter_powered(adapter):
            logger.debug("USB 复位后适配器成功上电")
            return True
        logger.warning("USB 复位后适配器仍无法上电")
    else:
        logger.warning("USB 复位失败，无法恢复蓝牙适配器")

    logger.debug("USB 复位无法恢复，执行深层恢复...")
    return _deep_reset_bluetooth_adapter()

def _get_reconnect_manager():
    global _auto_reconnect_manager
    with _reconnect_lock:
        if _auto_reconnect_manager is None:
            _auto_reconnect_manager = AutoReconnectManager(
                bus=_get_system_bus()
            )
            _auto_reconnect_manager.start()
            # 从配置同步初始开关状态，配置默认为 True 则自动重连默认开启
            try:
                cfg_enabled = config.get_auto_reconnect()
                _auto_reconnect_manager.set_enabled(bool(cfg_enabled))
            except Exception as e:
                logger.debug(f"读取 auto_reconnect 配置失败，使用默认关闭: {e}")
        return _auto_reconnect_manager

def set_reconnect_enabled(enabled):
    rm = _get_reconnect_manager()
    rm.set_enabled(enabled)
    try:
        config.set_auto_reconnect(enabled)
    except Exception as e:
        logger.debug(f"持久化 auto_reconnect 失败: {e}")

def get_reconnect_status():
    try:
        return _get_reconnect_manager().get_status()
    except Exception:
        return {'monitoring': False, 'reconnecting_devices': [], 'manual_disconnects': [], 'cooldown_devices': []}

def get_all_controllers():
    controllers = []
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_ADAPTER in ifaces:
                props = ifaces[BLUEZ_IFACE_ADAPTER]
                controllers.append({"name": path.split('/')[-1], "mac": str(props.get('Address', ''))})
    except dbus.exceptions.DBusException as e:
        logger.debug(f"D-Bus 获取控制器失败: {e}")
    return controllers

def get_controller_details(controller_name):
    details = {
        "name": controller_name, "status": "DOWN", "mac": "", "type": "",
        "features": "", "packet_types": "", "link_policy": "", "link_mode": "",
        "hci_version": "", "manufacturer": "", "bus": "", "powered": False
    }

    hci_result = run_command(f"{platform_paths.CMD_HCICONFIG} -a {shlex.quote(controller_name)} 2>/dev/null")
    if hci_result['stdout']:
        _parse_hciconfig(hci_result['stdout'], details)

    adapter_path = _find_adapter_path_for_controller(controller_name)
    if adapter_path:
        try:
            props = _get_properties(BLUEZ_IFACE_ADAPTER, adapter_path)
            if not details['mac']:
                details["mac"] = str(props.get('Address', ''))
            details["powered"] = bool(props.get('Powered', False))
            details["discoverable"] = bool(props.get('Discoverable', False))
            details["pairable"] = bool(props.get('Pairable', False))
            details["discovering"] = bool(props.get('Discovering', False))
            details["alias"] = str(props.get('Alias', '')) or str(props.get('Name', ''))
            if not details['type']:
                supported_tech = props.get('SupportedTechnologies')
                if isinstance(supported_tech, list):
                    tech_names = {'br-edr': 'BR/EDR', 'le': 'LE'}
                    types = [tech_names.get(t.lower(), t) for t in supported_tech]
                    details['type'] = ' + '.join(types)
                elif isinstance(supported_tech, str):
                    details['type'] = supported_tech
                if not details['type']:
                    uuids = props.get('UUIDs', [])
                    has_le = any('00001800' in u or '00001801' in u or 'le' in u.lower() for u in uuids)
                    details['type'] = ('BR/EDR + LE' if has_le else 'BR/EDR') if uuids else ''
            if props.get('Class'):
                details["device_class"] = '0x{:06X}'.format(int(props['Class']))
            details["status"] = "UP" if details["powered"] else "DOWN"
        except dbus.exceptions.DBusException as e:
            logger.debug(f"获取适配器属性失败: {e}")

    if not details['type']:
        sysfs_type = run_command(f"cat {platform_paths.SYSFS_BLUETOOTH}/{controller_name}/type 2>/dev/null")
        if sysfs_type['stdout']:
            type_map = {'1': 'BR/EDR', '2': 'AMP', '3': 'LE'}
            details['type'] = type_map.get(sysfs_type['stdout'].strip(), sysfs_type['stdout'].strip())

    if not details['hci_version'] or not details['manufacturer']:
        hci_info = run_command(f"{platform_paths.CMD_HCITOOL} info {shlex.quote(controller_name)} 2>/dev/null")
        if hci_info['stdout']:
            _parse_hcitool_info(hci_info['stdout'], details)

    return details

HCI_VERSION_NAMES = {
    '0': 'Bluetooth 1.0B', '1': 'Bluetooth 1.1', '2': 'Bluetooth 1.2',
    '3': 'Bluetooth 2.0 + EDR', '4': 'Bluetooth 2.1 + EDR', '5': 'Bluetooth 3.0 + HS',
    '6': 'Bluetooth 4.0', '7': 'Bluetooth 4.1', '8': 'Bluetooth 4.2',
    '9': 'Bluetooth 5.0', '0xa': 'Bluetooth 5.1', '0xb': 'Bluetooth 5.2',
    '0xc': 'Bluetooth 5.3', '0xd': 'Bluetooth 5.4',
    '5.1': 'Bluetooth 5.1', '5.2': 'Bluetooth 5.2', '5.3': 'Bluetooth 5.3', '5.4': 'Bluetooth 5.4',
}

def _parse_hciconfig(output, details):
    for line in output.split('\n'):
        line = line.strip()
        m = re.search(r'Bus:\s*(\S+)', line)
        if m:
            details['bus'] = m.group(1)
            continue
        m = re.search(r'Type:\s*(\S+)', line)
        if m:
            details['type'] = m.group(1)
            continue
        m = re.search(r'BD Address:\s*([0-9A-Fa-f:]+)', line)
        if m:
            details['mac'] = m.group(1)
            continue
        m = re.match(r'Features( page \d+)?:\s+(0x[0-9a-fA-F\s]+)', line)
        if m:
            parts = line.split('Features')[1].strip()
            details['features'] = (details['features'] + ' | ' + parts) if details['features'] else parts
            continue
        m = re.search(r'Packet type:\s*(.+)', line)
        if m:
            details['packet_types'] = m.group(1).strip()
            continue
        m = re.search(r'Link policy:\s*(.+)', line)
        if m:
            details['link_policy'] = m.group(1).strip()
            continue
        m = re.search(r'Link mode:\s*(.+)', line)
        if m:
            details['link_mode'] = m.group(1).strip()
            continue
        m = re.search(r'HCI Version:\s*([\d.]+)\s*\(([^)]+)\)', line)
        if m:
            details['hci_version'] = f"v{m.group(1)} ({HCI_VERSION_NAMES.get(m.group(1), m.group(1))})"
            continue
        m = re.search(r'Revision:\s*(\S+)', line)
        if m and not details.get('hci_revision'):
            details['hci_revision'] = m.group(1)
            continue
        m = re.search(r'Manufacturer:\s*(.+?)\s*\((\d+)\)', line)
        if m:
            details['manufacturer'] = m.group(1).strip()
            details['manufacturer_id'] = m.group(2)

def _parse_hcitool_info(output, details):
    for line in output.split('\n'):
        line = line.strip()
        m = re.search(r'HCI Ver:\s*([\d.]+)\s*\(([^)]+)\)', line)
        if m and not details['hci_version']:
            details['hci_version'] = f"v{m.group(1)} ({HCI_VERSION_NAMES.get(m.group(1), m.group(1))})"
            continue
        m = re.search(r'Manufacturer:\s*(.+?)\s*\((\d+)\)', line)
        if m and not details['manufacturer']:
            details['manufacturer'] = m.group(1).strip()
            details['manufacturer_id'] = m.group(2)

def check_bluetooth_hardware():
    result = run_command(f"{platform_paths.CMD_LSUSB} 2>/dev/null | grep -iE 'bluetooth|wireless|radio'")
    usb_devices = []
    if result["stdout"]:
        for line in result["stdout"].split('\n'):
            if line.strip():
                match = re.search(r'Bus\s+(\d+)\s+Device\s+(\d+):\s+ID\s+([0-9a-fA-F:]+)\s+(.+)$', line)
                if match:
                    usb_devices.append({
                        "bus": match.group(1), "device": match.group(2),
                        "id": match.group(3), "name": match.group(4).strip()
                    })
    return usb_devices

def get_bluetooth_status():
    # dbus 缺失降级:返回结构化"不可用"状态而非抛异常,使前端状态面板可正常渲染
    # 并据 dbus_available=False 提示用户安装 python3-dbus,避免蓝牙区域白屏或反复报错。
    if not HAS_DBUS:
        return {
            "status": "unavailable", "service_active": False,
            "btctl_installed": False, "controllers": [], "usb_devices": [],
            "bluetooth_audio_ready": False, "dbus_available": False,
            "message": "缺少 python3-dbus,蓝牙功能不可用,请安装后重启应用"
        }
    _ensure_bluetoothd()
    usb_devices = check_bluetooth_hardware()
    controllers = get_all_controllers()
    _details_cache = {}
    def _get_details(name):
        if name not in _details_cache:
            _details_cache[name] = get_controller_details(name)
        return _details_cache[name]

    controller_details = [_get_details(c["name"]) for c in controllers]

    result = run_command(f"{platform_paths.CMD_SYSTEMCTL} is-active bluetooth 2>/dev/null || echo inactive")
    service_active = "active" in result["stdout"]
    any_powered = any(c.get("powered", False) for c in controller_details)

    if service_active and controller_details and not any_powered and not _is_manual_power_off():
        # 自愈上电必须异步 + 冷却：本函数被 SSE 事件检测(1s)与前端状态轮询(200ms/2s)
        # 高频调用，若同步执行 _power_on_adapter(最坏走软重启→USB 复位→rmmod 深层链，
        # 数十秒)会阻塞所有调用方；且"识别到适配器但持续无法上电"时，每轮调用都会
        # systemctl restart bluetooth 形成服务重启循环。改为后台执行 + 60s 冷却，
        # status 立即返回当前真实状态，上电结果由后续轮询自然反映。
        global _last_auto_power_at
        now = time.time()
        if now - _last_auto_power_at >= 60.0:
            _last_auto_power_at = now
            logger.warning("蓝牙服务运行中但适配器未上电，后台自动上电(冷却60s)...")
            threading.Thread(target=_power_on_adapter, daemon=True).start()

    if service_active and controller_details and any_powered:
        # 蓝牙服务运行+适配器已上电 但音频端点可能尚未注册完成 需额外检查音频端点就绪 避免首屏误报就绪导致连接失败
        audio_ready = check_bluetooth_audio_ready()
        status = "active" if audio_ready else "starting"
    elif service_active and controller_details:
        status = "service_running"
    elif usb_devices or controller_details:
        status = "hardware_detected"
    else:
        status = "not_detected"

    return {
        "status": status, "service_active": service_active,
        "btctl_installed": bool(run_command(f"which {platform_paths.CMD_BLUETOOTHCTL} 2>/dev/null")['stdout']),
        "controllers": controller_details, "usb_devices": usb_devices,
        "bluetooth_audio_ready": status == "active"
    }

def ensure_controller_up():
    adapter_path = _find_adapter_path()
    if adapter_path:
        try:
            _set_property(BLUEZ_IFACE_ADAPTER, adapter_path, 'Powered', dbus.Boolean(True))
            time.sleep(0.5)
        except dbus.exceptions.DBusException as e:
            logger.debug(f"适配器上电失败: {e}")
    controllers = get_all_controllers()
    return controllers[0]["name"] if controllers else "hci0"

def check_bluetooth_audio_ready():
    # 就绪判定 = “蓝牙音频栈是否就绪、可扫描/配对/连接并承载音频”，而非“是否已有设备连接”。
    #
    # 主判据：pw_dump 中出现 SPA 蓝牙相关节点(node.name/factory.name 含 'bluez')。
    #   WirePlumber 通过 SPA 蓝牙插件(api.bluez5.*)加载后，即使无任何设备连接，也会存在
    #   api.bluez5.enum.dbus 等枚举器/监控节点——这正是“音频栈已就绪、可扫描配对连接”的可靠信号。
    #
    # 辅助判据：BlueZ ObjectManager 下的 org.bluez.MediaEndpoint1。
    #   注意：WirePlumber 注册给 BlueZ 的本地端点归属 WirePlumber 自己的总线名，不在 org.bluez 的
    #   ObjectManager 树内；org.bluez 树内的 MediaEndpoint1 通常只在“设备连接后”才出现。
    #   因此该判据仅作补充确认，不能作为唯一就绪标准，否则无设备时会永远判为“未就绪/启动中”。
    try:
        pw_data = pw_dump()
        if pw_data:
            for obj in pw_data:
                if isinstance(obj, dict):
                    props = obj.get('info', {}).get('props', {})
                    name = props.get('node.name', '').lower()
                    factory = props.get('factory.name', '').lower()
                    if 'bluez' in name or 'bluez' in factory:
                        return True
    except Exception as e:
        logger.debug(f"检查 PipeWire 蓝牙音频就绪失败: {e}")
    try:
        for path, ifaces in _get_managed_objects().items():
            if 'org.bluez.MediaEndpoint1' in ifaces:
                return True
    except dbus.exceptions.DBusException as e:
        logger.debug(f"检查 BlueZ MediaEndpoint 失败: {e}")
    return False

def _ensure_bluetooth_audio_ready():
    if check_bluetooth_audio_ready():
        logger.debug("[音频预检] 蓝牙音频环境已就绪 (bluez 节点/端点已就绪)")
        return True, '已就绪'

    logger.warning("[音频预检] 蓝牙音频环境未就绪，尝试自动修复...")

    from utils import _get_pw_uid
    pw_uid = _get_pw_uid()
    pw_check = run_command(f"pgrep -u {pw_uid} -x pipewire 2>/dev/null") if pw_uid is not None else {'success': False, 'stdout': ''}
    pw_running = bool(pw_check['success'] and pw_check['stdout'].strip())
    if not pw_running or not _pw_socket_exists():
        logger.debug("[音频预检] PipeWire 未运行或 socket 缺失，启动 PipeWire...")
        start_pw_service('pipewire')
        for _ in range(10):
            if _pw_socket_exists():
                break
            time.sleep(0.5)

    if not _pw_socket_exists():
        detail = f"PipeWire运行={'是' if pw_running else '否'}, PipeWire socket缺失, 蓝牙音频组件未就绪"
        logger.error(f"[音频预检] PipeWire socket 未就绪: {detail}")
        return False, detail

    wp_check = run_command(f"pgrep -u {pw_uid} -x wireplumber 2>/dev/null")
    if not (wp_check['success'] and wp_check['stdout'].strip()):
        logger.debug("[音频预检] WirePlumber 未运行，尝试启动...")
        start_pw_service('wireplumber')
        time.sleep(2)

    try:
        ensure_wireplumber_bluez_config()
    except Exception as e:
        logger.warning(f"[音频预检] 部署 WirePlumber 蓝牙配置失败: {e}")

    logger.debug("[音频预检] 等待蓝牙音频组件就绪...")
    for _ in range(16):
        if check_bluetooth_audio_ready():
            logger.debug("[音频预检] 修复成功，蓝牙音频组件已就绪")
            return True, '修复后已就绪'
        time.sleep(0.5)

    logger.error("[音频预检] 修复失败，8秒后蓝牙音频组件仍未就绪")
    wp_recheck = run_command(f"pgrep -u {pw_uid} -x wireplumber 2>/dev/null")
    wp_running = bool(wp_recheck['success'] and wp_recheck['stdout'].strip())

    spa_result = run_command("dpkg -L libspa-0.2-bluetooth 2>/dev/null | grep -E '\\.so$' | head -1")
    spa_ok = bool(spa_result['success'] and spa_result['stdout'].strip())

    detail = f"PipeWire socket={'存在' if _pw_socket_exists() else '缺失'}, WirePlumber运行={'是' if wp_running else '否'}, SPA插件={'存在' if spa_ok else '缺失'}, 蓝牙音频组件未就绪(pw-dump 无 bluez 节点)"
    logger.error(f"[音频预检] 诊断: {detail}")
    return False, detail

def ensure_wireplumber_bluez_config():
    return _wpc.deploy_bluez_config()

def check_bluetooth_connections():
    connected = []
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_DEVICE in ifaces:
                props = ifaces[BLUEZ_IFACE_DEVICE]
                if props.get('Connected', False):
                    mac = _mac_from_path(path)
                    name = str(props.get('Alias', '') or props.get('Name', mac))
                    connected.append({"mac": mac, "name": name})
    except dbus.exceptions.DBusException as e:
        logger.debug(f"检查连接失败: {e}")
    return connected

_activating_devices = {}
_activating_devices_lock = threading.Lock()
_ACTIVATING_TIMEOUT = 30
# 连续自动激活失败后的退避表(秒)：第1次失败后静默60s，第2次180s，第3次起300s。
# 防止 keep-alive 对无法激活的设备(如未开始播放的手机)每分钟反复拉起激活线程，
# 失败→发 bluetooth.changed SSE→前端重渲染→下一轮再来的闪烁循环(runtime.log 20261030)。
_activation_fail_counts = {}
_activation_retry_after = {}
_ACTIVATION_BACKOFF_STEPS = (60, 180, 300)
# 音频 endpoint 被旧 WirePlumber/其他会话占用时，BlueZ 已连接但 PipeWire 无节点。
# 断开重连可让当前 WirePlumber 重新注册 endpoint；120s 冷却避免反复断链。
_audio_sink_recovery_last = {}
_AUDIO_SINK_RECOVERY_COOLDOWN = 120
# 设备 A2DP 方向缓存(UUID 集合在连接期间不变，避免每轮保活重复走 D-Bus)
_audio_role_cache = {}
# 端点级恢复(WirePlumber 重启)冷却：断开重连也救不回时才动用，
# 重启会短暂中断全部音频路由，600s 内最多一次
_WP_ENDPOINT_RESTART_COOLDOWN = 600
_wp_endpoint_restart_last = 0.0

def _get_device_uuid_shorts(mac):
    # 读取设备 UUID 短码集合；设备不存在/无 UUID 返回空集合
    device_path = _find_device_path(mac)
    if not device_path:
        return set()
    try:
        uuids = _get_property(BLUEZ_IFACE_DEVICE, device_path, 'UUIDs') or []
    except dbus.exceptions.DBusException as e:
        logger.debug(f"读取设备 {mac} UUID 失败: {e}")
        return set()
    return {_extract_bt_uuid_short(u) for u in uuids}

def _get_device_audio_role(mac):
    # 判断设备相对本机的 A2DP 方向：
    #   'sink'   音箱/耳机(暴露 AudioSink 110B)：本机推流给它，走 activate_bluez_sink
    #   'source' 手机等(暴露 AudioSource 110A)：它推流给本机，节点 bluez_source.* / bluez_input.*
    #            由设备端发起播放(AVDTP transport)才创建，本机无法主动拉起
    #   ''       未知(UUID 未就绪/非音频设备)：按传统 sink 兜底处理
    cached = _audio_role_cache.get(mac)
    if cached:
        return cached
    shorts = _get_device_uuid_shorts(mac)
    role = ''
    if _A2DP_SINK_UUID in shorts:
        role = 'sink'
    elif _A2DP_SOURCE_UUID in shorts:
        role = 'source'
    if role:
        _audio_role_cache[mac] = role
    return role

def _device_has_bluez_node(mac, pw_data=None):
    # 判断指定设备的 bluez 节点是否已出现(输出/输入任一)
    if pw_data is None:
        pw_data = pw_dump()
    mac_us = mac.replace(':', '_').lower()
    return any(
        isinstance(obj, dict) and obj.get('type') == 'PipeWire:Interface:Node'
        and mac_us in str(obj.get('info', {}).get('props', {}).get('node.name', '') or '').lower()
        for obj in pw_data
    )

def _bluez_pw_stats(mac):
    # 诊断辅助：pw-dump 中该设备的 bluez Device 对象与 Node 数量。
    # Device 有/Node 无 = 监控看到了设备但 transport 未建立(端点协商层问题)；
    # Device 也无 = WirePlumber bluez 监控根本没接管该设备。
    pw_data = pw_dump()
    mac_us = mac.replace(':', '_').lower()
    mac_colon = mac.upper()
    devices = nodes = 0
    for obj in pw_data:
        if not isinstance(obj, dict):
            continue
        props = obj.get('info', {}).get('props', {}) or {}
        if obj.get('type') == 'PipeWire:Interface:Device':
            addr = str(props.get('api.bluez5.address', '') or '').upper()
            dev_name = str(props.get('device.name', '') or '').lower()
            if addr == mac_colon or (mac_us in dev_name):
                devices += 1
        elif obj.get('type') == 'PipeWire:Interface:Node':
            if mac_us in str(props.get('node.name', '') or '').lower():
                nodes += 1
    return f"PW蓝牙Device对象={devices}, 本设备节点={nodes}"

def _other_pw_instances():
    # 检测非 root 用户的 pipewire/wireplumber/pipewire-pulse 实例(桌面会话)。
    # 它们会向 BlueZ 注册自己的 MediaEndpoint：蓝牙 transport 可能被协商到
    # 桌面会话的端点上，root 侧(本应用管理的) PipeWire 因此永远看不到
    # bluez 节点——表现为"已连接但长期等待音频接管"，且重启 WirePlumber 无效。
    try:
        result = run_command(
            "ps -eo user,pid,comm 2>/dev/null | grep -E 'pipewire|wireplumber' | grep -v -E '^[[:space:]]*root'",
            timeout=3)
        return [l.strip() for l in (result.get('stdout') or '').splitlines() if l.strip()]
    except Exception:
        return []

def keep_bluetooth_alive():
    if _is_manual_power_off():
        return
    _ensure_bluetoothd()
    connected = check_bluetooth_connections()
    for dev in connected:
        device_path = _find_device_path(dev['mac'])
        if device_path:
            try:
                _set_property(BLUEZ_IFACE_DEVICE, device_path, 'Trusted', dbus.Boolean(True))
            except dbus.exceptions.DBusException as e:
                logger.debug(f"设置设备 Trusted 属性失败: {e}")
    pw_data = pw_dump()
    for dev in connected:
        mac_us = dev['mac'].replace(':', '_')
        has_sink = any(
            isinstance(obj, dict) and obj.get('type') == 'PipeWire:Interface:Node'
            and 'bluez' in obj.get('info', {}).get('props', {}).get('node.name', '').lower()
            and mac_us.lower() in obj.get('info', {}).get('props', {}).get('node.name', '').lower()
            for obj in pw_data
        )
        mac = dev['mac']
        if not has_sink and _get_device_audio_role(mac) == 'source':
            # 手机等 A2DP source 设备：bluez_source.* / bluez_input.* 节点由设备端开始播放才创建，
            # "已连接但无节点"是正常待播状态而非故障。不拉起激活线程，
            # 避免周期性"激活失败"误报与前端闪烁。
            logger.debug(f"设备 {mac} 为 A2DP source，输入节点将在设备端开始播放后出现，无需激活")
            continue
        if has_sink:
            # 节点已出现：清除该设备的失败退避状态
            with _activating_devices_lock:
                _activation_fail_counts.pop(mac, None)
                _activation_retry_after.pop(mac, None)
        else:
            with _activating_devices_lock:
                if mac in _activating_devices:
                    if time.time() - _activating_devices[mac] > _ACTIVATING_TIMEOUT:
                        _activating_devices.pop(mac, None)
                    else:
                        continue
                # 退避期内跳过：连续失败的设备等退避窗口过了再自动重试
                if time.time() < _activation_retry_after.get(mac, 0):
                    continue
                _activating_devices[mac] = time.time()
            threading.Thread(target=_activate_audio, args=(mac,), daemon=True).start()

def _activate_audio(mac):
    ok = False
    try:
        ok = _trust_and_activate_audio(mac) or False
    finally:
        with _activating_devices_lock:
            _activating_devices.pop(mac, None)
        if ok:
            with _activating_devices_lock:
                if _activation_fail_counts.pop(mac, None) is not None:
                    _activation_retry_after.pop(mac, None)
                    logger.info(f"蓝牙设备 {mac} 音频激活成功，已重置失败退避")
        else:
            with _activating_devices_lock:
                fails = _activation_fail_counts.get(mac, 0) + 1
                _activation_fail_counts[mac] = fails
                backoff = _ACTIVATION_BACKOFF_STEPS[min(fails, len(_ACTIVATION_BACKOFF_STEPS)) - 1]
                _activation_retry_after[mac] = time.time() + backoff
            # 关键诊断：无节点时区分三种根因——设备没有 A2DP sink 能力 /
            # WirePlumber 未注册 bluez endpoint / endpoint 正常但协商失败。
            # 这些信息决定下一步修复动作，也是排查"长期等待音频接管"的依据。
            shorts = _get_device_uuid_shorts(mac)
            ready = check_bluetooth_audio_ready()
            logger.warning(
                f"蓝牙设备 {mac} 音频激活连续 {fails} 次失败，{backoff}s 内暂停自动激活。"
                f"诊断: A2DP输出(110B)={'有' if _A2DP_SINK_UUID in shorts else '无'}, "
                f"A2DP输入(110A)={'有' if _A2DP_SOURCE_UUID in shorts else '无'}, "
                f"HFP(111E)={'有' if '111E' in shorts else '无'}, "
                f"蓝牙音频环境就绪={ready}, {_bluez_pw_stats(mac)}, "
                f"非root音频实例={_other_pw_instances() or '无'}")
            # 蓝牙音频环境未就绪 = WirePlumber 根本没有注册 bluez endpoint，
            # 断开重连无法恢复；须重部署配置并重启 WirePlumber
            # (deploy_bluez_config 内部有 600s 自愈冷却与活跃流守卫，不会风暴)
            if not ready:
                try:
                    logger.warning(f"蓝牙设备 {mac} 激活失败且蓝牙音频环境未就绪，尝试重部署 WirePlumber 蓝牙配置")
                    ensure_wireplumber_bluez_config()
                except Exception as e:
                    logger.warning(f"重部署 WirePlumber 蓝牙配置失败: {e}")

def _restart_wireplumber_for_endpoints(mac):
    """端点级最后一级恢复：重启 WirePlumber 使其重新向 BlueZ 注册 MediaEndpoint。

    适用场景(由日志实证)：设备 A2DP 能力正常(110B=有)、check_bluetooth_audio_ready=True
    (bluez 枚举节点存在)，但 Connect 半秒即成功、始终无 bluez_output 节点——
    即 WirePlumber 进程活着而端点注册已丢失。此时断开重连无效(BlueZ 侧没有
    音频端点可协商)，唯一有效动作是重启 WirePlumber 触发端点重注册。
    600s 冷却防止重启风暴(重启会短暂中断全部音频路由)。
    """
    global _wp_endpoint_restart_last
    now = time.time()
    if now - _wp_endpoint_restart_last < _WP_ENDPOINT_RESTART_COOLDOWN:
        remaining = int(_WP_ENDPOINT_RESTART_COOLDOWN - (now - _wp_endpoint_restart_last))
        logger.debug(f"WirePlumber 端点恢复重启冷却期内(剩余 {remaining}s)，跳过 (设备 {mac})")
        return False
    _wp_endpoint_restart_last = now
    others = _other_pw_instances()
    if others:
        logger.warning(
            f"检测到非 root 音频会话: {others}。蓝牙 transport 可能被协商到该会话的端点，"
            f"root 侧(本应用管理的) PipeWire 因此看不到节点。先停止该会话的音频实例，"
            f"再重启 root 侧 WirePlumber 重新注册端点")
        # 停止抢占端点的桌面会话实例(PipeBridge 以 root 独占管理音频)。
        # 实测根因：桌面会话 WirePlumber 的端点抢走了蓝牙 transport，
        # root 侧重启无法解决，必须先移除竞争端点
        try:
            from utils import _stop_nonroot_pw_instances
            _stop_nonroot_pw_instances()
        except Exception as e:
            logger.warning(f"停止非 root 音频会话失败: {e}")
    try:
        from system_manager import get_wp_config_manager
        logger.warning(
            f"设备 {mac} 断开重连后仍无音频节点，判定为 WirePlumber 蓝牙端点注册丢失，"
            f"重启 WirePlumber 重新注册端点")
        get_wp_config_manager().restart_wireplumber()
    except Exception as e:
        logger.warning(f"重启 WirePlumber 失败: {e}")
        return False
    # WirePlumber 启动并重注册端点
    time.sleep(3)
    if _device_has_bluez_node(mac):
        logger.info(f"设备 {mac} 在 WirePlumber 重启后音频节点已出现")
        return True
    # 端点已重注册，但已连接设备不会自动重协商 transport：断开重连一次。
    # 本路径自身有 600s 冷却，故绕过单设备 120s 冷却(上次恢复刚消耗过)
    _audio_sink_recovery_last.pop(mac, None)
    ok = _recover_audio_sink_by_reconnect(mac)
    if ok:
        logger.info(f"设备 {mac} 在 WirePlumber 重启+重连后音频节点已恢复")
    return ok

def _recover_audio_sink_by_reconnect(mac):
    # 针对“BlueZ 已连接但 PipeWire 没有 bluez_output.*”的恢复。
    # 典型场景：应用/系统重启时，旧 WirePlumber 或其他用户会话曾注册过 BlueZ endpoint；
    # 新的 root WirePlumber 启动后无法接管已存在的 transport，表现为设备已连接但无音频节点。
    # 断开并重连该设备可让当前 WirePlumber 重新协商 A2DP/HFP endpoint。
    now = time.time()
    if now - _audio_sink_recovery_last.get(mac, 0) < _AUDIO_SINK_RECOVERY_COOLDOWN:
        logger.debug(f"设备 {mac} 音频 endpoint 恢复重连处于冷却期，跳过")
        return False
    _audio_sink_recovery_last[mac] = now

    device_path = _find_device_path(mac)
    if not device_path:
        logger.warning(f"音频 endpoint 恢复失败: 未找到设备 {mac}")
        return False

    logger.warning(f"设备 {mac} 已连接但 PipeWire 未接管音频，尝试断开重连以恢复 endpoint")
    # 抑制自动重连管理器：它监听到断开事件后会自行发起重连，与本恢复流程的
    # Disconnect→Connect 竞争(日志中"计划重连/停止重连"交错)。恢复流程自己做
    # 受控重连；重连成功后管理器会自动清除手动断开标记。
    try:
        rm = _get_reconnect_manager()
        if rm:
            rm.mark_manual_disconnect(mac)
    except Exception as e:
        logger.debug(f"标记手动断开(抑制自动重连)失败: {e}")
    try:
        _get_object(device_path).Disconnect(dbus_interface=BLUEZ_IFACE_DEVICE)
    except dbus.exceptions.DBusException as e:
        logger.warning(f"设备 {mac} 恢复重连时断开失败(继续尝试连接): {e}")

    time.sleep(2)
    try:
        _get_object(device_path).Connect(dbus_interface=BLUEZ_IFACE_DEVICE)
    except dbus.exceptions.DBusException as e:
        logger.warning(f"设备 {mac} 恢复重连失败: {e}")
        return False

    import audio_manager
    # 轻量轮询：每秒只查节点是否出现(不调 activate_bluez_sink——它内部带 3 次重试，
    # 节点不存在时每次空耗约 5s，旧写法 15 轮可拖到 90s+ 并超出前端超时)。
    # 节点出现后再做一次 A2DP profile 激活。
    mac_us = mac.replace(':', '_').lower()
    for _ in range(30):
        time.sleep(1)
        pw_data = pw_dump()
        has_node = any(
            isinstance(obj, dict) and obj.get('type') == 'PipeWire:Interface:Node'
            and mac_us in str(obj.get('info', {}).get('props', {}).get('node.name', '') or '').lower()
            for obj in pw_data
        )
        if has_node and audio_manager.activate_bluez_sink(mac):
            logger.info(f"设备 {mac} 断开重连后音频 endpoint 已恢复")
            return True
    logger.warning(f"设备 {mac} 断开重连后仍未恢复音频 endpoint")
    return False

def install_bluetooth_driver():
    pkgs = ["bluez", "bluez-tools", "libspa-0.2-bluetooth", "pipewire", "pipewire-pulse", "wireplumber"]
    missing = []
    for pkg in pkgs:
        check = run_command(f"dpkg -s {shlex.quote(pkg)} 2>/dev/null | grep -c '^Status: install ok installed'")
        if not check["stdout"] or "0" in check["stdout"]:
            missing.append(pkg)
    if missing:
        result = run_command(f"apt-get update -qq && apt-get install -y -qq {' '.join(shlex.quote(p) for p in missing)}", timeout=180)
        if not result["success"]:
            raise CommandError(result["stderr"] or "蓝牙驱动安装失败")
    run_command(f"{platform_paths.CMD_SYSTEMCTL} enable bluetooth 2>/dev/null")
    run_command(f"{platform_paths.CMD_SYSTEMCTL} start bluetooth 2>/dev/null")
    time.sleep(2)
    _ensure_bluetoothd()
    ensure_controller_up()
    _power_on_adapter()
    config.set_bt_power_enabled(True)
    return "蓝牙驱动安装成功"

def _refresh_link_status(duration=1.5):
    """强制 Discovery 刷新所有适配器的设备链路状态，消除 stale 缓存。
    供配对/连接前调用，确保 BlueZ 拥有最新设备广播信息。"""
    adapter_paths = _find_all_adapter_paths()
    if not adapter_paths:
        return
    started_adapters = []
    try:
        with _discovery_lock:
            for ap in adapter_paths:
                try:
                    adapter = dbus.Interface(_get_object(ap), BLUEZ_IFACE_ADAPTER)
                    adapter.StartDiscovery()
                    started_adapters.append(adapter)
                except dbus.exceptions.DBusException as e:
                    logger.debug(f"[Discovery刷新] 适配器 {ap} StartDiscovery 失败: {e}")
            time.sleep(duration)
    except Exception as e:
        logger.debug(f"[Discovery刷新] 失败(忽略): {e}")
    finally:
        for adapter in started_adapters:
            try:
                adapter.StopDiscovery()
            except dbus.exceptions.DBusException as e:
                logger.debug(f"[Discovery刷新] StopDiscovery 失败: {e}")


def _discover_device_until_found(mac, timeout=8.0, poll_interval=0.5, all_adapters=True):
    # 公共设备发现：在所有(或首个)适配器上开启 Discovery，轮询等待目标 mac 出现在 D-Bus 中，
    # 命中或超时后统一 StopDiscovery。供「连接前快速扫描」和「配对前扫描」复用，统一超时/锁/清理行为。
    # 返回 True 表示已在 managed objects 中发现该设备。
    if _find_device_path(mac):
        return True
    adapter_paths = _find_all_adapter_paths()
    if not adapter_paths:
        return False
    if not all_adapters:
        adapter_paths = adapter_paths[:1]

    started = []
    try:
        with _discovery_lock:
            for ap in adapter_paths:
                try:
                    adapter = dbus.Interface(_get_object(ap), BLUEZ_IFACE_ADAPTER)
                    adapter.StartDiscovery()
                    started.append(adapter)
                except dbus.exceptions.DBusException as e:
                    logger.debug(f"[发现] 适配器 {ap} StartDiscovery 失败: {e}")
            try:
                deadline = time.time() + timeout
                while time.time() < deadline:
                    time.sleep(poll_interval)
                    if _find_device_path(mac):
                        return True
                return _find_device_path(mac) is not None
            finally:
                for adapter in started:
                    try:
                        adapter.StopDiscovery()
                    except dbus.exceptions.DBusException as e:
                        logger.debug(f"停止设备发现失败: {e}")
    except dbus.exceptions.DBusException as e:
        logger.debug(f"[发现] {mac} 设备发现失败: {e}")
    return _find_device_path(mac) is not None

def scan_devices():
    if _is_manual_power_off():
        raise InvalidParamError("蓝牙电源已关闭，请先开启电源")

    with _connecting_lock:
        # 条目结构为 [lock, 引用计数]，判断"正在连接中"看锁本身是否被持有
        active = [m for m, l in _connecting_devices_lock.items() if l[0].locked()]
    if active:
        raise InvalidParamError(f"有设备正在连接中 ({', '.join(active)})，请稍后扫描")

    _ensure_bluetoothd()
    adapter_paths = _find_all_adapter_paths()
    if not adapter_paths:
        return []

    for adapter_path in adapter_paths:
        try:
            _set_property(BLUEZ_IFACE_ADAPTER, adapter_path, 'Powered', dbus.Boolean(True))
        except dbus.exceptions.DBusException as e:
            logger.debug(f"设置适配器属性失败: {e}")
    time.sleep(0.5)

    collected = []

    def on_interfaces_added(path, interfaces):
        if BLUEZ_IFACE_DEVICE in interfaces:
            props = interfaces[BLUEZ_IFACE_DEVICE]
            mac = _mac_from_path(path)
            name = str(props.get('Alias', '') or props.get('Name', mac))
            rssi = props.get('RSSI')
            if mac not in [d['mac'] for d in collected]:
                collected.append({"mac": mac, "name": name, "rssi": rssi if rssi is not None else None})

    bus = _get_system_bus()
    signal_match = bus.add_signal_receiver(
        on_interfaces_added,
        dbus_interface='org.freedesktop.DBus.ObjectManager',
        signal_name='InterfacesAdded'
    )

    try:
        with _discovery_lock:
            started_adapters = []
            for adapter_path in adapter_paths:
                try:
                    adapter = dbus.Interface(_get_object(adapter_path), BLUEZ_IFACE_ADAPTER)
                    # 仅设置 Transport:auto 覆盖 BR/EDR + LE 全类型设备；
                    # 不设 DuplicateData:False —— 该选项会让 BlueZ 对同一设备的重复广播去重、
                    # 停止上报后续广播包，导致「首包不含完整信息、靠后续包补全」的设备被漏发现或信息残缺，
                    # 是「扫描不出所有设备」的诱因之一。个别 BlueZ/适配器不支持 filter 时不阻断裸扫。
                    try:
                        adapter.SetDiscoveryFilter({'Transport': dbus.String('auto')})
                    except dbus.exceptions.DBusException as e:
                        logger.debug(f"SetDiscoveryFilter 不支持或失败，继续裸扫: {e}")
                    adapter.StartDiscovery()
                    started_adapters.append(adapter)
                except dbus.exceptions.DBusException as e:
                    logger.debug(f"启动设备发现失败: {e}")

            # 发现窗口策略：兼顾「扫全」与「不空等」。
            #   MIN_SCAN  最小保底扫描时长：无论如何先扫满这段，给慢广播/省电 BLE/已休眠
            #             经典设备充分的露面机会——这是「扫全」的关键，不可被早停跳过。
            #   QUIET_GAP 静默早停窗口：过了最小时长后，若连续这么久没有任何新设备出现，
            #             判定环境已扫尽，提前结束，避免设备稀少时空等到上限。
            #   MAX_SCAN  最大总时长上限：兜底，防止个别设备零星广播把扫描无限拖长。
            # InterfacesAdded 信号在整个窗口内持续把新设备收进 collected。
            MIN_SCAN = 15.0
            QUIET_GAP = 8.0
            MAX_SCAN = 30.0
            start_ts = time.time()
            last_count = len(collected)
            last_change = start_ts
            while True:
                time.sleep(0.2)
                now = time.time()
                elapsed = now - start_ts
                cur = len(collected)
                if cur != last_count:
                    last_count = cur
                    last_change = now
                if elapsed >= MAX_SCAN:
                    break
                # 仅在超过最小保底时长后，才允许「静默早停」生效
                if elapsed >= MIN_SCAN and (now - last_change) >= QUIET_GAP:
                    break

            for adapter in started_adapters:
                try:
                    adapter.StopDiscovery()
                except Exception as e:
                    logger.debug(f"停止设备发现失败: {e}")
    finally:
        signal_match.remove()

    all_devices = list(collected)
    seen_macs = {d["mac"] for d in all_devices}
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_DEVICE in ifaces:
                mac = _mac_from_path(path)
                if mac not in seen_macs and mac != "00:00:00:00:00:00":
                    props = ifaces[BLUEZ_IFACE_DEVICE]
                    name = str(props.get('Alias', '') or props.get('Name', mac))
                    seen_macs.add(mac)
                    rssi = props.get('RSSI')
                    dev_entry = {"mac": mac, "name": name}
                    if rssi is not None:
                        dev_entry["rssi"] = rssi
                    all_devices.append(dev_entry)
    except dbus.exceptions.DBusException as e:
        logger.debug(f"获取 managed objects 补充设备列表失败: {e}")

    # 用 device_aliases 补充自定义名称
    aliases = config.get_device_aliases()
    for d in all_devices:
        mac = d["mac"].upper()
        if mac in aliases:
            d["alias"] = aliases[mac]
            if not d.get("name"):
                d["name"] = aliases[mac]

    # 扫描结果为运行时数据，不持久化到配置文件
    return all_devices

def _enrich_device_info(mac, name=""):
    _ensure_bluetoothd()
    alias = config.get_device_alias(mac)
    device_info = {
        "mac": mac.upper(), "name": name or alias or "Unknown",
        "connected": False, "type": "", "paired": True, "trusted": False, "blocked": False,
        "alias": alias, "icon": "", "vendor": "", "battery": "", "is_audio": False,
        "bt_audio_role": "sink"
    }

    device_path = _find_device_path(mac)
    if not device_path:
        return device_info

    try:
        props = _get_properties(BLUEZ_IFACE_DEVICE, device_path)
        device_info["connected"] = bool(props.get('Connected', False))
        device_info["paired"] = bool(props.get('Paired', False))
        device_info["trusted"] = bool(props.get('Trusted', False))
        device_info["blocked"] = bool(props.get('Blocked', False))
        device_info["services_resolved"] = bool(props.get('ServicesResolved', False))
        if props.get('Class'):
            device_info["device_class"] = '0x{:06X}'.format(int(props['Class']))
        if device_info.get('connected'):
            rssi_val = get_connected_rssi(mac)
            if rssi_val:
                device_info["rssi"] = rssi_val
            elif props.get('RSSI') is not None:
                device_info["rssi"] = str(props['RSSI']) + " dBm"
            else:
                try:
                    rssi_dbus = _get_property(BLUEZ_IFACE_DEVICE, device_path, 'RSSI')
                    if rssi_dbus is not None:
                        device_info["rssi"] = str(rssi_dbus) + " dBm"
                except dbus.exceptions.DBusException as e:
                    logger.debug(f"获取 RSSI 失败: {e}")
        else:
            if props.get('RSSI') is not None:
                device_info["rssi"] = str(props['RSSI']) + " dBm"
            else:
                try:
                    rssi_dbus = _get_property(BLUEZ_IFACE_DEVICE, device_path, 'RSSI')
                    if rssi_dbus is not None:
                        device_info["rssi"] = str(rssi_dbus) + " dBm"
                except dbus.exceptions.DBusException as e:
                    logger.debug(f"获取 RSSI 失败: {e}")
        if props.get('TxPower'):
            device_info["tx_power"] = str(props['TxPower']) + " dBm"
        if props.get('Alias'):
            alias = str(props['Alias']).strip()
            if alias:
                device_info["alias"] = alias
        if props.get('Icon'):
            device_info["icon"] = str(props['Icon']).strip()
            device_info["type"] = device_info["icon"]
        if props.get('UUIDs'):
            uuids = props['UUIDs']
            if uuids:
                device_info["uuid"] = [str(u) for u in uuids]
                if not device_info.get("type"):
                    device_info["type"] = _guess_type_from_uuids(uuids)
                uuid_shorts = {_extract_bt_uuid_short(u) for u in uuids}
                if uuid_shorts & _AUDIO_UUID_SHORTS:
                    device_info["is_audio"] = True
                has_a2dp_sink = _A2DP_SINK_UUID in uuid_shorts
                has_a2dp_source = _A2DP_SOURCE_UUID in uuid_shorts
                if has_a2dp_sink:
                    device_info["bt_audio_role"] = 'sink'
                elif has_a2dp_source:
                    device_info["bt_audio_role"] = 'source'
        if props.get('Modalias'):
            device_info["modalias"] = str(props['Modalias']).strip()
        if props.get('Name') and (not device_info.get("name") or device_info.get("name") == "Unknown"):
            device_info["name"] = str(props['Name']).strip()
        if props.get('Appearance'):
            appearance_val = int(props['Appearance'])
            device_info["appearance"] = _BT_APPEARANCE.get(appearance_val, f'0x{appearance_val:04X}')
            if appearance_val in _AUDIO_APPEARANCES:
                device_info["is_audio"] = True
                if not device_info.get("type"):
                    device_info["type"] = 'audio-headset' if appearance_val in (0x0401, 0x0402, 0x0403, 0x0410, 0x0411, 0x0412) else 'audio-speakers'
            if appearance_val in _PHONE_APPEARANCE_RANGE:
                device_info["bt_audio_role"] = 'source'
            if not device_info.get("type"):
                if appearance_val in _KEYBOARD_APPEARANCES:
                    device_info["type"] = 'input-keyboard'
                elif appearance_val in _MOUSE_APPEARANCES:
                    device_info["type"] = 'input-mouse'
                elif appearance_val in _GAMEPAD_APPEARANCES:
                    device_info["type"] = 'input-joystick'
        if props.get('AddressType'):
            addr_type = str(props['AddressType']).strip()
            device_info["address_type"] = '公网' if addr_type == 'public' else '随机'
        if props.get('Adapter'):
            device_info["adapter_path"] = str(props['Adapter'])
        if props.get('ManufacturerData'):
            mfr_data = dict(props['ManufacturerData'])
            mfr_ids = list(mfr_data.keys())
            if mfr_ids:
                mfr_id = int(str(mfr_ids[0]))
                mfr_name = _BT_MANUFACTURER.get(mfr_id, f'0x{mfr_id:04X}')
                device_info["vendor"] = mfr_name
                device_info["manufacturer_id"] = f"0x{mfr_id:04X}"
        try:
            battery_props = _get_properties(BLUEZ_IFACE_BATTERY, device_path)
            if battery_props.get('Percentage') is not None:
                device_info["battery"] = str(int(battery_props['Percentage'])) + '%'
        except dbus.exceptions.DBusException as e:
            logger.debug(f"获取电池信息失败: {e}")
    except dbus.exceptions.DBusException as e:
        logger.debug(f"获取设备信息失败: {e}")

    return device_info

def get_connected_rssi(mac):
    
    try:
        out = run_command(f"{platform_paths.CMD_HCITOOL} rssi {shlex.quote(mac)} 2>/dev/null", timeout=3)
        out_text = out.get('stdout', '') + out.get('stderr', '')
        if 'RSSI return value' in out_text:
            m = re.search(r'-?\d+', out_text.split('RSSI return value')[-1])
            if m:
                return m.group() + " dBm"
    except Exception as e:
        logger.debug(f"获取设备 {mac} RSSI 失败: {e}")
    return None

def get_paired_devices():
    _ensure_bluetoothd()
    devices = []
    seen = set()

    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_DEVICE in ifaces:
                props = ifaces[BLUEZ_IFACE_DEVICE]
                if props.get('Paired', False):
                    mac = _mac_from_path(path)
                    if mac not in seen:
                        seen.add(mac)
                        name = str(props.get('Alias', '') or props.get('Name', mac))
                        devices.append(_enrich_device_info(mac, name))
    except dbus.exceptions.DBusException as e:
        logger.debug(f"获取已配对设备失败: {e}")

    # 补充 device_aliases 中的自定义名称到已发现设备
    try:
        aliases = config.get_device_aliases()
        for dev in devices:
            custom_alias = aliases.get(dev.get('mac', '').upper())
            if custom_alias:
                dev['alias'] = custom_alias
                if not dev.get('name') or dev['name'] == dev.get('mac'):
                    dev['name'] = custom_alias
    except Exception as e:
        logger.debug(f"应用 device_aliases 失败: {e}")

    return devices

def _match_dbus_error(msg, translations, default):
    # BlueZ D-Bus 错误信息归一化匹配的公共实现:
    # 去除大小写/下划线/空格差异后按顺序匹配翻译表, 命中返回中文, 否则返回默认文案。
    msg_norm = msg.lower().replace('_', '').replace(' ', '')
    for key, cn in translations:
        if key.lower().replace('_', '') in msg_norm:
            return cn
    return default

def _translate_pairing_error(msg):
    translations = [
        ('AlreadyExists', '设备已配对，请先删除后重试'),
        ('ConnectionAttemptFailed', '连接尝试失败'),
        ('AuthenticationRejected', '配对被拒绝'),
        ('AuthenticationTimeout', '配对验证超时'),
        ('AuthenticationFailed', '配对验证失败'),
        ('InProgress', '配对正在进行中，请稍后重试'),
        ('DoesNotExist', '设备未找到，请重新扫描'),
        ('NotSupported', '操作不支持'),
        ('InvalidArgs', '参数无效'),
        ('NotReady', '蓝牙未就绪，请稍后重试'),
        ('Failed', '配对失败，请确认设备处于可配对模式'),
    ]
    cn = _match_dbus_error(msg, translations, None)
    if cn is not None:
        return cn
    if '设备' in msg and '未找到' in msg:
        return msg
    return '配对失败，请重试'

def _translate_connection_error(msg):
    translations = [
        ('AlreadyConnected', '设备已连接'),
        ('ConnectionAttemptFailed', '连接尝试失败'),
        ('ResourceNotAvailable', '资源不可用，请检查蓝牙服务'),
        ('AuthenticationRejected', '连接被拒绝'),
        ('AuthenticationTimeout', '连接验证超时'),
        ('AuthenticationFailed', '连接验证失败'),
        ('InProgress', '连接正在进行中，请稍后'),
        ('DoesNotExist', '设备未找到，请重新扫描'),
        ('NotAvailable', '蓝牙服务不可用'),
        ('NotSupported', '操作不支持'),
        ('NotReady', '蓝牙未就绪，请稍后'),
        ('Failed', '连接失败，请重试'),
    ]
    return _match_dbus_error(msg, translations, '连接失败，请重试')

def _translate_disconnect_error(msg):
    translations = [
        ('DoesNotExist', '设备未找到'),
        ('NotConnected', '设备未连接'),
        ('NotReady', '蓝牙未就绪'),
        ('Failed', '操作失败'),
    ]
    return _match_dbus_error(msg, translations, '操作失败，请重试')

def _is_pairing_invalid_error(error):
    # 判断已配对设备的连接失败是否源于"配对记录失效"(需删配对重配)。
    # 仅认证类失败(AuthenticationFailed/AuthenticationRejected)视为配对失效；
    # 连接超时、profile 暂不可用等临时性错误保留配对密钥，交由用户/重连重试。
    if error is None:
        return False
    msg = str(getattr(error, 'message', '') or error).lower()
    return 'authenticationfailed' in msg or 'authenticationrejected' in msg or '认证失败' in msg

def pair_device(mac, pin=None):
    logger.debug(f"[配对入口] pair_device({mac}, pin={'有' if pin else '无'})")
    if _is_manual_power_off():
        logger.warning(f"[配对入口] {mac} 蓝牙电源已关闭")
        raise InvalidParamError("蓝牙电源已关闭，请先开启电源")
    _ensure_bluetoothd()
    if not get_all_controllers():
        logger.error(f"[配对入口] {mac} 未检测到蓝牙控制器")
        raise DeviceNotFoundError("未检测到蓝牙控制器")
    if not _power_on_adapter():
        logger.error(f"[配对入口] {mac} 蓝牙控制器无法上电")
        raise CommandError("蓝牙控制器无法上电")

    device_name = mac
    device_path = _find_device_path(mac)
    if device_path:
        try:
            alias = _get_property(BLUEZ_IFACE_DEVICE, device_path, 'Alias')
            if alias:
                device_name = alias
        except dbus.exceptions.DBusException as e:
            logger.debug(f"获取设备 Alias 失败: {e}")

    if device_path:
        try:
            already_paired = bool(_get_property(BLUEZ_IFACE_DEVICE, device_path, 'Paired'))
            already_connected = bool(_get_property(BLUEZ_IFACE_DEVICE, device_path, 'Connected'))
            logger.debug(f"[配对入口] {mac} 状态检查: paired={already_paired}, connected={already_connected}")
            if already_paired and already_connected:
                logger.debug(f"[配对入口] {mac} 已配对且已连接，直接返回")
                return {
                    "data": f"设备 {device_name} 已配对并已连接",
                    "connected": True, "device_name": device_name
                }
            if already_paired:
                logger.debug(f"[配对入口] {mac} 已配对但未连接，尝试连接...")
                connect_error = None
                try:
                    connect_device(mac)
                except Exception as e:
                    connect_error = e
                    logger.warning(f"[配对入口] {mac} 已配对设备连接失败: {e}")
                if connect_error is None:
                    try:
                        _set_property(BLUEZ_IFACE_DEVICE, device_path, 'Trusted', dbus.Boolean(True))
                    except dbus.exceptions.DBusException as e:
                        logger.debug(f"设置设备 Trusted 属性失败: {e}")
                    threading.Thread(target=_trust_and_activate_audio, args=(mac,), daemon=True).start()
                    return {
                        "data": f"设备 {device_name} 已连接",
                        "connected": True, "device_name": device_name
                    }
                # 收窄：仅当配对记录本身失效(认证类失败)时才删除旧配对重配；
                # 连接超时/profile 暂不可用等临时性失败保留配对密钥，直接上报让用户/重连重试，
                # 避免误删有效配对导致下次需重新走完整配对流程。
                if not _is_pairing_invalid_error(connect_error):
                    logger.debug(f"[配对入口] {mac} 连接失败为临时性错误，保留配对，向上报错")
                    raise connect_error
                logger.debug(f"[配对入口] {mac} 配对记录已失效，删除旧记录重新配对")
                try:
                    adapter_path = _find_adapter_path()
                    if adapter_path:
                        adapter = dbus.Interface(_get_object(adapter_path), BLUEZ_IFACE_ADAPTER)
                        adapter.RemoveDevice(device_path)
                except dbus.exceptions.DBusException:
                    try:
                        run_command(f"{platform_paths.CMD_BLUETOOTHCTL} remove {shlex.quote(mac)} 2>/dev/null", timeout=10)
                    except Exception as e:
                        logger.debug(f"bluetoothctl remove 删除旧配对记录失败: {e}")
                time.sleep(1)
        except dbus.exceptions.DBusException as e:
            logger.debug(f"[配对入口] {mac} 检查配对状态失败: {e}")

    if not _find_device_path(mac):
        logger.debug(f"[配对入口] {mac} 不在 D-Bus 中，触发扫描（最多8秒）...")
        _discover_device_until_found(mac, timeout=8.0)
        if not _find_device_path(mac):
            logger.error(f"[配对入口] {mac} 扫描后仍未在 D-Bus 中发现")
            raise DeviceNotFoundError(f"未找到设备 {device_name}，请重新扫描后重试")

    # 配对前强制 Discovery 刷新 1.5s，消除 stale 链路状态（与连接流程一致）
    # 避免已扫描但链路过期的设备触发 AuthenticationTimeout
    logger.debug(f"[配对入口] {mac} 配对前 Discovery 刷新链路状态...")
    _refresh_link_status()

    logger.debug(f"[配对入口] {mac} 开始执行配对...")
    try:
        _pair_device_interactive(mac, pin=pin)
    except InvalidParamError as e:
        if not pin and isinstance(e, PairingNeedPinError):
            raise PairingNeedPinError('需要PIN码', device_name=getattr(e, 'device_name', None) or device_name)
        raise
    except CommandError as e:
        raise CommandError(e.message, command=e.command)

    logger.info(f"[配对入口] {mac} 配对成功，尝试自动连接...")

    # 配对后 BlueZ 可能已自动建立 ACL 连接(Connected=True)，但不保证 A2DP 音频 profile
    # 已激活。必须调用 device.Connect() 来触发所有支持的 profile(含 A2DP)协商，
    # 否则 PipeWire 不会注册蓝牙 sink 节点，音频激活会失败。
    # 因此无论 Connected 状态如何，都走 connect_device(force_connect=True)，
    # 它会调用 _connect_device_interactive → device.Connect() 来激活 A2DP profile。
    connected = False
    try:
        connect_device(mac, force_connect=True)
        connected = True
    except Exception as e:
        logger.warning(f"[配对入口] {mac} 配对后自动连接失败: {e}")

    if connected:
        logger.debug(f"[配对入口] {mac} 配对并连接成功")
        device_path2 = _find_device_path(mac)
        if device_path2:
            try:
                _set_property(BLUEZ_IFACE_DEVICE, device_path2, 'Trusted', dbus.Boolean(True))
            except dbus.exceptions.DBusException as e:
                logger.debug(f"设置设备 Trusted 属性失败: {e}")
        # connect_device 内部已启动 _trust_and_activate_audio，无需重复启动

    return {
        "data": f"设备 {device_name} 配对{'并已连接' if connected else '成功'}",
        "connected": connected, "device_name": device_name
    }

def _trust_and_activate_audio(mac, is_auto_reconnect=False):
    try:
        device_path = _find_device_path(mac)
        if device_path:
            try:
                if not _get_property(BLUEZ_IFACE_DEVICE, device_path, 'Connected'):
                    logger.debug(f"设备 {mac} 已断开，跳过音频激活")
                    return False
                _set_property(BLUEZ_IFACE_DEVICE, device_path, 'Trusted', dbus.Boolean(True))
            except dbus.exceptions.DBusException as e:
                logger.debug(f"设置设备 Trusted 属性失败: {e}")

        import audio_manager
        if _get_device_audio_role(mac) == 'source':
            # A2DP source(手机等)：输入节点由设备端开始播放才创建，本机无法主动激活。
            # 短暂等待覆盖"用户连接后立即在手机端点播放"的场景，超时则视为待播而非故障。
            for _ in range(5):
                time.sleep(1)
                if audio_manager.find_bluez_source_node(mac):
                    logger.info(f"设备 {mac} A2DP 输入节点已出现(设备端已开始播放)")
                    try:
                        from event_system import event_bus
                        event_bus.publish('bluetooth.changed')
                    except Exception as e:
                        logger.debug(f"发布 bluetooth.changed 事件失败: {e}")
                    return True
            logger.info(f"设备 {mac} 为 A2DP source(手机等)：输入节点将在设备端开始播放后出现，无需激活")
            return False

        mac_us = shlex.quote(mac.replace(':', '_'))
        for _ in range(10):
            time.sleep(1)
            pw_check = run_command(f"{platform_paths.CMD_PW_DUMP} 2>/dev/null | grep -c {mac_us}")
            if pw_check["stdout"] and pw_check["stdout"].strip() != "0":
                break
        else:
            # 节点 10s 未出现：当场输出根因诊断(不等恢复失败后的退避日志)，
            # 短窗口导出的日志也能看到。区分：设备无 A2DP 能力 / 蓝牙音频环境未就绪 / 协商失败
            shorts = _get_device_uuid_shorts(mac)
            logger.warning(
                f"[音频接管] 设备 {mac} 已连接但 PipeWire 无节点。"
                f"诊断: A2DP输出(110B)={'有' if _A2DP_SINK_UUID in shorts else '无'}, "
                f"A2DP输入(110A)={'有' if _A2DP_SOURCE_UUID in shorts else '无'}, "
                f"HFP(111E)={'有' if '111E' in shorts else '无'}, "
                f"蓝牙音频环境就绪={check_bluetooth_audio_ready()}, {_bluez_pw_stats(mac)}, "
                f"非root音频实例={_other_pw_instances() or '无'}")

        # 连接成功后确保蓝牙 sink 运行在 A2DP profile(启用 AVRCP)。
        # 不再设默认设备：默认设备完全由用户手动掌控。
        ok = audio_manager.activate_bluez_sink(mac)
        if not ok:
            # BlueZ 已连接但 PipeWire 无节点时，普通 profile 激活无法恢复；
            # 断开重连一次，让当前 WirePlumber 重新注册 BlueZ endpoint。
            ok = _recover_audio_sink_by_reconnect(mac)
        if not ok:
            # 最后一级：断开重连仍无节点 = WirePlumber 端点注册丢失
            # (进程活着但 BlueZ 侧无 MediaEndpoint，Connect 半秒即返回)，
            # 须重启 WirePlumber 重新注册端点
            ok = _restart_wireplumber_for_endpoints(mac)
        # 音频激活后立即推送事件 让前端实时看到设备出现在音频列表中 避免 _trust_and_activate_audio 耗时数秒期间前端无更新
        if ok:
            try:
                from event_system import event_bus
                event_bus.publish('bluetooth.changed')
            except Exception as e:
                logger.debug(f"发布 bluetooth.changed 事件失败: {e}")
        try:
            _get_reconnect_manager()
        except Exception as e:
            logger.debug(f"获取重连管理器失败: {e}")
        return ok
    except Exception:
        # 作为 daemon 线程 target，任何未预期异常都不应逃逸到线程顶层
        logger.exception(f"音频激活线程处理设备 {mac} 时发生未预期异常")
        return False

def _get_max_connections():
    
    adapter = _find_adapter_path()
    if not adapter:
        return 7
    try:
        max_conn = _get_property(BLUEZ_IFACE_ADAPTER, adapter, 'SupportedMaxConnections')
        if max_conn and isinstance(max_conn, (int, float)):
            return int(max_conn)
    except dbus.exceptions.DBusException as e:
        logger.debug(f"获取最大连接数失败: {e}")
    return 7

def _count_connected_devices():
    count = 0
    try:
        for path, ifaces in _get_managed_objects().items():
            if BLUEZ_IFACE_DEVICE in ifaces:
                props = ifaces[BLUEZ_IFACE_DEVICE]
                if props.get('Connected', False):
                    count += 1
    except dbus.exceptions.DBusException as e:
        logger.debug(f"计算已连接设备数失败: {e}")
    return count

def connect_device(mac, is_auto_reconnect=False, force_connect=False):
    mac = mac.upper()
    logger.debug(f"[连接入口] connect_device({mac}, auto_reconnect={is_auto_reconnect}, force_connect={force_connect})")
    if _is_manual_power_off():
        logger.warning(f"[连接入口] {mac} 蓝牙电源已关闭")
        raise InvalidParamError("蓝牙电源已关闭，请先开启电源")
    entry = _acquire_device_lock(mac)
    lock = entry[0]
    try:
        with lock:
            _ensure_bluetoothd()
            if not _power_on_adapter():
                logger.error(f"[连接入口] {mac} 蓝牙控制器无法上电")
                raise CommandError("蓝牙控制器无法上电")

            device_path = _find_device_path(mac)
            already_connected = False
            if device_path:
                try:
                    already_connected = bool(_get_property(BLUEZ_IFACE_DEVICE, device_path, 'Connected'))
                except dbus.exceptions.DBusException as e:
                    logger.debug(f"获取设备 Connected 属性失败: {e}")

            # 已连接设备直接返回，跳过 Discovery 刷新和 Connect 调用。
            # force_connect=True 时例外（如配对后场景）：即使 Connected=True 也要调
            # device.Connect() 触发 A2DP 音频 profile 协商，否则 PipeWire 不会注册蓝牙 sink。
            if already_connected and not force_connect:
                logger.debug(f"[连接入口] {mac} 设备已连接，短路返回")
                alias = mac
                try:
                    alias = str(_get_property(BLUEZ_IFACE_DEVICE, device_path, 'Alias'))
                except Exception:
                    pass
                threading.Thread(target=_trust_and_activate_audio, args=(mac, is_auto_reconnect), daemon=True).start()
                return {'data': f'设备 {alias} 已连接', 'output': '', 'device_name': alias}

            # 全局连接序列化: 蓝牙控制器同一时刻只能成功建立一条 ACL 链路。
            # 多设备并发 Connect() 会导致控制器无法为新链路分配 socket
            # (br-connection-create-socket),即使退避重试也因其他连接仍在并发而失败。
            # 用全局锁确保 device.Connect() 调用串行化,前一个连接完成(含 profile 协商)
            # 后再发起下一个。per-MAC 锁仍负责同 MAC 的连接/断开/重连竞态保护。
            with _global_connect_lock:
                # 上限检查必须在全局锁内：并发连接若在锁外计数，双方都会在对方 Connect
                # 完成前通过检查，绕过上限后触发 br-connection-create-socket 失败
                if not already_connected:
                    max_conn = _get_max_connections()
                    current = _count_connected_devices()
                    if current >= max_conn:
                        logger.warning(f"[连接入口] {mac} 连接数已达上限: {current}/{max_conn}")
                        raise CommandError(f"蓝牙适配器连接数已达上限 ({max_conn})，请断开其他设备后重试")
                result = _connect_device_interactive(mac)
                # 连接成功后,在释放全局锁前等待 A2DP profile 协商初步稳定。
                # _connect_device_interactive 仅确认 Connected=True 即返回,
                # 此时 BlueZ/PipeWire 可能仍在注册音频 endpoint。立即释放锁让下一个
                # 设备开始 Connect,虽然不影响 HCI 层面,但给控制器一个喘息窗口可
                # 降低连续多设备连接的 br-connection-create-socket 概率。
                time.sleep(1.0)

            logger.info(f"蓝牙设备 {mac} 连接成功")
            device_path = _find_device_path(mac)
            if device_path:
                try:
                    _set_property(BLUEZ_IFACE_DEVICE, device_path, 'Trusted', dbus.Boolean(True))
                except dbus.exceptions.DBusException as e:
                    logger.debug(f"设置设备 Trusted 属性失败: {e}")
            threading.Thread(target=_trust_and_activate_audio, args=(mac, is_auto_reconnect), daemon=True).start()
            return result or {'data': f'设备 {mac} 连接成功', 'device_name': mac}
    finally:
        _release_device_lock(mac, entry)

def disconnect_device(mac):
    mac = mac.upper()
    logger.debug(f"[断开入口] disconnect_device({mac})")

    # 先标记手动断开，阻止自动重连管理器在断开过程中发起重连
    try:
        rm = _get_reconnect_manager()
        if rm:
            rm.mark_manual_disconnect(mac)
    except Exception as e:
        logger.debug(f"标记手动断开失败: {e}")

    # 获取 per-MAC 锁：如果正在连接中(connect_device 持有锁)，等待其完成
    # 避免与正在进行的 device.Connect() 在 BlueZ 层面冲突导致后续操作卡死
    entry = _acquire_device_lock(mac)
    lock = entry[0]
    try:
        with lock:
            # 锁获取后可能设备路径已变化(如连接过程中路径刷新)，重新查找
            device_path = _find_device_path(mac)
            if not device_path:
                logger.debug(f"[断开入口] {mac} 未找到设备路径(可能已断开)")
                return f"设备 {mac} 已断开"

            try:
                device = dbus.Interface(_get_object(device_path), BLUEZ_IFACE_DEVICE)
                device.Disconnect()
            except dbus.exceptions.DBusException as e:
                error_msg = str(e)
                if 'not connected' in error_msg.lower():
                    logger.debug(f"[断开入口] {mac} 设备已处于未连接状态")
                else:
                    raise CommandError(_translate_disconnect_error(error_msg) or f"断开设备 {mac} 失败")

            # 轮询确认 Connected=False，避免 BlueZ 内部异步导致状态延迟
            # 等待最多 5s，确保断开操作真正完成后再返回
            for _ in range(10):
                try:
                    connected = bool(_get_property(BLUEZ_IFACE_DEVICE, device_path, 'Connected'))
                    if not connected:
                        break
                except dbus.exceptions.DBusException:
                    break
                time.sleep(0.5)
            else:
                logger.warning(f"[断开入口] {mac} 断开后 5s 仍检测到 Connected=True")

            return f"设备 {mac} 已断开"
    finally:
        _release_device_lock(mac, entry)

def remove_device(mac):
    adapter_path = _find_adapter_path()
    if not adapter_path:
        raise DeviceNotFoundError("未找到蓝牙适配器")
    device_path = _find_device_path(mac)
    if not device_path:
        return f"设备 {mac} 已删除"

    # 删除前先阻止自动重连并断开连接（未连接设备 Disconnect 会静默失败，无副作用）。
    # 核心问题：RemoveDevice 是异步调用，返回时设备对象未必已从 D-Bus 移除——无论设备
    # 当前是否连接，都可能因后端返回过早而残留，导致列表刷新后设备仍在、需再删一次。
    # 因此下方统一轮询确认设备真正消失后再返回。
    try:
        rm = _get_reconnect_manager()
        if rm:
            rm.mark_manual_disconnect(mac)
    except Exception as e:
        logger.debug(f"标记手动断开失败: {e}")
    try:
        device = dbus.Interface(_get_object(device_path), BLUEZ_IFACE_DEVICE)
        device.Disconnect()
    except dbus.exceptions.DBusException as e:
        logger.debug(f"断开设备连接失败: {e}")

    try:
        adapter = dbus.Interface(_get_object(adapter_path), BLUEZ_IFACE_ADAPTER)
        adapter.RemoveDevice(device_path)
    except dbus.exceptions.DBusException as e:
        if 'Does Not Exist' not in str(e):
            raise CommandError(_translate_disconnect_error(str(e)))

    # RemoveDevice 是异步的：轮询确认设备已从 D-Bus 消失，若仍残留则用 bluetoothctl 兜底
    removed = False
    for _ in range(10):
        if not _find_device_path(mac):
            removed = True
            break
        time.sleep(0.3)

    if not removed:
        logger.warning(f"[删除设备] {mac} RemoveDevice 后仍残留在 D-Bus，使用 bluetoothctl remove 兜底")
        try:
            run_command(f"{platform_paths.CMD_BLUETOOTHCTL} remove {shlex.quote(mac)} 2>/dev/null", timeout=10)
        except Exception as e:
            logger.debug(f"bluetoothctl remove 兜底删除失败: {e}")
        for _ in range(5):
            if not _find_device_path(mac):
                removed = True
                break
            time.sleep(0.3)

    if not removed:
        logger.error(f"[删除设备] {mac} 删除后仍残留在 D-Bus 中")

    # 设备删除后清理持久化别名与音量，避免遗留脏数据（交由 config.py 统一处理）
    # 音量键为设备名/MAC，蓝牙设备以 MAC 记忆，删除后若不清理会在重新配对时被旧音量覆盖
    try:
        config.remove_device_alias(mac)
    except Exception as e:
        logger.debug(f"清理设备别名失败: {e}")
    try:
        # 音量键为 PipeWire node.name（蓝牙形如 bluez_output.AA_BB_CC_DD_EE_FF.a2dp-sink），
        # 与 MAC 非字面相等，故按下划线形式的 MAC 子串匹配后逐个清理
        mac_key = mac.upper().replace(':', '_')
        for vol_key in list(config.get_device_volumes().keys()):
            if mac_key in vol_key.upper():
                config.remove_device_volume(vol_key)
    except Exception as e:
        logger.debug(f"清理设备音量失败: {e}")

    return f"设备 {mac} 已删除"

def set_device_alias(mac, alias):
    if not mac or not alias:
        raise InvalidParamError("MAC 地址和别名不能为空")
    alias = alias.strip()
    if not alias:
        raise InvalidParamError("别名不能为空")
    device_path = _find_device_path(mac)
    if not device_path:
        raise DeviceNotFoundError(f"设备 {mac} 未找到")
    try:
        # 直连 Properties.Set 需 variant 签名("ssv");统一走 _set_property
        # (内部做 variant 提升),避免裸 dbus.String 产生 "sss" 错误签名
        _set_property(BLUEZ_IFACE_DEVICE, device_path, 'Alias', dbus.String(alias))
        # 持久化交由 config.py 统一处理（键统一大写 MAC）
        config.set_device_alias(mac, alias)
        return f"别名已设为 {alias}"
    except dbus.exceptions.DBusException as e:
        raise CommandError(str(e)[:200])

def set_device_trusted(mac, trusted=True):
    device_path = _find_device_path(mac)
    if not device_path:
        raise DeviceNotFoundError(f"设备 {mac} 未找到")
    try:
        _set_property(BLUEZ_IFACE_DEVICE, device_path, 'Trusted', dbus.Boolean(trusted))
        return f"设备 {mac} 已{'信任' if trusted else '取消信任'}"
    except dbus.exceptions.DBusException as e:
        raise CommandError(str(e)[:200])

def set_device_blocked(mac, blocked=True):
    device_path = _find_device_path(mac)
    if not device_path:
        raise DeviceNotFoundError(f"设备 {mac} 未找到")
    try:
        _set_property(BLUEZ_IFACE_DEVICE, device_path, 'Blocked', dbus.Boolean(blocked))
        return f"设备 {mac} 已{'阻塞' if blocked else '取消阻塞'}"
    except dbus.exceptions.DBusException as e:
        raise CommandError(str(e)[:200])

def set_power(enabled):
    _ensure_bluetoothd()
    controllers = get_all_controllers()
    if not controllers:
        raise DeviceNotFoundError("未检测到蓝牙控制器")
    success = 0
    for ctrl in controllers:
        adapter_path = _find_adapter_path_for_controller(ctrl["name"])
        if adapter_path:
            try:
                _set_property(BLUEZ_IFACE_ADAPTER, adapter_path, 'Powered', dbus.Boolean(enabled))
                success += 1
            except dbus.exceptions.DBusException as e:
                logger.debug(f"设置适配器 Powered 失败: {e}")
    if success > 0:
        config.set_bt_power_enabled(enabled)
        return f"蓝牙电源已{'开启' if enabled else '关闭'} ({success}/{len(controllers)})"
    raise CommandError("电源操作失败")

def set_discoverable(enabled):
    _ensure_bluetoothd()
    controllers = get_all_controllers()
    if not controllers:
        raise DeviceNotFoundError("未检测到蓝牙控制器")
    success = 0
    for ctrl in controllers:
        adapter_path = _find_adapter_path_for_controller(ctrl["name"])
        if adapter_path:
            try:
                _set_property(BLUEZ_IFACE_ADAPTER, adapter_path, 'Discoverable', dbus.Boolean(enabled))
                success += 1
            except dbus.exceptions.DBusException as e:
                logger.debug(f"设置适配器 Discoverable 失败: {e}")
    if success > 0:
        return f"可发现已{'开启' if enabled else '关闭'} ({success}/{len(controllers)})"
    raise CommandError("可发现设置失败")

def set_pairable(enabled):
    _ensure_bluetoothd()
    controllers = get_all_controllers()
    if not controllers:
        raise DeviceNotFoundError("未检测到蓝牙控制器")
    success = 0
    for ctrl in controllers:
        adapter_path = _find_adapter_path_for_controller(ctrl["name"])
        if adapter_path:
            try:
                _set_property(BLUEZ_IFACE_ADAPTER, adapter_path, 'Pairable', dbus.Boolean(enabled))
                success += 1
            except dbus.exceptions.DBusException as e:
                logger.debug(f"设置适配器 Pairable 失败: {e}")
    if success > 0:
        return f"可配对已{'开启' if enabled else '关闭'} ({success}/{len(controllers)})"
    raise CommandError("可配对设置失败")

def set_discoverable_timeout(timeout):
    timeout = max(0, int(timeout))
    _ensure_bluetoothd()
    controllers = get_all_controllers()
    if not controllers:
        raise DeviceNotFoundError("未检测到蓝牙控制器")
    success = 0
    for ctrl in controllers:
        adapter_path = _find_adapter_path_for_controller(ctrl["name"])
        if adapter_path:
            try:
                _set_property(BLUEZ_IFACE_ADAPTER, adapter_path, 'DiscoverableTimeout', dbus.UInt32(timeout))
                success += 1
            except dbus.exceptions.DBusException as e:
                logger.debug(f"设置适配器 DiscoverableTimeout 失败: {e}")
    if success > 0:
        return f"可发现超时已设为 {timeout} 秒 ({success}/{len(controllers)})"
    raise CommandError("可发现超时设置失败")

from bt_audio_profiles import (
    get_bluetooth_audio_sources,
    get_bluetooth_audio_profiles,
    switch_bluetooth_profile,
    enable_bluetooth_microphone,
    disable_bluetooth_microphone,
)

from bluetooth_agent import (
    ensure_agent,
    release_agent,
    _pair_device_interactive,
    _connect_device_interactive,
)

__all__ = [
    'get_bluetooth_audio_sources', 'get_bluetooth_audio_profiles',
    'switch_bluetooth_profile', 'enable_bluetooth_microphone',
    'disable_bluetooth_microphone', 'ensure_agent', 'release_agent',
]
