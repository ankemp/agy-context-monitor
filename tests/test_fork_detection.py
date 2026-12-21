from __future__ import annotations

import sqlite3
from pathlib import Path

from context_monitor.fork import ForkInfo, extract_native_fork_info


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_varint_field(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _encode_ld_field(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def _make_parent_ref_blob(
    step_idx: int | None,
    parent_cid: str | None,
    *,
    traj_id: str = "traj-1",
) -> bytes:
    buf = _encode_ld_field(1, traj_id.encode("utf-8"))
    if step_idx is not None:
        buf += _encode_varint_field(2, step_idx)
    buf += _encode_varint_field(3, 4)
    buf += _encode_varint_field(5, 2)
    if parent_cid is not None:
        buf += _encode_ld_field(6, parent_cid.encode("utf-8"))
    return buf


def _write_conv_db(convs_dir: Path, cid: str, rows: list[tuple[int, bytes]] | None) -> None:
    db_path = convs_dir / f"{cid}.db"
    conn = sqlite3.connect(db_path)
    if rows is not None:
        conn.execute("CREATE TABLE parent_references (idx INTEGER PRIMARY KEY, data BLOB)")
        conn.executemany("INSERT INTO parent_references (idx, data) VALUES (?, ?)", rows)
    else:
        conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    conn.commit()
    conn.close()


def test_extract_single_and_multihop_fork(tmp_path: Path) -> None:
    root_id = "98cb06b8-b188-4ecb-954a-68e6696d20ba"
    mid_id = "527bdf42-ca98-4298-8b14-f075de4ad016"
    leaf_id = "3c781422-c65a-4494-8b97-b7fd8d0b017d"

    _write_conv_db(
        tmp_path,
        leaf_id,
        [
            (0, _make_parent_ref_blob(1184, root_id)),
            (1, _make_parent_ref_blob(1591, root_id)),
            (2, _make_parent_ref_blob(2288, mid_id)),
            # Trailing in-place self-reference must be ignored in favor of idx=2
            (3, _make_parent_ref_blob(2310, leaf_id)),
        ],
    )

    info = extract_native_fork_info(leaf_id, conversations_dir=tmp_path)
    assert info == ForkInfo(forked_from_id=mid_id, fork_step_index=2288)


def test_extract_ignores_self_refs_and_uint64_neg1_sentinel(tmp_path: Path) -> None:
    cid = "4465b455-1111-4444-8888-aaaaaaaaaaaa"
    parent_id = "05f8a319-2222-4444-8888-bbbbbbbbbbbb"
    sentinel_neg1 = (1 << 64) - 1  # 18446744073709551615

    # Only self-ref + sentinel -> not a fork
    _write_conv_db(
        tmp_path,
        cid,
        [
            (0, _make_parent_ref_blob(sentinel_neg1, cid)),
            (1, _make_parent_ref_blob(sentinel_neg1, parent_id)),
        ],
    )
    assert extract_native_fork_info(cid, conversations_dir=tmp_path) is None

    # Valid external ref before a sentinel external ref -> picks the valid one
    cid2 = "480aeca6-3333-4444-8888-cccccccccccc"
    _write_conv_db(
        tmp_path,
        cid2,
        [
            (0, _make_parent_ref_blob(sentinel_neg1, parent_id)),
            (1, _make_parent_ref_blob(542, parent_id)),
            (2, _make_parent_ref_blob(sentinel_neg1, "c97a3f9b-0000-4444-8888-dddddddddddd")),
        ],
    )
    assert extract_native_fork_info(cid2, conversations_dir=tmp_path) == ForkInfo(
        forked_from_id=parent_id, fork_step_index=542
    )


def test_extract_missing_db_table_and_corrupt_data(tmp_path: Path) -> None:
    assert extract_native_fork_info("does-not-exist", conversations_dir=tmp_path) is None

    no_table_cid = "11111111-1111-4111-8111-111111111111"
    _write_conv_db(tmp_path, no_table_cid, None)
    assert extract_native_fork_info(no_table_cid, conversations_dir=tmp_path) is None

    corrupt_cid = "22222222-2222-4222-8222-222222222222"
    _write_conv_db(tmp_path, corrupt_cid, [(0, b"\xff\xff\xff\xff")])
    assert extract_native_fork_info(corrupt_cid, conversations_dir=tmp_path) is None
