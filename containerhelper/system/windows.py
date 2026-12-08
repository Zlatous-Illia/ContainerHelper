"""The Windows side of the system layer: Win32 through `ctypes`.

A failed call answers "could not tell" — an empty string, None, False — not
an exception, because the callers already treat that as a normal outcome: an
unread version is shown as unread, an unread filesystem as unknown.
"""

from __future__ import annotations

import ctypes
import locale
import os
import string
import subprocess
import winreg
from ctypes import wintypes
from pathlib import Path

#: The ShellExecuteW verb that raises the UAC prompt.
RUNAS = "runas"

#: Anything ShellExecuteW returns that is not greater than this is an error.
#: That is how the function's own documentation puts it: success returns a
#: "pseudo-HINSTANCE" greater than 32.
SHELL_EXECUTE_OK = 32

#: ShellExecuteW's last argument: show no window. The one program started
#: this way is the collection worker, and it has no window to show; from the
#: sources it is python.exe, whose console would stand open the whole run.
SW_HIDE = 0

#: What GetDriveTypeW answers for a drive letter mapped to a network share.
DRIVE_REMOTE = 4

#: Buffer length for GetVolumeInformationW: MAX_PATH + 1, as its
#: documentation asks.
NAME_BUFFER = 261


def root_path(drive: str) -> str:
    """Turn 'E', 'E:' or 'E:\\' into the root path of the volume."""
    cleaned = drive.strip().rstrip("\\/")
    if not cleaned.endswith(":"):
        cleaned = f"{cleaned[:1]}:"
    return f"{cleaned}\\"


def cluster_size(root: str) -> int | None:
    """Cluster size of the volume. None if it could not be determined."""
    sectors_per_cluster = wintypes.DWORD()
    bytes_per_sector = wintypes.DWORD()
    free_clusters = wintypes.DWORD()
    total_clusters = wintypes.DWORD()

    ok = ctypes.windll.kernel32.GetDiskFreeSpaceW(
        ctypes.c_wchar_p(root),
        ctypes.byref(sectors_per_cluster),
        ctypes.byref(bytes_per_sector),
        ctypes.byref(free_clusters),
        ctypes.byref(total_clusters),
    )
    if not ok:
        return None
    return sectors_per_cluster.value * bytes_per_sector.value


def mounted_drives() -> list[str]:
    """Letters of the mounted volumes, for example ['C:', 'E:']."""
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [
        f"{letter}:"
        for index, letter in enumerate(string.ascii_uppercase)
        if mask & (1 << index)
    ]


def network_drive(path: Path) -> str | None:
    """The mapped network drive the path lies on, as 'Z:'.

    None — a local drive, a UNC path, or it could not be told. Only a
    letter is asked about: a letter mapped to a share belongs to the logon
    session that mapped it, and a process started with rights through UAC
    lives in another one and does not see it. A relative path is taken
    against the working directory, which may itself be on such a drive.
    """
    drive = Path(os.path.abspath(path)).drive
    if len(drive) != 2 or drive[1] != ":":
        return None
    try:
        kind = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root_path(drive)))
    except (OSError, AttributeError):
        return None
    return drive.upper() if kind == DRIVE_REMOTE else None


def volume_filesystem(root: str) -> str:
    """Volume filesystem name: 'NTFS', 'exFAT', 'FAT32'. Empty — it failed."""
    name = ctypes.create_unicode_buffer(NAME_BUFFER)
    filesystem = ctypes.create_unicode_buffer(NAME_BUFFER)
    serial = wintypes.DWORD()
    max_component = wintypes.DWORD()
    flags = wintypes.DWORD()

    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root),
        name,
        ctypes.sizeof(name) // ctypes.sizeof(ctypes.c_wchar),
        ctypes.byref(serial),
        ctypes.byref(max_component),
        ctypes.byref(flags),
        filesystem,
        ctypes.sizeof(filesystem) // ctypes.sizeof(ctypes.c_wchar),
    )
    return filesystem.value if ok else ""


