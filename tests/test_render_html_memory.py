"""Drawing the HTML pages takes memory in step with the pages, not a multiple of it (#13647).

Each piece of a page used to be kept as text until the end, 4 bytes a character once it
held an icon, so a text-heavy session took 3.4 times the size of its pages."""

import json
import tracemalloc

from cc_warehouse.render import RenderOptions, render_html


def _talk(turns: int) -> bytes:
    rows: list[bytes] = []
    for n in range(turns):
        role = "user" if n % 2 == 0 else "assistant"
        text = f"plain words here {n} " * 90
        rows.append(
            json.dumps(
                {
                    "type": role,
                    "uuid": f"u{n}",
                    "sessionId": "00000001-0000-4000-8000-000000000001",
                    "cwd": "/home/alice/widget",
                    "timestamp": f"2026-12-01T{n // 60 % 24:02d}:{n % 60:02d}:00.000Z",
                    "message": {
                        "role": role,
                        "content": text if n % 2 == 0 else [{"type": "text", "text": text}],
                    },
                }
            ).encode()
        )
    return b"\n".join(rows) + b"\n"


def test_drawing_a_long_talk_does_not_hold_its_pages_many_times_over() -> None:
    data = _talk(1_000)
    tracemalloc.start()
    try:
        pages = render_html(data, RenderOptions())
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    size = sum(map(len, pages))
    assert size > 5 * len(data)  # the pages are what costs here
    assert peak < 1.6 * size, f"peak {peak:,} for {size:,} bytes of pages"
