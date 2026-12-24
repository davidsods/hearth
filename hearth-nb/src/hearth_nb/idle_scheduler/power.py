"""Read the current macOS power source and system pressure."""

import ctypes as C
import subprocess
from functools import lru_cache


@lru_cache(maxsize=1)
def _process_info():
    C.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
    objc = C.CDLL("/usr/lib/libobjc.A.dylib")
    pointer = C.c_void_p
    for function in (objc.objc_getClass, objc.sel_registerName):
        function.argtypes = [C.c_char_p]
        function.restype = pointer
    send = C.cast(objc.objc_msgSend, pointer).value
    info = C.CFUNCTYPE(pointer, pointer, pointer)(send)(
        objc.objc_getClass(b"NSProcessInfo"), objc.sel_registerName(b"processInfo")
    )
    low_power = C.CFUNCTYPE(C.c_bool, pointer, pointer)(send)
    thermal = C.CFUNCTYPE(C.c_long, pointer, pointer)(send)
    return info, low_power, objc.sel_registerName(b"isLowPowerModeEnabled"), thermal, objc.sel_registerName(b"thermalState")


def power_block_reason() -> str | None:
    try:
        source = subprocess.check_output(["/usr/bin/pmset", "-g", "batt"], text=True, timeout=1)
        if source.startswith("Now drawing from 'Battery Power'"):
            return "this Mac is on battery power"
        if source.startswith("Now drawing from 'AC Power'"):
            info, low_power, low_sel, thermal, thermal_sel = _process_info()
            if low_power(info, low_sel):
                return "Low Power Mode is on"
            if thermal(info, thermal_sel) >= 2:  # NSProcessInfo serious / critical
                return "this Mac is too hot"
            return None
    except (OSError, subprocess.SubprocessError, AttributeError):
        pass
    return "power or thermal status is unavailable"
