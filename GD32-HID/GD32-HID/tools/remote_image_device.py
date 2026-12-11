"""Read and apply portable images using the programmer's existing USB commands."""
from dataclasses import dataclass
from hashlib import sha256
import re

from image_tool import (
    IMAGE_BANK_SIZE, IMAGE_BANK_VERSION, IMAGE_FW_MAX, IMAGE_ID_NONE, IMAGE_RECORD_SIZE,
    IMAGE_REC_DISPLAY_NAME, IMAGE_REC_OPT, IMAGE_REC_SEALED, IMAGE_REC_SUM, IMAGE_REC_VALID, IMAGE_SLOTS,
    bank_crc, build_bank, commit_detail_text, display_program_name, empty_record, pack_record,
    sum32, unpack_record,
)
from sealed_image import SEALED_SUITE, sealed_size
from remote_image import NOTE_MAX_BYTES, RemoteImage, note_payload, validate_filename, validate_summary


DOWNLOAD = "0:/download/"
BIN = DOWNLOAD + "bin/"
ALGO = DOWNLOAD + "firmware/"
STAGE = DOWNLOAD + "stg.dat"
NAME_DIR = DOWNLOAD + "name/"  # Display-only NXFN banks, keyed by the physical BIN name.
CHANNEL_SET = 0x08
CHANNEL_B = 0x10
# The firmware copies both reserved bytes unchanged. Old/locally created
# records contain zero. Track which assets this importer actually created.
_OWNER_TAG = 0xD7
_OWNER_BITS = {"algorithm": 1, "program": 2, "opt": 4, "display_name": 8}


@dataclass(frozen=True)
class InstalledImage:
    display_name: str
    warning: str | None = None


class CommittedImageError(RuntimeError):
    """The bank was committed, but its final usable selection is unconfirmed."""


def _opt_name(name):
    # All image validation/burn paths in run.c use the last dot and this fallback.
    dot = name.rfind(".")
    return name[:dot] + "_opt.bin" if 0 <= dot < 30 else "default_opt.bin"


def _image_info(device, slot):
    if type(slot) is not int or not 0 <= slot < IMAGE_SLOTS:
        raise ValueError("镜像号必须为 000–099")
    if not device.is_connected():
        raise ConnectionError("烧录器未连接")
    info = device.image_info()
    if (info["version"] != IMAGE_BANK_VERSION or info["slots"] != IMAGE_SLOTS
            or info["flags"] not in (0, 1)
            or not (0 <= info["current"] < IMAGE_SLOTS or info["current"] == IMAGE_ID_NONE)
            or not 0 <= info["seq"] <= 0xFFFFFFFF):
        raise RuntimeError("烧录器镜像表版本或存储状态异常")
    if not info["flags"] and (info["current"] != IMAGE_ID_NONE or info["seq"] != 0):
        raise RuntimeError("烧录器返回的空镜像表状态不一致")
    return info


def _record(device, slot):
    raw = device.image_get_record(slot)
    if raw is None or len(raw) != IMAGE_RECORD_SIZE or raw[0] != slot:
        raise RuntimeError(f"镜像 {slot:03d} 的记录不完整或槽号不符")
    return raw


def _read(device, path, maximum):
    size = device.file_size(path)
    if size is None or not 0 < size <= maximum:
        raise RuntimeError(f"设备文件缺失或长度无效：{path}")
    return _read_exact(device, path, size)


def _read_exact(device, path, size):
    data = device.pull_bytes(path, size)
    if len(data) != size:
        raise RuntimeError(f"设备文件读取不完整：{path}（{len(data)}/{size} B）")
    return data


def _read_quota(device, name, restore=False):
    # QUOTA_PEEK reads the archived catalog. The current file's latest burns
    # live in the authenticated journal until GET/SET selects another name.
    try:
        quota = device.get_burn_quota(name)
        if quota["fault"]:
            raise RuntimeError("设备烧录次数账本异常")
        return quota["enabled"], quota["remaining"]
    finally:
        if restore and device.is_connected():
            if device.get_burn_quota()["fault"]:
                raise RuntimeError("恢复当前烧录次数账本失败")


