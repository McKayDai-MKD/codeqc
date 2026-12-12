"""部署档位：让开源用户自己判断该用哪一档。

## 为什么开源项目必须有这个

闭源交付时，"部署方式"由我们定，客户照着做。
开源之后，情况完全不同：

- 有人在一台笔记本上试用（10 分钟，不能让他装 MySQL）
- 有人给一个工位装（要能断电自恢复）
- 有人给 20 个工位装（要汇总看板）
- 有人在全内网环境装（不能联网拉镜像）

**如果只有一种部署方式，其中三类人会卡住。**

所以这里定义 5 档，每档明确回答三个问题：
1. 我需要装什么
2. 我牺牲了什么
3. 我什么时候该升级到下一档

## 关键设计：低档必须能无损升级到高档

- L0 用的是 SQLite → L1 换 MySQL，**数据要能迁过去**
- L1 用的表结构 → L2 加 device_id，**老数据要能兼容**

这两条如果一开始不想清楚，用户升到一半就卡住了，
最后只能重装 —— 开源项目里这意味着**用户直接放弃**。

## ★ 最重要的取舍：L0 不能被 L1 拖累

L0（试用）的用户只想 10 分钟看到东西。
如果为了"架构统一"强制他装 MySQL + Redis + Docker，
他会在第一步就关掉页面。

**所以 L0 必须能纯 pip install 跑起来**，
数据库用 SQLite，缓存用 NullCache（已有实现），
不需要任何外部服务。

这不是"简化版"，是"同样的代码用最小配置跑"。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Profile:
    """一个部署档位。"""

    key: str
    name: str
    who: str                  # 谁会用
    requires: list[str]       # 需要装什么
    gives: list[str]          # 能得到什么
    sacrifices: list[str]     # 牺牲什么
    upgrade_when: str         # 什么时候该升到下一档
    db: str = "sqlite"
    cache: str = "none"
    compose: bool = False

    def to_dict(self) -> dict:
        return {
            "key": self.key, "name": self.name, "who": self.who,
            "requires": self.requires, "gives": self.gives,
            "sacrifices": self.sacrifices,
            "upgrade_when": self.upgrade_when,
            "db": self.db, "cache": self.cache, "compose": self.compose,
        }


PROFILES: dict[str, Profile] = {
    "l0": Profile(
        key="l0", name="L0 试用 / 单机验证",
        who="想先看看效果的人、开发者、做 POC",
        requires=["Python 3.9+", "pip install -e ."],
        gives=["完整检测链路", "质量体检单", "单机界面", "SQLite 存数据"],
        sacrifices=[
            "没有 MySQL（数据在一张文件里）",
            "没有 Redis（界面每次查库，单人的话感觉不出来）",
            "没有 Docker（直接跑进程）",
        ],
        upgrade_when="要接真产线、要求断电自恢复时 → L1",
        db="sqlite", cache="none", compose=False,
    ),
    "l1": Profile(
        key="l1", name="L1 单工位生产",
        who="一个工位、一条产线、要长期无人值守",
        requires=["Docker + Compose", "Ubuntu 22.04（推荐）", "8 核 8 G"],
        gives=[
            "断电自恢复（restart + healthcheck）",
            "MySQL 持久化 + 备份",
            "Redis 缓存",
            "守护进程独立容器（主程序崩了能救）",
            "MES 上报 + 欠账补传",
        ],
        sacrifices=[
            "没有多工位汇总（要看别的工位得开另一个浏览器标签）",
            "没有集中管理后台",
        ],
        upgrade_when="工位数 ≥ 2，或老板要看全厂时 → L2",
        db="mysql", cache="redis", compose=True,
    ),
    "l2": Profile(
        key="l2", name="L2 多工位汇总",
        who="多条产线 / 多个工位，要一个看板看全厂",
        requires=["L1 的所有东西", "一台上位机（可跑在同一台）"],
        gives=[
            "上位机看板：全厂一屏",
            "按设备维度汇总（产量/不良率/停机）",
            "跨工位对比",
            "集中告警",
        ],
        sacrifices=[
            "上位机本身是单点（但它挂了不影响产线检测）",
            "跨工位只汇总数字，不看单件细节",
        ],
        upgrade_when="跨车间 / 跨网段，或要分厂级、车间级两层看 → L3",
        db="mysql", cache="redis", compose=True,
    ),
    "l3": Profile(
        key="l3", name="L3 多车间分层",
        who="大厂：多个车间、多个厂区",
        requires=["L2 的所有东西", "分层部署（车间级 + 厂级）"],
        gives=[
            "车间级上位机汇总本车间",
            "厂级上位机汇总各车间",
            "分级告警（班组 → 车间 → 厂部）",
        ],
        sacrifices=[
            "部署复杂，需要专职运维",
            "跨层延迟（厂级看到的是分钟前的数据）",
        ],
        upgrade_when="已经到这档，再往上就是 MES/ERP 集成，不是本项目职责",
        db="mysql", cache="redis", compose=True,
    ),
    "l4": Profile(
        key="l4", name="L4 全离线私有化",
        who="客户内网禁外网（军工、部分药企、老国企）",
        requires=["离线镜像包（tar）", "离线依赖（wheel 目录）"],
        gives=["完全离线安装", "离线升级（U 盘拷贝）"],
        sacrifices=[
            "拿不到在线更新",
            "镜像包体积大（含 OCR 时 2G+）",
        ],
        upgrade_when="客户开放外网时可以用在线方案，省事",
        db="mysql", cache="redis", compose=True,
    ),
}


def get_profile(key: str) -> Profile:
    k = (key or "l0").strip().lower()
    if k not in PROFILES:
        raise KeyError(
            f"未知部署档位「{key}」。可选：{', '.join(PROFILES)}")
    return PROFILES[k]


def suggest(devices: int = 1, offline: bool = False,
            single_machine: bool = True) -> Profile:
    """按条件推荐档位。给 README 和 CLI 用。"""
    if offline:
        return PROFILES["l4"]
    if devices <= 1:
        return PROFILES["l0"] if single_machine else PROFILES["l1"]
    if devices <= 20:
        return PROFILES["l2"]
    return PROFILES["l3"]


def env_for_profile(profile: Profile) -> dict[str, str]:
    """生成该档位需要的环境变量。

    ★ 这是"同一份代码，不同配置"落到实处的地方：
      不需要为每档维护一套代码，只需要一套环境变量。
    """
    env = {
        "CODEQC_DB": profile.db,
        "CODEQC_CACHE": profile.cache,
    }
    if profile.db == "mysql":
        env.update({
            "CODEQC_DB_HOST": "mysql",
            "CODEQC_DB_PORT": "3306",
            "CODEQC_DB_NAME": "codeqc",
        })
    if profile.cache == "redis":
        env.update({
            "CODEQC_REDIS_HOST": "redis",
            "CODEQC_REDIS_PORT": "6379",
        })
    return env


def format_table() -> str:
    """给人看的档位对照表。"""
    lines = []
    lines.append(f"{'档位':<22}{'需要装':<30}{'牺牲':<28}升级时机")
    lines.append("-" * 108)
    for p in PROFILES.values():
        req = p.requires[0] if p.requires else "-"
        sac = p.sacrifices[0] if p.sacrifices else "-"
        lines.append(f"{p.name:<22}{req:<30}{sac:<28}{p.upgrade_when}")
    return "\n".join(lines)
