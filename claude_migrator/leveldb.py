"""Reads the data blocks of a LevelDB table file (`*.ldb`), uncompressed.

Claude's browser storage (Local Storage, IndexedDB) is LevelDB. Recent writes
sit in a plain `.log` file, but once LevelDB compacts them into an `.ldb` table
most blocks are Snappy-compressed, and an e-mail inside one is invisible to a
plain byte search. This module undoes that, read-only, with no dependencies:
just enough of the table format to find each data block, and a Snappy decoder.

Anything malformed is skipped rather than raised: this feeds a best-effort scan.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator

TABLE_MAGIC = bytes.fromhex("57fb808b247547db")
FOOTER_SIZE = 48
TRAILER_SIZE = 5  # one byte of compression type, four of checksum
NO_COMPRESSION, SNAPPY = 0, 1

# A data block is a few KB. Anything claiming to be far bigger is corrupt.
MAX_BLOCK = 64 * 1024 * 1024


class Malformed(ValueError):
    pass


def _varint(data: bytes, index: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if index >= len(data) or shift > 63:
            raise Malformed("truncated varint")
        byte = data[index]
        index += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, index
        shift += 7


def snappy_decompress(data: bytes) -> bytes:
    """Decode one raw Snappy block (not the framed stream format)."""
    length, index = _varint(data, 0)
    if length > MAX_BLOCK:
        raise Malformed("block too large")
    out = bytearray()
    while index < len(data):
        tag = data[index]
        index += 1
        kind = tag & 3
        if kind == 0:  # literal
            size = tag >> 2
            if size >= 60:
                extra = size - 59
                size = int.from_bytes(data[index:index + extra], "little")
                index += extra
            size += 1
            if index + size > len(data):
                raise Malformed("literal runs past the end")
            out += data[index:index + size]
            index += size
            continue
        if kind == 1:
            size = ((tag >> 2) & 7) + 4
            offset = ((tag >> 5) << 8) | data[index]
            index += 1
        elif kind == 2:
            size = (tag >> 2) + 1
            offset = int.from_bytes(data[index:index + 2], "little")
            index += 2
        else:
            size = (tag >> 2) + 1
            offset = int.from_bytes(data[index:index + 4], "little")
            index += 4
        if offset == 0 or offset > len(out):
            raise Malformed("copy reaches before the start")
        start = len(out) - offset
        if offset >= size:
            out += out[start:start + size]
        else:  # the copy overlaps itself: it repeats the last `offset` bytes
            pattern = bytes(out[start:])
            repeats, rest = divmod(size, offset)
            out += pattern * repeats + pattern[:rest]
    if len(out) != length:
        raise Malformed("decoded length does not match")
    return bytes(out)


def _block(data: bytes, offset: int, size: int) -> bytes:
    if size > MAX_BLOCK or offset + size + TRAILER_SIZE > len(data):
        raise Malformed("block handle out of range")
    raw = data[offset:offset + size]
    kind = data[offset + size]
    if kind == NO_COMPRESSION:
        return raw
    if kind == SNAPPY:
        return snappy_decompress(raw)
    raise Malformed(f"unknown compression {kind}")


def data_blocks(data: bytes) -> Iterator[bytes]:
    """Each data block of a table file, uncompressed. Yields nothing for a file
    that is not a LevelDB table, and stops quietly at the first damage."""
    if len(data) < FOOTER_SIZE or data[-8:] != TABLE_MAGIC:
        return
    try:
        footer = data[-FOOTER_SIZE:]
        _, index = _varint(footer, 0)  # metaindex offset
        _, index = _varint(footer, index)  # metaindex size
        index_offset, index = _varint(footer, index)
        index_size, _ = _varint(footer, index)
        block_index = _block(data, index_offset, index_size)

        restarts = struct.unpack("<I", block_index[-4:])[0]
        end = len(block_index) - 4 - 4 * restarts
        if end < 0:
            return
        position = 0
        while position < end:
            _, position = _varint(block_index, position)  # shared key bytes
            unshared, position = _varint(block_index, position)
            value_size, position = _varint(block_index, position)
            position += unshared
            handle = block_index[position:position + value_size]
            position += value_size
            offset, cursor = _varint(handle, 0)
            size, _ = _varint(handle, cursor)
            yield _block(data, offset, size)
    except (Malformed, IndexError, struct.error):
        return
