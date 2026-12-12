import unittest

from tg_bot_exfa.runtime import restart_argv


class RestartTests(unittest.TestCase):
    def test_windows_quotes_both_paths_for_execv(self):
        python = r"C:\STARVELL API\.venv\Scripts\python.exe"
        path = r"C:\STARVELL API\starvell_api\run_bot.py"
        self.assertEqual(restart_argv(python, path, windows=True), [f'"{python}"', f'"{path}"'])

    def test_posix_passes_literal_paths(self):
        self.assertEqual(restart_argv("/my python", "/my bot", windows=False), ["/my python", "/my bot"])
