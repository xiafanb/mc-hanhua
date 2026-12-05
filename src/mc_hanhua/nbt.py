from __future__ import annotations

import gzip
import io
import math
import os
import struct
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

TAG_END = 0
TAG_BYTE = 1
TAG_SHORT = 2
TAG_INT = 3
TAG_LONG = 4
TAG_FLOAT = 5
TAG_DOUBLE = 6
TAG_BYTE_ARRAY = 7
TAG_STRING = 8
TAG_LIST = 9
TAG_COMPOUND = 10
TAG_INT_ARRAY = 11
TAG_LONG_ARRAY = 12

_I8 = struct.Struct(">b")
_I16 = struct.Struct(">h")
_U16 = struct.Struct(">H")
_I32 = struct.Struct(">i")
_I64 = struct.Struct(">q")
_F32 = struct.Struct(">f")
_F64 = struct.Struct(">d")

_FIXED_SCALAR_SIZES: dict[int, int] = {
    TAG_BYTE: 1,
    TAG_SHORT: 2,
    TAG_INT: 4,
    TAG_LONG: 8,
    TAG_FLOAT: 4,
    TAG_DOUBLE: 8,
}


@dataclass(slots=True)
class NbtTag:
    type_id: int
    value: Any


@dataclass(slots=True)
class NbtDocument:
    name: str
    root: NbtTag
    compression: str = "raw"


def read_nbt_file(path: Path) -> NbtDocument:
    data = path.read_bytes()
    doc = read_nbt_bytes(data)
    doc.compression = "gzip" if data[:2] == b"\x1f\x8b" else "raw"
    return doc


def write_nbt_file(path: Path, doc: NbtDocument) -> None:
    raw = write_nbt_bytes(doc.name, doc.root)
    if doc.compression == "gzip":
        raw = gzip.compress(raw)
    _write_bytes_atomic(path, raw)


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    # Write to a sibling temp file first so a mid-write crash cannot destroy
    # the existing file.
    tmp = path.with_name(path.name + ".mc-hanhua-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def read_nbt_bytes(
    data: bytes,
    *,
    skip_arrays: bool = False,
    skip_root_keys: frozenset[str] = frozenset(),
) -> NbtDocument:
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    total = len(data)
    if total < 3:
        raise EOFError("unexpected EOF")
    type_id = data[0]
    if type_id != TAG_COMPOUND:
        raise ValueError("NBT root must be a compound")
    name, pos = _read_string_buf(data, 1, total)
    root_value, _pos = _read_compound_buf(
        data,
        pos,
        total,
        skip_arrays=skip_arrays,
        skip_root_keys=skip_root_keys,
        allow_skip_level=bool(skip_root_keys),
    )
    return NbtDocument(name=name, root=NbtTag(type_id, root_value))


def write_nbt_bytes(name: str, root: NbtTag) -> bytes:
    stream = io.BytesIO()
    _write_u8(stream, root.type_id)
    _write_string(stream, name)
    _write_payload(stream, root)
    return stream.getvalue()


def get_tag(root: NbtTag, path: list[str | int]) -> NbtTag:
    cur = root
    for part in path:
        if cur.type_id == TAG_COMPOUND:
            cur = cur.value[str(part)]
        elif cur.type_id == TAG_LIST:
            cur = cur.value[1][int(part)]
        else:
            raise KeyError(path)
    return cur


def set_string(root: NbtTag, path: list[str | int], value: str) -> None:
    tag = get_tag(root, path)
    if tag.type_id != TAG_STRING:
        raise TypeError("target NBT tag is not a string")
    tag.value = value


def iter_children(tag: NbtTag) -> list[tuple[str | int, NbtTag]]:
    if tag.type_id == TAG_COMPOUND:
        return list(tag.value.items())
    if tag.type_id == TAG_LIST:
        return list(enumerate(tag.value[1]))
    return []


