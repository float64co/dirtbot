"""
Run the bot: python -m dirtbot [config.json | http://host/config.json]
"""
import argparse
import asyncio
import logging
import sys

from .bot import DirtBot
from .config import ConfigError, daemonise, drop_privileges, load_config, setup_logging

try:
    import setproctitle
    setproctitle.setproctitle("dirtbot")
except ImportError:
    pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog="dirtbot", description="A scriptable IRC bot.")
    parser.add_argument("config", nargs="?", default="config.json",
                        help="path or http(s) URL of the JSON config (default: config.json)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    log = logging.getLogger("dirtbot")
    try:
        config = load_config(args.config)
        drop_privileges(config)
        if config["daemonise"]:
            if not config["log_file"]:
                log.warning("Daemonising without a log_file: logs will be discarded.")
            daemonise(config["pidfile"])
    except ConfigError as e:
        log.error("%s", e)
        return 1

    setup_logging(config, to_stderr=not config["daemonise"])
    asyncio.run(DirtBot(config).run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
