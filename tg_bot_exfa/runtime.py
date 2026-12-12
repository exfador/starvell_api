import asyncio
import os
import subprocess
import sys

from tg_bot_exfa.paths import PROJECT_ROOT


def restart_argv(executable: str, script: str, *, windows: bool) -> list[str]:
    args = [executable, script]
    if windows:
        return [subprocess.list2cmdline([arg]) for arg in args]
    return args


async def restart_process_after(delay: float = 1.0) -> None:
    await asyncio.sleep(max(0.0, delay))
    args = restart_argv(sys.executable, str(PROJECT_ROOT / "run_bot.py"), windows=os.name == "nt")
    os.execv(sys.executable, args)


def schedule_restart(delay: float = 1.0) -> asyncio.Task:
    return asyncio.create_task(restart_process_after(delay))
