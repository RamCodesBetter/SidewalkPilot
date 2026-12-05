"""Refresh only presentation assets in an existing offline deferred audit bundle."""

import argparse
import json
import shutil
from pathlib import Path

from PIL import Image


def build(bundle):
    assets = Path(__file__).with_name("assets")
    rows = json.loads((bundle / "sample.json").read_text())
    for row in rows:
        frame = row["frame"]
        with Image.open(bundle / f"{frame}-mask.png") as mask:
            if mask.mode != "L" or mask.getextrema()[1] > 1:
                raise ValueError(f"Expected binary class IDs for frame {frame}")
            blue = Image.new("RGBA", mask.size, (41, 121, 255, 255))
            blue.putalpha(mask.point(lambda value: 255 * value))
            blue.save(bundle / f"{frame}-blue.png")

    for name in ("comparison.css", "lucide.min.js", "LUCIDE-LICENSE.txt"):
        shutil.copyfile(assets / name, bundle / name)
    template = (assets / "deferred-review.html").read_text()
    # Embed the inventory because local file URLs cannot reliably fetch JSON.
    data = json.dumps(rows).replace("<", "\\u003c")
    (bundle / "index.html").write_text(template.replace("__AUDIT_ROWS__", data))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    build(parser.parse_args().bundle)
