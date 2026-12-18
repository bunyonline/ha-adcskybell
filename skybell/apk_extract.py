"""Extract the Alarm.com MWS client Haiku identifier from an official Android APK/APKM.

Uses Python stdlib only (no Java/jadx required). Traces the DEX bytecode reference
chain generically without relying on ProGuard-obfuscated class or field names:

  1. Locate `const-string "Haiku"` followed by `invoke-static ()Ljava/lang/String;`.
  2. Inside that getter, locate `sget-object` referencing a static `long[]` (`[J`) field.
  3. Inside the owning class's `<clinit>`, locate the `fill-array-data` payload written
     to that field and decode the `java.util.Random`-XORed `ObfuscatedString` array.
"""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path
from typing import Iterator


class ApkExtractError(RuntimeError):
    """Raised when the Haiku identifier cannot be extracted from an APK/APKM."""


def _read_uleb128(buf: bytes, pos: int) -> tuple[int, int]:
    res = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return res, pos
        shift += 7


def _java_random_next_longs(seed: int) -> Iterator[int]:
    """Reproduce java.util.Random(seed).nextLong() sequence."""
    state = (seed ^ 0x5DEECE66D) & ((1 << 48) - 1)

    def next_bits(bits: int) -> int:
        nonlocal state
        state = (state * 0x5DEECE66D + 0xB) & ((1 << 48) - 1)
        val = state >> (48 - bits)
        if val & (1 << 31):
            val -= 1 << 32
        return val

    while True:
        hi = next_bits(32)
        lo = next_bits(32)
        val = ((hi << 32) + lo) & ((1 << 64) - 1)
        if val >= (1 << 63):
            val -= 1 << 64
        yield val


def decode_obfuscated_longs(longs: tuple[int, ...] | list[int]) -> str:
    """Decode an ObfuscatedString long[] array (seed at index 0, XORed UTF-8 payload)."""
    if len(longs) < 2:
        raise ApkExtractError("ObfuscatedString array is too short")
    rng = _java_random_next_longs(longs[0])
    out = bytearray()
    for word in longs[1:]:
        plain = (word ^ next(rng)) & ((1 << 64) - 1)
        out.extend(plain.to_bytes(8, "little"))
    try:
        return bytes(out).rstrip(b"\x00").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApkExtractError(f"Decoded bytes are not valid UTF-8: {exc}") from exc


def encode_obfuscated_longs(text: str, seed: int = 0x123456789ABCDEF) -> list[int]:
    """Encode a UTF-8 string into an ObfuscatedString long[] array (for testing)."""
    raw = text.encode("utf-8")
    rng = _java_random_next_longs(seed)
    out = [seed]
    for offset in range(0, len(raw), 8):
        chunk = raw[offset : offset + 8].ljust(8, b"\x00")
        word = int.from_bytes(chunk, "little", signed=False)
        enc = (word ^ next(rng)) & ((1 << 64) - 1)
        if enc >= (1 << 63):
            enc -= 1 << 64
        out.append(enc)
    return out


