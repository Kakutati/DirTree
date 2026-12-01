"""DirTree — Q-Dir 스타일 탭/분할 탐색기 + TreeSize 스타일 용량 트리 + Everything 스타일 파일 검색."""
import ctypes
import fnmatch
import json
import os
import re
import shutil
import string
import subprocess
import sys
import time
from datetime import datetime, timedelta
from ctypes import wintypes
from struct import pack, unpack_from

import _fastindex  # C 확장: python setup.py build_ext --inplace

from PySide6.QtCore import (
    QAbstractItemModel, QDir, QEvent, QItemSelection, QItemSelectionModel, QMimeData, QModelIndex, QObject, QPointF,
    QRectF, QSettings,
    QSize, Qt, QThread, QTimer, QUrl, Signal,
)
from PySide6.QtGui import (
    QActionGroup, QColor, QFont, QIcon, QKeySequence, QLinearGradient, QPainter, QPen, QPixmap, QShortcut, QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QColorDialog, QDialog, QDialogButtonBox, QDockWidget, QFileDialog,
    QFileIconProvider, QFileSystemModel, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListView,
    QMainWindow, QMenu, QMessageBox, QPushButton, QSpinBox, QSplitter, QStackedWidget, QStyle, QStyledItemDelegate, QTabBar,
    QTableWidget, QTableWidgetItem, QTabWidget, QToolBar, QToolButton, QTreeView, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

UR = Qt.UserRole
DEFAULT_DEPTH = 10
HOME = os.path.expanduser("~")
# C 인덱스의 대소문자 무시 비교를 Python str.lower()와 똑같이 맞춘다
_fastindex.set_lower("".join(c.lower() if len(c.lower()) == 1 else c for c in map(chr, range(65536)))
                     .encode("utf-16-le", "surrogatepass"))


# ---------------------------------------------------------------- 코어 (Qt 없음)

def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


def existing(p):
    """p가 없으면 존재하는 가장 가까운 상위 폴더, 그것도 없으면 홈 폴더."""
    while p and not os.path.isdir(p):
        parent = os.path.dirname(p)
        if parent == p:
            return HOME
        p = parent
    return p or HOME


class Node:
    """폴더 하나. 경로 문자열은 저장하지 않고 이름 + 부모만 둔다(루트의 name = 전체 경로). row = 부모 안에서의 순서."""
    __slots__ = ("name", "parent", "size", "files", "children", "denied", "row")

    def __init__(self, name, parent=None):
        self.name, self.parent, self.size, self.files, self.children, self.denied, self.row = \
            name, parent, 0, 0, [], False, 0

    @property
    def path(self):
        parts, n = [], self
        while n:
            parts.append(n.name)
            n = n.parent
        return os.path.join(*reversed(parts))


def scan(path, stop=lambda: False, tick=lambda: None, parent=None):
    """폴더를 재귀로 훑어 크기/파일 수를 합산(용량 탭). 정션·심볼릭 링크는 따라가지 않음(중복 집계·무한 루프 방지)."""
    node = Node(os.path.basename(path) if parent else path, parent)
    try:
        with os.scandir(path) as it:
            for e in it:
                if stop():
                    break
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.is_junction():
                            continue
                        child = scan(e.path, stop, tick, node)
                        child.row = len(node.children)
                        node.children.append(child)
                        node.size += child.size
                        node.files += child.files
                    else:
                        node.size += e.stat(follow_symlinks=False).st_size
                        node.files += 1
                except OSError:
                    pass
    except OSError:
        node.denied = True
    tick()
    return node


# --- Windows API (관리자 권한, MFT, 휴지통)

def is_admin():
    return os.name == "nt" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def launcher():
    """(pythonw.exe, dirtree.py 경로). pythonw면 콘솔 창 없이 뜸."""
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return (pyw if os.path.exists(pyw) else exe), os.path.abspath(__file__)


def relaunch_as_admin():
    """UAC 창을 띄워 관리자 권한으로 다시 실행. 사용자가 취소하면 False."""
    exe, script = launcher()
    args = subprocess.list2cmdline([script])
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, None, 1) > 32


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"  # 현재 사용자 로그인 시 실행 (관리자 권한 불필요)


def autostart(enable=None):
    """Windows 시작 시 실행 등록 여부. enable=True/False면 등록/해제 후 상태를 돌려줌."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, "DirTree", 0, winreg.REG_SZ, subprocess.list2cmdline(launcher()))
        elif enable is False:
            try:
                winreg.DeleteValue(k, "DirTree")
            except FileNotFoundError:
                pass
        try:
            winreg.QueryValueEx(k, "DirTree")
            return True
        except FileNotFoundError:
            return False


if os.name == "nt":
    K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    K32.CreateFileW.restype = wintypes.HANDLE
    K32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    K32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]


class Volume:
    """\\\\.\\C: 볼륨 핸들. 관리자 권한 필요, 실패 시 OSError."""

    def __init__(self, drive):
        self.h = K32.CreateFileW(f"\\\\.\\{drive[0]}:", 0x80000000, 3, None, 3, 0, None)  # GENERIC_READ, 읽기/쓰기 공유
        if self.h in (None, wintypes.HANDLE(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())

    def ioctl(self, code, inp, size):
        out, got = ctypes.create_string_buffer(size), wintypes.DWORD()
        buf = ctypes.create_string_buffer(inp, len(inp)) if inp else None
        if not K32.DeviceIoControl(self.h, code, buf, len(inp), out, size, ctypes.byref(got), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return out.raw[:got.value]

    def journal(self):
        """FSCTL_QUERY_USN_JOURNAL → (저널 ID, 다음 USN)."""
        jid, _, nxt = unpack_from("<Qqq", self.ioctl(0x900F4, b"", 64))
        return jid, nxt

    def read_journal(self, jid, start):
        """FSCTL_READ_USN_JOURNAL, 파일 핸들이 닫힐 때의 최종 기록만(ReturnOnlyOnClose), 기다리지 않음.
        (다음 USN, 원본 버퍼) — 버퍼 해석은 C 인덱스가 한다."""
        data = self.ioctl(0x900BB, pack("<qIIQQQ", start, 0xFFFFFFFF, 1, 0, 0, jid), 1 << 16)
        return unpack_from("<q", data)[0], data

    def close(self):
        K32.CloseHandle(self.h)


def mft_buffers(vol, stop):
    """NTFS 볼륨의 MFT를 통째로 읽는다(Everything과 같은 방식). 1 MB짜리 원본 버퍼를 차례로 내준다."""
    start = 0
    while not stop():
        try:
            data = vol.ioctl(0x900B3, pack("<Qqq", start, 0, 2**63 - 1), 1 << 20)  # FSCTL_ENUM_USN_DATA
        except OSError as e:
            if e.winerror == 38:  # ERROR_HANDLE_EOF = 끝까지 읽음
                return
            raise
        yield data
        start = unpack_from("<Q", data)[0]


def no_confirm_recycle():
    """휴지통 속성의 '삭제 확인 대화 상자 표시'가 꺼져 있으면 True (탐색기와 같은 동작을 위해)."""
    try:
        st = (ctypes.c_uint32 * 16)()
        ctypes.windll.shell32.SHGetSetSettings(st, 0x8000, False)  # SSF_NOCONFIRMRECYCLE
        return bool(st[0] & 4)
    except (AttributeError, OSError):
        return False


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


FO_MOVE, FO_COPY, FO_DELETE = 1, 2, 3


def shell_op(func, paths, dest=None, flags=0, hwnd=None):
    """탐색기와 같은 셸 파일 작업(진행 창, 덮어쓰기 확인, 실행 취소 기록 포함)."""
    op = SHFILEOPSTRUCTW(hwnd, func, "\0".join(paths) + "\0", dest + "\0" if dest else None, flags)  # 이중 NUL 종료
    return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))


def file_sizes(paths):
    sizes = {}
    for p in paths:
        try:
            sizes[p] = os.stat(p, follow_symlinks=False).st_size
        except OSError:
            pass
    return sizes


def delete_paths(paths, permanent, hwnd=None):
    """탐색기와 같은 셸 삭제: 기본은 휴지통, permanent=True면 즉시 삭제(항상 확인 창).
    (실제로 지워진 경로 목록, 삭제 전 파일 크기) 반환."""
    sizes = file_sizes(paths)
    flags = 0
    if not permanent:
        flags = 0x40 | 0x4000 | (0x10 if no_confirm_recycle() else 0)  # ALLOWUNDO | WANTNUKEWARNING | NOCONFIRMATION
    shell_op(FO_DELETE, paths, flags=flags, hwnd=hwnd)
    return [p for p in paths if not os.path.lexists(p)], sizes


def copy_or_move(paths, dest, move, hwnd=None):
    """붙여넣기: 같은 폴더에 복사하면 탐색기처럼 '- 복사본'으로 이름을 바꾼다. (옮겨져 사라진 원본, 원본 크기) 반환."""
    sizes = file_sizes(paths)
    same = any(os.path.normcase(os.path.dirname(p)) == os.path.normcase(dest) for p in paths)
    flags = 0x40 | (0x8 if same and not move else 0)  # ALLOWUNDO | RENAMEONCOLLISION
    shell_op(FO_MOVE if move else FO_COPY, paths, dest, flags, hwnd)
    return ([p for p in paths if not os.path.lexists(p)] if move else []), sizes


def drop_action(paths, dest, ctrl=False, shift=False):
    """끌어다 놓기 규칙(탐색기와 같음): True = 이동, False = 복사, None = 놓을 수 없음.
    Ctrl = 복사, Shift = 이동, 아무 키도 없으면 같은 드라이브는 이동 / 다른 드라이브는 복사."""
    nd = os.path.normcase(os.path.normpath(dest))
    for p in paths:
        np_ = os.path.normcase(p).rstrip("\\")
        if nd == np_ or nd.startswith(np_ + "\\"):
            return None  # 폴더를 자기 자신이나 그 안으로
    if ctrl:
        move = False
    elif shift:
        move = True
    else:
        drive = lambda p: os.path.splitdrive(p)[0].lower()
        move = all(drive(p) == drive(dest) for p in paths)
    if move and all(os.path.normcase(os.path.dirname(p)) == nd for p in paths):
        return None  # 이미 그 폴더에 있음
    return move


def show_properties(path, hwnd=None):
    ctypes.windll.shell32.SHObjectProperties(hwnd, 2, path, None)  # SHOP_FILEPATH: 탐색기의 '속성' 창


# --- 탐색기 우클릭 메뉴 (IContextMenu): 압축, 연결 프로그램, 보내기, 7-Zip·백신 같은 셸 확장까지 탐색기와 같은 메뉴
def _iid(s):
    from uuid import UUID
    return (ctypes.c_byte * 16).from_buffer_copy(UUID(s).bytes_le)


IID_IShellFolder = _iid("000214E6-0000-0000-C000-000000000046")
IID_IContextMenu = _iid("000214E4-0000-0000-C000-000000000046")
IID_IContextMenu2 = _iid("000214F4-0000-0000-C000-000000000046")
IID_IContextMenu3 = _iid("BCFCE0A0-EC17-11D0-8D10-00A0C90F2719")
MY_PC_CLSID = "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}"  # 셸에서 '내 PC'
HR, VP, LRES = ctypes.HRESULT, ctypes.c_void_p, ctypes.c_ssize_t


def _vcall(obj, idx, argtypes, *args, restype=HR):
    """COM 메서드 호출: vtable의 idx번째 함수. HRESULT 실패면 OSError."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(VP)))[0]
    return ctypes.WINFUNCTYPE(restype, VP, *argtypes)(vtbl[idx])(obj, *args)


class CMINVOKECOMMANDINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.DWORD), ("hwnd", wintypes.HWND), ("lpVerb", VP),
                ("lpParameters", VP), ("lpDirectory", VP), ("nShow", ctypes.c_int), ("dwHotKey", wintypes.DWORD),
                ("hIcon", wintypes.HANDLE), ("lpTitle", VP), ("lpVerbW", VP), ("lpParametersW", VP),
                ("lpDirectoryW", wintypes.LPCWSTR), ("lpTitleW", VP), ("ptInvoke", wintypes.POINT)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", VP), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


_cm = {"menu": None, "level": 0, "owner": None, "proc": None}  # 메뉴가 떠 있는 동안 하위 메뉴 메시지를 넘길 대상


def _shell_api():
    u, s = ctypes.windll.user32, ctypes.windll.shell32
    u.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    u.DefWindowProcW.restype = LRES
    u.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD) + \
        (ctypes.c_int,) * 4 + (wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, VP)
    u.CreateWindowExW.restype = wintypes.HWND
    u.CreatePopupMenu.restype = wintypes.HMENU
    u.AppendMenuW.argtypes = (wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR)
    u.GetMenuItemCount.argtypes = u.DestroyMenu.argtypes = (wintypes.HMENU,)
    u.TrackPopupMenuEx.argtypes = (wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, VP)
    u.SetForegroundWindow.argtypes = (wintypes.HWND,)
    u.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    s.SHParseDisplayName.argtypes = (wintypes.LPCWSTR, VP, ctypes.POINTER(VP), wintypes.ULONG, VP)
    s.SHParseDisplayName.restype = HR
    s.SHBindToParent.argtypes = (VP, VP, ctypes.POINTER(VP), ctypes.POINTER(VP))
    s.SHBindToParent.restype = HR
    s.SHBindToObject.argtypes = (VP, VP, VP, VP, ctypes.POINTER(VP))
    s.SHBindToObject.restype = HR
    s.ILFindLastID.argtypes, s.ILFindLastID.restype = (VP,), VP
    ctypes.windll.ole32.CoTaskMemFree.argtypes = (VP,)
    return u, s


