"""测试包：先把 AstrBot 的 app 目录与插件父目录放进 sys.path。

AstrBot 内部模块（``astrbot.core.*``）需要 ``<install>\\backend\\app`` 在
sys.path 上；插件本身则要按包名 ``astrbot_plugin_image_slim`` 导入（AstrBot 就是
这么加载的，``main.py`` 里用的是相对 import），所以插件父目录也要在路径里。

另外：**导入 astrbot.api 时会按 ``ASTRBOT_ROOT``/cwd 建 ``data/``**（cmd_config.json、
t2i_templates、temp/tool_images）。测试不希望在插件目录里拉出这些东西，所以在任何
astrbot 模块被导入之前，先把根目录指到一个一次性目录。
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile

_ASTRBOT_APP = os.environ.get("ASTRBOT_APP_PATH", "")
_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PLUGINS_ROOT = os.path.dirname(_PLUGIN_DIR)

for _path in (_PLUGIN_DIR, _PLUGINS_ROOT, _ASTRBOT_APP):
    if os.path.isdir(_path) and _path not in sys.path:
        sys.path.insert(0, _path)

ASTRBOT_APP = _ASTRBOT_APP
PLUGIN_DIR = _PLUGIN_DIR

if not os.environ.get("ASTRBOT_ROOT"):
    _SANDBOX_ROOT = tempfile.mkdtemp(prefix="imgslim_testroot_")
    os.environ["ASTRBOT_ROOT"] = _SANDBOX_ROOT
    atexit.register(shutil.rmtree, _SANDBOX_ROOT, True)
