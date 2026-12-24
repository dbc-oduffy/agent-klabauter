"""Read macOS Terminal tab metadata without starting Terminal or a subprocess."""

from __future__ import annotations
import ctypes as c
import functools
import math
import sys
import threading
import time

P = c.c_void_p
U = c.c_uint32
I = c.c_ssize_t
C = c.c_char_p


def code(s):
    return int.from_bytes(s.encode("ascii"), "big")


@functools.cache
def runtime():
    c.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    lib = c.CDLL("/usr/lib/libobjc.A.dylib")
    lib.objc_getClass.argtypes = [C]
    lib.objc_getClass.restype = P
    lib.sel_registerName.argtypes = [C]
    lib.sel_registerName.restype = P
    return lib


@functools.cache
def method(selector, result, types):
    lib = runtime()
    send = c.CFUNCTYPE(result, P, P, *types)(("objc_msgSend", lib))
    return send, lib.sel_registerName(selector.encode())


def call(obj, name, result=P, types=(), args=()):
    send, selector = method(name, result, types)
    return send(obj, selector, *args)


def cls(name):
    return runtime().objc_getClass(name.encode())


def _snapshot(deadline):
    pool = call(call(cls("NSAutoreleasePool"), "alloc"), "init")
    try:
        ns = call(
            cls("NSString"),
            "stringWithUTF8String:",
            types=(C,),
            args=(b"com.apple.Terminal",),
        )
        apps = call(
            cls("NSRunningApplication"),
            "runningApplicationsWithBundleIdentifier:",
            types=(P,),
            args=(ns,),
        )
        if call(apps, "count", I) != 1:
            return ()
        pid = call(call(apps, "firstObject"), "processIdentifier", c.c_int)
        if pid <= 0:
            return ()
        ae = cls("NSAppleEventDescriptor")
        target = call(
            ae, "descriptorWithProcessIdentifier:", types=(c.c_int,), args=(pid,)
        )

        def typed(four):
            return call(ae, "descriptorWithTypeCode:", types=(U,), args=(code(four),))

        def spec(want, form, data, container):
            record = call(ae, "recordDescriptor")
            enum = call(ae, "descriptorWithEnumCode:", types=(U,), args=(code(form),))
            for key, value in (
                ("want", typed(want)),
                ("form", enum),
                ("seld", data),
                ("from", container),
            ):
                call(
                    record,
                    "setDescriptor:forKeyword:",
                    None,
                    (P, U),
                    (value, code(key)),
                )
            return call(
                record, "coerceToDescriptorType:", types=(U,), args=(code("obj "),)
            )

        all_value = U(code("all "))
        every = call(
            ae,
            "descriptorWithDescriptorType:bytes:length:",
            types=(U, P, I),
            args=(code("abso"), c.byref(all_value), 4),
        )
        windows = spec("cwin", "indx", every, call(ae, "nullDescriptor"))
        tabs = spec("ttab", "indx", every, windows)

        def get(obj):
            event = call(
                ae,
                "appleEventWithEventClass:eventID:targetDescriptor:returnID:transactionID:",
                types=(U, U, P, c.c_int16, c.c_int32),
                args=(code("core"), code("getd"), target, -1, 0),
            )
            call(
                event,
                "setParamDescriptor:forKeyword:",
                None,
                (P, U),
                (obj, code("----")),
            )
            left = deadline - time.monotonic()
            if left < 1 / 60:
                raise TimeoutError
            err = P()
            reply = call(
                event,
                "sendEventWithOptions:timeout:error:",
                types=(I, c.c_double, c.POINTER(P)),
                args=(0x13, left, c.byref(err)),
            )
            error = call(
                reply, "paramDescriptorForKeyword:", types=(U,), args=(code("errn"),)
            )
            if not reply or call(error, "int32Value", c.c_int32):
                raise OSError(
                    "Terminal get failed", call(error, "int32Value", c.c_int32)
                )
            return call(
                reply, "paramDescriptorForKeyword:", types=(U,), args=(code("----"),)
            )

        def decode(obj):
            if call(obj, "descriptorType", U) == code("list"):
                return tuple(
                    decode(call(obj, "descriptorAtIndex:", types=(I,), args=(i,)))
                    for i in range(1, call(obj, "numberOfItems", I) + 1)
                )
            value = call(call(obj, "stringValue"), "UTF8String", C)
            if value is None:
                raise ValueError("missing text")
            return value.decode()

        def values(key):
            return decode(get(spec("prop", "prop", typed(key), tabs)))

        devices = values("ttty")
        titles = values("titl")
        if devices != values("ttty"):
            return ()
        rows = []
        for window_devices, window_titles in zip(devices, titles, strict=True):
            if not isinstance(window_devices, tuple) or not isinstance(
                window_titles, tuple
            ):
                return ()
            for device, title in zip(window_devices, window_titles, strict=True):
                if (
                    not isinstance(device, str)
                    or not device.startswith("/dev/")
                    or not isinstance(title, str)
                ):
                    return ()
                rows.append((device, title))
        if len({device for device, _ in rows}) != len(rows):
            return ()
        return tuple(rows)
    finally:
        call(pool, "drain", None)


_in_flight = threading.Lock()


def terminal_tab_snapshot(timeout=0.12):
    """Return (tty, custom title) pairs or () on failure or timeout."""
    if sys.platform != "darwin" or not math.isfinite(timeout) or timeout <= 0:
        return ()
    deadline = time.monotonic() + timeout
    if not _in_flight.acquire(timeout=timeout):
        return ()
    done = threading.Event()
    result = []

    def read():
        try:
            result.append(_snapshot(deadline))
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            done.set()
            _in_flight.release()

    try:
        threading.Thread(target=read, name="Terminal metadata", daemon=True).start()
    except RuntimeError:
        _in_flight.release()
        return ()
    done.wait(max(0, deadline - time.monotonic()))
    return result[0] if result and time.monotonic() <= deadline else ()