def _extract_raw_chunk_from_bytes(data: bytes, index: int) -> dict[str, Any] | None:
    loc_off = index * 4
    offset = int.from_bytes(data[loc_off : loc_off + 3], "big")
    sectors = data[loc_off + 3]
    ts_off = 4096 + loc_off
    timestamp = int.from_bytes(data[ts_off : ts_off + 4], "big")
    if offset == 0 and sectors == 0:
        return None
    if offset == 0 or sectors == 0:
        raise ValueError(f"Region chunk {index} has an incomplete location entry")
    start = offset * 4096
    total = len(data)
    if start + 5 > total:
        raise ValueError(f"Region chunk {index} points outside file")
    length = int.from_bytes(data[start : start + 4], "big")
    compression = data[start + 4]
    if length < 1 or start + 4 + length > start + sectors * 4096 or start + 4 + length > total:
        raise ValueError(f"Region chunk {index} has invalid payload length")
    if compression not in (1, 2, 3):
        raise ValueError(f"Region chunk {index} uses unsupported compression {compression}")
    declared_end = start + sectors * 4096
    truncated = declared_end > total
    payload = data[start + 5 : start + 4 + length]
    raw_chunk = data[start:declared_end]
    if truncated:
        # Some map archives remove only the zero padding after the final
        # valid chunk. Restore the missing padding in memory so a later
        # write can rebuild a sector-aligned region without moving data.
        raw_chunk += b"\x00" * (declared_end - total)
    return {
        "index": index,
        "timestamp": timestamp,
        "raw": raw_chunk,
        "payload": payload,
        "compression": compression,
        "changed": False,
        "truncated": truncated,
    }


def parse_region_chunk_nbt(
    raw_chunk_info: dict[str, Any],
    *,
    skip_arrays: bool = False,
    skip_root_keys: frozenset[str] = frozenset(),
) -> NbtDocument:
    index = int(raw_chunk_info["index"])
    if "payload" in raw_chunk_info and "compression" in raw_chunk_info:
        payload = raw_chunk_info["payload"]
        compression = int(raw_chunk_info["compression"])
    else:
        raw = raw_chunk_info["raw"]
        if len(raw) < 5:
            raise ValueError(f"Unable to parse region chunk {index}")
        length = int.from_bytes(raw[:4], "big")
        compression = raw[4]
        if length < 1 or 4 + length > len(raw):
            raise ValueError(f"Region chunk {index} has invalid payload length")
        payload = raw[5 : 4 + length]
    try:
        if compression == 1:
            nbt_data = gzip.decompress(payload)
        elif compression == 2:
            nbt_data = zlib.decompress(payload)
        elif compression == 3:
            nbt_data = payload
        else:
            raise ValueError(f"Region chunk {index} uses unsupported compression {compression}")
        return read_nbt_bytes(nbt_data, skip_arrays=skip_arrays, skip_root_keys=skip_root_keys)
    except Exception as exc:
        raise ValueError(f"Unable to parse region chunk {index}") from exc


def iter_region_raw_chunks(path: Path) -> Iterator[dict[str, Any]]:
    data = path.read_bytes()
    if len(data) < 8192:
        raise ValueError("Region file is shorter than the 8192-byte header")
    for index in range(1024):
        raw_info = _extract_raw_chunk_from_bytes(data, index)
        if raw_info is not None:
            yield raw_info


def iter_region_chunks(
    path: Path,
    *,
    skip_arrays: bool = False,
    skip_root_keys: frozenset[str] = frozenset(),
) -> Iterator[dict[str, Any]]:
    for raw_info in iter_region_raw_chunks(path):
        doc = parse_region_chunk_nbt(raw_info, skip_arrays=skip_arrays, skip_root_keys=skip_root_keys)
        yield {
            "index": raw_info["index"],
            "timestamp": raw_info["timestamp"],
            "raw": raw_info["raw"],
            "doc": doc,
            "changed": False,
            "truncated": raw_info["truncated"],
        }


