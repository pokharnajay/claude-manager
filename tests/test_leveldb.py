"""Reading compressed LevelDB tables, so an e-mail in one can be found."""

from __future__ import annotations

import struct

from claude_migrator import identity, leveldb


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def snappy_literal(data: bytes) -> bytes:
    """The simplest valid Snappy block: one literal (data under 60 bytes)."""
    assert 0 < len(data) <= 60
    return varint(len(data)) + bytes([(len(data) - 1) << 2]) + data


def table(blocks: list[tuple[bytes, int]]) -> bytes:
    """A minimal LevelDB table: the given (payload, compression) data blocks,
    an index block pointing at them, and a footer."""
    out = bytearray()
    handles = []
    for payload, kind in blocks:
        handles.append((len(out), len(payload)))
        out += payload + bytes([kind]) + b"\0\0\0\0"
    index = bytearray()
    for number, (offset, size) in enumerate(handles):
        key = f"k{number}".encode()
        handle = varint(offset) + varint(size)
        index += varint(0) + varint(len(key)) + varint(len(handle)) + key + handle
    index += struct.pack("<I", 0) + struct.pack("<I", 1)
    index_offset = len(out)
    out += index + b"\0" + b"\0\0\0\0"
    footer = varint(0) + varint(0) + varint(index_offset) + varint(len(index))
    footer = footer.ljust(40, b"\0") + leveldb.TABLE_MAGIC
    return bytes(out + footer)


def test_snappy_literals_and_copies_decode() -> None:
    # "abc", then a copy of 9 bytes from 3 back, which overlaps itself.
    block = varint(12) + bytes([0x08]) + b"abc" + bytes([((9 - 4) << 2) | 1, 3])
    assert leveldb.snappy_decompress(block) == b"abcabcabcabc"


def test_a_snappy_copy_before_the_start_is_refused() -> None:
    block = varint(4) + bytes([((4 - 4) << 2) | 1, 9])
    try:
        leveldb.snappy_decompress(block)
    except leveldb.Malformed:
        return
    raise AssertionError("a copy reaching before the start was accepted")


def test_every_data_block_comes_back_uncompressed() -> None:
    data = table([(b"plain block", 0), (snappy_literal(b"squeezed block"), 1)])
    assert list(leveldb.data_blocks(data)) == [b"plain block", b"squeezed block"]


def test_a_file_that_is_not_a_table_yields_nothing() -> None:
    assert list(leveldb.data_blocks(b"not a table at all" * 10)) == []
    body = table([(b"x", 0)])[:-48]
    # A footer whose index handle points past the end of the file.
    footer = (varint(0) + varint(0) + varint(10_000) + varint(5)).ljust(40, b"\0")
    assert list(leveldb.data_blocks(body + footer + leveldb.TABLE_MAGIC)) == []


def test_an_email_inside_a_compressed_block_is_found(tmp_path) -> None:
    uuid = "1f2e3d4c-5b6a-4789-8abc-def012345678"
    head = f'"{uuid}","email":"team@'.encode()
    tail = b'.co"'
    record = head + b"team" + tail
    # Snappy writes the second "team" as a copy of the first, so the address is
    # never in one piece in the file. Two literals, since one holds 60 bytes.
    block = varint(len(record))
    for start in range(0, len(head), 40):
        piece = head[start:start + 40]
        block += bytes([(len(piece) - 1) << 2]) + piece
    block += bytes([((4 - 4) << 2) | 1, 5])  # copy 4 bytes from 5 back: "team"
    block += bytes([(len(tail) - 1) << 2]) + tail
    store = tmp_path / "Local Storage" / "leveldb"
    store.mkdir(parents=True)
    (store / "000007.ldb").write_bytes(table([(block, 1)]))

    # Hidden from a plain byte search…
    assert b"team@team.co" not in (store / "000007.ldb").read_bytes()
    # …but found once the block is read uncompressed.
    found = identity._from_electron_stores(tmp_path)
    assert found[uuid].email == "team@team.co"
