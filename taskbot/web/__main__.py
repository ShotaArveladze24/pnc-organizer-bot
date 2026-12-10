"""Run the web app: python -m taskbot.web [--port 8002]  (listens on 127.0.0.1 only)."""

import argparse
import logging
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(os.environ.get("TASKBOT_WEB_PORT", "8002")))
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("TASKBOT_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run("taskbot.web.app:create_app", factory=True, host="127.0.0.1", port=args.port,
                proxy_headers=True, log_level="warning")


if __name__ == "__main__":
    main()
