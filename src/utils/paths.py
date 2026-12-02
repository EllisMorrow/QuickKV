import ctypes
import os
import sys


_data_root = None


def set_data_root(root):
    global _data_root
    _data_root = os.fspath(root)


def get_data_root():
    return _data_root if _data_root is not None else get_base_path()

def get_base_path():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    else:
        # Return the src directory
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def resource_path(relative_path):
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_dir, relative_path)


def get_system_powershell_path():
    """Resolve Windows PowerShell through Windows, preserving filesystem redirection."""
    get_system_directory = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW
    get_system_directory.argtypes = (ctypes.c_wchar_p, ctypes.c_uint)
    get_system_directory.restype = ctypes.c_uint

    capacity = 260
    while True:
        buffer = ctypes.create_unicode_buffer(capacity)
        length = get_system_directory(buffer, capacity)
        if length == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        if length < capacity:
            directory = buffer.value
            break
        capacity = length + 1

    if not os.path.isabs(directory):
        raise OSError("Windows returned a non-absolute system directory")
    path = os.path.join(directory, "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.isfile(path):
        raise FileNotFoundError("Windows PowerShell is unavailable")
    return path