def _saved_quota(device, name, current):
    if current != IMAGE_ID_NONE:
        active_name = unpack_record(_record(device, current))["bin"]
        if active_name:
            # Make sure the journal covers the displayed task. Other names have
            # consequently been checkpointed, so PEEK needs no Flash writes.
            active_balance = _read_quota(device, active_name)
            if active_name.lower() == name.lower():
                return active_balance
            archived = device.quota_peek(name)
            if archived is None:
                raise RuntimeError("设备未能读取已保存的烧录次数")
            return archived["enabled"], archived["remaining"]
    # With a manual or empty selection the protocol has no active-name query.
    return _read_quota(device, name, restore=True)


def _saved_program_name(device, rec):
    physical = rec["bin"]
    if not rec["flags"] & IMAGE_REC_DISPLAY_NAME or len(physical) > 28:
        return physical  # FatFs permits at most 32 characters including ".nam".
    path = DOWNLOAD + physical + ".nam"
    size = device.file_size(path)
    if size is None or not 1 <= size <= 31:
        return physical
    data = _read(device, path, size)  # A USB or short-read error must reach the caller.
    try:
        name = data.decode("ascii")
        validate_filename(name)
    except ValueError:
        return physical
    return name


def export_image(device, slot, *, quota_setting=None):
    """Read an indexed slot with its saved balance or a publisher-supplied burn limit."""
    device.ensure_connection()
    info = _image_info(device, slot)
    if not info["flags"] & 1:
        raise RuntimeError("烧录器尚无已保存的镜像表")
    raw = _record(device, slot)
    rec = unpack_record(raw)
    if not rec["valid"]:
        raise RuntimeError(f"镜像 {slot:03d} 为空")
    if rec["flags"] & IMAGE_REC_SEALED:
        raise RuntimeError("加密镜像无法导出，请用原始固件重新发布")
    for name in (rec["algo"], rec["bin"]):
        validate_filename(name)  # Check the basename before any USB file access.
    program_name = _saved_program_name(device, rec)
    program = _read(device, BIN + rec["bin"], IMAGE_FW_MAX)
    if rec["flags"] & IMAGE_REC_SUM and sum32(program) != rec["checksum"]:
        raise RuntimeError(f"镜像 {slot:03d} 的主程序 SUM32 与存档不符")
    algo = _read(device, ALGO + rec["algo"], 2048)
    opt = (_read(device, BIN + _opt_name(rec["bin"]), 128)
           if rec["flags"] & IMAGE_REC_OPT else None)
    if quota_setting is None:
        enabled, remaining = _saved_quota(device, rec["bin"], info["current"])
    else:
        enabled, remaining = quota_setting
        if not enabled:
            remaining = 0
    if _image_info(device, slot) != info or _record(device, slot) != raw:
        raise RuntimeError("读取期间镜像表已更改，请重试")
    channel = bool(rec["flags"] & CHANNEL_B) if rec["flags"] & CHANNEL_SET else None
    note = None
    note_path = f"{DOWNLOAD}note/{slot:03d}.bin"
    try:
        note_size = device.file_size(note_path)
        if note_size is not None and 4 <= note_size <= NOTE_MAX_BYTES:
            data = _read(device, note_path, NOTE_MAX_BYTES)
            if data[:4] == b"NXNF":
                note = data
    except Exception:
        note = None
    return RemoteImage(slot, rec["chip"], rec["desc"], program_name, rec["algo"], channel,
                       enabled, remaining, program, algo, opt, note=note)


@dataclass(frozen=True)
class _File:
    kind: str
    path: str
    size: int
    upload: bool


def _file(device, summary, kind, path, in_use):
    """Return a reusable or new file, or None for an occupied/missing live path."""
    size = summary[kind + "_size"]
    old = device.file_size(path)
    if old is None:
        return None if path.lower() in in_use else _File(kind, path, size, True)
    if kind == "program" or summary.get("sealed_suite") == SEALED_SUITE:
        # Every claim starts a batch. Its named SET must never reset statistics
        # for an existing slot or a manually selected file before the commit.
        return None
    if old == size and sha256(_read(device, path, size)).hexdigest() == summary[kind + "_sha256"]:
        return _File(kind, path, size, False)
    return None