def _owner_window(u):
    """메뉴 주인 창(숨김). 셸이 '보내기'·'새로 만들기' 같은 하위 메뉴를 채우고 아이콘을 그리는 메시지를 여기로 보낸다."""
    if _cm["owner"]:
        return _cm["owner"]

    @ctypes.WINFUNCTYPE(LRES, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    def proc(hwnd, msg, wp, lp):
        cm = _cm["menu"]
        if cm and msg in (0x117, 0x2B, 0x2C, 0x120):  # WM_INITMENUPOPUP, DRAWITEM, MEASUREITEM, MENUCHAR
            try:
                if _cm["level"] == 3:
                    res = LRES(0)
                    _vcall(cm, 7, (wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, ctypes.POINTER(LRES)),
                           msg, wp, lp, ctypes.byref(res))
                    return res.value
                _vcall(cm, 6, (wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM), msg, wp, lp)
                return 0
            except OSError:
                pass
        return u.DefWindowProcW(hwnd, msg, wp, lp)

    wc = WNDCLASSW(lpfnWndProc=ctypes.cast(proc, VP), lpszClassName="DirTreeShellMenu")
    ctypes.windll.user32.RegisterClassW(ctypes.byref(wc))
    _cm["proc"] = proc  # 콜백이 지워지지 않게
    _cm["owner"] = u.CreateWindowExW(0, "DirTreeShellMenu", "", 0, 0, 0, 0, 0, None, None, None, None)
    return _cm["owner"]


def shell_menu(paths, hwnd, extra=(), handlers=None, background=None):
    """탐색기 우클릭 메뉴를 마우스 위치에 띄운다.
    paths: 항목들(첫 항목과 같은 폴더의 것만). 없으면 background 폴더의 빈 곳 메뉴(새로 만들기, 붙여넣기 …).
    extra: 맨 위에 붙일 [(글자, 함수)] (글자 None = 구분선). handlers: {셸 동사: 함수} 셸 대신 직접 처리.
    셸 메뉴를 만들 수 없으면 OSError."""
    handlers = handlers or {}
    u, s = _shell_api()
    pidls, folder, cm, cm2 = [], VP(), VP(), VP()
    hmenu = u.CreatePopupMenu()

    def parse(p):
        pidl = VP()
        s.SHParseDisplayName(p, None, ctypes.byref(pidl), 0, None)
        pidls.append(pidl)
        return pidl

    try:
        if paths:
            parent = os.path.normcase(os.path.dirname(paths[0]))
            same = [p for p in paths if os.path.normcase(os.path.dirname(p)) == parent]
            last = VP()
            s.SHBindToParent(parse(same[0]), ctypes.byref(IID_IShellFolder), ctypes.byref(folder), ctypes.byref(last))
            kids = (VP * len(same))(last, *[s.ILFindLastID(parse(p)) for p in same[1:]])
            _vcall(folder, 10, (wintypes.HWND, wintypes.UINT, VP, VP, VP, ctypes.POINTER(VP)),  # GetUIObjectOf
                   hwnd, len(same), kids, ctypes.byref(IID_IContextMenu), None, ctypes.byref(cm))
            directory = os.path.dirname(same[0])
        else:
            s.SHBindToObject(None, parse(background), None, ctypes.byref(IID_IShellFolder), ctypes.byref(folder))
            _vcall(folder, 8, (wintypes.HWND, VP, ctypes.POINTER(VP)),  # CreateViewObject
                   hwnd, ctypes.byref(IID_IContextMenu), ctypes.byref(cm))
            directory = background if os.path.isdir(background) else None

        ids = {}
        for i, (text, fn) in enumerate(extra):
            u.AppendMenuW(hmenu, 0x800 if text is None else 0, 0x8000 + i, text)  # MF_SEPARATOR
            ids[0x8000 + i] = fn
        if extra:
            u.AppendMenuW(hmenu, 0x800, 0, None)
        shift = ctypes.windll.user32.GetKeyState(0x10) & 0x8000
        flags = (0x10 if "rename" in handlers else 0) | (0x100 if shift else 0)  # CMF_CANRENAME, CMF_EXTENDEDVERBS
        _vcall(cm, 3, (wintypes.HMENU, wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.UINT),  # QueryContextMenu
               hmenu, u.GetMenuItemCount(hmenu), 1, 0x7FFF, flags)
        for level, iid in ((3, IID_IContextMenu3), (2, IID_IContextMenu2)):
            try:
                _vcall(cm, 0, (VP, ctypes.POINTER(VP)), ctypes.byref(iid), ctypes.byref(cm2))  # QueryInterface
                _cm.update(menu=cm2.value, level=level)
                break
            except OSError:
                pass

        owner = _owner_window(u)
        pt = wintypes.POINT()
        u.GetCursorPos(ctypes.byref(pt))
        u.SetForegroundWindow(owner)  # 없으면 메뉴 밖을 눌러도 메뉴가 안 닫힘
        cmd = u.TrackPopupMenuEx(hmenu, 0x100 | 0x2, pt.x, pt.y, owner, None)  # TPM_RETURNCMD | TPM_RIGHTBUTTON
        u.PostMessageW(owner, 0, 0, 0)
        _cm.update(menu=None, level=0)
        if not cmd:
            return
        if cmd in ids:
            return ids[cmd]()
        verb = ctypes.create_unicode_buffer(260)
        try:
            _vcall(cm, 5, (ctypes.c_size_t, wintypes.UINT, VP, VP, wintypes.UINT),  # GetCommandString(GCS_VERBW)
                   cmd - 1, 4, None, verb, 260)
        except OSError:
            pass
        if verb.value.lower() in handlers:
            return handlers[verb.value.lower()]()
        info = CMINVOKECOMMANDINFOEX(cbSize=ctypes.sizeof(CMINVOKECOMMANDINFOEX), hwnd=hwnd, lpVerb=cmd - 1,
                                     lpVerbW=cmd - 1, lpDirectoryW=directory, nShow=1, ptInvoke=pt,
                                     fMask=0x4000 | 0x20000000 | (0x10000000 if shift else 0))  # UNICODE|PTINVOKE|SHIFT
        _vcall(cm, 4, (VP,), ctypes.byref(info))  # InvokeCommand
    finally:
        _cm.update(menu=None, level=0)
        u.DestroyMenu(hmenu)
        for obj in (cm2, cm, folder):
            if obj.value:
                _vcall(obj, 2, (), restype=ctypes.c_ulong)  # Release
        for pidl in pidls:
            ctypes.windll.ole32.CoTaskMemFree(pidl)


# --- 가상 파일 받기: Outlook 첨부·메일처럼 경로 없이 내용만 주는 끌기(FileGroupDescriptorW + FileContents)
VIRTUAL_FILES = 'application/x-qt-windows-mime;value="FileGroupDescriptorW"'
_drag = {"data": None, "orig": None, "obj": None, "keep": None}  # data = 지금 끌고 있는 IDataObject


class FORMATETC(ctypes.Structure):
    _fields_ = [("cfFormat", ctypes.c_ushort), ("ptd", VP), ("dwAspect", wintypes.DWORD), ("lindex", ctypes.c_long),
                ("tymed", wintypes.DWORD)]


class STGMEDIUM(ctypes.Structure):
    _fields_ = [("tymed", wintypes.DWORD), ("handle", VP), ("pUnkForRelease", VP)]


def save_virtual_files(data, dest):
    """IDataObject의 가상 파일들을 dest에 저장(같은 이름이 있으면 '이름 (2)'). 저장한 경로 목록."""
    k32, ole = ctypes.windll.kernel32, ctypes.windll.ole32
    k32.GlobalLock.argtypes = k32.GlobalSize.argtypes = k32.GlobalUnlock.argtypes = (VP,)
    k32.GlobalLock.restype, k32.GlobalSize.restype = VP, ctypes.c_size_t
    ole.ReleaseStgMedium.argtypes = (ctypes.POINTER(STGMEDIUM),)
    ole.StgCreateDocfile.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(VP))
    ole.StgCreateDocfile.restype = HR
    cf = ctypes.windll.user32.RegisterClipboardFormatW

    def get(fmt, index, tymed):
        fe, med = FORMATETC(fmt, None, 1, index, tymed), STGMEDIUM()
        _vcall(data, 3, (ctypes.POINTER(FORMATETC), ctypes.POINTER(STGMEDIUM)), ctypes.byref(fe), ctypes.byref(med))
        return med

    med = get(cf("FileGroupDescriptorW"), -1, 1)
    try:
        p = k32.GlobalLock(med.handle)
        raw = ctypes.string_at(p, k32.GlobalSize(med.handle))
        k32.GlobalUnlock(med.handle)
    finally:
        ole.ReleaseStgMedium(ctypes.byref(med))
    count, saved, base = unpack_from("<I", raw)[0], [], os.path.normcase(os.path.abspath(dest))
    for i in range(count):
        off = 4 + i * 592  # FILEDESCRIPTORW 592바이트: 속성 +36, 크기 +64/+68, 이름 +72 (WCHAR 260)
        flags, attrs = unpack_from("<I", raw, off)[0], unpack_from("<I", raw, off + 36)[0]
        size = unpack_from("<I", raw, off + 64)[0] << 32 | unpack_from("<I", raw, off + 68)[0]
        name = raw[off + 72:off + 592].decode("utf-16-le").split("\0")[0]
        name = re.sub(r'[<>:"/|?*]', "_", name.replace("/", "\\")).strip("\\ ")  # 하위 폴더는 '\'로 옴
        target = os.path.abspath(os.path.join(dest, name))
        if not name or not os.path.normcase(target).startswith(base + os.sep):
            continue  # '..' 등으로 대상 폴더 밖에 쓰려는 이름은 무시
        if attrs & 0x10:  # 폴더
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(target))
        target = unique_name(os.path.dirname(target), stem, ext)
        med = get(cf("FileContents"), i, 1 | 4 | 8)  # HGLOBAL | ISTREAM | ISTORAGE
        try:
            if med.tymed == 8:  # Outlook 메일(.msg) 등 복합 문서: 새 docfile에 통째로 복사
                stg = VP()
                ole.StgCreateDocfile(target, 0x1000 | 0x2 | 0x10, 0, ctypes.byref(stg))  # CREATE|READWRITE|EXCLUSIVE
                try:
                    _vcall(med.handle, 7, (VP, VP, VP, VP), 0, None, None, stg)  # IStorage::CopyTo
                    _vcall(stg, 9, (wintypes.DWORD,), 0)  # Commit
                finally:
                    _vcall(stg, 2, (), restype=ctypes.c_ulong)
            else:
                with open(target, "wb") as f:
                    if med.tymed == 4:  # IStream: 끝까지 읽기
                        buf, n = ctypes.create_string_buffer(1 << 20), wintypes.ULONG()
                        while True:
                            _vcall(med.handle, 3, (VP, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)),
                                   buf, len(buf), ctypes.byref(n), restype=ctypes.c_long)  # S_FALSE도 정상
                            if not n.value:
                                break
                            f.write(buf.raw[:n.value])
                    else:  # HGLOBAL: 크기를 알면 그만큼(블록이 더 클 수 있음)
                        total = k32.GlobalSize(med.handle)
                        f.write(ctypes.string_at(k32.GlobalLock(med.handle), min(size, total) if flags & 0x40 else total))
                        k32.GlobalUnlock(med.handle)
        finally:
            ole.ReleaseStgMedium(ctypes.byref(med))
        saved.append(target)
    return saved


def install_drop_proxy(hwnd):
    """Qt가 창에 등록한 IDropTarget을 감싸 끌고 있는 IDataObject를 잡아 둔다(Qt는 FileContents의 항목 번호를
    지정해 읽을 수 없어서). 나머지는 전부 Qt에 그대로 넘김. 실패하면 조용히 Qt 그대로."""
    u, ole = ctypes.windll.user32, ctypes.windll.ole32
    u.GetPropW.argtypes, u.GetPropW.restype = (wintypes.HWND, wintypes.LPCWSTR), VP
    ole.RegisterDragDrop.argtypes, ole.RevokeDragDrop.argtypes = (wintypes.HWND, VP), (wintypes.HWND,)
    orig = u.GetPropW(hwnd, "OleDropTargetInterface")
    if not orig:
        return False
    LONG, PT = ctypes.c_long, ctypes.c_uint64  # POINTL(8바이트)은 x64에서 값 하나로 전달
    fwd = lambda idx, types, *a: _vcall(orig, idx, types, *a, restype=LONG)
    PDW = ctypes.POINTER(wintypes.DWORD)

    def enter(this, obj, keys, pt, eff):
        _drag["data"] = obj
        return fwd(3, (VP, wintypes.DWORD, PT, PDW), obj, keys, pt, eff)

    def leave(this):
        _drag["data"] = None
        return fwd(5, ())

    def drop(this, obj, keys, pt, eff):
        _drag["data"] = obj
        try:
            return fwd(6, (VP, wintypes.DWORD, PT, PDW), obj, keys, pt, eff)
        finally:
            _drag["data"] = None

    def qi(this, riid, ppv):
        ppv[0] = this
        return 0  # IUnknown / IDropTarget 만 요청됨

    funcs = [ctypes.WINFUNCTYPE(LONG, VP, VP, ctypes.POINTER(VP))(qi),
             ctypes.WINFUNCTYPE(ctypes.c_ulong, VP)(lambda this: 1),
             ctypes.WINFUNCTYPE(ctypes.c_ulong, VP)(lambda this: 1),
             ctypes.WINFUNCTYPE(LONG, VP, VP, wintypes.DWORD, PT, PDW)(enter),
             ctypes.WINFUNCTYPE(LONG, VP, wintypes.DWORD, PT, PDW)(
                 lambda this, keys, pt, eff: fwd(4, (wintypes.DWORD, PT, PDW), keys, pt, eff)),
             ctypes.WINFUNCTYPE(LONG, VP)(leave),
             ctypes.WINFUNCTYPE(LONG, VP, VP, wintypes.DWORD, PT, PDW)(drop)]
    vtbl = (VP * 7)(*[ctypes.cast(f, VP) for f in funcs])
    obj = (VP * 1)(ctypes.addressof(vtbl))
    _vcall(orig, 1, (), restype=ctypes.c_ulong)  # AddRef: 등록을 풀어도 Qt 것이 살아 있게
    ole.RevokeDragDrop(hwnd)
    if ole.RegisterDragDrop(hwnd, ctypes.addressof(obj)) != 0:
        ole.RegisterDragDrop(hwnd, orig)  # 되돌림
        return False
    _drag.update(orig=orig, obj=obj, keep=(funcs, vtbl))  # 콜백·표가 지워지지 않게
    return True


def unique_name(folder, base, ext=""):
    """'새 폴더', '새 폴더 (2)' … 처럼 겹치지 않는 경로."""
    path, n = os.path.join(folder, base + ext), 2
    while os.path.lexists(path):
        path, n = os.path.join(folder, f"{base} ({n}){ext}"), n + 1
    return path


DROP_EFFECT = 'application/x-qt-windows-mime;value="Preferred DropEffect"'  # 탐색기가 잘라내기/복사를 구분하는 형식


def set_clipboard_files(paths, cut):
    """탐색기와 같은 형식으로 클립보드에 파일을 올린다(탐색기에 붙여넣기 가능)."""
    m = QMimeData()
    m.setUrls([QUrl.fromLocalFile(p) for p in paths])
    m.setData(DROP_EFFECT, pack("<I", 2 if cut else 5))  # MOVE / COPY|LINK
    QApplication.clipboard().setMimeData(m)


