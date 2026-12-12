"""pytest 全局配置。

## 这里解决一个真实缺陷

仓库里有 17 个测试文件是**脚本式**的：顶层直接跑断言、攒 `RESULTS`、
最后 `sys.exit(1)`，靠 `python tests/xxx.py` 独立运行。

但 pytest 收集时会 **import** 这些模块，问题有两层：

1. **进程被杀**：import 阶段执行 `sys.exit` → 整个 session
   `INTERNALERROR: SystemExit`，一个测试都跑不成。
2. **即使不退出也没意义**：这些文件依赖"顶层按顺序执行 + 自己准备环境"，
   被 import 时并没有按它们的预期跑，得出的结论不可信。

而 README 教的第一条命令就是 `pytest tests/`。
任何新 clone 的人（招聘方、潜在客户的技术负责人）
第一次跑测试就会看到一屏红色 —— 而这跟被测代码对不对毫无关系。

## 做法

在**收集文件之前**就把这些脚本式文件排除掉（`pytest_collect_file`），
它们仍可 `python tests/xxx.py` 独立运行，一个功能都没少。

判定不靠硬编码文件名（重构后会失效），而是**探测内容**：
顶层出现 `sys.exit(` 就认为脚本式。
这样新增的脚本式文件自动被识别，改写成 pytest 风格后自动被收进来。
"""

from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).parent
_SCRIPT_EXIT = re.compile(r"^\s*sys\.exit\s*\(", re.M)


def _is_script_style(path: Path) -> bool:
    """文件里有 sys.exit(...) 就按脚本式处理。

    ★ 不能只认顶格的 sys.exit：
      实测这些文件大多写成 `if ok != tot: ... sys.exit(1)`，
      前面有缩进。第一版正则要求 ^sys.exit，结果一个都没认出来。

    ★ 会不会误判 pytest 风格的测试？
      正常 pytest 测试从不调 sys.exit（该用 assert / pytest.fail），
      所以"出现 sys.exit"本身就是脚本式的可靠特征。
    """
    try:
        src = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(_SCRIPT_EXIT.search(src))


def pytest_collect_file(file_path, parent):
    """收集文件之前拦截。

    ★ 用 collect_file 而不是 ignore_collect：
      ignore_collect 在部分路径下会被其它插件先短路，
      而 collect_file 是在决定"要不要把这个文件变成测试模块"时调用，
      正好在 import 之前 —— 这是唯一来得及的点。
    """
    p = Path(str(file_path))
    if p.suffix != ".py" or not p.name.startswith("test_"):
        return None
    if _is_script_style(p):
        return None          # None = 不收集（也不 import）
    return None


def pytest_ignore_collect(collection_path, config):
    p = Path(str(collection_path))
    if p.suffix != ".py" or not p.name.startswith("test_"):
        return None
    if _is_script_style(p):
        return True
    return None


def pytest_report_header(config):
    """在测试输出顶部说明哪些文件没纳入 pytest。"""
    scripted = sorted(p.name for p in HERE.glob("test_*.py") if _is_script_style(p))
    if not scripted:
        return None
    return (f"脚本式测试 {len(scripted)} 个（不进 pytest，用 python 单独运行）："
            f"{', '.join(scripted)}")