def read_region_chunk(path: Path, index: int) -> dict[str, Any] | None:
    """O(1) single-chunk random read from an .mca region file."""

    if not (0 <= index < 1024):
        return None
    file_size = path.stat().st_size
    if file_size < 8192:
        raise ValueError("Region file is shorter than the 8192-byte header")
    with path.open("rb") as fh:
        header = fh.read(8192)
        if len(header) < 8192:
            raise ValueError("Region file is shorter than the 8192-byte header")
        loc_off = index * 4
        offset = int.from_bytes(header[loc_off : loc_off + 3], "big")
        sectors = header[loc_off + 3]
        ts_off = 4096 + loc_off
        timestamp = int.from_bytes(header[ts_off : ts_off + 4], "big")
        if offset == 0 and sectors == 0:
            return None
        if offset == 0 or sectors == 0:
            raise ValueError(f"Region chunk {index} has an incomplete location entry")
        start = offset * 4096
        if start + 5 > file_size:
            raise ValueError(f"Region chunk {index} points outside file")
        declared_size = sectors * 4096
        declared_end = start + declared_size
        truncated = declared_end > file_size
        fh.seek(start)
        raw_chunk = fh.read(declared_size)
    if len(raw_chunk) < 5:
        raise ValueError(f"Region chunk {index} points outside file")
    length = int.from_bytes(raw_chunk[:4], "big")
    compression = raw_chunk[4]
    if length < 1 or 4 + length > declared_size or 4 + length > len(raw_chunk):
        raise ValueError(f"Region chunk {index} has invalid payload length")
    if compression not in (1, 2, 3):
        raise ValueError(f"Region chunk {index} uses unsupported compression {compression}")
    payload = raw_chunk[5 : 4 + length]
    if truncated:
        raw_chunk += b"\x00" * (declared_size - len(raw_chunk))
    doc = parse_region_chunk_nbt(
        {"index": index, "payload": payload, "compression": compression},
    )
    return {
        "index": index,
        "timestamp": timestamp,
        "raw": raw_chunk,
        "doc": doc,
        "changed": False,
        "truncated": truncated,
    }


def read_region_chunks(path: Path) -> list[dict[str, Any]]:
    return list(iter_region_chunks(path))


def write_region_chunks(path: Path, chunks: list[dict[str, Any]]) -> None:
    locations = bytearray(4096)
    timestamps = bytearray(4096)
    body = bytearray()
    sector = 2
    for chunk in chunks:
        if chunk.get("changed"):
            raw_nbt = write_nbt_bytes(chunk["doc"].name, chunk["doc"].root)
            payload = zlib.compress(raw_nbt)
            chunk_data = len(payload + b"\x02").to_bytes(4, "big") + b"\x02" + payload
            sectors = int(math.ceil(len(chunk_data) / 4096))
            chunk_data += b"\x00" * (sectors * 4096 - len(chunk_data))
        else:
            chunk_data = bytes(chunk["raw"])
            sectors = len(chunk_data) // 4096
        index = int(chunk["index"])
        locations[index * 4 : index * 4 + 4] = sector.to_bytes(3, "big") + bytes([sectors])
        timestamps[index * 4 : index * 4 + 4] = int(chunk["timestamp"]).to_bytes(4, "big")
        body.extend(chunk_data)
        sector += sectors
    _write_bytes_atomic(path, bytes(locations) + bytes(timestamps) + bytes(body))


def _read_string_buf(data: bytes, pos: int, total: int) -> tuple[str, int]:
    if pos + 2 > total:
        raise EOFError("unexpected EOF")
    length = _U16.unpack_from(data, pos)[0]
    pos += 2
    end = pos + length
    if end > total:
        raise EOFError("unexpected EOF in NBT string")
    return _decode_mutf8(data[pos:end]), end