class _DexFile:
    def __init__(self, data: bytes) -> None:
        if len(data) < 112 or data[:4] != b"dex\n":
            raise ApkExtractError("Invalid DEX header")
        self.data = data
        (
            self.str_count,
            self.str_off,
            self.type_count,
            self.type_off,
            self.proto_count,
            self.proto_off,
            self.field_count,
            self.field_off,
            self.method_count,
            self.method_off,
            self.class_count,
            self.class_off,
        ) = struct.unpack_from("<12I", data, 56)
        self._strings: list[str | None] = [None] * self.str_count

    def string(self, idx: int) -> str:
        s = self._strings[idx]
        if s is None:
            off = struct.unpack_from("<I", self.data, self.str_off + idx * 4)[0]
            _, p = _read_uleb128(self.data, off)
            end = self.data.find(b"\x00", p)
            s = self.data[p:end].decode("utf-8", errors="replace") if end != -1 else ""
            self._strings[idx] = s
        return s

    def type_name(self, idx: int) -> str:
        str_idx = struct.unpack_from("<I", self.data, self.type_off + idx * 4)[0]
        return self.string(str_idx)

    def field_sig(self, idx: int) -> tuple[str, str, str]:
        cls_idx, type_idx, name_idx = struct.unpack_from("<HHI", self.data, self.field_off + idx * 8)
        return (self.type_name(cls_idx), self.string(name_idx), self.type_name(type_idx))

    def method_sig(self, idx: int) -> tuple[str, str, bool, str]:
        cls_idx, proto_idx, name_idx = struct.unpack_from("<HHI", self.data, self.method_off + idx * 8)
        _, ret_idx, params_off = struct.unpack_from("<III", self.data, self.proto_off + proto_idx * 12)
        return (self.type_name(cls_idx), self.string(name_idx), params_off == 0, self.type_name(ret_idx))

    def iter_methods(self) -> Iterator[tuple[int, int, int]]:
        for i in range(self.class_count):
            off = self.class_off + i * 32
            _, _, _, _, _, _, class_data_off, _ = struct.unpack_from("<8I", self.data, off)
            if class_data_off == 0:
                continue
            p = class_data_off
            sf, p = _read_uleb128(self.data, p)
            if_, p = _read_uleb128(self.data, p)
            dm, p = _read_uleb128(self.data, p)
            vm, p = _read_uleb128(self.data, p)
            for _ in range(sf + if_):
                _, p = _read_uleb128(self.data, p)
                _, p = _read_uleb128(self.data, p)
            for count in (dm, vm):
                m_idx = 0
                for _ in range(count):
                    diff, p = _read_uleb128(self.data, p)
                    _, p = _read_uleb128(self.data, p)
                    code_off, p = _read_uleb128(self.data, p)
                    m_idx += diff
                    if code_off:
                        insns_size = struct.unpack_from("<I", self.data, code_off + 12)[0]
                        yield m_idx, code_off + 16, insns_size


def _load_dex_files_from_zip(zf: zipfile.ZipFile) -> list[_DexFile]:
    names = sorted(zf.namelist())
    dex_names = [n for n in names if n.endswith(".dex") and "/" not in n]
    if dex_names:
        return [_DexFile(zf.read(n)) for n in dex_names]

    # APKM / XAPK bundle containing base.apk (or nested .apk files)
    apk_names = [n for n in names if n.endswith(".apk")]
    apk_names.sort(key=lambda n: (0 if Path(n).name == "base.apk" else 1, n))
    for apk_name in apk_names:
        raw_apk = zf.read(apk_name)
        try:
            with zipfile.ZipFile(io.BytesIO(raw_apk)) as inner:
                dexes = _load_dex_files_from_zip(inner)
                if dexes:
                    return dexes
        except zipfile.BadZipFile:
            continue
    return []


