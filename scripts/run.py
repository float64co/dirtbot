"""
!run <program> [args...]: run a program on the bot's host and show its output.
Admins only (the "admins" hostmasks in the config). No shell is involved, so
pipes and redirects don't work.

script_config.run:
    "timeout": 20       seconds before the program is killed
    "max_lines": 10     lines of output to send to IRC
"""
import asyncio
import shlex

from dirtbot import command


@command("run", admin=True, help="run <program> [args...] - run a program (admins only)")
async def run(ctx):
    try:
        argv = shlex.split(ctx.args)
    except ValueError as e:
        ctx.reply("Can't parse that: %s" % e)
        return
    if not argv:
        ctx.reply("Usage: %srun <program> [args...]" % ctx.bot.scripts.prefix)
        return

    timeout = ctx.config.get("timeout", 20)
    max_lines = ctx.config.get("max_lines", 10)
    ctx.log.info("%s ran: %s", ctx.line.prefix, ctx.args)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as e:
        ctx.reply("Couldn't run %s: %s" % (argv[0], e.strerror or e))
        return
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        ctx.reply("Killed %s after %d seconds." % (argv[0], timeout))
        return

    lines = [l for l in output.decode("utf-8", errors="replace").splitlines() if l.strip()]
    for line in lines[:max_lines]:
        ctx.reply(line)
    if len(lines) > max_lines:
        ctx.reply("... and %d more lines." % (len(lines) - max_lines))
    if proc.returncode:
        ctx.reply("(exit status %d)" % proc.returncode)
