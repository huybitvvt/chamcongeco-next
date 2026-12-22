"""Download and verify pinned models before starting the server."""

import argparse

from backend.runtime.assets import MASK_FILE, PROFILES, prepare
from backend.runtime.settings import Settings


def main():
    settings = Settings.from_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=sorted(PROFILES), default=settings.model_profile)
    parser.add_argument("--with-mask", action="store_true", help="Also download optional ONNX face mask classifier.")
    args = parser.parse_args()
    prepare(settings.model_dir, profile=args.profile, include_mask=args.with_mask)
    mask_note = f" + {MASK_FILE}" if args.with_mask else ""
    print(f"Verified model profile '{args.profile}'{mask_note} in {settings.model_dir}")


if __name__ == "__main__":
    main()
