"""One short-lived libtorrent session per explicitly allowed source."""

import ipaddress
import time
from contextlib import contextmanager
from pathlib import Path
from .bundles import MIB, kind, maximum, positive, safe, space


def selection(lt, ti, folder, max_files, text_limit):
    fs = ti.files()
    if fs.num_files() > max_files:
        raise ValueError("Превышено число файлов раздачи")
    files = []
    seen = set()
    total = 0
    for i in range(fs.num_files()):
        name = fs.file_path(i)
        flags = fs.file_flags(i)
        if flags & lt.file_storage.flag_pad_file:
            continue
        if flags & lt.file_storage.flag_symlink or not safe(name):
            raise ValueError("Недопустимый путь или ссылка в раздаче")
        if name.casefold() in seen:
            raise ValueError("Повторяющиеся пути раздачи")
        seen.add(name.casefold())
        fmt = kind(name)
        if not fmt or fmt == "torrent":
            continue
        size = fs.file_size(i)
        cap = (
            maximum()
            if fmt in {"archive", "warc"}
            else 128 * MIB
            if fmt == "epub"
            else text_limit
        )
        if not 0 < size <= cap:
            continue
        total += size
        files.append((i, name, size))
    if not files:
        raise ValueError("В раздаче нет подходящих текстов или архивов")
    # Adjacent files can share torrent pieces. Reserve the full size of each wanted piece.
    intervals = []
    for i, _, size in files:
        begin = fs.file_offset(i) // ti.piece_length()
        end = (fs.file_offset(i) + size - 1) // ti.piece_length()
        if intervals and intervals[-1][1] >= begin:
            intervals[-1][1] = max(intervals[-1][1], end)
        else:
            intervals.append([begin, end])
    needed = sum((end - start + 1) * ti.piece_length() for start, end in intervals)
    needed = min(needed, ti.total_size())
    if needed > maximum():
        raise ValueError("Выбранные части раздачи превышают лимит")
    space(folder, needed)
    priorities = [0] * fs.num_files()
    for i, _, _ in files:
        priorities[i] = 4
    return files, priorities, total


def session(lt, local):
    settings = {
        "enable_ip_notifier": False,
        "enable_upnp": False,
        "enable_natpmp": False,
        "enable_lsd": False,
        "enable_dht": not local,
        "max_web_seed_connections": 0,
        "stop_tracker_timeout": 1,
        "ssrf_mitigation": True,
        "apply_ip_filter_to_trackers": True,
        "max_metadata_size": 16 * MIB,
        "listen_interfaces": "127.0.0.1:0" if local else "0.0.0.0:0,[::]:0",
        "alert_mask": int(
            lt.alert.category_t.status_notification
            | lt.alert.category_t.storage_notification
            | lt.alert.category_t.error_notification
        ),
    }
    if local:
        settings["outgoing_interfaces"] = "127.0.0.1"
    client = lt.session(settings)
    if not local:
        blocked = lt.ip_filter()
        for network in (
            "0.0.0.0/8",
            "10.0.0.0/8",
            "100.64.0.0/10",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "224.0.0.0/3",
            "::/128",
            "::1/128",
            "fc00::/7",
            "fe80::/10",
            "ff00::/8",
        ):
            subnet = ipaddress.ip_network(network)
            blocked.add_rule(
                str(subnet.network_address), str(subnet.broadcast_address), 1
            )
        client.set_ip_filter(blocked)
    return client


@contextmanager
def retrieve(address, folder, max_files, text_limit, *, _loopback_port=None):
    import libtorrent as lt

    local = _loopback_port is not None
    folder = Path(folder) / "payload"
    folder.mkdir(mode=0o700)
    try:
        if isinstance(address, str):
            params = lt.parse_magnet_uri(address)
        else:
            params = lt.add_torrent_params()
            params.ti = lt.torrent_info(address)
    except RuntimeError as exc:
        raise ValueError("Некорректная раздача") from exc
    flags = lt.torrent_flags
    params.flags |= (
        flags.default_dont_download | flags.override_web_seeds | flags.apply_ip_filter
    )
    params.flags &= ~(flags.paused | flags.auto_managed)
    params.save_path = str(folder)
    params.peers = []
    params.url_seeds = []
    params.http_seeds = []
    params.dht_nodes = []
    if local:
        params.flags |= flags.disable_dht | flags.disable_pex | flags.override_trackers
        params.trackers = []
    if params.ti is not None:
        files, priorities, total = selection(
            lt, params.ti, folder, max_files, text_limit
        )
        params.file_priorities = priorities
    client = session(lt, local)
    handle = client.add_torrent(params)
    deadline = time.monotonic() + positive("TORRENT_SECONDS", 3600)

    def tick():
        if time.monotonic() > deadline:
            raise TimeoutError("Истекло время загрузки раздачи")
        for alert in client.pop_alerts():
            if isinstance(alert, (lt.torrent_error_alert, lt.file_error_alert)):
                raise OSError(alert.message())
        time.sleep(0.12)

    try:
        if local:
            handle.connect_peer(("127.0.0.1", _loopback_port))
        while not (ti := handle.torrent_file()):
            tick()
        if params.ti is None:
            files, priorities, total = selection(lt, ti, folder, max_files, text_limit)
            handle.prioritize_files(priorities)
            if local:
                handle.connect_peer(("127.0.0.1", _loopback_port))
        while True:
            tick()
            progress = handle.file_progress()
            if (
                handle.status().is_finished
                and len(progress) == len(priorities)
                and all(progress[i] >= size for i, _, size in files)
            ):
                break
        handle.pause()
        handle.flush_cache()
        deadline = min(deadline, time.monotonic() + 30)
        while not any(
            isinstance(a, lt.cache_flushed_alert) for a in client.pop_alerts()
        ):
            if time.monotonic() > deadline:
                raise TimeoutError("Запись раздачи не завершена")
            time.sleep(0.05)
        paths = []
        for _, name, size in files:
            path = folder / name
            if (
                not path.resolve().is_relative_to(folder.resolve())
                or path.is_symlink()
                or path.stat().st_size != size
            ):
                raise ValueError("Не удалось подтвердить файл раздачи")
            paths.append((name, path))
        hashes = ti.info_hashes()
        info = {
            key: str(getattr(hashes, key))
            for key in ("v1", "v2")
            if getattr(hashes, "has_" + key)()
        }
        yield (
            paths,
            dict(
                info_hashes=info,
                selected_bytes=total,
                selected=len(files),
                unselected=len(priorities) - len(files),
            ),
        )
    finally:
        client.remove_torrent(handle)
        client.pause()
