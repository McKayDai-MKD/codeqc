"""部署配置校验：Docker 起来之前就要发现配置错误。

## 为什么要有这个

Docker 配置错误的代价特别高：
- 现场装到一半失败，人已经到客户那里了
- 容器起来又立刻退出，日志只有一行看不懂的错
- healthcheck 写错 → 容器永远 unhealthy → 编排一直不送流量

这些**都能在 CI 里静态查出来**，不用等现场。

这个文件查四类：
1. compose 语法 + 服务完整性
2. 引用的**命令和端点是否真的存在**（最容易漏）
3. 现场部署必配项（日志限大小、数据落宿主卷、健康检查）
4. Dockerfile 的关键约定（exec 形式 CMD、非 root）
"""

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).parent.parent


@pytest.fixture(scope="module")
def compose():
    p = ROOT / "docker-compose.yml"
    assert p.exists(), "缺 docker-compose.yml"
    return yaml.safe_load(p.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def dockerfile():
    p = ROOT / "Dockerfile"
    assert p.exists(), "缺 Dockerfile"
    return p.read_text(encoding="utf-8")


# ══ 一、结构完整性 ══════════════════════════════════════
def test_services_present(compose):
    svcs = compose["services"]
    for s in ("codeqc", "agent", "mysql", "redis"):
        assert s in svcs, f"缺服务 {s}"


def test_no_deprecated_version_field(compose):
    """Compose V2 已废弃 version 字段，留着会有警告。"""
    assert "version" not in compose


def test_mysql_waits_for_healthy(compose):
    """★ codeqc 必须等 mysql 真的健康。

    depends_on 默认只等"容器启动"，而 MySQL 启动 2 秒、
    能接受连接要 10–20 秒。不等健康 → 重启后 codeqc 连不上然后自杀。
    """
    dep = compose["services"]["codeqc"]["depends_on"]
    assert isinstance(dep, dict), "depends_on 必须是带 condition 的形式"
    assert dep["mysql"]["condition"] == "service_healthy"
    assert dep["redis"]["condition"] == "service_healthy"


# ══ 二、引用的命令和端点必须真的存在 ══════════════════
def test_agent_module_is_executable():
    """★ compose 里写的 agent 启动命令必须能跑。

    实测踩到：写了 `python -m codeqc.agent.server`，
    但没确认它有 __main__ 块 —— 容器会立刻退出。
    """
    import importlib.util
    spec = importlib.util.find_spec("codeqc.agent.server")
    assert spec is not None, "模块不存在"
    src = Path(spec.origin).read_text(encoding="utf-8")
    assert '__name__ == "__main__"' in src, "没有 __main__ 块，-m 执行不会做任何事"


def test_cli_serve_command_exists():
    """★ compose 的 CMD 用 `codeqc.cli serve`，这个子命令必须存在。"""
    from codeqc.cli import main  # noqa: F401
    src = (ROOT / "src" / "codeqc" / "cli.py").read_text(encoding="utf-8")
    assert 'add_parser("serve"' in src, "cli 没有 serve 子命令，容器起不来"


def test_healthz_endpoint_exists():
    """★ healthcheck 探的 /healthz 必须真的存在。

    不存在的话容器永远 unhealthy，编排不会送流量 ——
    看起来"起来了"，实际用不了。
    """
    src = (ROOT / "src" / "codeqc" / "engine" / "ui_server.py").read_text(
        encoding="utf-8")
    assert '"/healthz"' in src, "没有 /healthz 路由"


def test_readiness_endpoint_exists():
    """就绪探针要和存活探针分开 —— 活着 ≠ 能干。"""
    src = (ROOT / "src" / "codeqc" / "engine" / "ui_server.py").read_text(
        encoding="utf-8")
    assert '"/api/readiness"' in src


# ══ 三、现场部署必配项 ════════════════════════════════
def test_all_services_have_log_limits(compose):
    """★ 日志必须限大小。

    工控机 eMMC 32GB。不限大小，崩一次刷几十 MB，
    一周写满 → MySQL 写不进 → 整系统挂。
    这是现场最常见的死法。
    """
    for name, svc in compose["services"].items():
        log = svc.get("logging")
        assert log, f"{name} 没配 logging"
        opts = log.get("options") or {}
        assert "max-size" in opts, f"{name} 日志没限大小"
        assert "max-file" in opts, f"{name} 日志没限文件数"


def test_data_volumes_are_host_bind(compose):
    """★ 数据必须落宿主目录。

    落容器内 = 升级镜像删容器时，客户三个月记录全没。
    """
    for name in ("codeqc", "mysql", "redis"):
        vols = compose["services"][name].get("volumes") or []
        assert any("./data" in str(v) for v in vols), \
            f"{name} 的数据没落到宿主 ./data"


def test_mysql_flush_safe_for_power_loss(compose):
    """★ InnoDB 必须每次提交刷盘。

    工控机断电是常态。为了性能改成 2，
    断电就丢掉最后几秒的事务 —— 那是客户的生产记录。
    """
    cmd = " ".join(compose["services"]["mysql"]["command"])
    assert "innodb-flush-log-at-trx-commit=1" in cmd, "断电会丢数据"


def test_memory_limits_set(compose):
    """工控机内存有限，每个服务都要限。"""
    for name, svc in compose["services"].items():
        lim = (svc.get("deploy") or {}).get("resources", {}).get("limits")
        assert lim and lim.get("memory"), f"{name} 没限内存"


def test_secrets_not_hardcoded(compose):
    """★ 密码不能写死在 compose 里。

    写死会进 git，客户现场所有人都能看到 root 密码。
    """
    txt = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for line in txt.splitlines():
        if "PASSWORD:" in line or "_PASS:" in line:
            assert "${" in line, f"密码可能是硬编码：{line.strip()}"


def test_agent_is_separate_container(compose):
    """★ 守护进程必须独立容器。

    打进主程序容器的话，主程序崩了容器就重启，
    守护逻辑没机会执行 —— 守护白设计。
    """
    assert "agent" in compose["services"]
    assert compose["services"]["agent"] is not compose["services"]["codeqc"]


# ══ 四、Dockerfile 关键约定 ═══════════════════════════
def test_cmd_uses_exec_form(dockerfile):
    """★ CMD 必须是 exec 形式（JSON 数组）。

    shell 形式会让 python 变成 shell 的子进程，
    docker stop 的 SIGTERM 到不了 python → 等 10 秒后 SIGKILL
    → 队列里没写完的件全丢。
    """
    m = re.search(r'^CMD\s+(\[.*\])', dockerfile, re.M)
    assert m, "CMD 不是 exec 形式"
    assert "python" in m.group(1).lower()


def test_runs_as_non_root(dockerfile):
    """不能以 root 运行（挂载目录被程序写坏的风险）。"""
    assert "USER codeqc" in dockerfile


def test_has_healthcheck(dockerfile):
    assert "HEALTHCHECK" in dockerfile


def test_ocr_is_separate_stage(dockerfile):
    """OCR 依赖 2GB+，必须能分开构建。

    很多客户只用条码，不该被迫拉 2GB 镜像。
    """
    assert "FROM base AS with-ocr" in dockerfile


def test_libgl_installed(dockerfile):
    """★ 必须装 libgl1。

    不装的话 opencv 在 import 时报
    "libGL.so.1: cannot open shared object file"，
    这个错看起来像 Python 问题，实际是系统库缺失，很多人查很久。
    """
    assert "libgl1" in dockerfile


# ══ 五、MySQL 初始化脚本 ═══════════════════════════════
def test_mysql_init_schema_exists():
    p = ROOT / "deploy" / "mysql-init" / "01-schema.sql"
    assert p.exists(), "缺 MySQL 初始化脚本"
    sql = p.read_text(encoding="utf-8")
    for tbl in ("judge_log", "stat_hourly", "mes_outbox"):
        assert tbl in sql, f"初始化脚本里缺表 {tbl}"
    assert "AUTO_INCREMENT" in sql, "自增主键没改成 MySQL 语法"
    # ★ 只看非注释行：文件头有段"SQLite → MySQL 对照"说明，
    #   里面会提到 AUTOINCREMENT。整文本搜会误判（第一版就这么错了）。
    code_lines = [
        ln for ln in sql.splitlines()
        if ln.strip() and not ln.strip().startswith("--")
    ]
    code = "\n".join(code_lines)
    assert "AUTOINCREMENT" not in code, "还留着 SQLite 的自增语法"


def test_mysql_init_uses_json_type():
    """指标快照用 JSON 类型，不塞 TEXT。

    MySQL 8 的 JSON 有校验 + 可以建函数索引，TEXT 什么都没有。
    """
    sql = (ROOT / "deploy" / "mysql-init" / "01-schema.sql").read_text(
        encoding="utf-8")
    assert "metrics_json JSON" in sql


def test_mysql_init_columns_match_schema():
    """★ init SQL 的列必须与 schema.py 逐列一致（后者是唯一真相源）。

    2026-12-13 真机验收踩到的坑：schema.py 加了 device_id，init SQL 没跟。
    首次建库建出旧结构，后果有两个，都很隐蔽：
      1. 应用层 INSERT 带 device_id → 报 unknown column
      2. 唯一索引不带 device_id → 两工位同小时同配方互相覆盖，
         汇总少一半但不报错，看起来一切正常
    只靠人记得同步是靠不住的，这里用生成器结果逐列比对。
    """
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from codeqc.capabilities import schema  # noqa: E402

    sql = (ROOT / "deploy" / "mysql-init" / "01-schema.sql").read_text(
        encoding="utf-8")
    for table in ("judge_log", "stat_hourly", "mes_outbox"):
        m = re.search(
            rf"CREATE TABLE IF NOT EXISTS {table}\s*\((.*?)\)\s*ENGINE",
            sql, re.S)
        assert m, f"init SQL 找不到 {table} 的建表语句"
        cols = []
        for line in m.group(1).splitlines():
            line = line.strip()
            if (not line or line.startswith("--")
                    or re.match(r"(INDEX|PRIMARY|UNIQUE|KEY|CONSTRAINT)\b", line)):
                continue
            cm = re.match(r"([a-z_][a-z0-9_]*)\s+[A-Z]", line)
            if cm:
                cols.append(cm.group(1))
        expected = schema.column_names(table)
        assert cols == expected, (
            f"{table} 列不一致：init={cols} / schema={expected}。"
            "请改 schema.py 后重新生成 init SQL（见文件头注释）")


def test_mysql_init_unique_index_has_device():
    """★ stat_hourly 的唯一索引必须带 device_id。

    不带的话两个工位在同一小时、同一配方的记录会互相覆盖 ——
    汇总数字少一半，而且不报错，是最难查的一类 bug。
    """
    sql = (ROOT / "deploy" / "mysql-init" / "01-schema.sql").read_text(
        encoding="utf-8")
    m = re.search(r"CREATE UNIQUE INDEX uniq_stat ON stat_hourly\(([^)]+)\)", sql)
    assert m, "缺 uniq_stat 唯一索引"
    idx_cols = [c.strip() for c in m.group(1).split(",")]
    assert idx_cols[0] == "device_id", (
        f"uniq_stat 首列必须是 device_id，实际是 {idx_cols}")


# ══ 六、构建上下文排除 ═════════════════════════════════
def test_dockerignore_excludes_venv():
    """★ .venv 必须排除。

    实测 .venv-q 有 215MB。不排除的话 `COPY src` 会把它带进镜像，
    构建慢几十秒、镜像大几百 MB，而客户现场可能是慢网络拉镜像。
    """
    p = ROOT / ".dockerignore"
    assert p.exists(), "缺 .dockerignore"
    txt = p.read_text(encoding="utf-8")
    assert ".venv" in txt, "没排除虚拟环境"


def test_dockerignore_keeps_examples():
    """★ examples/ 不能被整个排除。

    README 的「5 分钟验证」和 `codeqc quality` 都要用 examples 里的样图。
    排除了等于把首次体验砍掉 —— 这正是"看着能跑实际跑不了"的典型。

    （实测踩到：第一版写了 examples/ 排除，后来才发现示例图没了）
    """
    txt = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    active = [ln.strip() for ln in txt.splitlines()
              if ln.strip() and not ln.strip().startswith("#")]
    assert "examples/" not in active and "examples" not in active, (
        "examples/ 被排除了，quality 命令的示例图会缺失")


def test_dockerignore_excludes_runtime_data():
    """运行时数据不能进镜像（会覆盖客户已有数据）。"""
    txt = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    for pat in ("logs/", "*.db"):
        assert pat in txt, f"没排除 {pat}"


# ══ 七、上位机服务（L2）════════════════════════════════
def test_supervisor_uses_profile(compose):
    """★ 上位机必须用 profile 开关。

    单工位（L1）装它没意义，还会多占一个端口。
    默认不启动，多工位时才 --profile supervisor up。
    """
    sv = compose["services"]["supervisor"]
    assert sv.get("profiles") == ["supervisor"]


def test_supervisor_does_not_depend_on_codeqc(compose):
    """★ 上位机不能依赖本机检测程序。

    它是给**远端**工控机用的。如果 depends_on: codeqc，
    本机检测挂的时候上位机也会被拖住 —— 那是错误的耦合。
    """
    dep = compose["services"]["supervisor"].get("depends_on", {})
    names = list(dep) if isinstance(dep, dict) else dep
    assert "codeqc" not in names, f"上位机不该依赖 codeqc：{names}"


def test_supervisor_no_missing_volume(compose):
    """★ 不能挂不存在的外部文件。

    实测踩到：写了 ./deploy/supervisor-devices.txt 但文件不存在，
    docker compose up 直接报错起不来。
    设备列表改用环境变量（compose 的惯例做法）。
    """
    vols = compose["services"]["supervisor"].get("volumes") or []
    for v in vols:
        src = str(v).split(":")[0]
        if not src.startswith("./"):
            continue
        rel = src[2:]
        # ★ data/ 下的是运行时目录，安装时由 mkdir 创建，仓库里本来就不该有。
        #   真正的坑是挂一个"仓库里该有但没有"的文件（如 deploy/xxx.txt）。
        if rel.startswith("data/"):
            continue
        p = ROOT / rel
        assert p.exists(), f"挂载源不存在，compose 会起不来：{src}"


def test_supervisor_devices_via_env(compose):
    """设备列表走环境变量，不走外部文件。"""
    env = compose["services"]["supervisor"]["environment"]
    assert "SUPERVISOR_DEVICES" in env
