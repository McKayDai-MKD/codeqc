# Issue 标签约定

建仓库后在 Settings → Labels 里按这张表建。**没建的标签，模板里的 `labels:` 会自动失效**（GitHub 不报错，只是不生效）。

| 标签 | 颜色 | 含义 | 谁会看 |
|---|---|---|---|
| `sample-image` | `#3ddc97` 绿 | 真实工况样图 | 用于定「清晰度判定」阈值 |
| `bug` | `#ff8c42` 橙 | 代码缺陷 | 优先修 |
| `field-report` | `#4a9eff` 蓝 | 现场经验分享 | 转成文档或代码判断 |
| `needs-triage` | `#8b9aac` 灰 | 新提交，未分类 | 每一条都过一遍 |
| `not-a-bug` | `#5a6878` 灰 | 属于已知限制 | 指向 CAPABILITY-GAPS |
| `wontfix` | `#5a6878` 灰 | 明确不做 | 说明理由后关闭 |

## 为什么只有六个标签

标签一多就没人维护了。这六个覆盖了全部实际场景：

- 三个来源标签（`sample-image` / `bug` / `field-report`）—— 对应三个 Issue 模板
- 一个入口标签（`needs-triage`）—— 新东西先进这里
- 两个出口标签（`not-a-bug` / `wontfix`）—— 关闭时必须选一个，不留"关了不知道为什么"

**不需要** `priority` / `size` / `area/*` 这类。一个人维护的项目，加了也不会去填。
