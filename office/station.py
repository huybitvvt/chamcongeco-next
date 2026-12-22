"""Run the office API and the bundled frontend on loopback only."""

import argparse
import os
import secrets
from pathlib import Path

from dotenv import load_dotenv


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    ui = root / "frontend" / "dist"
    if not (ui / "index.html").is_file():
        raise SystemExit("Missing office UI. Build frontend with VITE_API_URL empty first.")
    if any(b".onrender.com" in file.read_bytes() for file in (ui / "assets").glob("index-*.js")):
        raise SystemExit("This frontend targets Render. Use the office build.")
    directory = Path(os.environ["LOCALAPPDATA"]) / "ChamCongEco" / "Station"
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "station.env"
    if args.setup and not config.exists():
        with config.open("x", encoding="utf-8") as out:
            for role in ("ADMIN", "KIOSK"):
                out.write(f"FACE_{role}_API_KEY={secrets.token_urlsafe(32)}\n")
            out.write("STORAGE_BACKEND=sqlite\nFACE_PHOTO_BACKEND=auto\nFACE_MODEL_PROFILE=fast\n")
    if not config.is_file():
        raise SystemExit("Run Setup.cmd first.")
    load_dotenv(config, override=True, interpolate=False)
    os.environ.update(
        APP_ENV="production",
        FACE_DATA_DIR=str(directory / "data"),
        FACE_MODEL_DIR=str(directory / "models"),
        FACE_CORS_ORIGINS="http://127.0.0.1:8765",
    )
    if args.setup:
        from backend.runtime.assets import prepare

        prepare(directory / "models", profile=os.environ["FACE_MODEL_PROFILE"], include_mask=True)
        print(f"Setup complete. Private key file: {config}")
        return

    import uvicorn
    from backend.runtime.app import app
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=ui, html=True), name="station")
    uvicorn.run(app, host="127.0.0.1", port=8765, workers=1, access_log=False)


if __name__ == "__main__":
    main()
