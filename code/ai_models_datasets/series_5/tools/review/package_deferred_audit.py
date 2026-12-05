"""Refresh only presentation assets in an existing offline deferred audit bundle."""

import argparse
import json
import shutil
from pathlib import Path

from PIL import Image


def relocate(bundle, name, folder):
    source = bundle / name
    destination = bundle / folder / name
    if source.exists():
        if destination.exists():
            raise FileExistsError(f"Both locations contain {name}; refusing to overwrite")
        source.rename(destination)


def build(bundle):
    assets = Path(__file__).with_name("assets")
    for folder in ("images", "prediction-class-ids", "predictions", "overlays", "metadata", "assets"):
        (bundle / folder).mkdir(exist_ok=True)
    for name in ("sample.json", "decisions.json"):
        relocate(bundle, name, "metadata")
    rows = json.loads((bundle / "metadata/sample.json").read_text())
    for row in rows:
        frame = row["frame"]
        for suffix, folder in ((".jpg", "images"), ("-mask.png", "prediction-class-ids"),
                               ("-blue.png", "predictions"), ("-overlay.jpg", "overlays")):
            relocate(bundle, f"{frame}{suffix}", folder)
        with Image.open(bundle / "prediction-class-ids" / f"{frame}-mask.png") as mask:
            if mask.mode != "L" or mask.getextrema()[1] > 1:
                raise ValueError(f"Expected binary class IDs for frame {frame}")
            blue = Image.new("RGBA", mask.size, (41, 121, 255, 255))
            blue.putalpha(mask.point(lambda value: 255 * value))
            blue.save(bundle / "predictions" / f"{frame}-blue.png")

    for name in ("comparison.css", "lucide.min.js", "LUCIDE-LICENSE.txt"):
        relocate(bundle, name, "assets")
        shutil.copyfile(assets / name, bundle / "assets" / name)
    template = (assets / "deferred-review.html").read_text()
    # Embed the inventory because local file URLs cannot reliably fetch JSON.
    data = json.dumps(rows).replace("<", "\\u003c")
    (bundle / "index.html").write_text(template.replace("__AUDIT_ROWS__", data))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    build(parser.parse_args().bundle)
