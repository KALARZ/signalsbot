"""Write schemas/signal.v1.schema.json from the Pydantic model.

Run it after changing ksb.core.signal: the tests fail while the file is out of date.
"""

from __future__ import annotations

import json
from pathlib import Path

from ksb.core.signal import signal_json_schema

TARGET = Path(__file__).resolve().parent.parent / "schemas" / "signal.v1.schema.json"


def main() -> None:
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(
        json.dumps(signal_json_schema(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"written {TARGET}")


if __name__ == "__main__":
    main()