def _skip_payload_buf(data: bytes, pos: int, total: int, type_id: int) -> int:
    """Validate and skip a tag payload without constructing Python NbtTag objects."""

    fixed = _FIXED_SCALAR_SIZES.get(type_id)
    if fixed is not None:
        end = pos + fixed
        if end > total:
            raise EOFError("unexpected EOF")
        return end
    if type_id == TAG_STRING:
        if pos + 2 > total:
            raise EOFError("unexpected EOF")
        length = _U16.unpack_from(data, pos)[0]
        pos += 2
        end = pos + length
        if end > total:
            raise EOFError("unexpected EOF in NBT string")
        # Keep UTF-8 / modified UTF-8 validation intact even inside skipped keys.
        _decode_mutf8(data[pos:end])
        return end
    if type_id == TAG_BYTE_ARRAY:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        length = _I32.unpack_from(data, pos)[0]
        if length < 0 or pos + 4 + length > total:
            raise EOFError("unexpected EOF")
        return pos + 4 + length
    if type_id == TAG_INT_ARRAY:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        length = _I32.unpack_from(data, pos)[0]
        if length < 0 or pos + 4 + length * 4 > total:
            raise EOFError("unexpected EOF")
        return pos + 4 + length * 4
    if type_id == TAG_LONG_ARRAY:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        length = _I32.unpack_from(data, pos)[0]
        if length < 0 or pos + 4 + length * 8 > total:
            raise EOFError("unexpected EOF")
        return pos + 4 + length * 8
    if type_id == TAG_LIST:
        if pos + 5 > total:
            raise EOFError("unexpected EOF")
        elem_type = data[pos]
        length = _I32.unpack_from(data, pos + 1)[0]
        pos += 5
        if length < 0:
            raise ValueError(f"negative NBT list length {length}")
        if length == 0:
            return pos
        elem_fixed = _FIXED_SCALAR_SIZES.get(elem_type)
        if elem_fixed is not None:
            end = pos + length * elem_fixed
            if end > total:
                raise EOFError("unexpected EOF")
            return end
        for _ in range(length):
            pos = _skip_payload_buf(data, pos, total, elem_type)
        return pos
    if type_id == TAG_COMPOUND:
        while True:
            if pos >= total:
                raise EOFError("unexpected EOF")
            child_type = data[pos]
            pos += 1
            if child_type == TAG_END:
                return pos
            if pos + 2 > total:
                raise EOFError("unexpected EOF")
            name_len = _U16.unpack_from(data, pos)[0]
            pos += 2
            end = pos + name_len
            if end > total:
                raise EOFError("unexpected EOF in NBT string")
            _decode_mutf8(data[pos:end])
            pos = _skip_payload_buf(data, end, total, child_type)
    raise ValueError(f"unsupported NBT tag {type_id}")


def _read_compound_buf(
    data: bytes,
    pos: int,
    total: int,
    *,
    skip_arrays: bool = False,
    skip_root_keys: frozenset[str] = frozenset(),
    allow_skip_level: bool = False,
) -> tuple[dict[str, NbtTag], int]:
    values: dict[str, NbtTag] = {}
    while True:
        if pos >= total:
            raise EOFError("unexpected EOF")
        child_type = data[pos]
        pos += 1
        if child_type == TAG_END:
            return values, pos
        name, pos = _read_string_buf(data, pos, total)
        if skip_root_keys and name in skip_root_keys:
            pos = _skip_payload_buf(data, pos, total, child_type)
            continue
        if allow_skip_level and child_type == TAG_COMPOUND and name == "Level":
            child_val, pos = _read_compound_buf(
                data,
                pos,
                total,
                skip_arrays=skip_arrays,
                skip_root_keys=skip_root_keys,
                allow_skip_level=False,
            )
            values[name] = NbtTag(TAG_COMPOUND, child_val)
            continue
        child_val, pos = _read_payload_buf(data, pos, total, child_type, skip_arrays=skip_arrays)
        values[name] = NbtTag(child_type, child_val)