def clipboard_files():
    """클립보드의 파일(탐색기에서 복사한 것 포함) → (경로 목록, 잘라내기 여부)."""
    m = QApplication.clipboard().mimeData()
    if m is None:  # 클립보드가 비어 있음
        return [], False
    paths = [os.path.normpath(u.toLocalFile()) for u in m.urls() if u.isLocalFile()]
    effect = bytes(m.data(DROP_EFFECT))
    return paths, len(effect) >= 4 and bool(unpack_from("<I", effect)[0] & 2)


class Index:
    """파일명 검색 인덱스. 저장·검색·USN 반영은 C 확장(_fastindex.Names, 드라이브마다 하나)이 한다.
    관리자 + NTFS면 MFT로 만들고 USN 저널로 실시간 갱신, 아니면 폴더 스캔(변경은 '다시 인덱싱' 때 반영).
    ponytail: 지운 항목은 표시만 하고 자리는 남김 — 오래 켜 두면 조금씩 커짐, 다시 인덱싱하면 정리됨."""

    def __init__(self):
        self.vols = []  # _fastindex.Names 목록
        self.live = {}  # Names → {"vol", "jid", "usn"}

    def __len__(self):
        return sum(len(v) for v in self.vols)

    def add_drive(self, drive, stop=lambda: False):
        """관리자면 MFT로, 아니면(또는 NTFS가 아니면) 폴더를 직접 훑는다. 사용한 방식을 반환."""
        if is_admin():
            try:
                vol = Volume(drive)
            except OSError:
                vol = None
            if vol:
                try:
                    jid, usn = vol.journal()  # MFT 읽기 '전' 위치부터 따라가야 그 사이 변경을 놓치지 않음
                except OSError:
                    jid = None  # 이 볼륨은 저널이 꺼져 있음
                names = _fastindex.Names(drive)
                self.vols.append(names)
                try:
                    for buf in mft_buffers(vol, stop):
                        names.apply(buf)
                except OSError:
                    vol.close()
                    self.vols.remove(names)
                else:
                    names.compact()
                    if jid is None:
                        vol.close()
                        return "MFT"
                    self.live[names] = {"vol": vol, "jid": jid, "usn": usn}
                    return "MFT+USN"
        self.add_tree(drive, stop)
        return "폴더 스캔"

    def add_tree(self, root, stop=lambda: False):
        """폴더 스캔: 항목마다 가짜 FRN(일련번호)을 붙여 MFT와 같은 구조로 넣는다."""
        names = _fastindex.Names(root)
        self.vols.append(names)
        stack, n = [(root, 0)], 0  # 0 = 루트(항목 아님)
        while stack and not stop():
            d, dfrn = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        n += 1
                        try:
                            is_dir = e.is_dir(follow_symlinks=False) and not e.is_junction()
                        except OSError:
                            is_dir = False
                        names.add(n, dfrn, e.name, is_dir)
                        if is_dir:
                            stack.append((e.path, n))
            except OSError:
                pass
        names.compact()

    def poll(self):
        """실시간 드라이브의 USN 저널에서 새 변경을 읽어 반영. 레코드 수 반환, 저널이 끊기면 OSError."""
        n = 0
        for names, v in self.live.items():
            while True:
                nxt, data = v["vol"].read_journal(v["jid"], v["usn"])
                n += names.apply(data, True)
                if nxt == v["usn"]:
                    break
                v["usn"] = nxt
        return n

    def close(self):
        for v in self.live.values():
            v["vol"].close()
        self.live.clear()

    def search(self, query, limit=1000):
        """공백 = AND, * ? = 이름 전체 와일드카드, \\ 포함 단어 = 전체 경로 대상.
        (일치 수, 앞쪽 limit개의 (Names, 번호)) 반환."""
        terms = [(t, int("*" in t or "?" in t) | (2 if os.sep in t else 0)) for t in query.lower().split()]
        if not terms:
            return 0, []
        terms.sort(key=lambda t: t[1] & 2)  # 이름 조건 먼저(빠름), 경로 조건은 걸러진 것만
        total, hits = 0, []
        for names in self.vols:
            n, ids = names.search(terms, limit - len(hits))
            total += n
            hits += [(names, i) for i in ids]
        return total, hits

    @staticmethod
    def path(hit):
        return hit[0].path(hit[1])

    @staticmethod
    def name(hit):
        return hit[0].name(hit[1])


def fixed_drives():
    if os.name != "nt":
        return ["/"]
    return [f"{d}:\\" for d in string.ascii_uppercase if ctypes.windll.kernel32.GetDriveTypeW(f"{d}:\\") == 3]


def tab_title(p):
    return os.path.basename(p.rstrip("\\/")) or p


# ---------------------------------------------------------------- UI

class Worker(QThread):
    """fn(worker)를 백그라운드에서 실행하고 결과를 done으로 보낸다."""
    done = Signal(object)
    progress = Signal(int)

    def __init__(self, fn):
        super().__init__()
        self.fn, self.stopped, self.count = fn, False, 0

    def tick(self):
        self.count += 1
        if self.count % 500 == 0:
            self.progress.emit(self.count)

    def run(self):
        self.done.emit(self.fn(self))

    def stop(self):
        self.stopped = True
        self.wait()


def delete_keys(view, paths):
    """탐색기와 같은 키: Del = 휴지통, Shift+Del = 즉시 삭제."""
    for keys, permanent in (("Del", False), ("Shift+Del", True)):
        sc = QShortcut(QKeySequence(keys), view)
        sc.setContext(Qt.WidgetShortcut)
        sc.activated.connect(lambda permanent=permanent: view.window().delete(paths(), permanent))


class Dropper(QObject):
    """보기에서 파일을 끌어 내보내고(탐색기·다른 앱으로), 받은 파일을 folder_at(위치) 폴더로 복사/이동.
    놓기는 보기 기본 처리(QFileSystemModel.dropMimeData) 대신 여기서 가로채 셸 복사로 처리 → 진행 창·실행 취소."""

    def __init__(self, view, folder_at):
        super().__init__(view)
        self.view, self.folder_at = view, folder_at
        view.setDragEnabled(True)
        view.viewport().setAcceptDrops(True)
        view.viewport().installEventFilter(self)

    def eventFilter(self, obj, e):
        t = e.type()
        if t not in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop):
            return False
        paths = [os.path.normpath(u.toLocalFile()) for u in e.mimeData().urls() if u.isLocalFile()]
        # Outlook 첨부·메일 등: 경로 없이 내용만 → 복사만 가능
        virtual = not paths and e.mimeData().hasFormat(VIRTUAL_FILES) and _drag["data"]
        if t == QEvent.DragEnter:  # 받아 둬야 DragMove가 계속 온다. 놓을 수 있는지는 DragMove에서 위치별로
            e.accept() if paths or virtual else e.ignore()
            return True
        dest = self.folder_at(e.position().toPoint())
        mods = e.modifiers()
        if virtual:
            move = False if dest else None
        else:
            move = drop_action(paths, dest, bool(mods & Qt.ControlModifier), bool(mods & Qt.ShiftModifier)) \
                if paths and dest else None
        if move is None:
            e.ignore()
            return True
        e.setDropAction(Qt.MoveAction if move else Qt.CopyAction)  # 커서 모양(이동/복사)
        e.accept()
        if t == QEvent.Drop and virtual:  # 끌기가 끝나면 내용을 못 읽으므로 지금 바로 저장
            e.setDropAction(Qt.CopyAction)
            try:
                save_virtual_files(_drag["data"], dest)
            except OSError as err:
                QTimer.singleShot(0, lambda: QMessageBox.warning(self.view.window(), "끌어다 놓기",
                                                                 f"파일을 받지 못했습니다:\n{err}"))
        elif t == QEvent.Drop:
            e.setDropAction(Qt.CopyAction)  # 이동도 여기서 직접 하므로 끌어 온 쪽이 원본을 지우지 않게
            # 끌어 온 쪽(탐색기 등)의 끌기가 끝난 뒤에 복사 시작 → 복사 중에 그쪽이 멈추지 않게
            QTimer.singleShot(0, lambda: self.view.window().transfer(paths, dest, move))
        return True


class GroupModel(QStandardItemModel):
    """그룹 보기: 끌기할 때 항목의 경로(UR)를 파일 목록으로 내보냄."""

    def mimeData(self, indexes):
        m = QMimeData()
        m.setUrls([QUrl.fromLocalFile(p) for i in indexes if i.column() == 0 and (p := self.itemFromIndex(i).data(UR))])
        return m

    def supportedDragActions(self):
        return Qt.CopyAction | Qt.MoveAction


class Highlight:
    """색 강조 필터(Q-Dir 방식): 이름이 패턴에 맞으면 글자색을 바꾼다. 위에 있는 규칙이 먼저."""
    DEFAULT = [
        ["*.exe;*.msi;*.bat;*.cmd;*.ps1", "#e5534b"],
        ["*.zip;*.7z;*.rar;*.tar;*.gz", "#d4a72c"],
        ["*.jpg;*.jpeg;*.png;*.gif;*.bmp;*.webp;*.svg", "#a371f7"],
        ["*.mp4;*.mkv;*.avi;*.mov;*.mp3;*.wav;*.flac", "#db61a2"],
        ["*.pdf;*.doc;*.docx;*.xls;*.xlsx;*.ppt;*.pptx;*.hwp", "#4493f8"],
        ["*.py;*.c;*.h;*.cpp;*.js;*.ts;*.json;*.ini;*.txt;*.md", "#3fb950"],
    ]

    def __init__(self):
        self.on = True
        self.set_rules(self.DEFAULT)

    def set_rules(self, rules):
        self.rules = [list(r) for r in rules]
        self.compiled = []
        for pats, color in self.rules:
            parts = [fnmatch.translate(p.strip().lower()) for p in pats.split(";") if p.strip()]
            if parts and QColor(color).isValid():
                self.compiled.append((re.compile("|".join(parts)), QColor(color)))

    def color(self, name):
        if self.on:
            n = name.lower()
            for rx, c in self.compiled:
                if rx.match(n):
                    return c
        return None


HIGHLIGHT = Highlight()


class SHFILEINFOW(ctypes.Structure):
    _fields_ = [("hIcon", ctypes.c_void_p), ("iIcon", ctypes.c_int), ("dwAttributes", wintypes.DWORD),
                ("szDisplayName", wintypes.WCHAR * 260), ("szTypeName", wintypes.WCHAR * 80)]


_TYPE_NAMES = {}


def shell_type(path, is_dir):
    """탐색기와 같은 '종류' 이름(PDF 문서, 응용 프로그램, 파일 폴더, 로컬 디스크 …). 확장자별로 한 번만 묻는다."""
    drive = len(path) <= 3 and path.endswith((":/", ":\\"))
    key = path.upper() if drive else "<dir>" if is_dir else os.path.splitext(path)[1].lower()
    if key not in _TYPE_NAMES:
        info = SHFILEINFOW()
        if drive:  # 드라이브는 실제로 물어야 종류(로컬 디스크/USB 드라이브)가 나온다. 'C:/'는 못 알아봐서 'C:\'로
            ctypes.windll.shell32.SHGetFileInfoW(path[:2] + "\\", 0, ctypes.byref(info), ctypes.sizeof(info), 0x400)
        else:  # USEFILEATTRIBUTES: 디스크를 읽지 않고 확장자만으로
            ctypes.windll.shell32.SHGetFileInfoW("x" + key if not is_dir else "x", 0x10 if is_dir else 0x80,
                                                 ctypes.byref(info), ctypes.sizeof(info), 0x400 | 0x10)
        _TYPE_NAMES[key] = info.szTypeName or (f"{key[1:].upper()} 파일" if key.startswith(".") else "파일")
    return _TYPE_NAMES[key]


class ColorFS(QFileSystemModel):
    """파일 목록용: 한국어 열 제목, 탐색기와 같은 종류 이름·크기 표기, 색 강조 필터."""
    HEAD = ("이름", "크기", "종류", "수정한 날짜")

    def data(self, index, role=Qt.DisplayRole):
        c = index.column()
        if role == Qt.DisplayRole and c == 1:
            return "" if self.isDir(index) else human(self.size(index))
        if role == Qt.DisplayRole and c == 2:
            return shell_type(self.filePath(index), self.isDir(index))
        if role == Qt.ForegroundRole and c == 0:
            col = HIGHLIGHT.color(self.fileName(index))
            if col is not None:
                return col
        return super().data(index, role)

    def headerData(self, section, orient, role=Qt.DisplayRole):
        if orient == Qt.Horizontal and role == Qt.DisplayRole and section < len(self.HEAD):
            return self.HEAD[section]
        return super().headerData(section, orient, role)


