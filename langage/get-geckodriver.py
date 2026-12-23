# SPDX-FileCopyrightText: 2026 technology-langage
# SPDX-License-Identifier: AGPL-3.0-or-later
"""入っている Firefox に合う geckodriver を Selenium に選ばせ、/usr/bin に置く（イメージを作るときだけ使う）。"""
import shutil

from selenium.webdriver.common.selenium_manager import SeleniumManager

paths = SeleniumManager().binary_paths(["--browser", "firefox", "--browser-path", "/usr/bin/firefox", "--skip-driver-in-path"])
print(paths)
shutil.copy(paths["driver_path"], "/usr/bin/geckodriver")
shutil.os.chmod("/usr/bin/geckodriver", 0o755)
