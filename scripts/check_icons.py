"""Compare compiled PE icon groups with the packaged ICO on Windows."""
import ctypes as c
from pathlib import Path
import struct
import sys

kernel = c.WinDLL("kernel32", use_last_error=True)
ptr = c.c_void_p
enum_type = c.WINFUNCTYPE(c.c_int, ptr, ptr, ptr, ptr)
kernel.LoadLibraryExW.argtypes = (c.c_wchar_p, ptr, c.c_uint)
kernel.LoadLibraryExW.restype = ptr
kernel.EnumResourceNamesW.argtypes = (ptr, ptr, enum_type, ptr)
kernel.FindResourceW.argtypes = (ptr, ptr, ptr)
kernel.FindResourceW.restype = ptr
kernel.SizeofResource.argtypes = (ptr, ptr)
kernel.SizeofResource.restype = c.c_uint
kernel.LoadResource.argtypes = (ptr, ptr)
kernel.LoadResource.restype = ptr
kernel.LockResource.argtypes = (ptr,)
kernel.LockResource.restype = ptr
kernel.FreeLibrary.argtypes = (ptr,)


def verify(path: Path, expected: set[bytes]) -> None:
    with path.open("rb") as stream:
        stream.seek(60)
        stream.seek(int.from_bytes(stream.read(4), "little"))
        if stream.read(6) != b"PE\0\0\x64\x86":
            raise ValueError("Expected an AMD64 PE file")
    module = kernel.LoadLibraryExW(str(path.resolve()), None, 2)
    if not module:
        raise c.WinError(c.get_last_error())

    def resource(name, kind):
        ref = kernel.FindResourceW(module, name, kind)
        data = kernel.LockResource(kernel.LoadResource(module, ref)) if ref else None
        if not data:
            raise c.WinError(c.get_last_error())
        return c.string_at(data, kernel.SizeofResource(module, ref))

    groups = []

    @enum_type
    def collect(_module, _kind, name, _param):
        groups.append(name if name < 65536 else c.c_wchar_p(c.wstring_at(name)))
        return 1

    try:
        if not kernel.EnumResourceNamesW(module, 14, collect, None):
            raise c.WinError(c.get_last_error())
        group = resource(groups[0], 14)
        actual = {resource(fields[-1], 3) for fields in struct.iter_unpack("<BBBBHHIH", group[6:])}
        if actual != expected:
            raise ValueError(f"{path.name}: matched {len(actual & expected)}/{len(expected)}, found {len(actual)}")
        print(f"{path.name}: AMD64, all {len(actual)} icon images identical")
    finally:
        kernel.FreeLibrary(module)


if __name__ == "__main__":
    ico = Path(sys.argv[1]).read_bytes()
    count = struct.unpack_from("<H", ico, 4)[0]
    entries = struct.iter_unpack("<BBBBHHII", ico[6:6+16*count])
    images = {ico[offset:offset+size] for *_, size, offset in entries}
    if len(images) < 1 or len(sys.argv) < 3:
        raise SystemExit("Pass Orchard.ico followed by the executable paths")
    for binary in sys.argv[2:]:
        verify(Path(binary), images)