def _paths(rec):
    if not rec["valid"]:
        return {}
    names = {"algorithm": ALGO + rec["algo"], "program": BIN + rec["bin"]}
    if rec["flags"] & IMAGE_REC_OPT:
        names["opt"] = BIN + _opt_name(rec["bin"])
    if rec["flags"] & IMAGE_REC_DISPLAY_NAME:
        names["display_name"] = DOWNLOAD + rec["bin"] + ".nam"
    return {kind: path.lower() for kind, path in names.items()}


def _names(preferred, prefix, fingerprint, alternate=None):
    if preferred:
        yield preferred
    if alternate and alternate != preferred:
        try:
            validate_filename(alternate)  # Stripping a prefix can expose a reserved FAT name.
        except ValueError:
            pass
        else:
            yield alternate
    # Keep a non-overwriting alternative if even a hash-prefixed name collides.
    for index in range(256):
        suffix = "" if index == 0 else f"-{index:x}"
        yield f"{prefix}{fingerprint[:12]}{suffix}.bin"


def _plan_files(device, slot, summary, records):
    entries = [unpack_record(raw) for raw in records]
    live = {path for rec in entries for path in _paths(rec).values()}
    sealed = summary.get("sealed_suite") == SEALED_SUITE
    preferred_algo = None if sealed else summary["algorithm_name"]
    for algo in _names(preferred_algo, "rimg-a-", summary["algorithm_sha256"]):
        algorithm = _file(device, summary, "algorithm", ALGO + algo, live)
        if algorithm:
            break
    else:
        raise RuntimeError("设备上未找到可用的算法文件名")

    balance = (summary["quota_enabled"], summary["quota_remaining"])
    key = f'{summary["program_sha256"]}|{summary["opt_sha256"]}|{balance}'
    digest = sha256(key.encode("ascii")).hexdigest()
    original = summary["program_name"]
    visible = display_program_name(slot, original)
    preferred, alternate = (None, None) if sealed else (original, visible)
    for name in _names(preferred, f"{slot:03d}_r", digest, alternate):
        main = BIN + name
        program = _file(device, summary, "program", main, live)
        if not program:
            continue
        files = [algorithm, program]
        if summary["opt_size"]:
            opt_name = _opt_name(name)
            if len(opt_name) > 32:
                continue
            opt = _file(device, summary, "opt", BIN + opt_name, live)
            if not opt:
                continue
            files.append(opt)
        if name != original:
            label = DOWNLOAD + name + ".nam"
            if len(name) > 28 or label.lower() in live or device.file_size(label) is not None:
                continue
            files.append(_File("display_name", label, len(original), True))
        return algo, name, files
    raise RuntimeError("设备上未找到可用的主程序文件名")


def _prepare(device, slot, summary):
    validate_summary(summary)
    if summary["slot"] != slot:
        raise ValueError("远程镜像号与所选目标槽号不符")
    if summary.get("sealed_suite") == SEALED_SUITE:
        device.check_sealed_image_support()
        summary = dict(summary)
        for kind in ("program", "algorithm", "opt"):
            field = kind + "_size"
            summary[field] = sealed_size(summary[field])
    info = _image_info(device, slot)
    records = ([_record(device, i) for i in range(IMAGE_SLOTS)] if info["flags"] & 1
               else [empty_record(i) for i in range(IMAGE_SLOTS)])
    for directory in (DOWNLOAD, BIN, ALGO):
        try:
            device.list_dir(directory)
        except FileNotFoundError:
            device.mkdir(directory)
            device.list_dir(directory)
    _read_quota(device, None)
    algo, name, files = _plan_files(device, slot, summary, records)
    capacity = device.get_free()
    free, total = capacity["free_kb"], capacity["total_kb"]
    if type(free) is not int or type(total) is not int or not 0 <= free <= total or total <= 0:
        raise RuntimeError("设备返回的剩余空间无效")
    # GET_FREE is in whole KiB. Allow for FAT allocation, directory growth
    # and the quota checkpoint. The old stage is replaced by CREATE_ALWAYS.
    def allocated(size):
        return (size + 4095) // 4096 * 4096
    stage_bytes = device.file_size(STAGE) or 0
    need = (sum(allocated(f.size) for f in files if f.upload)
            + max(0, allocated(IMAGE_BANK_SIZE) - stage_bytes) + 8192)
    if free * 1024 < need:
        raise RuntimeError(f"烧录器空间不足，需要约 {(need + 1023) // 1024} KiB，剩余 {free} KiB")
    if _image_info(device, slot) != info:
        raise RuntimeError("预检期间镜像表已更改，请重试")
    return info, records, algo, name, files


