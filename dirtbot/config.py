"""
Configuration loading, logging setup, privilege dropping and daemonising.
"""
import atexit
import grp
import json
import logging
import logging.handlers
import os
import pwd
import sys
import urllib.request

log = logging.getLogger("dirtbot")

DEFAULTS = {
    "nick": "dirtbot",
    "realname": "Automata",
    "prefix": "!",
    "scripts": "scripts",
    "database": "dirtbot.db",
    "admins": [],
    "disabled_commands": [],
    "disabled_scripts": ["mrreader", "title"],
    "blocked_users": [],
    "flood_lines": 1,
    "flood_seconds": 3,
    "rejoin_on_kick": True,
    "rejoin_delay": 5,
    "servers": [],
    "script_config": {},
    "script_timeout": 30,
    "script_max_errors": 10,
    "auto_reload": True,
    "daemonise": False,
    "pidfile": "dirtbot.pid",
    "log_file": None,
    "log_level": None,      # defaults to DEBUG if "debug" is true, else INFO
    "quit_message": "Leaving",
}

# Paths that should still point at the same files after daemonising.
PATH_KEYS = ("scripts", "database", "pidfile", "log_file")


class ConfigError(Exception):
    pass


def load_config(location):
    """Load a JSON config from a file path or an http(s) URL."""
    try:
        if location.startswith(("http://", "https://")):
            with urllib.request.urlopen(location, timeout=30) as response:
                text = response.read().decode("utf-8")
        else:
            with open(location, encoding="utf-8") as f:
                text = f.read()
        data = json.loads(text)
    except (OSError, ValueError) as e:
        raise ConfigError("Couldn't load config from %s: %s" % (location, e))
    if not isinstance(data, dict):
        raise ConfigError("The config must be a JSON object.")

    config = dict(DEFAULTS)
    config.update(data)
    for key in PATH_KEYS:
        if config.get(key):
            config[key] = os.path.abspath(config[key])
    if not config["servers"]:
        log.warning("No servers are configured.")
    return config


def setup_logging(config, to_stderr=True):
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    if config.get("log_level"):
        root.setLevel(config["log_level"].upper())
    else:
        # "debug" turns on debug output for dirtbot only, not every library.
        root.setLevel(logging.INFO)
        logging.getLogger("dirtbot").setLevel(logging.DEBUG if config.get("debug") else logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    handlers = []
    if to_stderr:
        handlers.append(logging.StreamHandler(sys.stderr))
    if config.get("log_file"):
        handlers.append(logging.handlers.RotatingFileHandler(
            config["log_file"], maxBytes=5 * 1024 * 1024, backupCount=5,
            encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)


def drop_privileges(config):
    """Switch to the "run_as" user, if one is set and we aren't it already."""
    user = config.get("run_as")
    if not user:
        return
    try:
        entry = pwd.getpwnam(user)
    except KeyError:
        raise ConfigError('No such user "%s".' % user)
    if os.getuid() == entry.pw_uid:
        return
    try:
        os.setgroups([g.gr_gid for g in grp.getgrall() if user in g.gr_mem])
        os.setgid(entry.pw_gid)
        os.setuid(entry.pw_uid)
    except OSError as e:
        raise ConfigError('Couldn\'t switch to user "%s": %s' % (user, e))
    log.info("Now running as %s.", user)


def daemonise(pidfile):
    """Detach from the terminal with the usual double fork and write a pidfile."""
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        pass        # no pidfile, unreadable, or that process is gone
    else:
        raise ConfigError("Already running with pid %d (%s)." % (pid, pidfile))

    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    os.umask(0o022)

    # Point stdin/out/err at /dev/null rather than closing them, so that the
    # next file we open doesn't become fd 2 and collect stray writes.
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    os.close(devnull)

    with open(pidfile, "w") as f:
        f.write("%d\n" % os.getpid())

    def remove_pidfile():
        try:
            os.remove(pidfile)
        except OSError:
            pass
    atexit.register(remove_pidfile)
