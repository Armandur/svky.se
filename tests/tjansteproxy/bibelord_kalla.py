import json
from pathlib import Path
from threading import Thread

import feed


def las_provvers(_):
    return feed.validate_verse(json.loads(Path("/provdata/bibelord.json").read_bytes()))


feed.fetch_verse = las_provvers
feed.POLL_SECONDS = 1
vercache = feed.Feed(Path("/data/verse.json"))
with feed.FeedServer(("0.0.0.0", 8080), vercache) as server:
    Thread(target=vercache.poll, args=("",), daemon=True).start()
    server.serve_forever()