def app_icon():
    """DirTree 아이콘: 파란 둥근 사각형 위에 폴더 트리(위 폴더 하나에서 가지 두 개)."""
    icon = QIcon()
    for s in (16, 24, 32, 48, 64, 128, 256):
        pm = QPixmap(s, s)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        g = QLinearGradient(0, 0, 0, s)
        g.setColorAt(0, QColor("#4f8ff7"))
        g.setColorAt(1, QColor("#1f5fd6"))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawRoundedRect(QRectF(s * .03, s * .03, s * .94, s * .94), s * .2, s * .2)
        def folder(left, top, w):
            h = w * .68
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#ffd166"))
            p.drawRoundedRect(QRectF(left, top - h * .18, w * .45, h * .4), w * .08, w * .08)  # 탭
            p.drawRoundedRect(QRectF(left, top, w, h), w * .1, w * .1)
            return top + h / 2  # 가지가 닿는 높이

        p.setPen(QPen(QColor("white"), max(1.2, s * .07), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x, ys = s * .29, (s * .542, s * .802)  # 줄기 위치, 가지 높이(아래 두 폴더의 가운데)
        p.drawLine(QPointF(x, s * .38), QPointF(x, ys[1]))
        for y in ys:
            p.drawLine(QPointF(x, y), QPointF(s * .5, y))
        folder(s * .14, s * .16, s * .34)  # 위(중심) 폴더
        folder(s * .47, s * .44, s * .30)
        folder(s * .47, s * .70, s * .30)
        p.end()
        icon.addPixmap(pm)
    return icon


def std_icon(name):
    return QApplication.style().standardIcon(getattr(QStyle.StandardPixmap, name))


class HighlightDialog(QDialog):
    """색 강조 필터 편집: 패턴(; 로 구분, * ? 사용)과 색. 색 칸을 더블클릭하면 색 선택."""

    def __init__(self, parent, rules):
        super().__init__(parent)
        self.setWindowTitle("색 강조 필터")
        self.resize(560, 360)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["패턴 (; 로 구분, * ? 사용)", "색"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.cellDoubleClicked.connect(lambda r, c: c == 1 and self.pick(r))
        for pats, color in rules:
            self.add_row(pats, color)
        row = QHBoxLayout()
        for text, fn in (("추가", lambda: self.add_row("*.확장자", "#4493f8")), ("삭제", self.remove_row),
                         ("위로", lambda: self.move(-1)), ("아래로", lambda: self.move(1)),
                         ("색 선택", lambda: self.pick(self.table.currentRow())),
                         ("기본값", lambda: self.reset(Highlight.DEFAULT))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        ok = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok.accepted.connect(self.accept)
        ok.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(self.table)
        lay.addLayout(row)
        lay.addWidget(ok)

    def add_row(self, pats, color, at=None):
        r = self.table.rowCount() if at is None else at
        self.table.insertRow(r)
        self.table.setItem(r, 0, QTableWidgetItem(pats))
        c = QTableWidgetItem(color)
        c.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        c.setBackground(QColor(color))
        self.table.setItem(r, 1, c)

    def remove_row(self):
        if self.table.currentRow() >= 0:
            self.table.removeRow(self.table.currentRow())

    def move(self, step):
        r = self.table.currentRow()
        if 0 <= r and 0 <= r + step < self.table.rowCount():
            rules = self.rules()
            rules.insert(r + step, rules.pop(r))
            self.reset(rules)
            self.table.setCurrentCell(r + step, 0)

    def pick(self, r):
        if r < 0:
            return
        item = self.table.item(r, 1)
        c = QColorDialog.getColor(QColor(item.text()), self)
        if c.isValid():
            item.setText(c.name())
            item.setBackground(c)

    def reset(self, rules):
        self.table.setRowCount(0)
        for pats, color in rules:
            self.add_row(pats, color)

    def rules(self):
        return [[self.table.item(r, 0).text(), self.table.item(r, 1).text()] for r in range(self.table.rowCount())]


def path_menu(view, pos, paths, extra=(), folder=None, navigate=None):
    """공통 우클릭 메뉴 = 탐색기 메뉴(압축·연결 프로그램·보내기·셸 확장…) + 맨 위에 DirTree 항목.
    paths가 없으면 folder의 빈 곳 메뉴(새로 만들기·붙여넣기). navigate가 있으면 폴더 '열기'는 DirTree 안에서."""
    win = view.window()
    editable = isinstance(view.model(), (QFileSystemModel, GroupModel))  # 탐색 창만(용량 탭·검색 결과는 이름 편집 불가)
    if paths:
        p = paths[0]
        top = list(extra) + ([("즐겨찾기에 추가", lambda: win.add_favorite(p))] if os.path.isdir(p) else [])
        top.append(("경로 복사", lambda: QApplication.clipboard().setText("\n".join(paths))))
        # 삭제는 직접: 휴지통/Shift 영구 삭제 + 용량 탭 반영
        handlers = {"delete": lambda: win.delete(paths, bool(QApplication.queryKeyboardModifiers() & Qt.ShiftModifier))}
        if editable:
            handlers["rename"] = lambda: win.rename(view)
        if navigate and os.path.isdir(p):
            handlers["open"] = lambda: navigate(p)
    elif folder:
        top, handlers = list(extra), {}
    else:
        return
    try:
        shell_menu(paths, int(win.winId()), top, handlers, background=MY_PC_CLSID if folder == MY_PC else folder)
        win.activateWindow()  # 메뉴가 숨은 주인 창을 앞으로 가져갔으므로 되돌림
        return
    except OSError:
        if not paths:
            return  # 셸 메뉴를 못 만들면 아래 기본 메뉴로
    m = QMenu(view)
    for text, fn in extra:
        m.addAction(text, fn)
    if os.path.isdir(p):
        m.addAction("즐겨찾기에 추가", lambda: view.window().add_favorite(p))
    m.addAction("열기", lambda: os.startfile(p))
    m.addAction("탐색기에서 위치 보기", lambda: subprocess.Popen(f'explorer /select,"{p}"'))
    m.addAction("경로 복사", lambda: QApplication.clipboard().setText("\n".join(paths)))
    m.addSeparator()
    if editable:
        m.addAction("이름 바꾸기\tF2", lambda: view.window().rename(view))
    m.addAction("삭제\tDel", lambda: view.window().delete(paths, False))
    m.addAction("영구 삭제\tShift+Del", lambda: view.window().delete(paths, True))
    m.exec(view.viewport().mapToGlobal(pos))


class BarDelegate(QStyledItemDelegate):
    """TreeSize처럼 상위 폴더 대비 비율을 막대로 그린다."""

    def paint(self, p, opt, idx):
        super().paint(p, opt, idx)
        frac = idx.data(UR) or 0.0
        r = opt.rect.adjusted(3, 4, -3, -4)
        p.fillRect(r.x(), r.y(), int(r.width() * frac), r.height(), QColor(66, 133, 244, 150))
        p.setPen(opt.palette.text().color())
        p.drawText(opt.rect, Qt.AlignCenter, f"{frac:.1%}")


class SizeModel(QAbstractItemModel):
    """스캔 결과(Node 트리)를 그대로 보여주는 모델. 폴더마다 Qt 객체를 만들지 않고, 보이는 줄만 그때그때 그린다."""
    HEAD = ("폴더", "크기", "비율", "파일 수")
    KEYS = (lambda n: n.name.lower(), lambda n: n.size, lambda n: n.size, lambda n: n.files)  # 비율 = 같은 부모 안 크기 순

    def __init__(self, parent):
        super().__init__(parent)
        self.root = None
        self.whole = True  # 비율 기준: True = 드라이브 전체 용량 대비, False = 바로 위 폴더 대비
        self.total = 0  # 드라이브 전체 용량(바이트)
        self.icon = QFileIconProvider().icon(QFileIconProvider.Folder)

    def set_whole(self, on):
        self.whole = on
        self.headerDataChanged.emit(Qt.Horizontal, 2, 2)

    def set_root(self, node):
        self.beginResetModel()
        self.root = node
        self.endResetModel()

    def index_of(self, n, col=0):
        return self.createIndex(n.row, col, n)

    def index(self, row, col, parent=QModelIndex()):
        if not parent.isValid():
            return self.createIndex(0, col, self.root) if self.root and row == 0 else QModelIndex()
        kids = parent.internalPointer().children
        return self.createIndex(row, col, kids[row]) if 0 <= row < len(kids) else QModelIndex()

    def parent(self, index=QModelIndex()):
        if not index.isValid():
            return QModelIndex()
        p = index.internalPointer().parent
        return self.createIndex(p.row, 0, p) if p else QModelIndex()

    def rowCount(self, parent=QModelIndex()):
        if not parent.isValid():
            return 1 if self.root else 0
        return len(parent.internalPointer().children) if parent.column() == 0 else 0

    def columnCount(self, parent=QModelIndex()):
        return 4

    def headerData(self, section, orient, role=Qt.DisplayRole):
        if orient == Qt.Horizontal and role == Qt.DisplayRole:
            if section == 2:
                return "비율 (드라이브 대비)" if self.whole else "비율 (상위 폴더 대비)"
            return self.HEAD[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        n, c = index.internalPointer(), index.column()
        if role == Qt.DisplayRole:
            return n.name if c == 0 else human(n.size) if c == 1 else f"{n.files:,}" if c == 3 else None
        if role == UR:  # 0열 = 경로, 2열 = 비율(드라이브 전체 용량 또는 상위 폴더 대비)
            if c == 0:
                return n.path
            if c == 2:
                if self.whole:
                    return n.size / self.total if self.total else 0.0
                return n.size / n.parent.size if n.parent and n.parent.size else float(not n.parent)
        elif role == Qt.DecorationRole and c == 0:
            return self.icon
        elif role == Qt.TextAlignmentRole and c in (1, 3):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        elif role == Qt.ForegroundRole and n.denied:
            return QColor("gray")
        elif role == Qt.ToolTipRole and n.denied:
            return "접근 거부 — 크기에 포함되지 않음"
        return None

    def sort(self, col, order=Qt.AscendingOrder):
        if not self.root:
            return
        self.layoutAboutToBeChanged.emit()
        old = self.persistentIndexList()  # 펼침·선택 상태 유지
        keep = [(i.internalPointer(), i.column()) for i in old]
        key, stack = self.KEYS[col], [self.root]
        while stack:
            n = stack.pop()
            n.children.sort(key=key, reverse=order == Qt.DescendingOrder)
            for r, child in enumerate(n.children):
                child.row = r
            stack.extend(n.children)
        self.changePersistentIndexList(old, [self.createIndex(n.row, c, n) for n, c in keep])
        self.layoutChanged.emit()

    def find(self, path):
        """경로 → Node (트리에 없으면 None). 루트에서 이름으로 내려간다."""
        if not self.root:
            return None
        try:
            rel = os.path.relpath(path, self.root.name)
        except ValueError:  # 다른 드라이브
            return None
        if rel == ".":
            return self.root
        if rel.startswith(".."):
            return None
        n = self.root
        for part in os.path.normcase(rel).split(os.sep):
            n = next((c for c in n.children if os.path.normcase(c.name) == part), None)
            if not n:
                return None
        return n

    def remove(self, n):
        p = n.parent
        self.beginRemoveRows(self.index_of(p), n.row, n.row)
        del p.children[n.row]
        for r in range(n.row, len(p.children)):
            p.children[r].row = r
        self.endRemoveRows()

    def refresh(self, n):
        """n의 크기·파일 수, 그리고 자식들의 비율을 다시 그린다."""
        self.dataChanged.emit(self.index_of(n, 1), self.index_of(n, 3))
        if n.children:
            self.dataChanged.emit(self.index_of(n.children[0], 2), self.index_of(n.children[-1], 2))


MY_PC = "내 PC"  # 드라이브 목록을 보여주는 가상 위치(실제 폴더 아님). 실제 폴더는 항상 절대 경로라 겹치지 않음
MY_PC_NAMES = {"", "내 pc", "this pc", "내 컴퓨터", "my computer", "::{20d04fe0-3aea-1069-a2d8-08002b30309d}"}


def is_my_pc(path):
    return path.strip().strip('"').lower() in MY_PC_NAMES


def parent_of(path):
    """↑: 드라이브 맨 위(C:\\)의 위는 내 PC."""
    if path == MY_PC:
        return MY_PC
    up = os.path.dirname(path)
    return MY_PC if up == path else up


def normalize(path):
    path = path.strip().strip('"')
    if path.endswith(":"):
        path += "\\"
    return os.path.abspath(path)


def tool(text, tip, fn, bar, icon=None):
    """작은 버튼. icon(표준 아이콘 이름)을 주면 글자 대신 아이콘."""
    b = QToolButton(toolTip=tip)
    if icon:
        b.setIcon(std_icon(icon))
        b.setFixedWidth(22)
    else:
        b.setText(text)
        b.setFixedWidth(max(22, b.fontMetrics().horizontalAdvance(text) + 12))  # 기본 여백(최소 44px) 대신 글자 폭만큼
    b.setAutoRaise(True)
    b.clicked.connect(fn)
    bar.addWidget(b)
    return b


def browse(owner):
    p = QFileDialog.getExistingDirectory(owner, "폴더 선택", owner.root)
    if p:
        owner.navigate(p)


class SizePane(QWidget):
    """용량 탭 (TreeSize): 중심 폴더 아래를 전부 훑어 크기·비율·파일 수 트리 하나로 보여준다."""
    rooted = Signal(str)

    def __init__(self, path, depth=DEFAULT_DEPTH, whole=True):
        super().__init__()
        self.root, self.worker, self.folders = None, None, 0
        self.sizes = SizeModel(self)

        bar = QHBoxLayout()
        tool("↑", "상위 폴더", lambda: self.navigate(os.path.dirname(self.root)), bar, "SP_FileDialogToParent")
        tool("…", "폴더 선택", lambda: browse(self), bar, "SP_DirOpenIcon")
        tool("⟳", "다시 스캔", lambda: self.navigate(self.root), bar, "SP_BrowserReload")
        self.addr = QLineEdit()
        self.addr.returnPressed.connect(lambda: self.navigate(self.addr.text()))
        bar.addWidget(self.addr, 1)
        self.whole = tool("드라이브 기준", "비율을 드라이브 전체 용량 대비로(켬) / 바로 위 폴더 대비로(끔)", lambda: None, bar)
        self.whole.setCheckable(True)
        self.whole.toggled.connect(self.set_whole)
        self.whole.setChecked(whole)
        self.set_whole(whole)
        self.depth = QSpinBox()
        self.depth.setRange(0, 99)
        self.depth.setValue(depth)
        self.depth.setPrefix("펼침 깊이 ")
        self.depth.setToolTip("'모두 펼치기'로 펼칠 단계 수 (바꿔도 바로 펼치지 않음)")
        bar.addWidget(self.depth)
        tool("모두 펼치기", "펼침 깊이만큼 한 번에 펼치기", self.expand_all, bar)
        tool("모두 접기", "중심 폴더 바로 아래만 남기고 접기", self.collapse_all, bar)

        self.tree = QTreeView()
        self.tree.setModel(self.sizes)
        self.tree.setUniformRowHeights(True)  # 줄 높이 계산을 줄마다 하지 않음(큰 트리 속도)
        self.tree.setSortingEnabled(True)
        self.tree.setItemDelegateForColumn(2, BarDelegate(self.tree))
        for c, width in enumerate((420, 110, 260)):
            self.tree.setColumnWidth(c, width)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.tree_menu)
        delete_keys(self.tree, self.selection)
        self.info = QLabel()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.addLayout(bar)
        lay.addWidget(self.tree, 1)
        lay.addWidget(self.info)
        self.navigate(existing(path))

    def selection(self):
        cur = self.tree.currentIndex()
        return [cur.internalPointer().path] if cur.isValid() else []

    def navigate(self, path):
        if is_my_pc(path) or path == MY_PC:  # 용량 탭은 실제 폴더만(빈 칸이 실행 폴더로 해석되지 않게)
            self.addr.setText(self.root or "")
            return
        path = normalize(path)
        if not os.path.isdir(path):
            self.info.setText(f"폴더가 없습니다: {path}")
            return
        self.stop()
        self.root = path
        self.addr.setText(path)
        self.rooted.emit(path)
        self.sizes.set_root(None)
        self.sizes.total = shutil.disk_usage(os.path.splitdrive(path)[0] + os.sep).total
        self.folders = 0
        self.info.setText("스캔 중…")
        w = self.worker = Worker(lambda w: scan(path, lambda: w.stopped, w.tick))
        w.progress.connect(lambda n: self.info.setText(f"스캔 중… 폴더 {n:,}개"))
        w.done.connect(self.on_scanned)
        w.start()

    def on_scanned(self, node):
        if not self.worker or self.sender() is not self.worker:  # 취소된 이전 스캔의 결과는 버림
            return
        self.folders = self.worker.count
        self.sizes.set_root(node)
        self.tree.sortByColumn(1, Qt.DescendingOrder)
        self.collapse_all()  # 스캔이 끝나면 바로 아래만. 더 펼치기는 사용자가(모두 펼치기 / 폴더마다 ▸)
        self.tree.setCurrentIndex(self.sizes.index_of(node))
        self.update_info()

    def update_info(self):
        top = self.sizes.root
        if not top:
            return
        du = shutil.disk_usage(os.path.splitdrive(self.root)[0] + os.sep)  # 중심 폴더가 지워져도 드라이브 루트는 있음
        self.info.setText(f"폴더 {self.folders:,}개 · 파일 {top.files:,}개 · {human(top.size)}"
                          f"   |   드라이브 {human(du.used)} / {human(du.total)} 사용 ({du.used / du.total:.0%})")

    def on_deleted(self, deleted, sizes):
        """어디서 지웠든(탐색 창/검색/이 탭) 트리에서 빼고 상위 폴더 크기·비율·개수를 다시 계산."""
        if not self.root or not os.path.isdir(self.root):  # 중심 폴더 자체가 지워짐
            self.navigate(existing(self.root))
            return
        for p in deleted:
            n = self.sizes.find(p)
            if n and n.parent:  # 트리에 있는 폴더
                parent, size, files = n.parent, n.size, n.files
                stack = [n]
                while stack:  # 지운 폴더 수만큼 폴더 개수에서 뺀다
                    self.folders -= 1
                    stack.extend(stack.pop().children)
                self.sizes.remove(n)
            else:  # 파일 (또는 트리에 없는 폴더)
                parent = self.sizes.find(os.path.dirname(p))
                size, files = sizes.get(p, 0), 1
            while parent:
                parent.size -= size
                parent.files -= files
                self.sizes.refresh(parent)
                parent = parent.parent
        self.tree.viewport().update()  # 전체 기준이면 모든 줄의 비율이 바뀜
        self.update_info()

    def set_whole(self, on):
        self.sizes.set_whole(on)
        if hasattr(self, "tree"):
            self.tree.viewport().update()

    def expand_all(self):
        self.tree.collapseAll()
        self.tree.expandToDepth(self.depth.value())

    def collapse_all(self):
        self.tree.collapseAll()
        self.tree.expandToDepth(0)

    def tree_menu(self, pos):
        idx = self.tree.indexAt(pos)
        if idx.isValid():
            p = idx.internalPointer().path
            path_menu(self.tree, pos, [p], (("이 폴더를 중심으로", lambda: self.navigate(p)),
                                            ("탐색 창에서 열기", lambda: self.window().open_tab(p)),
                                            ("이 폴더 펼치기 (펼침 깊이만큼)",
                                             lambda: self.tree.expandRecursively(idx, self.depth.value())),
                                            ("이 폴더 접기", lambda: self.tree.collapse(idx))))

    def state(self):
        return {"kind": "size", "root": self.root, "depth": self.depth.value(), "whole": self.whole.isChecked()}

    def stop(self):
        if self.worker:
            self.worker.stop()
            self.worker = None


VIEWS = (("자세히", "details", "Ctrl+Shift+6"), ("목록", "list", "Ctrl+Shift+5"),
         ("아이콘", "icons", "Ctrl+Shift+3"), ("큰 아이콘", "large", "Ctrl+Shift+2"))
SORTS = (("이름", 0), ("크기", 1), ("종류", 2), ("수정한 날짜", 3))  # 파일 시스템 모델의 열 번호
GROUPS = (("없음", None), ("종류", "type"), ("수정한 날짜", "date"), ("크기", "size"))
DATE_GROUPS = ("오늘", "어제", "이번 주", "이번 달", "올해", "오래 전")
SIZE_GROUPS = ("폴더", "빈 파일", "아주 작음 (16 KB 미만)", "작음 (1 MB 미만)", "보통 (128 MB 미만)",
               "큼 (1 GB 미만)", "아주 큼 (1 GB 이상)")


def group_key(how, m, idx):
    """파일 하나가 들어갈 그룹 이름."""
    if how == "type":
        if m.isDir(idx):
            return "폴더"
        ext = os.path.splitext(m.fileName(idx))[1][1:].upper()
        return f"{ext} 파일" if ext else "확장자 없음"
    if how == "size":
        if m.isDir(idx):
            return "폴더"
        n = m.size(idx)
        for limit, name in ((1, "빈 파일"), (16 << 10, "아주 작음 (16 KB 미만)"), (1 << 20, "작음 (1 MB 미만)"),
                            (128 << 20, "보통 (128 MB 미만)"), (1 << 30, "큼 (1 GB 미만)")):
            if n < limit:
                return name
        return "아주 큼 (1 GB 이상)"
    t = m.lastModified(idx).toPython()  # how == "date"
    today = datetime.now().date()
    d = t.date()
    if d >= today:
        return "오늘"
    if d == today - timedelta(days=1):
        return "어제"
    if d >= today - timedelta(days=today.weekday()):
        return "이번 주"
    if (d.year, d.month) == (today.year, today.month):
        return "이번 달"
    return "올해" if d.year == today.year else "오래 전"


def group_order(how, key):
    if how == "date":
        return (DATE_GROUPS.index(key), "")
    if how == "size":
        return (SIZE_GROUPS.index(key), "")
    return (0 if key == "폴더" else 2 if key == "확장자 없음" else 1, key)


class ExplorePane(QWidget):
    """탐색 창의 폴더 탭 하나 (탐색기/Q-Dir 방식).
    왼쪽 = 드라이브부터 시작하는 폴더 트리(보이기/숨기기). 지금 폴더까지의 경로만 펼치고, 나머지는 사용자가 펼칠 때 그 폴더만 읽는다.
    오른쪽 = 지금 폴더의 파일 목록(자세히 / 목록 / 아이콘 / 큰 아이콘, 정렬, 그룹). 바뀐 내용은 바로 반영된다.
    opts = {"view": "details"|"list"|"icons"|"large", "sort": [열, 0 오름|1 내림], "group": None|"type"|"date"|"size"}"""
    rooted = Signal(str)

    def __init__(self, path, tree=True, opts=None):
        super().__init__()
        self.root, self.syncing = None, False
        opts = opts or {}

        bar = QHBoxLayout()
        self.tree_btn = tool("트리", "폴더 트리 보이기/숨기기", lambda: None, bar)
        self.tree_btn.setCheckable(True)
        self.tree_btn.setChecked(tree)
        self.tree_btn.toggled.connect(self.show_tree)
        tool("↑", "상위 폴더 (드라이브 맨 위에서는 내 PC)", lambda: self.navigate(parent_of(self.root)), bar,
             "SP_FileDialogToParent")
        tool("…", "폴더 선택", lambda: browse(self), bar, "SP_DirOpenIcon")
        self.addr = QLineEdit()
        self.addr.returnPressed.connect(lambda: self.navigate(self.addr.text()))
        bar.addWidget(self.addr, 1)

        self.dirs = QFileSystemModel(self)
        self.dirs.setFilter(QDir.AllDirs | QDir.NoDotAndDotDot | QDir.Drives | QDir.Hidden)
        self.dirs.setReadOnly(False)  # F2로 이름 바꾸기
        self.dirs.setRootPath("")  # 맨 위 = 드라이브 목록
        self.tree = QTreeView()
        self.tree.setModel(self.dirs)
        self.tree.setUniformRowHeights(True)
        self.tree.setHeaderHidden(True)
        for c in (1, 2, 3):
            self.tree.hideColumn(c)
        # 이름 열을 창 폭에 맞춰 늘이지 않고 내용 길이만큼 → 깊은 폴더는 좌우 스크롤로 본다
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.tree.selectionModel().currentChanged.connect(self.on_tree_current)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.tree_menu)
        delete_keys(self.tree, self.tree_selection)

        # 파일 목록: 자세히(files) / 목록·아이콘(icons)은 같은 모델과 선택을 공유, 그룹(groups)은 따로 만든 표
        self.model = ColorFS(self)  # 색 강조 필터 적용
        self.model.setReadOnly(False)  # F2로 이름 바꾸기, 새 폴더 만들기
        self.files = QTreeView()
        self.files.setModel(self.model)
        self.files.setSortingEnabled(True)
        self.files.setColumnWidth(0, 260)
        self.icons = QListView()
        self.icons.setModel(self.model)
        self.icons.setSelectionModel(self.files.selectionModel())
        self.icons.setResizeMode(QListView.Adjust)
        self.icons.setUniformItemSizes(True)
        self.icons.setWordWrap(True)
        self.groups = QTreeView()
        self.gmodel = GroupModel(self)
        self.groups.setModel(self.gmodel)
        self.groups.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.groups.activated.connect(self.open_group_entry)
        for v in (self.files, self.icons, self.groups):
            v.setSelectionMode(QAbstractItemView.ExtendedSelection)
            v.setContextMenuPolicy(Qt.CustomContextMenu)
            v.customContextMenuRequested.connect(lambda pos, v=v: self.file_menu(v, pos))
            delete_keys(v, self.file_selection)
            v.setMinimumSize(30, 30)  # 기본 최소 70px → 창을 더 작게 줄일 수 있게
        for v in (self.files, self.icons):
            v.activated.connect(self.open_entry)  # 더블클릭 + Enter
            v.setEditTriggers(QAbstractItemView.EditKeyPressed)  # 이름 편집은 F2로만(더블클릭은 열기)
        self.tree.setMinimumSize(30, 30)
        self.tree.setEditTriggers(QAbstractItemView.EditKeyPressed)
        # 끌어다 놓기: 폴더 위면 그 폴더로, 빈 곳·파일 위면 지금 폴더로. 트리는 폴더 위에서만
        for v in (self.files, self.icons, self.groups):
            Dropper(v, lambda pos, v=v: self.drop_folder(v, pos))
        Dropper(self.tree, lambda pos: (i := self.tree.indexAt(pos)).isValid() and os.path.normpath(self.dirs.filePath(i)))
        self.stack = QStackedWidget()
        for v in (self.files, self.icons, self.groups):
            self.stack.addWidget(v)

        self.view_mode, self.group_by = "details", None
        self.regroup = QTimer(self, singleShot=True, interval=150, timeout=self.rebuild_groups)
        for sig in (self.model.rowsInserted, self.model.rowsRemoved, self.model.dataChanged,
                    self.model.layoutChanged, self.model.directoryLoaded):
            sig.connect(lambda *_: self.group_by and self.regroup.start())

        # 상태 줄: 항목 수 · 선택 수와 크기
        self.status = QLabel()
        self.status.setStyleSheet("color: gray; padding: 0 4px;")
        self.status.setMinimumWidth(10)
        self.restatus = QTimer(self, singleShot=True, interval=80, timeout=self.update_status)
        for sig in (self.files.selectionModel().selectionChanged, self.groups.selectionModel().selectionChanged,
                    self.model.rowsInserted, self.model.rowsRemoved, self.model.directoryLoaded):
            sig.connect(lambda *_: self.restatus.start())

        self.addr.setMinimumWidth(30)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.tree)
        split.addWidget(self.stack)
        split.setSizes([300, 500])
        self.tree.setVisible(tree)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(1, 1, 1, 1)
        lay.setSpacing(2)
        bar.setSpacing(1)
        lay.addLayout(bar)
        lay.addWidget(split, 1)
        lay.addWidget(self.status)
        self.navigate(path if path == MY_PC else existing(path))
        col, order = opts.get("sort") or (0, 0)
        self.set_sort(col, Qt.SortOrder(order))
        self.set_view(opts.get("view", "details"))
        self.set_group(opts.get("group"))

    # --- 보기 / 정렬 / 그룹
    def options(self):
        return {"view": self.view_mode, "sort": [self.sort_col(), self.sort_order().value], "group": self.group_by}

    def sort_col(self):
        return self.files.header().sortIndicatorSection()

    def sort_order(self):
        return self.files.header().sortIndicatorOrder()

    def current_view(self):
        return self.stack.currentWidget()

    def set_view(self, mode):
        self.view_mode = mode
        if mode == "list":
            self.icons.setViewMode(QListView.ListMode)
            self.icons.setFlow(QListView.TopToBottom)
            self.icons.setWrapping(True)
            self.icons.setIconSize(QSize(16, 16))
            self.icons.setGridSize(QSize())
        elif mode in ("icons", "large"):
            size = 48 if mode == "icons" else 96
            self.icons.setViewMode(QListView.IconMode)
            self.icons.setFlow(QListView.LeftToRight)
            self.icons.setWrapping(True)
            self.icons.setMovement(QListView.Static)
            self.icons.setIconSize(QSize(size, size))
            self.icons.setGridSize(QSize(size + 56, size + 44))
        self.show_files()

    def set_sort(self, col, order):
        self.files.sortByColumn(col, order)  # 같은 모델이라 목록·아이콘 보기도 같은 순서
        if self.group_by:
            self.rebuild_groups()

    def set_group(self, how):
        self.group_by = how
        if how:
            self.rebuild_groups()
        self.show_files()

    def show_files(self):
        self.stack.setCurrentWidget(self.groups if self.group_by else self.files if self.view_mode == "details"
                                    else self.icons)

    def rebuild_groups(self):
        """지금 폴더의 항목을 정렬 순서 그대로 그룹별로 나눠 표로 만든다."""
        if not self.group_by:
            return
        m, root = self.model, self.files.rootIndex()
        buckets = {}
        for r in range(m.rowCount(root)):
            idx = m.index(r, 0, root)
            buckets.setdefault(group_key(self.group_by, m, idx), []).append(idx)
        self.gmodel.clear()
        self.gmodel.setHorizontalHeaderLabels(["이름", "크기", "종류", "수정한 날짜"])
        bold = QFont()
        bold.setBold(True)
        for key in sorted(buckets, key=lambda k: group_order(self.group_by, k)):
            head = QStandardItem(f"{key} ({len(buckets[key])})")
            head.setFlags(Qt.ItemIsEnabled)  # 그룹 머리는 선택 안 됨
            head.setFont(bold)
            for idx in buckets[key]:
                path = os.path.normpath(m.filePath(idx))
                name = QStandardItem(m.fileIcon(idx), m.fileName(idx))
                name.setData(path, UR)
                if (c := HIGHLIGHT.color(m.fileName(idx))) is not None:
                    name.setForeground(c)
                size = QStandardItem("" if m.isDir(idx) else human(m.size(idx)))
                size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                head.appendRow([name, size, QStandardItem(shell_type(m.filePath(idx), m.isDir(idx))),
                                QStandardItem(m.lastModified(idx).toString("yyyy-MM-dd HH:mm"))])
            self.gmodel.appendRow(head)
        self.groups.expandAll()
        self.groups.setColumnWidth(0, 260)

    def open_group_entry(self, index):
        p = self.gmodel.itemFromIndex(index.siblingAtColumn(0)).data(UR)
        if p:
            self.navigate(p) if os.path.isdir(p) else os.startfile(p)

    def update_status(self):
        n = self.model.rowCount(self.files.rootIndex())
        sel = self.file_selection()
        text = f"항목 {n:,}개"
        if sel:
            size = sum(os.path.getsize(p) for p in sel if os.path.isfile(p))
            text += f"   ·   {len(sel):,}개 선택" + (f" ({human(size)})" if size else "")
        self.status.setText(text)

    # --- 선택
    def tree_selection(self):
        cur = self.tree.currentIndex()
        return [os.path.normpath(self.dirs.filePath(cur))] if cur.isValid() else []

    def drop_folder(self, view, pos):
        i = view.indexAt(pos)
        if i.isValid():
            if view is self.groups:
                p = self.gmodel.itemFromIndex(i.siblingAtColumn(0)).data(UR)
            else:
                p = os.path.normpath(self.model.filePath(i))
            if p and os.path.isdir(p):
                return p
        return None if self.root == MY_PC else self.root

    def file_selection(self):
        if self.group_by:
            return [p for i in self.groups.selectionModel().selectedIndexes()
                    if i.column() == 0 and (p := self.gmodel.itemFromIndex(i).data(UR))]
        return [os.path.normpath(self.model.filePath(i)) for i in self.files.selectionModel().selectedIndexes()
                if i.column() == 0]  # 목록·아이콘 보기는 0열만 선택되므로 selectedRows() 대신

    # --- 이동
    def navigate(self, path, from_tree=False):
        if is_my_pc(path) or path == MY_PC:  # 내 PC = 파일 목록에 드라이브 목록
            path = MY_PC
            idx = self.model.setRootPath("")
        else:
            path = normalize(path)
            if not os.path.isdir(path):
                self.addr.setText(self.root or "")
                return
            idx = self.model.setRootPath(path)
        self.files.selectionModel().clearSelection()  # 이전 폴더에서 고른 것이 남지 않게
        self.files.setRootIndex(idx)
        self.icons.setRootIndex(idx)
        self.root = path
        self.addr.setText(path)
        self.rooted.emit(path)
        self.restatus.start()
        if hasattr(self.window(), "update_title"):
            self.window().update_title()
        if self.group_by:
            self.rebuild_groups()
        if not from_tree and self.tree_btn.isChecked():
            self.sync_tree()

    def sync_tree(self):
        """트리를 지금 폴더까지의 경로만 펼친 상태로 맞춘다(내 PC면 드라이브만)."""
        if self.root == MY_PC:
            self.tree.collapseAll()
            self.syncing = True
            self.tree.setCurrentIndex(QModelIndex())
            self.syncing = False
            self.tree.scrollToTop()
            return
        idx = self.dirs.index(self.root)
        self.tree.collapseAll()
        p = idx.parent()
        while p.isValid():
            self.tree.expand(p)
            p = p.parent()
        self.syncing = True
        self.tree.setCurrentIndex(idx)
        self.syncing = False
        self.tree.scrollTo(idx)

    def on_tree_current(self, cur, _prev):
        if cur.isValid() and not self.syncing:
            self.navigate(self.dirs.filePath(cur), from_tree=True)

    def show_tree(self, on):
        self.tree.setVisible(on)
        if on:
            self.sync_tree()

    def on_deleted(self, deleted, sizes):
        if self.root != MY_PC and not os.path.isdir(self.root):  # 보고 있던 폴더가 지워짐 → 남아 있는 상위 폴더로
            self.navigate(existing(self.root))

    def open_entry(self, index):
        p = os.path.normpath(self.model.filePath(index))
        if self.model.isDir(index):
            self.navigate(p)
        else:
            os.startfile(p)

    def tree_menu(self, pos):
        idx = self.tree.indexAt(pos)
        if idx.isValid():
            p = os.path.normpath(self.dirs.filePath(idx))
            path_menu(self.tree, pos, [p], (("새 탭에서 열기", lambda: self.owner().add(p)),
                                            ("용량 분석", lambda: self.window().open_size(p))), navigate=self.navigate)

    def file_menu(self, view, pos):
        """파일 목록 우클릭: 항목 위 = 탐색기 메뉴(+ 폴더면 새 탭에서 열기), 빈 곳 = 폴더 빈 곳 메뉴 + 탭 항목."""
        paths = self.file_selection() if view.indexAt(pos).isValid() else []
        t = self.owner()
        if paths:
            extra = [("새 탭에서 열기", lambda: [t.add(p) for p in paths if os.path.isdir(p)])] \
                if any(os.path.isdir(p) for p in paths) else []
        else:
            i = t.indexOf(self)
            extra = [("새 탭 (내 PC)", lambda: t.add(MY_PC)), ("탭 복제", lambda: t.duplicate(i))]
            if t.count() > 1:
                extra += [("탭 닫기", lambda: t.close_tab(i)),
                          ("다른 탭 모두 닫기", lambda: t.close_others(i, right_only=False))]
        path_menu(view, pos, paths, extra, folder=self.root, navigate=self.navigate)

    def owner(self):
        """이 폴더 탭이 들어 있는 창(PaneTabs)."""
        w = self.parentWidget()
        while w and not isinstance(w, PaneTabs):
            w = w.parentWidget()
        return w

    def stop(self):
        pass  # 백그라운드 작업 없음


class PaneTabs(QTabWidget):
    """탐색 화면의 창 하나 = 폴더 탭 여러 개(Q-Dir 방식). state = {"tabs": [[폴더, 트리 보임, 보기 옵션]], "current": i}
    오른쪽 위: + 새 폴더 탭, ▾ 이 창을 좌우/상하로 나누기·닫기."""

    def __init__(self, state):
        super().__init__(documentMode=True, tabsClosable=True, movable=True)
        self.setMinimumSize(110, 80)
        self.tabCloseRequested.connect(self.close_tab)
        corner = QWidget()
        box = QHBoxLayout(corner)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        tool("+", "새 폴더 탭 — 내 PC에서 시작 (Ctrl+T)", lambda: self.add(MY_PC), box)
        more = QToolButton(text="▾", toolTip="창 나누기 / 닫기")
        more.setAutoRaise(True)
        more.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0px; }")  # Qt 기본 화살표와 겹침 방지
        more.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(more)
        self.split_actions = [menu.addAction("좌우로 나누기", lambda: self.explorer().split(self, "h")),
                              menu.addAction("상하로 나누기", lambda: self.explorer().split(self, "v"))]
        menu.addSeparator()
        self.close_action = menu.addAction("이 창 닫기", lambda: self.explorer().close_pane(self))
        menu.aboutToShow.connect(self.update_menu)
        more.setMenu(menu)
        box.addWidget(more)
        self.setCornerWidget(corner, Qt.TopRightCorner)
        self.tabBar().setContextMenuPolicy(Qt.CustomContextMenu)
        self.tabBar().customContextMenuRequested.connect(self.tab_menu)
        for t in state["tabs"]:  # 이전 버전: [폴더, 트리 보임] 또는 [폴더, 깊이, 트리 보임]
            tree = next((x for x in t[1:] if isinstance(x, bool)), True)
            opts = next((x for x in t[1:] if isinstance(x, dict)), None)
            self.add(t[0], tree, opts)
        self.setCurrentIndex(state.get("current", 0))

    def explorer(self):
        w = self.parentWidget()
        while w and not isinstance(w, Explorer):
            w = w.parentWidget()
        return w

    def update_menu(self):
        n = len(self.explorer().layout_panes())
        for a in self.split_actions:
            a.setEnabled(n < MAX_PANES)
        self.close_action.setEnabled(n > 1)

    def add(self, root, tree=None, opts=None):
        cur = self.currentWidget()
        if tree is None:  # 새 탭은 지금 탭의 트리 보임/숨김과 보기 옵션을 따른다
            tree = cur.tree_btn.isChecked() if cur else True
        if opts is None and cur:
            opts = cur.options()
        p = ExplorePane(root, tree, opts)
        self.setCurrentIndex(self.addTab(p, tab_title(p.root)))
        self.setTabToolTip(self.indexOf(p), p.root)
        p.rooted.connect(lambda path: (self.setTabText(self.indexOf(p), tab_title(path)),
                                       self.setTabToolTip(self.indexOf(p), path)))
        return p

    def close_tab(self, i):
        if self.count() > 1:
            w = self.widget(i)
            self.removeTab(i)
            w.deleteLater()

    def tab_menu(self, pos):
        """탭 우클릭: 새 탭 · 복제 · 닫기 · 다른 탭 / 오른쪽 탭 모두 닫기."""
        i = self.tabBar().tabAt(pos)
        m = QMenu(self)
        m.addAction("새 탭 (내 PC)", lambda: self.add(MY_PC))
        if i >= 0:
            m.addAction("탭 복제", lambda: self.duplicate(i))
            m.addSeparator()
            for text, fn, on in (("탭 닫기", lambda: self.close_tab(i), self.count() > 1),
                                 ("다른 탭 모두 닫기", lambda: self.close_others(i, right_only=False), self.count() > 1),
                                 ("오른쪽 탭 모두 닫기", lambda: self.close_others(i, right_only=True), i < self.count() - 1)):
                m.addAction(text, fn).setEnabled(on)
        m.exec(self.tabBar().mapToGlobal(pos))

    def duplicate(self, i):
        """같은 폴더·트리 보임·보기 옵션의 탭을 바로 오른쪽에."""
        p = self.widget(i)
        q = self.add(p.root, p.tree_btn.isChecked(), p.options())
        self.tabBar().moveTab(self.indexOf(q), i + 1)
        self.setCurrentWidget(q)
        return q

    def close_others(self, i, right_only):
        keep = self.widget(i)
        doomed = self.panes()[i + 1:] if right_only else [w for w in self.panes() if w is not keep]
        for w in doomed:
            self.close_tab(self.indexOf(w))
        self.setCurrentWidget(keep)

    def panes(self):
        return [self.widget(i) for i in range(self.count())]

    def copy_state(self):
        """이 창의 지금 폴더 탭 하나로 새 창을 열 때 쓰는 상태."""
        cur = self.currentWidget()
        return {"tabs": [[cur.root, cur.tree_btn.isChecked(), cur.options()]]}

    def state(self):
        return {"tabs": [[p.root, p.tree_btn.isChecked(), p.options()] for p in self.panes()],
                "current": self.currentIndex()}


MAX_PANES = 4
P = None  # 배치 모음에서 '창 하나' 자리
PRESETS = (  # (이름, 단축키, 배치) — 배치 = P 또는 ("h"|"v", [배치, ...])  h = 좌우, v = 상하
    ("1 창", "Ctrl+1", P),
    ("2 좌우", "Ctrl+2", ("h", [P, P])),
    ("2 상하", "Ctrl+3", ("v", [P, P])),
    ("4 창", "Ctrl+4", ("v", [("h", [P, P]), ("h", [P, P])])),
    ("3 좌우", "", ("h", [P, P, P])),
    ("3 상하", "", ("v", [P, P, P])),
    ("3: 왼쪽 1 + 오른쪽 2", "", ("h", [P, ("v", [P, P])])),
    ("3: 왼쪽 2 + 오른쪽 1", "", ("h", [("v", [P, P]), P])),
    ("3: 위 1 + 아래 2", "", ("v", [P, ("h", [P, P])])),
    ("3: 위 2 + 아래 1", "", ("v", [("h", [P, P]), P])),
    ("4 좌우", "", ("h", [P, P, P, P])),
)


class Explorer(QWidget):
    """탐색 화면 = 창(PaneTabs)을 좌우/상하 분할로 자유롭게 배치(최대 4개), 창마다 폴더 탭.
    state = {"kind": "explore", "layout": 배치}  배치 = {"pane": PaneTabs state} 또는 {"split": "h"|"v", "sizes": [...], "items": [배치, ...]}"""

    def __init__(self, state):
        super().__init__()
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.top, self.spare, self.active = None, [], None
        QApplication.instance().focusChanged.connect(self.track_focus)
        layout = state.get("layout") or [1, 1]
        if isinstance(layout, list):  # 이전 버전: [행, 열] + {"행,열": 창}
            layout = self.from_grid(layout, state.get("panes", {}))
        self.set_top(self.make(layout))

    # --- 배치 만들기 / 저장
    @staticmethod
    def from_grid(shape, panes):
        def pane(k):
            s = panes.get(k) or {"tabs": [[HOME, True]]}
            return {"pane": {"tabs": [[s[0], True]]} if isinstance(s, list) else s}
        rows = [{"split": "h", "items": [pane(f"{r},{c}") for c in range(shape[1])]} for r in range(shape[0])]
        rows = [r["items"][0] if len(r["items"]) == 1 else r for r in rows]
        return rows[0] if len(rows) == 1 else {"split": "v", "items": rows}

    def splitter(self, o):
        # 부모를 처음부터 지정: replaceWidget()으로 끼울 때 PySide가 소유권을 넘기지 않아 Python이 지워 버리는 것 방지
        s = QSplitter(Qt.Horizontal if o == "h" else Qt.Vertical, self)
        s.setChildrenCollapsible(False)
        return s

    def make(self, node):
        if "pane" in node:
            return PaneTabs(node["pane"])
        s = self.splitter(node["split"])
        for n in node["items"]:
            s.addWidget(self.make(n))
        s.setSizes(node.get("sizes") or [10000] * s.count())
        return s

    def dump(self, w):
        if isinstance(w, PaneTabs):
            return {"pane": w.state()}
        return {"split": "h" if w.orientation() == Qt.Horizontal else "v", "sizes": w.sizes(),
                "items": [self.dump(w.widget(i)) for i in range(w.count())]}

    def set_top(self, w):
        old, self.top = self.top, w
        self.box.addWidget(w)
        w.show()
        if old is not None and old is not w:
            self.box.removeWidget(old)
            if isinstance(old, QSplitter):  # 안에 남은 창은 이미 새 배치나 예비로 옮겨 둠
                old.deleteLater()

    def layout_panes(self, w=None):
        """배치에 들어 있는 창(PaneTabs), 왼쪽 위부터 차례로."""
        w = self.top if w is None else w
        if isinstance(w, PaneTabs):
            return [w]
        return [p for i in range(w.count()) for p in self.layout_panes(w.widget(i))]

    # --- 배치 바꾸기
    def load(self, layout):
        """저장해 둔 배치(Q-View)로 통째로 바꾼다. 지금 창과 예비 창은 버린다."""
        old = self.layout_panes() + self.spare
        self.spare, self.active = [], None
        self.set_top(self.make(layout))
        for t in old:
            t.deleteLater()

    def apply_preset(self, spec):
        """배치 모음 적용. 지금 창들을 왼쪽 위부터 다시 쓰고, 남는 창은 예비로 두었다가 창이 늘면 되살린다."""
        base = self.current()
        pool = self.layout_panes() + self.spare

        def build(n):
            if n is None:
                if not pool:
                    return PaneTabs(base.owner().copy_state())
                t = pool.pop(0)
                t.show()  # 예비로 숨겨 둔 창은 다시 보이게
                return t
            s = self.splitter(n[0])
            for c in n[1]:
                s.addWidget(build(c))
            s.setSizes([10000] * s.count())
            return s

        top = build(spec)
        for t in pool:  # 예비: 화면에서 빼 두기만
            t.hide()
            t.setParent(self)
        self.spare = pool
        self.set_top(top)

    def split(self, t, o):
        """창 t를 좌우(h)/상하(v)로 나눠 오른쪽/아래에 같은 폴더의 새 창을 연다."""
        if len(self.layout_panes()) >= MAX_PANES:
            return None
        new = PaneTabs(t.copy_state())
        parent, want = t.parentWidget(), Qt.Horizontal if o == "h" else Qt.Vertical
        if isinstance(parent, QSplitter) and parent.orientation() == want:  # 같은 방향이면 옆에 끼워 넣기
            i, sizes = parent.indexOf(t), parent.sizes()
            parent.insertWidget(i + 1, new)
            sizes[i:i + 1] = [sizes[i] // 2, sizes[i] - sizes[i] // 2]
            parent.setSizes(sizes)
        else:  # 다른 방향이면 t 자리를 새 분할로 바꾸기
            s = self.splitter(o)
            if isinstance(parent, QSplitter):
                parent.replaceWidget(parent.indexOf(t), s)
            else:
                self.box.removeWidget(t)
                self.box.addWidget(s)
                self.top = s
            s.addWidget(t)
            s.addWidget(new)
            t.show()
            s.setSizes([10000, 10000])
        self.active = new
        return new

    def close_pane(self, t):
        if len(self.layout_panes()) <= 1:
            return
        parent = t.parentWidget()
        t.hide()
        t.setParent(None)
        t.deleteLater()
        if parent.count() == 1:  # 하나만 남은 분할은 그 하나로 바꾼다
            only, gp = parent.widget(0), parent.parentWidget()
            if isinstance(gp, QSplitter):
                gp.replaceWidget(gp.indexOf(parent), only)
                only.show()
                parent.deleteLater()
            else:
                self.set_top(only)
        if self.active is t:
            self.active = None

    # --- 활성 창
    def track_focus(self, _old, new):
        while new and not isinstance(new, PaneTabs):
            new = new.parentWidget()
        if new is not None:
            self.active = new

    def active_tabs(self):
        """마지막으로 클릭한 창(배치에서 빠졌으면 첫 창)."""
        panes = self.layout_panes()
        return self.active if self.active in panes else panes[0]

    def current(self):
        return self.active_tabs().currentWidget()

    def panes(self):
        """모든 폴더 탭(예비 창 포함)."""
        return [p for t in self.layout_panes() + self.spare for p in t.panes()]

    def state(self):
        return {"kind": "explore", "layout": self.dump(self.top)}

    def stop(self):
        pass


class SearchPanel(QWidget):
    """Everything 스타일: 모든 고정 드라이브를 인덱싱하고 입력하는 즉시 검색."""
    open_folder = Signal(str)

    def __init__(self):
        super().__init__()
        self.index, self.worker = Index(), None
        self.box = QLineEdit(placeholderText="파일 이름 검색 — 공백 = AND,  *.pdf,  \\경로\\일부")
        self.box.setClearButtonEnabled(True)
        self.status = QLabel()
        again = QToolButton(text="다시 인덱싱")
        again.clicked.connect(self.build)
        self.list = QTreeWidget()
        self.list.setHeaderLabels(["이름", "폴더", "크기"])
        self.list.setColumnWidth(0, 280)
        self.list.setColumnWidth(1, 520)
        self.list.setRootIsDecorated(False)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.itemDoubleClicked.connect(lambda it: os.startfile(it.data(0, UR)))
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self.menu)
        delete_keys(self.list, self.selection)

        self.debounce = QTimer(self, singleShot=True, interval=200, timeout=self.run)
        self.box.textChanged.connect(self.debounce.start)
        self.poll = QTimer(self, interval=500, timeout=lambda: self.status.setText(f"인덱싱 중… {len(self.index):,}개"))
        self.live = QTimer(self, interval=1000, timeout=self.follow_journal)

        top = QHBoxLayout()
        top.addWidget(self.box, 1)
        top.addWidget(self.status)
        top.addWidget(again)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.addLayout(top)
        lay.addWidget(self.list)
        self.build()

    def selection(self):
        return [it.data(0, UR) for it in self.list.selectedItems()]

    def build(self):
        self.stop()
        idx = self.index = Index()
        drives = fixed_drives()
        t0 = time.monotonic()
        self.worker = Worker(lambda w: ([idx.add_drive(d, lambda: w.stopped) for d in drives], time.monotonic() - t0))
        self.worker.done.connect(self.indexed)
        self.worker.start()
        self.poll.start()

    def indexed(self, result):
        if not self.worker or self.sender() is not self.worker:  # 취소된 이전 인덱싱
            return
        modes, secs = result
        self.poll.stop()
        if self.index.live:
            hint = " · USN 실시간 반영 중"
            self.live.start()
        elif is_admin():
            hint = ""
        else:
            hint = " · 관리자로 실행하면 MFT로 수 초 만에 인덱싱 + 실시간 반영"
        self.status.setText(f"{len(self.index):,}개 인덱싱 ({secs:.1f}초, {'/'.join(sorted(set(modes)))}){hint}")
        self.run()

    def follow_journal(self):
        try:
            changed = self.index.poll()
        except OSError:  # 저널이 덮어써졌거나 재생성됨 → 처음부터
            self.status.setText("USN 저널이 끊겨 다시 인덱싱합니다…")
            self.build()
            return
        if changed and self.box.text().strip():
            self.run()

    def run(self):
        total, hits = self.index.search(self.box.text())
        self.list.clear()
        items = []
        for i in hits:
            p = self.index.path(i)
            try:
                st = os.stat(p)
            except OSError:
                continue  # 인덱싱 후 지워진 항목
            it = QTreeWidgetItem([self.index.name(i), os.path.dirname(p), "" if os.path.isdir(p) else human(st.st_size)])
            it.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)
            if (c := HIGHLIGHT.color(it.text(0))) is not None:
                it.setForeground(0, c)
            it.setData(0, UR, p)
            items.append(it)
        self.list.addTopLevelItems(items)
        if self.box.text().strip():
            more = f" (상위 {len(hits):,}개 표시)" if total > len(hits) else ""
            self.status.setText(f"{total:,}개 일치{more} · 인덱스 {len(self.index):,}개")

    def menu(self, pos):
        paths = self.selection()
        if paths:
            p = paths[0]
            folder = p if os.path.isdir(p) else os.path.dirname(p)
            path_menu(self.list, pos, paths, (("새 탭에서 폴더 열기", lambda: self.open_folder.emit(folder)),))

    def stop(self):
        if self.worker:
            self.worker.stop()
            self.worker = None
        self.poll.stop()
        self.live.stop()
        self.index.close()


