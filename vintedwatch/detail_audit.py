"""One pass over historical disappearance events, no sale database writes."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue

from .html_adapter import listing_id
from .render_probe import fetch
from .sale_trial import workers, cooldown

URLS = [
    "https://www.vinted.it/items/11317998432-vintage-christian-dior-shoes",
    "https://www.vinted.it/items/11328544360-valentino-rockstud-ballerinas",
    "https://www.vinted.it/items/11342151542-mocassins-chanel",
    "https://www.vinted.it/items/11343913435-chaussures-dior",
    "https://www.vinted.it/items/11342277459-louboutin-pigalle-beige-100mm",
    "https://www.vinted.it/items/11343666188-nude-christian-louboutin-pumps-met-rode-zool",
    "https://www.vinted.it/items/11341947832-talons-louboutin-kate",
    "https://www.vinted.it/items/11330036825-chanel-heeled-lace-up-oxford-shoes",
    "https://www.vinted.it/items/11329196741-ballerines-christian-dior",
    "https://www.vinted.it/items/11343792343-golden-goose-en-l-etat-37",
    "https://www.vinted.it/items/11340730829-mules-a-talon-miu-miu-cuir-a-bout-pointu-noires-ornees-de-disques-decoratifs-style-vintage",
    "https://www.vinted.it/items/11336088406-maison-margiela-tabi-flip-flops-in-black-size-40",
    "https://www.vinted.it/items/11343875240-sneaker",
    "https://www.vinted.it/items/11342851740-maison-martin-margiela",
    "https://www.vinted.it/items/11343669813-mm-gats-blackbeige",
    "https://www.vinted.it/items/11325608968-maison-margiela-gats",
    "https://www.vinted.it/items/11314530846-maison-margiela-tabi-shoes",
    "https://www.vinted.it/items/11344511422-baskets-maison-margiela-taille-44"
]


def main():
    queue = Queue()
    for url in URLS:
        assert listing_id(url)
        queue.put(url)
    stop = threading.Event()
    lock = threading.Lock()
    start = time.monotonic()

    def run(i, key):
        while not stop.is_set() and time.monotonic() - start < 1250:
            try:
                url = queue.get_nowait()
            except Empty:
                return
            row = dict(id=listing_id(url), url=url, verify_sale=True,
                       title=None, brand=None, size=None, condition=None,
                       thumbnail=None, price=None)
            rec, _ = fetch(i, key, ('historical', row, 0))
            rec.pop('photo_urls', None)
            pause = cooldown(rec, 1)
            rec.update(id=row['id'], cooldown=pause)
            if rec.get('stop'):
                stop.set()
            with lock:
                line = json.dumps(rec)
                print(line, flush=True)
                with open('render-report.jsonl', 'a') as out:
                    print(line, file=out)
            if not queue.empty():
                stop.wait(pause)

    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(run, i, key) for i, key in enumerate(workers()[:3], 1)]
        for job in jobs:
            job.result()
    if stop.is_set() or not queue.empty():
        raise SystemExit('Incomplete audit. Review render-report.jsonl.')


if __name__ == '__main__':
    main()