def extract_haiku_from_apk(path: str | Path) -> str:
    """Extract the Alarm.com MWS Haiku string from an Android `.apk` or `.apkm` file."""
    apk_path = Path(path)
    if not apk_path.is_file():
        raise ApkExtractError(f"APK/APKM file not found: {apk_path}")

    try:
        with zipfile.ZipFile(apk_path) as zf:
            dexes = _load_dex_files_from_zip(zf)
    except zipfile.BadZipFile as exc:
        raise ApkExtractError(f"Not a valid APK/APKM archive: {apk_path}") from exc

    if not dexes:
        raise ApkExtractError(f"No DEX files found inside {apk_path}")

    # Step 1: Find `const-string "Haiku"` followed shortly by `invoke-static ()Ljava/lang/String;`
    candidate_getters: set[tuple[str, str]] = set()
    for dex in dexes:
        haiku_sidx: int | None = None
        for idx in range(dex.str_count):
            if dex.string(idx) == "Haiku":
                haiku_sidx = idx
                break
        if haiku_sidx is None:
            continue

        for _m_idx, insns_off, insns_size in dex.iter_methods():
            words = struct.unpack_from(f"<{insns_size}H", dex.data, insns_off)
            for i, w in enumerate(words):
                op = w & 0xFF
                start = -1
                if op == 0x1A and i + 1 < insns_size and words[i + 1] == haiku_sidx:
                    start = i + 2
                elif (
                    op == 0x1B
                    and i + 2 < insns_size
                    and (words[i + 1] | (words[i + 2] << 16)) == haiku_sidx
                ):
                    start = i + 3
                if start < 0:
                    continue
                for j in range(start, min(insns_size - 2, start + 10)):
                    if (words[j] & 0xFF) in (0x71, 0x77):  # invoke-static(/range)
                        mid = words[j + 1]
                        if mid < dex.method_count:
                            mcls, mname, no_params, ret = dex.method_sig(mid)
                            if no_params and ret == "Ljava/lang/String;":
                                candidate_getters.add((mcls, mname))

    if not candidate_getters:
        raise ApkExtractError(
            "Could not locate a 'Haiku' parameter getter in the APK's DEX bytecode."
        )

    # Step 2: Inside candidate getters, find `sget-object` referencing a static `[J` field
    candidate_fields: set[tuple[str, str]] = set()
    for dex in dexes:
        for m_idx, insns_off, insns_size in dex.iter_methods():
            mcls, mname, _, _ = dex.method_sig(m_idx)
            if (mcls, mname) not in candidate_getters:
                continue
            words = struct.unpack_from(f"<{insns_size}H", dex.data, insns_off)
            for i, w in enumerate(words):
                if (w & 0xFF) == 0x62 and i + 1 < insns_size:  # sget-object
                    fid = words[i + 1]
                    if fid < dex.field_count:
                        fcls, fname, ftype = dex.field_sig(fid)
                        if ftype == "[J":
                            candidate_fields.add((fcls, fname))

    if not candidate_fields:
        raise ApkExtractError(
            "Found Haiku getter, but could not locate its backing long[] field."
        )

    # Step 3: Inside `<clinit>` of the owning class, decode the `fill-array-data` -> `sput-object`
    decoded_values: list[str] = []
    field_classes = {fcls for fcls, _ in candidate_fields}
    for dex in dexes:
        for m_idx, insns_off, insns_size in dex.iter_methods():
            mcls, mname, _, _ = dex.method_sig(m_idx)
            if mname != "<clinit>" or mcls not in field_classes:
                continue
            words = struct.unpack_from(f"<{insns_size}H", dex.data, insns_off)
            last_payload_off: int | None = None
            i = 0
            while i < insns_size:
                op = words[i] & 0xFF
                if op == 0x26 and i + 2 < insns_size:  # fill-array-data (3 code units)
                    rel = struct.unpack_from("<i", dex.data, insns_off + (i + 1) * 2)[0]
                    cand_off = insns_off + (i + rel) * 2
                    if 0 <= cand_off <= len(dex.data) - 8:
                        ident, elem_w, size = struct.unpack_from("<HHI", dex.data, cand_off)
                        if (
                            ident == 0x0300
                            and elem_w == 8
                            and 2 <= size <= 64
                            and cand_off + 8 + size * 8 <= len(dex.data)
                        ):
                            last_payload_off = cand_off
                    i += 3
                    continue
                if op == 0x69 and i + 1 < insns_size and last_payload_off is not None:  # sput-object
                    fid = words[i + 1]
                    if fid < dex.field_count:
                        fcls, fname, ftype = dex.field_sig(fid)
                        if (fcls, fname) in candidate_fields:
                            _, _, size = struct.unpack_from("<HHI", dex.data, last_payload_off)
                            longs = struct.unpack_from(f"<{size}q", dex.data, last_payload_off + 8)
                            decoded = decode_obfuscated_longs(longs)
                            if decoded and all(32 <= ord(c) < 127 for c in decoded):
                                decoded_values.append(decoded)
                            last_payload_off = None
                        elif ftype == "[J":
                            last_payload_off = None
                    i += 2
                    continue
                i += 1

    if not decoded_values:
        raise ApkExtractError(
            "Located Haiku field, but could not decode its fill-array-data payload."
        )

    return decoded_values[0]
