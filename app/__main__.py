"""``python -m app`` starts the service (same as ``python -m app.server``)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import server  # noqa: E402

if __name__ == "__main__":
    server.main()