def _read_payload_buf(
    data: bytes, pos: int, total: int, type_id: int, *, skip_arrays: bool = False
) -> tuple[Any, int]:
    if type_id == TAG_BYTE:
        if pos + 1 > total:
            raise EOFError("unexpected EOF")
        return _I8.unpack_from(data, pos)[0], pos + 1
    if type_id == TAG_SHORT:
        if pos + 2 > total:
            raise EOFError("unexpected EOF")
        return _I16.unpack_from(data, pos)[0], pos + 2
    if type_id == TAG_INT:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        return _I32.unpack_from(data, pos)[0], pos + 4
    if type_id == TAG_LONG:
        if pos + 8 > total:
            raise EOFError("unexpected EOF")
        return _I64.unpack_from(data, pos)[0], pos + 8
    if type_id == TAG_FLOAT:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        return _F32.unpack_from(data, pos)[0], pos + 4
    if type_id == TAG_DOUBLE:
        if pos + 8 > total:
            raise EOFError("unexpected EOF")
        return _F64.unpack_from(data, pos)[0], pos + 8
    if type_id == TAG_BYTE_ARRAY:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        length = _I32.unpack_from(data, pos)[0]
        pos += 4
        if length < 0 or pos + length > total:
            raise EOFError("unexpected EOF")
        if skip_arrays:
            return b"", pos + length
        return data[pos : pos + length], pos + length
    if type_id == TAG_STRING:
        return _read_string_buf(data, pos, total)
    if type_id == TAG_LIST:
        if pos + 5 > total:
            raise EOFError("unexpected EOF")
        elem_type = data[pos]
        length = _I32.unpack_from(data, pos + 1)[0]
        pos += 5
        if length < 0:
            raise ValueError(f"negative NBT list length {length}")
        if length == 0:
            return (elem_type, []), pos
        if skip_arrays and elem_type in _FIXED_SCALAR_SIZES:
            end = pos + length * _FIXED_SCALAR_SIZES[elem_type]
            if end > total:
                raise EOFError("unexpected EOF")
            return (elem_type, []), end
        items: list[NbtTag] = []
        append = items.append
        for _ in range(length):
            val, pos = _read_payload_buf(data, pos, total, elem_type, skip_arrays=skip_arrays)
            append(NbtTag(elem_type, val))
        return (elem_type, items), pos
    if type_id == TAG_COMPOUND:
        return _read_compound_buf(data, pos, total, skip_arrays=skip_arrays)
    if type_id == TAG_INT_ARRAY:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        length = _I32.unpack_from(data, pos)[0]
        pos += 4
        byte_len = length * 4
        if length < 0 or pos + byte_len > total:
            raise EOFError("unexpected EOF")
        if skip_arrays:
            return (), pos + byte_len
        if length == 0:
            return (), pos
        return struct.unpack_from(f">{length}i", data, pos), pos + byte_len
    if type_id == TAG_LONG_ARRAY:
        if pos + 4 > total:
            raise EOFError("unexpected EOF")
        length = _I32.unpack_from(data, pos)[0]
        pos += 4
        byte_len = length * 8
        if length < 0 or pos + byte_len > total:
            raise EOFError("unexpected EOF")
        if skip_arrays:
            return (), pos + byte_len
        if length == 0:
            return (), pos
        return struct.unpack_from(f">{length}q", data, pos), pos + byte_len
    raise ValueError(f"unsupported NBT tag {type_id}")


def _write_payload(stream: BinaryIO, tag: NbtTag) -> None:
    value = tag.value
    if tag.type_id == TAG_BYTE:
        stream.write(_I8.pack(int(value)))
    elif tag.type_id == TAG_SHORT:
        stream.write(_I16.pack(int(value)))
    elif tag.type_id == TAG_INT:
        stream.write(_I32.pack(int(value)))
    elif tag.type_id == TAG_LONG:
        stream.write(_I64.pack(int(value)))
    elif tag.type_id == TAG_FLOAT:
        stream.write(_F32.pack(float(value)))
    elif tag.type_id == TAG_DOUBLE:
        stream.write(_F64.pack(float(value)))
    elif tag.type_id == TAG_BYTE_ARRAY:
        raw_bytes = value if isinstance(value, (bytes, bytearray)) else bytes(value)
        stream.write(_I32.pack(len(raw_bytes)))
        stream.write(raw_bytes)
    elif tag.type_id == TAG_STRING:
        _write_string(stream, str(value))
    elif tag.type_id == TAG_LIST:
        elem_type, items = value
        _write_u8(stream, int(elem_type))
        stream.write(_I32.pack(len(items)))
        for item in items:
            _write_payload(stream, item)
    elif tag.type_id == TAG_COMPOUND:
        for name, child in value.items():
            _write_u8(stream, child.type_id)
            _write_string(stream, name)
            _write_payload(stream, child)
        _write_u8(stream, TAG_END)
    elif tag.type_id == TAG_INT_ARRAY:
        length = len(value)
        if length:
            stream.write(struct.pack(f">i{length}i", length, *(int(item) for item in value)))
        else:
            stream.write(_I32.pack(0))
    elif tag.type_id == TAG_LONG_ARRAY:
        length = len(value)
        if length:
            stream.write(struct.pack(f">i{length}q", length, *(int(item) for item in value)))
        else:
            stream.write(_I32.pack(0))
    else:
        raise ValueError(f"unsupported NBT tag {tag.type_id}")