class Main(QMainWindow):
    """맨 위 탭 = 닫을 수 없는 '탐색' 하나(분할 창 + 창마다 폴더 탭) + 필요할 때 여는 '용량' 탭들. 하단 = 검색."""

    def __init__(self, path=None):
        super().__init__()
        self.settings = QSettings("DirTree", "DirTree")
        self.setWindowTitle("DirTree [관리자]" if is_admin() else "DirTree")
        self.tabs = QTabWidget(documentMode=True, tabsClosable=True, movable=True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(lambda _: self.update_title())
        self.setCentralWidget(self.tabs)

        def add(menu, text, fn, keys=None):
            """keys가 문자열이면 단축키로 등록, '\t…'로 적힌 키는 표시만(창마다 따로 처리하는 키: Del, Enter)."""
            a = menu.addAction(text, fn)
            if keys:
                a.setShortcut(QKeySequence(keys))
            return a

        mb = self.menuBar()
        m = mb.addMenu("파일(&F)")
        add(m, "새 폴더", self.new_folder, "Ctrl+Shift+N")
        add(m, "새 텍스트 문서", self.new_text_file)
        m.addSeparator()
        add(m, "열기\tEnter", lambda: [os.startfile(p) for p in self.selected()])
        add(m, "연결 프로그램 선택…", self.open_with)
        add(m, "탐색기에서 보기", self.reveal)
        add(m, "여기서 명령 프롬프트 열기", self.open_cmd)
        m.addSeparator()
        add(m, "이름 바꾸기", self.rename, "F2")
        add(m, "삭제\tDel", lambda: self.delete(self.selected(), False))
        add(m, "영구 삭제\tShift+Del", lambda: self.delete(self.selected(), True))
        m.addSeparator()
        add(m, "속성", self.properties, "Alt+Return")
        m.addSeparator()
        start = add(m, "Windows 시작 시 실행", lambda: start.setChecked(autostart(start.isChecked())))
        start.setCheckable(True)
        start.setChecked(autostart())
        add(m, "끝내기\tAlt+F4", self.close)

        m = mb.addMenu("편집(&E)")
        add(m, "잘라내기", lambda: set_clipboard_files(self.selected(), True), QKeySequence.Cut)
        add(m, "복사", lambda: set_clipboard_files(self.selected(), False), QKeySequence.Copy)
        add(m, "붙여넣기", self.paste, QKeySequence.Paste)
        m.addSeparator()
        add(m, "경로 복사", lambda: QApplication.clipboard().setText("\n".join(self.selected() or [self.current_root()])),
            "Ctrl+Shift+C")
        m.addSeparator()
        add(m, "모두 선택", lambda: self.focus_view().selectAll(), QKeySequence.SelectAll)
        add(m, "선택 반전", self.invert_selection, "Ctrl+I")
        add(m, "선택 해제", lambda: self.focus_view().clearSelection())

        m = mb.addMenu("보기(&V)")  # 파일 보기·정렬·그룹은 지금 창(마지막으로 클릭한 창)의 지금 탭에 적용

        def radio(menu, items, apply):
            """체크 표시가 하나만 되는 하위 메뉴 항목들. (이름, 값, 단축키) → {값: 동작}"""
            group, acts = QActionGroup(self), {}
            for text, value, *keys in items:
                a = add(menu, text, lambda value=value: apply(value), keys[0] if keys else None)
                a.setCheckable(True)
                group.addAction(a)
                acts[value] = a
            return acts

        view = QMenu("파일 보기", m)
        m.addMenu(view)
        self.view_acts = radio(view, [(t, v, k) for t, v, k in VIEWS], lambda v: self.pane_view(v))
        sort = QMenu("정렬 기준", m)
        m.addMenu(sort)
        self.sort_acts = radio(sort, SORTS, lambda c: self.pane_sort(col=c))
        sort.addSeparator()
        self.order_acts = radio(sort, [("오름차순", Qt.AscendingOrder), ("내림차순", Qt.DescendingOrder)],
                                lambda o: self.pane_sort(order=o))
        grp = QMenu("그룹화 기준", m)
        m.addMenu(grp)
        self.group_acts = radio(grp, GROUPS, lambda g: self.pane_view(group=g))
        m.aboutToShow.connect(self.sync_view_menu)
        m.addSeparator()
        self.hl_action = add(m, "색 강조 필터 사용", lambda: self.set_highlight(on=self.hl_action.isChecked()))
        self.hl_action.setCheckable(True)
        add(m, "색 강조 필터 편집…", self.edit_highlight)

        self.fav_menu = mb.addMenu("즐겨찾기(&A)")
        self.fav_menu.setToolTipsVisible(True)
        self.fav_menu.aboutToShow.connect(self.fill_favorites)
        QShortcut(QKeySequence("Ctrl+D"), self, lambda: self.add_favorite(self.current_root()))

        m = mb.addMenu("배치(&L)")  # 창·탭에 관한 것은 전부 여기
        for text, keys, spec in PRESETS:
            add(m, text, lambda spec=spec: self.preset(spec), keys or None)
        m.addSeparator()
        add(m, "지금 창 좌우로 나누기", lambda: self.explorer.split(self.explorer.active_tabs(), "h"))
        add(m, "지금 창 상하로 나누기", lambda: self.explorer.split(self.explorer.active_tabs(), "v"))
        add(m, "지금 창 닫기", lambda: self.explorer.close_pane(self.explorer.active_tabs()))
        m.addSeparator()
        add(m, "새 폴더 탭 (내 PC)", lambda: self.open_tab(MY_PC), "Ctrl+T")
        add(m, "탭 닫기", self.close_current, "Ctrl+W")
        add(m, "폴더 트리 보이기/숨기기", lambda: self.explorer.current().tree_btn.toggle(), "Ctrl+B")
        m.addSeparator()  # Q-View: 창 배치 + 창마다 폴더 탭을 이름 붙여 저장
        add(m, "Q-View로 저장…", self.save_qview, "Ctrl+Shift+S")
        self.qview_load = m.addMenu("Q-View 불러오기")
        self.qview_del = m.addMenu("Q-View 삭제")
        m.aboutToShow.connect(self.fill_qviews)

        self.setWindowIcon(app_icon())
        tb = self.addToolBar("도구")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        tb.setIconSize(QSize(16, 16))

        def act(text, keys, fn, icon):
            tb.addAction(std_icon(icon), text, fn).setShortcut(QKeySequence(keys))

        act("용량 분석", "Ctrl+U", lambda: self.open_size(self.current_root()), "SP_DriveHDIcon")

        self.search = SearchPanel()
        self.search.open_folder.connect(self.open_tab)
        dock = QDockWidget("검색", self)
        dock.setWidget(self.search)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)

        def focus_search():
            dock.show()
            self.search.box.setFocus()
            self.search.box.selectAll()

        act("검색", "Ctrl+F", focus_search, "SP_FileDialogContentsView")
        if not is_admin():
            tb.addSeparator()
            act("관리자 권한으로 실행", "", self.elevate, "SP_VistaShield")
        QApplication.instance().focusChanged.connect(self.update_title)  # 메서드로 연결: 창이 지워지면 자동으로 끊김

        self.resize(1400, 860)
        hl = self.stored("highlight", {})
        HIGHLIGHT.on = hl.get("on", True)
        HIGHLIGHT.set_rules(hl.get("rules") or Highlight.DEFAULT)
        self.hl_action.setChecked(HIGHLIGHT.on)
        self.restore(path)

    # --- 탭
    def restore(self, path):
        self.explorer, sizes, current = None, [], 0
        try:
            state = json.loads(self.settings.value("tabs") or "{}")
            current = state.get("current", 0)
            for s in state.get("tabs", []):
                if s.get("kind") == "size":
                    sizes.append(s)
                elif self.explorer is None:  # 이전 버전의 탐색 탭이 여럿이면 첫 번째만
                    self.explorer = Explorer(s)
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # 저장 상태가 깨졌으면 새로 시작
        if self.explorer is None:
            self.explorer = Explorer({"panes": {"0,0": {"tabs": [[path or HOME, True]]}}})
        elif path:
            self.explorer.active_tabs().add(path)
        self.tabs.addTab(self.explorer, "탐색")
        self.tabs.tabBar().setTabButton(0, QTabBar.RightSide, None)  # 탐색 화면은 닫지 않음
        for s in sizes:
            try:
                self.add_size(SizePane(s["root"], s["depth"], s.get("whole", True)))
            except (KeyError, TypeError):
                pass
        self.tabs.setCurrentIndex(0 if path else min(current, self.tabs.count() - 1))
        if geo := self.settings.value("geometry"):
            self.restoreGeometry(geo)

    def save_state(self):
        tabs = [self.tabs.widget(i).state() for i in range(self.tabs.count())]
        self.settings.setValue("tabs", json.dumps({"tabs": tabs, "current": self.tabs.currentIndex()}))
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.sync()

    def current_root(self):
        w = self.tabs.currentWidget()
        return self.explorer.current().root if w is self.explorer else w.root

    def update_title(self, *_):
        """창 제목 = 지금 보고 있는 폴더 — DirTree."""
        if getattr(self, "explorer", None) is None or self.tabs.currentWidget() is None:
            return
        root = self.current_root()
        self.setWindowTitle(f"{tab_title(root)} — DirTree" + (" [관리자]" if is_admin() else ""))

    def preset(self, spec):
        self.explorer.apply_preset(spec)
        self.tabs.setCurrentWidget(self.explorer)

    def open_tab(self, path):
        """마지막으로 쓴 탐색 창에 폴더 탭을 하나 더 연다."""
        self.explorer.active_tabs().add(path)
        self.tabs.setCurrentWidget(self.explorer)

    def add_size(self, w):
        self.tabs.setCurrentIndex(self.tabs.addTab(w, f"용량: {tab_title(w.root)}"))
        w.rooted.connect(lambda p: self.tabs.setTabText(self.tabs.indexOf(w), f"용량: {tab_title(p)}"))

    def open_size(self, path):
        if path == MY_PC:  # 드라이브 목록에서는 고른 드라이브를 분석
            path = next(iter(self.selected()), None)
            if not path:
                QMessageBox.information(self, "용량 분석", "내 PC에서는 분석할 드라이브를 먼저 고르세요.")
                return
        self.add_size(SizePane(path))

    def real_folder(self, title):
        """지금 창의 폴더(실제 폴더가 아니면 안내하고 None)."""
        root = self.explorer.current().root
        if root == MY_PC:
            QMessageBox.information(self, title, "내 PC에서는 할 수 없습니다. 드라이브나 폴더로 들어가세요.")
            return None
        return root

    def close_tab(self, i):
        w = self.tabs.widget(i)
        if w is not self.explorer:
            w.stop()
            self.tabs.removeTab(i)
            w.deleteLater()

    def close_current(self):
        if self.tabs.currentWidget() is self.explorer:
            t = self.explorer.active_tabs()
            t.close_tab(t.currentIndex())
        else:
            self.close_tab(self.tabs.currentIndex())

    # --- 파일 / 편집 메뉴가 다루는 대상
    def selected(self):
        """키보드 포커스가 있는 곳의 선택: 검색 결과, 용량 트리, 폴더 트리, 아니면 지금 창의 파일 목록."""
        f = QApplication.focusWidget()
        w = f
        while w:
            if w is self.search.list:
                return self.search.selection()
            if isinstance(w, SizePane):
                return w.selection()
            if isinstance(w, ExplorePane):
                return w.tree_selection() if f is w.tree else w.file_selection()
            w = w.parentWidget()
        return self.explorer.current().file_selection()

    def focus_view(self):
        f = QApplication.focusWidget()
        return f if isinstance(f, QAbstractItemView) else self.explorer.current().current_view()

    # --- 보기 메뉴
    def pane_view(self, mode=None, group=False):
        p = self.explorer.current()
        self.tabs.setCurrentWidget(self.explorer)
        if mode is not None:
            p.set_view(mode)
        if group is not False:
            p.set_group(group)

    def pane_sort(self, col=None, order=None):
        p = self.explorer.current()
        p.set_sort(p.sort_col() if col is None else col, p.sort_order() if order is None else order)

    def sync_view_menu(self):
        p = self.explorer.current()
        self.view_acts[p.view_mode].setChecked(True)
        self.sort_acts.get(p.sort_col(), self.sort_acts[0]).setChecked(True)
        self.order_acts[p.sort_order()].setChecked(True)
        self.group_acts[p.group_by].setChecked(True)

    @staticmethod
    def start_rename(p, idx):
        """새로 만든 항목을 선택하고 바로 이름 입력(그룹 보기는 이름 입력 없이 선택만)."""
        v = p.current_view()
        if v is not p.groups:
            v.setCurrentIndex(idx)
            v.edit(idx)

    def new_folder(self):
        if not self.real_folder("새 폴더"):
            return
        p = self.explorer.current()
        self.tabs.setCurrentWidget(self.explorer)
        idx = p.model.mkdir(p.files.rootIndex(), os.path.basename(unique_name(p.root, "새 폴더")))
        if idx.isValid():
            self.start_rename(p, idx)

    def new_text_file(self):
        if not self.real_folder("새 텍스트 문서"):
            return
        p = self.explorer.current()
        self.tabs.setCurrentWidget(self.explorer)
        path = unique_name(p.root, "새 텍스트 문서", ".txt")
        try:
            open(path, "x").close()
        except OSError as e:
            QMessageBox.warning(self, "새 텍스트 문서", str(e))
            return

        def edit():  # 파일 목록이 새 파일을 읽어 들인 뒤 이름 입력
            idx = p.model.index(path)
            if idx.isValid():
                self.start_rename(p, idx)

        QTimer.singleShot(300, edit)

    def rename(self, v=None):
        v = v or self.focus_view()
        cur = v.currentIndex()
        if not cur.isValid():
            return
        if isinstance(v.model(), GroupModel):  # 그룹 보기는 표가 따로라 바로 편집 대신 입력 창
            old = v.model().itemFromIndex(cur.siblingAtColumn(0)).data(UR)
            if not old:
                return
            name, ok = QInputDialog.getText(self, "이름 바꾸기", "새 이름:", text=os.path.basename(old))
            if ok and name.strip() and name != os.path.basename(old):
                try:
                    os.rename(old, os.path.join(os.path.dirname(old), name.strip()))
                except OSError as e:
                    QMessageBox.warning(self, "이름 바꾸기", str(e))
            return
        # 이름은 0열에만 있음: 크기·날짜 칸을 클릭해 둔 상태에서도 이름을 편집
        # (파일 시스템 모델만 편집 가능 — 용량 트리·검색 결과는 무시)
        v.edit(cur.siblingAtColumn(0))

    def open_with(self):
        for p in self.selected()[:1]:
            subprocess.Popen(["rundll32.exe", "shell32.dll,OpenAs_RunDLL", p])

    def reveal(self):
        sel = self.selected()
        if sel:
            subprocess.Popen(f'explorer /select,"{sel[0]}"')
        else:
            root = self.current_root()
            os.startfile("shell:MyComputerFolder" if root == MY_PC else root)

    def open_cmd(self):
        if root := self.real_folder("명령 프롬프트"):
            subprocess.Popen("cmd.exe", cwd=root, creationflags=subprocess.CREATE_NEW_CONSOLE)

    def properties(self):
        for p in self.selected()[:1] or [self.current_root()]:
            if p != MY_PC:
                show_properties(p, int(self.winId()))

    def paste(self):
        """클립보드의 파일을 지금 창의 폴더로 복사(잘라내기였으면 이동)."""
        paths, cut = clipboard_files()
        if not paths or not (dest := self.real_folder("붙여넣기")):
            return
        self.transfer(paths, dest, cut)
        if cut:
            QApplication.clipboard().clear()  # 탐색기처럼 잘라낸 것은 한 번만 붙여넣기

    def transfer(self, paths, dest, move):
        """붙여넣기·끌어다 놓기 공통: 셸 복사/이동 후 옮겨져 사라진 원본을 용량 탭 등에 반영."""
        self.removed(*copy_or_move(paths, dest, move, int(self.winId())))

    def invert_selection(self):
        v = self.focus_view()
        m, root = v.model(), v.rootIndex()
        n = m.rowCount(root)
        if n:
            v.selectionModel().select(QItemSelection(m.index(0, 0, root), m.index(n - 1, 0, root)),
                                      QItemSelectionModel.Toggle | QItemSelectionModel.Rows)

    # --- 삭제
    def delete(self, paths, permanent):
        if paths:
            self.removed(*delete_paths(paths, permanent, int(self.winId())))

    # --- 저장해 두는 목록(즐겨찾기, Q-View, 색 강조 필터)
    def stored(self, key, default):
        try:
            return json.loads(self.settings.value(key) or "null") or default
        except (ValueError, TypeError):
            return default

    def store(self, key, value):
        self.settings.setValue(key, json.dumps(value))
        self.settings.sync()

    # --- 색 강조 필터
    def set_highlight(self, on=None, rules=None):
        if on is not None:
            HIGHLIGHT.on = on
        if rules is not None:
            HIGHLIGHT.set_rules(rules)
        self.hl_action.setChecked(HIGHLIGHT.on)
        self.store("highlight", {"on": HIGHLIGHT.on, "rules": HIGHLIGHT.rules})
        for p in self.explorer.panes():  # 보이는 목록 다시 그리기
            p.current_view().viewport().update()
            p.rebuild_groups()
        self.search.run()

    def edit_highlight(self):
        d = HighlightDialog(self, HIGHLIGHT.rules)
        if d.exec():
            self.set_highlight(on=True, rules=d.rules())

    # --- 즐겨찾기: [[이름, 경로], ...]
    def add_favorite(self, path):
        favs = self.stored("favorites", [])
        if any(os.path.normcase(p) == os.path.normcase(path) for _, p in favs):
            return
        name, ok = QInputDialog.getText(self, "즐겨찾기에 추가", f"이름 ({path})", text=tab_title(path))
        if ok and name.strip():
            self.store("favorites", favs + [[name.strip(), path]])

    def fill_favorites(self):
        m = self.fav_menu
        m.clear()
        m.addAction("지금 폴더 추가\tCtrl+D", lambda: self.add_favorite(self.current_root()))  # 키는 창에 등록(겹치면 둘 다 안 됨)
        favs = self.stored("favorites", [])
        remove = QMenu("삭제", m)  # 부모 지정: addMenu("…")로 만들면 PySide가 함수 끝에서 지워 버림
        m.addMenu(remove)
        remove.setEnabled(bool(favs))
        if favs:
            m.addSeparator()
        for i, (name, path) in enumerate(favs):
            a = m.addAction(name, lambda path=path: self.go_favorite(path))
            a.setToolTip(path)
            remove.addAction(f"{name}  ({path})", lambda i=i: self.store("favorites", favs[:i] + favs[i + 1:]))

    def go_favorite(self, path):
        if path != MY_PC and not os.path.isdir(path):
            QMessageBox.warning(self, "즐겨찾기", f"폴더가 없습니다:\n{path}")
            return
        self.tabs.setCurrentWidget(self.explorer)
        self.explorer.current().navigate(path)

    # --- Q-View: {이름: 탐색 화면 상태}
    def save_qview(self):
        views = self.stored("qviews", {})
        name, ok = QInputDialog.getText(self, "Q-View로 저장", "이름 (같은 이름이면 덮어씀)")
        if ok and name.strip():
            views[name.strip()] = self.explorer.state()
            self.store("qviews", views)

    def fill_qviews(self):
        views = self.stored("qviews", {})
        for menu, fn in ((self.qview_load, self.load_qview), (self.qview_del, self.delete_qview)):
            menu.clear()
            menu.setEnabled(bool(views))
            for name in views:
                menu.addAction(name, lambda name=name, fn=fn: fn(name))

    def load_qview(self, name):
        state = self.stored("qviews", {}).get(name)
        if state:
            self.explorer.load(state["layout"])
            self.tabs.setCurrentWidget(self.explorer)

    def delete_qview(self, name):
        views = self.stored("qviews", {})
        views.pop(name, None)
        self.store("qviews", views)

    def removed(self, paths, sizes):
        """지워지거나 다른 곳으로 옮겨진 항목을 모든 폴더 탭·용량 탭·검색 결과에 반영."""
        if paths:
            panes = self.explorer.panes() + [self.tabs.widget(i) for i in range(1, self.tabs.count())]
            for p in panes:
                p.on_deleted(paths, sizes)
            self.search.run()

    # --- 관리자 권한
    def elevate(self):
        self.save_state()
        if relaunch_as_admin():
            self.close()

    def closeEvent(self, e):
        self.save_state()
        for i in range(self.tabs.count()):
            self.tabs.widget(i).stop()
        self.search.stop()
        super().closeEvent(e)


def main():
    if os.name == "nt":  # 작업 표시줄이 python 아이콘 대신 DirTree 아이콘으로 묶이게
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DirTree.App")
    app = QApplication(sys.argv)
    app.setWindowIcon(app_icon())
    w = Main(sys.argv[1] if len(sys.argv) > 1 else None)
    w.show()
    if os.name == "nt":
        install_drop_proxy(int(w.winId()))  # Outlook 첨부처럼 내용만 주는 끌기를 받기 위해
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