def preflight(device, slot, info):
    """Check destination, complete table, asset collisions and space before claim."""
    device.ensure_connection()
    _prepare(device, slot, info)


def _write(device, path, data, callback=None):
    sent = device.push_bytes(path, data) if callback is None else device.push_bytes(path, data, callback)
    if sent != len(data):
        raise RuntimeError(f"设备文件写入不完整：{path}")


def _push(device, path, data):
    _write(device, path, data)
    if device.file_size(path) != len(data):
        raise RuntimeError(f"设备文件写入不完整：{path}")


def _verify_write(device, path, data, digest=False):
    if digest:
        matches = device.file_sha256(path) == (len(data), sha256(data).digest())
    else:
        matches = _read_exact(device, path, len(data)) == data
    if not matches:
        raise RuntimeError(f"设备文件回读校验失败：{path}")


def _commit(device, previous, slot, records, phase=None):
    seq = (previous + 1) & 0xFFFFFFFF
    bank = build_bank(seq, slot, records)
    crc = bank_crc(bank)
    if phase:
        phase("写入镜像索引")
    _push(device, STAGE, bank)
    if phase:
        phase("设备认证并提交镜像")
    result = device.image_commit(previous, crc)
    if result["detail"]:
        raise RuntimeError(commit_detail_text(result["detail"]))
    if (result["current"], result["new_seq"], result["bank_crc"]) != (slot, seq, crc):
        raise RuntimeError("设备提交响应与预期槽位、序号或 CRC 不符")
    return seq


def _restore(device, info, original, slot, new_record, created, note_undo):
    # A lost acknowledgment can mean the new bank is already active. Only
    # roll it back when its exact record and sequence prove this was our commit.
    state = _image_info(device, slot)
    if state["seq"] != info["seq"]:
        expected = original.copy()
        expected[slot] = new_record
        if (state["seq"] != ((info["seq"] + 1) & 0xFFFFFFFF)
                or any(_record(device, i) != raw for i, raw in enumerate(expected))):
            raise RuntimeError("镜像表已被修改，请在烧录器上核对当前镜像")
        _commit(device, state["seq"], info["current"], original)
    def undo_files(paths):
        for path in paths:
            if device.file_size(path) is not None:
                device.rm(path)
        if note_undo is not None:
            path, data = note_undo
            _push(device, path, data)
            if data and _read(device, path, len(data)) != data:
                raise RuntimeError("未能恢复原镜像的烧录说明")

    if info["current"] == IMAGE_ID_NONE:
        # With no prior selection, clean up without re-arming the bank's saved slot.
        device.stage_algorithm("")
        undo_files((*created, STAGE))
        if _image_info(device, slot)["current"] != IMAGE_ID_NONE:
            raise RuntimeError("无法确认设备已清空当前镜像选择")
        return
    device.image_abort()  # Close a possibly interrupted upload before unlink.
    try:
        undo_files(created)
    finally:
        result = device.image_abort()
        if result["detail"] or result["current"] != info["current"]:
            current = _image_info(device, slot)
            if any(_record(device, i) != raw for i, raw in enumerate(original)):
                raise RuntimeError("无法安全恢复原镜像选择")
            _commit(device, current["seq"], info["current"], original)
        if _image_info(device, slot)["current"] != info["current"]:
            raise RuntimeError("设备未能恢复原镜像选择")