def _write_string(stream: BinaryIO, value: str) -> None:
    data = _encode_mutf8(value)
    if len(data) > 0xFFFF:
        raise ValueError("NBT string exceeds 65535 encoded bytes")
    stream.write(_U16.pack(len(data)))
    stream.write(data)


def _decode_mutf8(data: bytes) -> str:
    """Decode Java modified UTF-8: NUL as C0 80, supplementary as CESU-8 pairs.

    Standard 4-byte UTF-8 is tolerated on read (Java writeUTF never emits it)
    but re-encodes as CESU-8. Any other invalid byte raises so corrupt data
    fails closed instead of being silently mangled and rewritten.
    """
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    chars: list[str] = []
    i = 0
    total = len(data)
    while i < total:
        b0 = data[i]
        if b0 < 0x80:
            chars.append(chr(b0))
            i += 1
        elif b0 & 0xE0 == 0xC0:
            if i + 2 > total or data[i + 1] & 0xC0 != 0x80:
                raise ValueError(f"invalid modified UTF-8 at byte {i}")
            code = ((b0 & 0x1F) << 6) | (data[i + 1] & 0x3F)
            if 0 < code < 0x80:
                raise ValueError(f"invalid modified UTF-8 at byte {i}")
            chars.append(chr(code))
            i += 2
        elif b0 & 0xF0 == 0xE0:
            code = _decode_mutf8_triple(data, i)
            i += 3
            if 0xD800 <= code <= 0xDBFF and i + 3 <= total and data[i] & 0xF0 == 0xE0:
                low = _decode_mutf8_triple(data, i)
                if 0xDC00 <= low <= 0xDFFF:
                    code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                    i += 3
            chars.append(chr(code))
        elif b0 & 0xF8 == 0xF0:
            if i + 4 > total or any(data[j] & 0xC0 != 0x80 for j in range(i + 1, i + 4)):
                raise ValueError(f"invalid modified UTF-8 at byte {i}")
            code = ((b0 & 0x07) << 18) | ((data[i + 1] & 0x3F) << 12) | ((data[i + 2] & 0x3F) << 6) | (data[i + 3] & 0x3F)
            if code < 0x10000 or code > 0x10FFFF:
                raise ValueError(f"invalid modified UTF-8 at byte {i}")
            chars.append(chr(code))
            i += 4
        else:
            raise ValueError(f"invalid modified UTF-8 at byte {i}")
    return "".join(chars)


def _decode_mutf8_triple(data: bytes, i: int) -> int:
    if i + 3 > len(data) or data[i + 1] & 0xC0 != 0x80 or data[i + 2] & 0xC0 != 0x80:
        raise ValueError(f"invalid modified UTF-8 at byte {i}")
    code = ((data[i] & 0x0F) << 12) | ((data[i + 1] & 0x3F) << 6) | (data[i + 2] & 0x3F)
    if code < 0x800:
        raise ValueError(f"invalid modified UTF-8 at byte {i}")
    return code


def _encode_mutf8(value: str) -> bytes:
    """Encode Java modified UTF-8; inverse of _decode_mutf8 for round-trip safety."""
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:
        pass
    else:
        if not data or (max(data) < 0xF0 and 0 not in data):
            return data
    out = bytearray()
    for ch in value:
        code = ord(ch)
        if code == 0:
            out += b"\xc0\x80"
        elif code < 0x10000:
            out += ch.encode("utf-8", "surrogatepass")
        else:
            code -= 0x10000
            out += chr(0xD800 | (code >> 10)).encode("utf-8", "surrogatepass")
            out += chr(0xDC00 | (code & 0x3FF)).encode("utf-8", "surrogatepass")
    return bytes(out)


def _write_u8(stream: BinaryIO, value: int) -> None:
    stream.write(bytes([value]))