class _FixedFileInfo(ctypes.Structure):
    """VS_FIXEDFILEINFO: the numeric part of an exe's version resource."""

    _fields_ = [
        ("dwSignature", wintypes.DWORD),
        ("dwStrucVersion", wintypes.DWORD),
        ("dwFileVersionMS", wintypes.DWORD),
        ("dwFileVersionLS", wintypes.DWORD),
        ("dwProductVersionMS", wintypes.DWORD),
        ("dwProductVersionLS", wintypes.DWORD),
        ("dwFileFlagsMask", wintypes.DWORD),
        ("dwFileFlags", wintypes.DWORD),
        ("dwFileOS", wintypes.DWORD),
        ("dwFileType", wintypes.DWORD),
        ("dwFileSubtype", wintypes.DWORD),
        ("dwFileDateMS", wintypes.DWORD),
        ("dwFileDateLS", wintypes.DWORD),
    ]


def file_version(path: Path) -> str:
    """The file version from the exe resources. Empty means unreadable."""
    try:
        version_dll = ctypes.windll.version
        name = ctypes.c_wchar_p(str(path))
        size = version_dll.GetFileVersionInfoSizeW(name, None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(name, 0, size, buffer):
            return ""
        block = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version_dll.VerQueryValueW(
            buffer, ctypes.c_wchar_p("\\"), ctypes.byref(block), ctypes.byref(length)
        ):
            return ""
        info = ctypes.cast(block, ctypes.POINTER(_FixedFileInfo)).contents
    except (OSError, AttributeError, ValueError):
        return ""

    parts = [
        info.dwFileVersionMS >> 16,
        info.dwFileVersionMS & 0xFFFF,
        info.dwFileVersionLS >> 16,
        info.dwFileVersionLS & 0xFFFF,
    ]
    # VeraCrypt's fourth number is always zero and never comes up.
    while len(parts) > 3 and parts[-1] == 0:
        parts.pop()
    return ".".join(str(part) for part in parts)


def is_admin() -> bool:
    """Whether we run with full administrator rights."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (OSError, AttributeError):
        return False


def quote(arguments: list[str]) -> str:
    """Join the arguments into one string: ShellExecuteW accepts only that."""
    return " ".join(
        f'"{item}"' if " " in item or not item else item for item in arguments
    )


def launch_elevated(executable: str, arguments: list[str], workdir: Path) -> bool:
    """Start a program with administrator rights, through the UAC prompt,
    and without a window.

    True means the request was accepted and the program is starting; it says
    nothing about how the program will fare. The call returns once the prompt
    is answered: a refused prompt is False here, not a program that never
    shows up.
    """
    try:
        result = ctypes.windll.shell32.ShellExecuteW(
            None,
            RUNAS,
            executable,
            quote(arguments),
            str(workdir),
            SW_HIDE,
        )
    except (OSError, AttributeError):
        return False
    return int(result) > SHELL_EXECUTE_OK


def reveal(path: str) -> bool:
    """Open Explorer on the folder holding the path, with the path selected.

    One string, not a list: Explorer reads `/select,` and the path as a single
    argument, and the list form quotes the comma part apart from the path.
    Explorer's exit code says nothing (it is 1 even on success), so True
    means only that it was started.
    """
    try:
        subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    except OSError:
        return False
    return True


def ui_locale() -> str | None:
    """The Windows UI language as a locale name, or the process locale.

    The UI language, not the regional format: a Russian Windows set to
    German number formats still speaks Russian in its menus.
    """
    try:
        langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        name = locale.windows_locale.get(langid)
        if name:
            return name
    except (AttributeError, OSError):
        pass
    try:
        return locale.getlocale()[0]
    except ValueError:
        return None


def no_window_options() -> dict[str, object]:
    """`subprocess` options that keep a console window from flashing up.

    Without them every VeraCrypt call of a collection — twenty-six sizes, the
    self-check and the file sets — would blink a console on the screen.
    """
    return {"creationflags": subprocess.CREATE_NO_WINDOW}


# --- starting with Windows --------------------------------------------------
#
# The current user's Run key: the program starts without rights, so it needs
# no elevation to write the key, and none at the logon either.

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
#: The value's name. One for every copy: the key says which copy starts.
RUN_VALUE = "ContainerHelper"


def autostart_command() -> str | None:
    """The command Windows runs for us at logon; None — there is none."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, kind = winreg.QueryValueEx(key, RUN_VALUE)
    except OSError:
        return None
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str):
        return None
    return value


def set_autostart(command: str | None) -> bool:
    """Write the command into the Run key, or remove it: None. False — the
    registry refused; nothing that was there is lost on a refusal."""
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            if command is None:
                try:
                    winreg.DeleteValue(key, RUN_VALUE)
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, command)
    except OSError:
        return False
    return True


