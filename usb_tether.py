"""iPhone 个人热点的 USB 网卡：查状态、启用 / 禁用。

手机开着个人热点时插上线，Windows 会把它当成有线网。只要它能上网，Windows 的连接管理器（Wcmsvc）
就会对 Wi-Fi 做「软断开」：新流量先转到手机，约半分钟后直接断开 Wi-Fi，也不再自动重连。
这一步不看网卡跃点数，所以调低优先级挡不住，禁用这块网卡才可靠。电量等数据走 usbmux，不经过它。

查状态不需要管理员；启用 / 禁用通过系统自带的 pnputil 完成，会弹一次 UAC。
Windows 会记住结果，重新插拔、重启后都有效。
"""

import ctypes
import ctypes.wintypes as wt
import logging
import os
import re
from pathlib import Path
from typing import NamedTuple

log = logging.getLogger("usb_tether")

NET_CLASS = "{4d36e972-e325-11ce-bfc1-08002be10318}"
CM_GETIDLIST_FILTER_PRESENT = 0x100
CM_GETIDLIST_FILTER_CLASS = 0x200
CR_SUCCESS = 0
DN_HAS_PROBLEM = 0x400
CM_PROB_DISABLED = 22
# 复合设备下的网卡接口，例如 USB\VID_05AC&PID_12A8&MI_02\...
APPLE_NIC = re.compile(r"USB\\VID_05AC&PID_[0-9A-F]{4}&MI_[0-9A-F]{2}\\[^\"\s]+", re.IGNORECASE)

SEE_MASK_NOCLOSEPROCESS = 0x40
SEE_MASK_NOASYNC = 0x100
SEE_MASK_FLAG_NO_UI = 0x400  # 出错时不弹系统错误框（UAC 照常弹）
SW_HIDE = 0
ERROR_CANCELLED = 1223
ERROR_SUCCESS_REBOOT_REQUIRED = 3010
WAIT_MS = 30_000

OK, CANCELLED, FAILED = "ok", "cancelled", "failed"


class Adapter(NamedTuple):
    instance_id: str
    enabled: bool


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND), ("lpVerb", wt.LPCWSTR),
        ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR), ("lpDirectory", wt.LPCWSTR),
        ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY), ("dwHotKey", wt.DWORD),
        ("hIcon", wt.HANDLE), ("hProcess", wt.HANDLE),
    ]


def adapters() -> list[Adapter]:
    """现在插着的 iPhone USB 网卡（包括已禁用的）。没插手机或没装 Apple 驱动时为空。"""
    cfg = ctypes.windll.cfgmgr32
    flags = CM_GETIDLIST_FILTER_CLASS | CM_GETIDLIST_FILTER_PRESENT
    size = wt.ULONG()
    if cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), NET_CLASS, flags) != CR_SUCCESS or not size.value:
        return []
    buf = ctypes.create_unicode_buffer(size.value)
    if cfg.CM_Get_Device_ID_ListW(NET_CLASS, buf, size, flags) != CR_SUCCESS:
        return []
    found = []
    for instance_id in buf[:].split("\0"):
        if not APPLE_NIC.fullmatch(instance_id):
            continue
        node, status, problem = wt.DWORD(), wt.ULONG(), wt.ULONG()
        if cfg.CM_Locate_DevNodeW(ctypes.byref(node), instance_id, 0) != CR_SUCCESS:
            continue
        if cfg.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), node, 0) != CR_SUCCESS:
            continue
        disabled = bool(status.value & DN_HAS_PROBLEM) and problem.value == CM_PROB_DISABLED
        found.append(Adapter(instance_id, not disabled))
    return found


def _run_elevated(exe: Path, params: str) -> str:
    """以管理员身份运行并等它结束。阻塞，别在界面线程里调用。"""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI
    info.lpVerb, info.lpFile, info.lpParameters = "runas", str(exe), params
    info.nShow = SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == ERROR_CANCELLED:
            return CANCELLED
        log.warning("无法以管理员身份运行 %s：错误 %d", exe.name, error)
        return FAILED
    if not info.hProcess:
        return FAILED
    try:
        kernel32.WaitForSingleObject(info.hProcess, WAIT_MS)
        code = wt.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
    finally:
        kernel32.CloseHandle(info.hProcess)
    if code.value not in (0, ERROR_SUCCESS_REBOOT_REQUIRED):
        log.warning("%s 退出码 %d", exe.name, code.value)
        return FAILED
    return OK


def set_enabled(enabled: bool) -> str:
    """启用 / 禁用插着的 iPhone USB 网卡，返回 OK / CANCELLED / FAILED。已经是目标状态就不弹 UAC。"""
    pnputil = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "pnputil.exe"
    for adapter in adapters():
        if adapter.enabled == enabled:
            continue
        verb = "/enable-device" if enabled else "/disable-device"
        result = _run_elevated(pnputil, f'{verb} "{adapter.instance_id}"')
        if result != OK:
            return result
    # 以实际状态为准，不只看退出码
    return OK if all(a.enabled == enabled for a in adapters()) else FAILED