def _owned_paths(raw):
    tag, mask = raw[-2:]
    if tag != _OWNER_TAG or mask & ~15:
        return set()
    return {path for kind, path in _paths(unpack_record(raw)).items() if mask & _OWNER_BITS[kind]}


def _obsolete_paths(old, records):
    # Only reclaim our metadata and generated collision names. User-maintained
    # algorithms and ordinary firmware names may also serve the manual picker.
    entries = [unpack_record(raw) for raw in records]
    live = {path for entry in entries for path in _paths(entry).values()}
    old_paths = _paths(unpack_record(old))
    old_label = old_paths.get("display_name")
    for path in _owned_paths(old):
        directory, name = path.rsplit("/", 1)
        generated = (r"rimg-a-[0-9a-f]{12}(?:-[0-9a-f]{1,2})?\.bin"
                     if path.startswith(ALGO) else
                     r"[0-9]{3}_r[0-9a-f]{12}(?:-[0-9a-f]{1,2})?(?:_opt)?\.bin")
        # DOS 8.3 aliases can refer to the same long filename.
        if (path not in live and (path == old_label or re.fullmatch(generated, name)) and
                not any(p.startswith(directory + "/") and "~" in p for p in live)):
            yield path
            if path == old_paths.get("program"):
                yield NAME_DIR + name  # The filename bank of a reclaimed BIN.


def _confirm(device, slot, seq, record, name, balance, program_name):
    try:
        state = _image_info(device, slot)
        if state["seq"] != seq or state["current"] != slot or _record(device, slot) != record:
            raise RuntimeError("当前镜像号或记录不符")
        if _read_quota(device, name) != balance:
            raise RuntimeError("离线烧录余量不符")
        if _saved_program_name(device, unpack_record(record)) != program_name:
            raise RuntimeError("主程序显示名不符")
    except Exception as exc:
        raise CommittedImageError(f"镜像已写入，无法确认最终状态。请在烧录器核对当前选择：{exc}") from exc