# --- a file held open as a sign of life ------------------------------------
#
# The collection worker holds its `lock` file open with no sharing for its
# whole life; Windows closes the handle when the process dies, however it
# dies. Another process that cannot open the file knows the worker lives —
# without a PID, which Windows hands to the next process, and without a
# heartbeat, which a busy VeraCrypt call would stop.

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
OPEN_ALWAYS = 4
FILE_ATTRIBUTE_NORMAL = 0x80
ERROR_SHARING_VIOLATION = 32
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _open_unshared(path: Path, access: int, disposition: int) -> tuple[int | None, int]:
    """CreateFileW with no sharing: the handle, or None and the error."""
    try:
        kernel32 = _kernel32()
        handle = kernel32.CreateFileW(
            str(path), access, 0, None, disposition, FILE_ATTRIBUTE_NORMAL, None
        )
    except (OSError, AttributeError):
        return None, 0
    if handle is None or handle == INVALID_HANDLE_VALUE:
        return None, ctypes.get_last_error()
    return handle, 0


def hold_file(path: Path) -> int | None:
    """Open the file, creating it, so that nobody else can open it."""
    handle, _error = _open_unshared(path, GENERIC_READ | GENERIC_WRITE, OPEN_ALWAYS)
    return handle


def release_file(handle: int | None) -> None:
    if handle is not None:
        try:
            _kernel32().CloseHandle(handle)
        except (OSError, AttributeError):
            pass


def is_held(path: Path) -> bool:
    """Whether some process holds the file open: it refuses to share it.

    Any other failure — no file, no access — is "not held": a dead worker's
    file must not pass for a live one.
    """
    handle, error = _open_unshared(path, GENERIC_READ, OPEN_EXISTING)
    if handle is not None:
        release_file(handle)
        return False
    return error == ERROR_SHARING_VIOLATION


# --- who signed an exe ------------------------------------------------------
#
# The collection worker runs VeraCrypt's exe files with administrator rights,
# and the folder they come from was chosen by a window without them. A file
# put there by anyone who can write the folder would get the rights too; the
# Authenticode signature tells IDRIX's own files from anything else.

#: WinVerifyTrust's action: the ordinary Authenticode check.
WINTRUST_ACTION_GENERIC_VERIFY_V2 = "{00AAC56B-CD44-11D0-8CC2-00C04FC295EE}"
WTD_UI_NONE = 2
WTD_REVOKE_NONE = 0
WTD_CHOICE_FILE = 1
WTD_STATEACTION_IGNORE = 0
#: Revocation lists only from the cache: the check must not go online.
WTD_CACHE_ONLY_URL_RETRIEVAL = 0x1000

CERT_QUERY_OBJECT_FILE = 1
CERT_QUERY_CONTENT_FLAG_PKCS7_SIGNED_EMBED = 1 << 10
CERT_QUERY_FORMAT_FLAG_BINARY = 1 << 1
CMSG_SIGNER_CERT_INFO_PARAM = 7
X509_ASN_ENCODING = 0x1
PKCS_7_ASN_ENCODING = 0x10000
CERT_FIND_SUBJECT_CERT = 0xB << 16
CERT_NAME_SIMPLE_DISPLAY_TYPE = 4


class _Guid(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _WinTrustFileInfo(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pcwszFilePath", wintypes.LPCWSTR),
        ("hFile", wintypes.HANDLE),
        ("pgKnownSubject", ctypes.c_void_p),
    ]


class _WinTrustData(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pPolicyCallbackData", ctypes.c_void_p),
        ("pSIPClientData", ctypes.c_void_p),
        ("dwUIChoice", wintypes.DWORD),
        ("fdwRevocationChecks", wintypes.DWORD),
        ("dwUnionChoice", wintypes.DWORD),
        ("pFile", ctypes.POINTER(_WinTrustFileInfo)),
        ("dwStateAction", wintypes.DWORD),
        ("hWVTStateData", wintypes.HANDLE),
        ("pwszURLReference", wintypes.LPWSTR),
        ("dwProvFlags", wintypes.DWORD),
        ("dwUIContext", wintypes.DWORD),
        ("pSignatureSettings", ctypes.c_void_p),
    ]


def _guid(text: str) -> _Guid:
    guid = _Guid()
    ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(guid))
    return guid


