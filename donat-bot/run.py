import asyncio
import logging
import os

from app.main import main

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except BaseException:
        logging.exception("bot stopped")
        os._exit(1)  # exit for real (no thread may keep it alive) so systemd starts it again