def install_image(device, slot, image, *, sealed_info=None, name_bank=None, progress=None, phase=None):
    """Apply a claimed package. Never reconnect or retry a lost USB write.

    name_bank is an optional NXFN display bank for the physical BIN. progress
    counts asset upload bytes only; phase also covers verification and commit.
    """
    phase = phase or (lambda _: None)
    phase("检查镜像表和空间")
    summary = sealed_info if sealed_info is not None else image.summary()
    info, old, algo, name, files = _prepare(device, slot, summary)
    flags = IMAGE_REC_VALID | IMAGE_REC_SUM
    if sealed_info is not None:
        flags = IMAGE_REC_VALID | IMAGE_REC_SEALED
    if summary["opt_size"]:
        flags |= IMAGE_REC_OPT
    program_name = summary["program_name"]
    if name != program_name:
        flags |= IMAGE_REC_DISPLAY_NAME
    channel_b = summary["channel_b"]
    if channel_b is not None:
        flags |= CHANNEL_SET | (CHANNEL_B if channel_b else 0)
    balance = (summary["quota_enabled"], summary["quota_remaining"])
    records = old.copy()
    records[slot] = pack_record(
        slot, flags, summary["checksum"] if flags & IMAGE_REC_SUM else 0,
        algo, name, summary["chip"], summary["desc"]
    )
    previous_owned = _owned_paths(old[slot])
    owned = sum(_OWNER_BITS[f.kind] for f in files if f.upload or f.path.lower() in previous_owned)
    if owned:
        records[slot] = records[slot][:-2] + bytes((_OWNER_TAG, owned))
    created = []
    note_undo = None  # Unlike program assets, the slot's note path is shared by revisions.
    started = False
    total = sum(f.size for f in files if f.upload)
    done = 0
    try:
        for file in files:
            if file.upload:
                if device.file_size(file.path) is not None:
                    raise RuntimeError(f"设备文件在预检后已更改：{file.path}")
                if not started:
                    started = True
                    # A previous unnumbered STAGE may have left a consumed
                    # or mismatched quota token. Start a fresh import session.
                    device.stage_algorithm("")
                if file.kind == "program":
                    # The first successfully closed BIN after STAGE identifies
                    # the one named SET that initializes total and used.
                    device.stage_algorithm(algo)
                created.append(file.path)
                if file.kind == "display_name":
                    data = program_name.encode("ascii")
                elif sealed_info is not None:
                    data = image.assets[file.kind]
                else:
                    data = getattr(image, file.kind)
                if len(data) != file.size:
                    raise RuntimeError(f"镜像文件长度与清单不符：{file.path}")
                callback = None if progress is None else (lambda sent, _, base=done: progress(base + sent, total))
                phase("传输镜像文件")
                _write(device, file.path, data, callback)
                done += len(data)
                if progress is not None:
                    progress(done, total)
                phase("回读校验文件")
                use_digest = (sealed_info is not None and file.kind != "display_name"
                              and info.get("file_sha256", False))
                _verify_write(device, file.path, data, use_digest)
        phase("保存显示信息和烧录次数")
        note_path = f"{DOWNLOAD}note/{slot:03d}.bin"
        note = note_payload(summary["note"]) if summary.get("note") else None
        size = device.file_size(note_path)
        previous_note = None if size is None else (_read(device, note_path, NOTE_MAX_BYTES) if size else b"")
        if previous_note != note:
            if previous_note is None:
                created.append(note_path)
            else:
                note_undo = (note_path, previous_note)
            if note is None:
                device.rm(note_path)
            else:
                try:
                    device.mkdir(DOWNLOAD + "note/")
                except Exception:
                    pass
                _push(device, note_path, note)
                if _read(device, note_path, len(note)) != note:
                    raise RuntimeError("设备备注回读校验失败")
        # The firmware shows the bank only for this BIN and its plaintext SUM32.
        name_path = (NAME_DIR + name).lower()
        if name_bank:
            try:
                device.mkdir(NAME_DIR)
            except Exception:
                pass
            created.append(name_path)
            _push(device, name_path, name_bank)
            if _read(device, name_path, len(name_bank)) != name_bank:
                raise RuntimeError("设备固件文件名回读校验失败")
        elif device.file_size(name_path) is not None:
            device.rm(name_path)
        device.set_burn_quota(*balance, name)
        seq = _commit(device, info["seq"], slot, records, phase)
    except Exception as error:
        if not started:
            raise
        manual_hint = "；若原先使用手动文件，请在烧录器上重新选择。" if info["current"] == IMAGE_ID_NONE else ""
        if device.is_connected():
            try:
                _restore(device, info, old, slot, records[slot], created, note_undo)
            except Exception as recovery_error:
                raise RuntimeError(f"{error}；恢复设备时出错：{recovery_error}{manual_hint}") from error
        if manual_hint:
            raise RuntimeError(f"{error}{manual_hint}") from error
        raise

    phase("核对当前镜像")
    _confirm(device, slot, seq, records[slot], name, balance, program_name)
    obsolete = list(_obsolete_paths(old[slot], records))
    warning = None
    if obsolete:
        phase("清理旧镜像文件")
        try:
            for path in obsolete:
                if device.file_size(path) is not None:
                    if _image_info(device, slot)["seq"] != seq:
                        break  # A new bank can reference the previously obsolete file.
                    device.rm(path)
        except Exception as exc:
            warning = f"镜像已写入并确认，旧文件清理未完成：{exc}"
        # DELETE invalidates the OLED selection even for an unreferenced file.
        try:
            if _image_info(device, slot)["seq"] != seq:
                raise RuntimeError("清理期间镜像表已更改")
            result = device.image_abort()
            if result["detail"] or result["current"] != slot:
                raise RuntimeError("恢复当前选择失败")
        except Exception as exc:
            raise CommittedImageError(f"镜像已写入，请在烧录器核对当前选择：{exc}") from exc
        phase("核对当前镜像")
        _confirm(device, slot, seq, records[slot], name, balance, program_name)
    screen_name = program_name if info.get("display_name", False) else name
    return InstalledImage(display_program_name(slot, screen_name), warning)
