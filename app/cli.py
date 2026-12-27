import argparse
import threading
from types import SimpleNamespace

from app.config import Settings
from app.database import make_engine, make_session_factory
from app.lifecycle import cleanup_once
from app.storage import make_storage


def main():
    parser = argparse.ArgumentParser(description="CloudBox maintenance commands")
    parser.add_argument("command", choices=["cleanup", "check-storage"])
    args = parser.parse_args()
    settings = Settings()
    storage = make_storage(settings)
    if args.command == "check-storage":
        storage.check()
        print("Storage configuration is valid.")
        return
    engine = make_engine(settings.database_url)
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=settings,
            storage=storage,
            session_factory=make_session_factory(engine),
            file_lock=threading.RLock(),
        )
    )
    try:
        print(cleanup_once(app))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
