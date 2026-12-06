"""
test_triage.py - run triage() on every photo in test_photos/ and print results.

Usage (with venv active):
    python test_triage.py
"""

import json
import os
import time

from triage import triage

PHOTO_FOLDER = "test_photos"
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


def main():
    photos = [
        name for name in sorted(os.listdir(PHOTO_FOLDER))
        if name.lower().endswith(IMAGE_EXTENSIONS)
    ]

    if not photos:
        print(f"No photos found in {PHOTO_FOLDER}/ - add some and try again.")
        return

    for name in photos:
        path = os.path.join(PHOTO_FOLDER, name)
        print("=" * 60)
        print(f"PHOTO: {name}")

        start = time.time()
        try:
            result = triage(path)
        except Exception as error:
            # Keep going with the other photos even if one fails.
            print(f"ERROR: {error}")
            continue
        seconds = time.time() - start

        print(json.dumps(result, indent=2, ensure_ascii=False))
        print(f"(took {seconds:.1f}s)")


if __name__ == "__main__":
    main()