def _signature_valid(path: Path) -> bool:
    """Whether the file carries an Authenticode signature Windows trusts."""
    file_info = _WinTrustFileInfo(ctypes.sizeof(_WinTrustFileInfo), str(path), None, None)
    data = _WinTrustData()
    data.cbStruct = ctypes.sizeof(_WinTrustData)
    data.dwUIChoice = WTD_UI_NONE
    data.fdwRevocationChecks = WTD_REVOKE_NONE
    data.dwUnionChoice = WTD_CHOICE_FILE
    data.pFile = ctypes.pointer(file_info)
    data.dwStateAction = WTD_STATEACTION_IGNORE
    data.dwProvFlags = WTD_CACHE_ONLY_URL_RETRIEVAL
    action = _guid(WINTRUST_ACTION_GENERIC_VERIFY_V2)
    verify = ctypes.WinDLL("wintrust").WinVerifyTrust
    verify.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p]
    verify.restype = wintypes.LONG
    return verify(None, ctypes.byref(action), ctypes.byref(data)) == 0


def _crypt32():
    """crypt32 with the prototypes `_signer_name` needs. A library of its
    own, not `windll.crypt32`: prototypes set on the shared one would change
    it for every caller in the process."""
    crypt32 = ctypes.WinDLL("crypt32")
    handle_out = ctypes.POINTER(ctypes.c_void_p)
    dword_out = ctypes.POINTER(wintypes.DWORD)
    crypt32.CryptQueryObject.argtypes = [
        wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, dword_out, dword_out, dword_out, handle_out, handle_out,
        ctypes.c_void_p,
    ]
    crypt32.CryptQueryObject.restype = wintypes.BOOL
    crypt32.CryptMsgGetParam.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, dword_out,
    ]
    crypt32.CryptMsgGetParam.restype = wintypes.BOOL
    crypt32.CertFindCertificateInStore.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    crypt32.CertFindCertificateInStore.restype = ctypes.c_void_p
    crypt32.CertGetNameStringW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.LPWSTR, wintypes.DWORD,
    ]
    crypt32.CertFreeCertificateContext.argtypes = [ctypes.c_void_p]
    crypt32.CertCloseStore.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    crypt32.CryptMsgClose.argtypes = [ctypes.c_void_p]
    return crypt32


def _signer_name(path: Path) -> str:
    """The display name of the certificate the embedded signature was made
    with. Empty when there is none to read."""
    crypt32 = _crypt32()
    store = ctypes.c_void_p()
    message = ctypes.c_void_p()
    if not crypt32.CryptQueryObject(
        CERT_QUERY_OBJECT_FILE,
        ctypes.c_wchar_p(str(path)),
        CERT_QUERY_CONTENT_FLAG_PKCS7_SIGNED_EMBED,
        CERT_QUERY_FORMAT_FLAG_BINARY,
        0,
        None,
        None,
        None,
        ctypes.byref(store),
        ctypes.byref(message),
        None,
    ):
        return ""
    certificate = None
    try:
        size = wintypes.DWORD()
        if not crypt32.CryptMsgGetParam(
            message, CMSG_SIGNER_CERT_INFO_PARAM, 0, None, ctypes.byref(size)
        ):
            return ""
        info = ctypes.create_string_buffer(size.value)
        if not crypt32.CryptMsgGetParam(
            message, CMSG_SIGNER_CERT_INFO_PARAM, 0, info, ctypes.byref(size)
        ):
            return ""
        certificate = crypt32.CertFindCertificateInStore(
            store,
            X509_ASN_ENCODING | PKCS_7_ASN_ENCODING,
            0,
            CERT_FIND_SUBJECT_CERT,
            info,
            None,
        )
        if not certificate:
            return ""
        name = ctypes.create_unicode_buffer(NAME_BUFFER)
        crypt32.CertGetNameStringW(
            certificate, CERT_NAME_SIMPLE_DISPLAY_TYPE, 0, None, name, NAME_BUFFER
        )
        return name.value
    finally:
        if certificate:
            crypt32.CertFreeCertificateContext(certificate)
        crypt32.CertCloseStore(store, 0)
        crypt32.CryptMsgClose(message)


def file_signer(path: Path) -> str | None:
    """Who signed the exe, if Windows trusts the signature: the name on the
    certificate. Empty — no signature it trusts, or none at all.

    Only a signature embedded in the file counts: a system file signed
    through a catalog (`notepad.exe`) reads as unsigned. VeraCrypt's are
    embedded."""
    try:
        if not _signature_valid(path):
            return ""
        return _signer_name(path)
    except (OSError, AttributeError, ValueError):
        return ""
