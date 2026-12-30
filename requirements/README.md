# 运行环境依赖清单

仓库里原来没有任何依赖声明：每个模块各自 import，靠「谁在跑就装什么」的口头约定。这份清单把依赖钉死，换机器不用再问人。

## 安装

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements/dev.txt
```

## 用哪份

| 文件 | 覆盖的模块 |
| --- | --- |
| `dev.txt` | 所有测试用的公共依赖（pytest） |

依赖是「下限」而不是「锁死」：上游发大版本通常不破坏这里的用法，真出事了再在这里钉死具体版本。
