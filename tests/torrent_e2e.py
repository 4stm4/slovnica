"""Two isolated localhost peers using only generated data. No Internet trackers."""

import os
from pathlib import Path
import tempfile
import time
import zipfile
from unittest.mock import patch
import libtorrent as lt

from slovnica import torrents
from slovnica.collector import Collector
from slovnica.store import Store


def main():
    os.environ["SLOVNICA_TORRENT_SECONDS"] = "20"
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        book = home / "books"
        book.mkdir()
        (book / "a.txt").write_text("Лес и река", encoding="utf-8")
        (book / "clip.mp4").write_bytes(b"x" * 512000)
        with zipfile.ZipFile(book / "b.zip", "w") as bundle:
            bundle.writestr("duplicate.txt", "Лес    и река")
            bundle.writestr("story.txt", "Город на заре")
        fs = lt.list_files(str(book))
        creator = lt.create_torrent(fs, 16384, flags=lt.create_torrent.v1_only)
        lt.set_piece_hashes(creator, str(home))
        raw = lt.bencode(creator.generate())
        ti = lt.torrent_info(raw)
        seed = torrents.session(lt, True)
        seed_params = lt.add_torrent_params()
        seed_params.ti = ti
        seed_params.save_path = str(home)
        seed_params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
        handle = seed.add_torrent(seed_params)
        start = time.monotonic()
        while not handle.status().is_seeding:
            if time.monotonic() - start > 10:
                raise RuntimeError("seed timeout")
            time.sleep(0.05)
        original = torrents.retrieve
        source = home / "books.torrent"
        source.write_bytes(raw)
        addresses = [str(source), lt.make_magnet_uri(ti)]
        print("Local seed ready", flush=True)
        for index, address in enumerate(addresses):
            cat = Collector(Store(home / ("test" + str(index))), {})

            def local(a, f, n, b):
                return original(a, f, n, b, _loopback_port=seed.listen_port())

            with patch.object(torrents, "retrieve", local):
                result = cat.local(address)
            print("magnet" if index else ".torrent", result, flush=True)
            assert result["status"] == "done" and result["new_documents"] == 2
            assert (
                result["bundle"]["duplicates"] == 1
                and result["bundle"]["unselected"] == 1
            )
            assert result["bundle"]["selected_bytes"] < 1000 and cat.store.audit()["ok"]
            assert not any((cat.store.home / "spool").iterdir())
        seed.remove_torrent(handle)
        print("Local BitTorrent E2E passed")


if __name__ == "__main__":
    main()
