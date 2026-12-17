# capabilities/ — 平台能力声明

一个平台一份 TOML：`channels.toml`、`bilibili.toml`。这是契约层的数据文件，`pyv` 只**读**它，不 import 任何包。

- `[limits]` 段：标题/简介/标签等文本限额、视频时长与编码门槛——adapter 不自己抄一份数字，预检与文案校验都从这里拿。
- 顶层 `automation`：发布档位（`manual` / `api_publish`）。升档只改这一行，改完 TOML 快照跟着变——写死的话那是静默的假话。

新增平台时在这里登记它的门槛，再让 adapter 的代码引用它；限额数字与代码里出现第二份拷贝就是漂移的开始。
