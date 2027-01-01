---
description: "一条 Ceph 消息从 send 到对端 handler 经过哪些层？按 v22 源码拆开：帧格式、类型编号与注册、encode/decode 虚函数、收发路径、Dispatcher 与 DispatchQueue 的分工、CephX 与压缩，以及一条 MOSDOp 的完整调用链。"
---

# Messenger：消息怎么在机器之间跑

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：拆开 v22 里一条消息从 `send` 到对端 handler 的完整路径，覆盖帧格式、类型注册、编解码、收发路径、派发分工、CephX、线上压缩，以及动手章节的命令、断点表与测试文件。 | 2026-12-01 |

> 上一章讲的是 RADOS 对象的语义：一个对象由哪几部分组成、每部分落在哪。
> 这一章往回退一层，问一个更靠近硬件的问题：
>
> **一条消息从 `send` 到对端的 handler，中间到底经过哪些层、哪些类、哪些函数？**
>
> 这个问题看着机械，实际很难答准。Ceph 自己写了一套消息中间件（Messenger），
> 它同时要满足三组互相拉扯的要求：
>
> - 要快。OSD 每秒能处理上万条消息，多一层拷贝就是多一倍的内存带宽。
> - 要能限流。客户端连得太猛，OSD 得能把他挡在外面，而不是被打死。
> - 还要兼容。线上跑的机器可能有老版本，帧格式不能随便改。
>
> 这些要求在 v22 里被拆进了好几层：`Messenger` 管策略，`Connection` 管会话，
> `Protocol` 管报文格式，`Dispatcher` 管谁能处理，`DispatchQueue` 管排队和线程。
>
> 读完你应该能回答：
> 1. 一条消息在线上长什么样？msgr1 和 msgr2 的帧结构差在哪？消息类型编号由谁登记？
> 2. 一个类型号怎么变成一个 C++ 对象？`Message` 的编解码为什么做成纯虚函数？
> 3. 客户端调 `send` 之后消息在哪些队列里排过队？收到字节之后组帧是怎么做的？`Dispatcher` 和 `DispatchQueue` 分别归谁？
> 4. CephX 认证和线上压缩各发生在哪一步？一条 `MOSDOp` 从 `Objecter` 到 OSD 的 handler 完整经过哪些函数？

本文所有行号基于 `/work/cwork/ceph`（`v22.0.0` 标签，
commit `90b50e9b879`，2026-10-28）。
所有 `文件:行号` 都是在这一棵树上 grep / sed 出来的；
凡是本树里不存在的符号（例如某些老文章提到的 `ceph_msg_type`），
正文会明确写出来，并收进末尾的 v22 对照表。

## 9.1 先看全景

一条消息在 Ceph 里的旅程，可以粗分成三段：**编码上线**、**收线解码**、**派发到人**。
下面这两张图只画主干，细节留给后面每一节。

```mermaid
flowchart TB
  A[调用方构造消息] --> B[Messenger::send_to]
  B --> C[Connection::send_message]
  C --> D[Protocol 入优先级队列]
  D --> E[write_event 组帧]
  E --> F[socket 写出]
```

```mermaid
flowchart TB
  G[对端 socket 读入] --> H[Protocol 组帧解码]
  H --> I[DispatchQueue 排队或快派]
  I --> J[Dispatcher 交给处理器]
```

三条关键点：

1. **线上格式和对象格式是两回事。** 进程里的一条消息是 `Message` 对象
   （`src/msg/Message.h:Message`），线上是一条字节流。两者之间的转换由
   `Message::encode`（`src/msg/Message.cc:encode`）和 `decode_message`
   （`src/msg/Message.cc:decode_message`）这对函数负责，往返一次就是「对象 → 字节 → 对象」。

2. **派发不是一步完成的，中间有一个线程队列。** 收到消息的 I/O 线程不直接
   调 handler，它把消息交给 `DispatchQueue`（`src/msg/DispatchQueue.h:DispatchQueue`），
   由 `ms_dispatch` 线程取出，再按优先级顺序问遍所有 `Dispatcher`。

3. **v22 里没有名为 `Messenger::send` 的函数。** 对外入口叫 `send_to`
   （`src/msg/Messenger.h:Messenger`），它既管「发给谁」，也管「先建立连接」。

## 9.2 一条消息在线上长什么样

### 9.2.1 msgr1 的帧：tag + header + payload + footer

msgr1（老协议，`ProtocolV1`）在线上是这样排的：

```text
+--------+--------+----------------+-----------------+---------+
| tag(1) | header | front|middle|data| footer   |
+--------+--------+----------------+-----------------+---------+
   7=MSG   固定长    变长三段        定长
```

头部结构体定义在 `src/include/msgr.h:ceph_msg_header`，叫 `ceph_msg_header`。
字段逐个说：

| 字段 | 类型 | 位置 | 含义 |
| --- | --- | --- | --- |
| `seq` | `__le64` | `msgr.h:seq` | 会话内单调递增的消息序号，用来去重和丢旧包 |
| `tid` | `__le64` | 同上 | 事务 id，OSD 靠它把回复对回原请求 |
| `type` | `__le16` | 同上 | 消息类型号，见 9.3 |
| `priority` | `__le16` | `msgr.h:priority` | 优先级，值越大越优先 |
| `version` | `__le16` | 同上 | 消息编码版本 |
| `front_len` | `__le32` | `msgr.h:front_len` | front 段字节数 |
| `middle_len` | `__le32` | `msgr.h:middle_len` | middle 段字节数 |
| `data_len` | `__le32` | `msgr.h:data_len` | data 段字节数 |
| `data_off` | `__le16` | `msgr.h:data_off` | data 段在内存中的页对齐偏移 |
| `src` | `ceph_entity_name` | `msgr.h:src` | 发送方身份（类型 + 编号） |
| `compat_version` | `__le16` | `msgr.h:compat_version` | 最老能解码这条消息的版本 |
| `crc` | `__le32` | `msgr.h:crc` | 头部 CRC32C |

头部长度由 `sizeof(ceph_msg_header)` 决定，是编译期常量，两端一致。

帧的开头还有一个 **tag**，占 1 字节，定义在 `src/include/msgr.h:CEPH_MSGR_TAG_READY`。
常用的几个：

| tag | 值 | 位置 | 用途 |
| --- | --- | --- | --- |
| `CEPH_MSGR_TAG_READY` | 1 | `msgr.h:CEPH_MSGR_TAG_READY` | 一端就绪 |
| `CEPH_MSGR_TAG_MSG` | 7 | `msgr.h:CEPH_MSGR_TAG_MSG` | 后面跟一条完整消息 |
| `CEPH_MSGR_TAG_ACK` | 8 | `msgr.h:features` | 后面跟一个 `__le64` 序号，表示已收到哪条 |
| `CEPH_MSGR_TAG_CHALLENGE_AUTHORIZER` | 16 | `msgr.h:CEPH_MSGR_TAG_CHALLENGE_AUTHORIZER` | msgr1 的 CephX 挑战 |

尾部是 `ceph_msg_footer`（`src/include/msgr.h:ceph_msg_footer`），定长：

| 字段 | 位置 | 含义 |
| --- | --- | --- |
| `front_crc` / `middle_crc` / `data_crc` | `msgr.h:data_crc` | 三段各自的 CRC32C |
| `sig` | `msgr.h:sig` | 64 位数字签名，CephX 开了会话密钥才有 |
| `flags` | `msgr.h:flags` | 位标志，见下 |

`flags` 的三个取值在 `src/include/msgr.h:CEPH_MSG_FOOTER_COMPLETE`：

- `CEPH_MSG_FOOTER_COMPLETE (1<<0)`：消息完整，不是被截断的。
- `CEPH_MSG_FOOTER_NOCRC (1<<1)`：这条消息没有 data CRC。
- `CEPH_MSG_FOOTER_SIGNED (1<<2)`：这条消息带了签名。

老版本对端不认签名时，发送侧会退化成 `ceph_msg_footer_old`
（`src/include/msgr.h:ceph_msg_footer_old`），只带三个 CRC 和 flags，不带 `sig`。
判断走哪条路看 `connection->has_feature(CEPH_FEATURE_MSG_AUTH)`
（`ProtocolV1.cc:write_message`）。

### 9.2.2 msgr2 的帧：preamble + segment + epilogue

msgr2（`ProtocolV2`）换了一套帧结构，定义在
`src/msg/async/frames_v2.h`。它不再用「一个 tag + 一个固定头」，
而是把帧分成三块：

- **前导块（preamble）**：描述这一帧有几个 segment、每个多长。
- **段（segment）**：真正的内容，最多 4 段。
- **尾块（epilogue）**：CRC，以及加密时的附加信息。

段数上限写死在 `src/msg/async/frames_v2.h:MAX_NUM_SEGMENTS`：

```cpp
static constexpr std::size_t MAX_NUM_SEGMENTS = 4;
```

四个 segment 的语义在 `src/msg/async/frames_v2.h:preamble_block_t`：

| segment | 索引 | 位置 | 装什么 |
| --- | --- | --- | --- |
| `Msg::HEADER` | 0 | `frames_v2.h:Encode` | 消息头（msgr2 版） |
| `Msg::FRONT` | 1 | 同上 | front 段 |
| `Msg::MIDDLE` | 2 | 同上 | middle 段 |
| `Msg::DATA` | 3 | 同上 | data 段 |

前导块本身还可能分好几个 block，取决于段数。
`preamble_block_t` 在 `src/msg/async/frames_v2.h:preamble_block_t`，
里面 `segment_t segments[MAX_NUM_SEGMENTS]`（`frames_v2.h:segments`），
外加一组「前几段共用同一个 CRC」的复用标志。

msgr2 的头部是 `ceph_msg_header2`（`src/include/msgr.h:ceph_msg_header2`），
和 msgr1 相比有三处关键差异：

| 变化 | msgr1 | msgr2 | 位置 |
| --- | --- | --- | --- |
| 段长 | 头里有 `front_len`/`middle_len`/`data_len` | 头里没有，段长在 preamble 里 | `msgr.h:ceph_msg_header` vs `frames_v2.h:data_len` |
| 确认号 | 单独发 `CEPH_MSGR_TAG_ACK` | 头里带 `ack_seq` | `msgr.h:ack_seq` |
| 加密前导 | 无 | 头里有 `data_pre_padding_len` | `msgr.h:data_pre_padding_len` |

`ceph_msg_header2` 的完整字段：

| 字段 | 类型 | 位置 | 含义 |
| --- | --- | --- | --- |
| `seq` | `__le64` | `msgr.h:seq` | 会话内消息序号 |
| `tid` | `__le64` | 同上 | 事务 id |
| `type` | `__le16` | 同上 | 消息类型号 |
| `priority` | `__le16` | `msgr.h:priority` | 优先级 |
| `version` | `__le16` | `msgr.h:version` | 消息编码版本 |
| `data_pre_padding_len` | `__le32` | `msgr.h:data_pre_padding_len` | 加密时 data 段前的填充长度 |
| `data_off` | `__le16` | `msgr.h:data_off` | data 段页对齐偏移 |
| `ack_seq` | `__le64` | `msgr.h:ack_seq` | 已收到的对端消息序号 |
| `flags` | `__u8` | `msgr.h:flags` | 帧标志 |
| `compat_version` | `__le16` | `msgr.h:compat_version` | 最老能解码的版本 |

有意思的一点：msgr2 的头部**没有 `crc` 字段**。
CRC 挪到了尾块，尾块结构体在 `src/msg/async/frames_v2.h:epilogue_crc_rev0_block_t`。

CRC 数组长度是 `MAX_NUM_SEGMENTS`（`frames_v2.h:MAX_NUM_SEGMENTS`），
CRC 本身占 `FRAME_CRC_SIZE = 4` 字节（`src/msg/async/frames_v2.h:FRAME_CRC_SIZE`）。

还有一个细节：msgr2 里做加密时，对齐块大小是
`CRYPTO_BLOCK_SIZE = 16`（`src/msg/async/frames_v2.h:CRYPTO_BLOCK_SIZE`），
前导块和尾块都必须是它的整数倍——这由
`static_assert` 在 `preamble_block_t` 和 `epilogue_secure_rev0_block_t` 强制。

### 9.2.3 front / middle / data 三段

两种协议都把消息体切成三段，容器是 `ceph::buffer::list`。
这几个成员（连同 `header`、`footer`）在 `src/msg/Message.h:Message`：

```cpp
ceph_msg_header  header{};
ceph_msg_footer  footer{};
ceph::buffer::list payload;  // "front" unaligned blob
ceph::buffer::list middle;   // "middle" unaligned blob
ceph::buffer::list data;     // data payload (page-alignment preserved)
```

三段的分工：

| 段 | 对应成员 | 用途 | 访问器 |
| --- | --- | --- | --- |
| front | `payload` | 消息的元信息，一般是定长结构 | `get_payload()`（`Message.h:get_payload`） |
| middle | `middle` | 中间字段，位置依赖 front 的内容 | `get_middle()`（`Message.h:get_middle`） |
| data | `data` | 真正的数据块（写对象时的元数据或读回来的数据） | `get_data()`（`Message.h:get_data`） |

分三段不是为了好看。`data` 段单独存在的理由写在
`src/msg/Message.h:payload` 的注释里：它要保持**页对齐**。
这样零拷贝直接把这段映射给用户态缓冲区时，不用额外 memcpy。
`front` 和 `middle` 明确标注为 "unaligned blob"，不保证对齐。

写请求的实际用法可以看 `MOSDOp::encode_payload`
（`src/messages/MOSDOp.h:MOSDOp`）：操作码和目标放在 front，
真正要写的数据放在 data。

### 9.2.4 magic 和 version 各管什么

消息对象上有个 `magic` 字段（`src/msg/Message.h:magic`），
但它**不是线上帧的一部分**——它在 `Message::print`
（`src/msg/Message.h:print`）里被打出来，是给日志看的。
老文章说「每条消息有个 magic 用来校验」，在 v22 里不准确。

线上真正防错位的是 **CRC**：

- 头部 CRC 在写帧时算（`ProtocolV1::write_message` 的
  `m->calc_header_crc()`，`src/msg/async/ProtocolV1.cc:write_message`），
  读的时候先验（`src/msg/async/ProtocolV1.cc:handle_message_header`）。
- 三段 CRC 在 footer 里，收完整个消息一起验
  （`src/msg/Message.cc:encode`）。

CRC 开关是两项配置：`ms_crc_data`（`src/common/options/global.yaml.in`）
和 `ms_crc_header`（`src/common/options/global.yaml.in`），默认都开。

它们最终变成 `Messenger::crcflags`（`src/msg/Messenger.h:Messenger`），
由 `get_default_crc_flags` 从配置里读出来（`src/msg/Messenger.cc:get_default_crc_flags`）。

版本字段有两个，含义不同：

| 字段 | 位置 | 含义 |
| --- | --- | --- |
| `header.version` | `msgr.h:priority` | 这条消息**自己**的编码版本 |
| `header.compat_version` | `msgr.h:compat_version` | 最老的、还能解码这条消息的版本 |

`compat_version` 的作用是让老接收端知道「这条消息用了新字段，
但我读得懂哪些部分」。发送时如果编码器没显式设置，
`Message::encode` 会把它默认成 `version`（`src/msg/Message.cc:encode`）。

## 9.3 消息类型编号与注册

### 9.3.1 类型号定义在哪

消息类型号分两拨，来源完全不同。

**第一拨是 CephFS / RADOS 层的公开协议**，定义在
`src/include/ceph_fs.h:CEPH_MSG_SHUTDOWN`。这一组是跨模块的稳定契约：

| 常量 | 值 | 位置 | 含义 |
| --- | --- | --- | --- |
| `CEPH_MSG_SHUTDOWN` | 1 | `ceph_fs.h:CEPH_MSG_SHUTDOWN` | 关闭连接 |
| `CEPH_MSG_PING` | 2 | `ceph_fs.h:CEPH_MSG_PING` | 保活探测 |
| `CEPH_MSG_MON_MAP` | 4 | `ceph_fs.h:CEPH_MSG_MON_MAP` | MON 广播 osdmap |
| `CEPH_MSG_AUTH` | 17 | `ceph_fs.h:CEPH_MSG_AUTH` | 向 MON 申请认证票据 |
| `CEPH_MSG_MDS_MAP` | 21 | `ceph_fs.h:CEPH_MSG_MDS_MAP` | MDS map 分发 |
| `CEPH_MSG_CLIENT_SESSION` | 22 | `ceph_fs.h:CEPH_MSG_CLIENT_SESSION` | 客户端会话请求 |
| `CEPH_MSG_CLIENT_CAPS` | 0x310 | `ceph_fs.h:CEPH_MSG_CLIENT_CAPS` | 客户端能力协商 |
| `CEPH_MSG_OSD_MAP` | 41 | `ceph_fs.h:CEPH_MSG_OSD_MAP` | OSD map |
| `CEPH_MSG_OSD_OP` | 42 | `ceph_fs.h:CEPH_MSG_OSD_OP` | 读写等 OSD 操作 |
| `CEPH_MSG_OSD_OPREPLY` | 43 | `ceph_fs.h:CEPH_MSG_OSD_OPREPLY` | OSD 操作应答 |
| `CEPH_MSG_OSD_BACKOFF` | 61 | `ceph_fs.h:CEPH_MSG_OSD_BACKOFF` | OSD 让客户端退避 |

注意 `CEPH_MSG_CLIENT_CAPS` 是 `0x310`，不是 `0x16`。
这一段编号被 MON / OSD / MDS 一起用，所以留了大段空洞给新协议。

**第二拨是 Ceph 内部消息**，定义在 `src/msg/Message.h`。
这一组编号更密集，`src/msg/Message.h:MSG_MON_SCRUB` 里有 147 个 `MSG_*` 宏。
几个代表性的：

| 常量 | 位置 | 说明 |
| --- | --- | --- |
| `MSG_MON_COMMAND` | `Message.h:MSG_MON_COMMAND` | 发给 MON 的命令 |
| `MSG_MON_COMMAND_ACK` | `Message.h:MSG_MON_COMMAND_ACK` | MON 命令应答 |

其余内部消息大多定义在各自的头文件里，比如
`MSG_OSD_SCRUB2` 在 `src/messages/MOSDScrub2.h`，
`MSG_OSD_FORCE_RECOVERY` 在 `src/messages/MOSDForceRecovery.h`。
这类消息只在 Ceph 内部用，不对外承诺。

### 9.3.2 类型号怎么变成一个 C++ 对象

这里要纠正一个说法。**v22 里没有一个叫 `ceph_msg_type` 的注册表**。
我在整棵树上 grep 过，`ceph_msg_type` 这个符号在 `src/` 下不存在
（`git log --all -S "ceph_msg_type"` 翻遍历史
也只命中 2009 年 kclient 相关的无关提交）。

真实的机制是**一个 switch 语句**。

`decode_message` 是解码的入口，签名在 `src/msg/Message.cc:decode_message`：

```cpp
Message *decode_message(CephContext *cct, int crcflags,
                        ceph_msg_header& header, ceph_msg_footer& footer,
                        ceph::buffer::list& front, ceph::buffer::list& middle,
                        ceph::buffer::list& data, Message::ConnectionRef conn)
```

它先验 CRC（`src/msg/Message.cc:decode_message`），
然后进入一个巨大的 `switch (type)`。
每个 case 调 `make_message<T>()` 造出对应类型的对象。
比如 `MOSDOp` 那一条：

```cpp
case CEPH_MSG_OSD_OP:
  m = make_message<MOSDOp>();
  break;
```

在 `src/msg/Message.cc:decode_message`。

`make_message` 是 `ceph::` 命名空间里的辅助模板，
作用是「new 一个 `T` 并包成 `ref_t<Message>`」。
整个 switch 从 `src/msg/Message.cc:decode_message` 的开头一直排到接近函数末尾。

switch 末尾是兜底分支：

```cpp
default:
  ldout(cct, 0) << "can't decode unknown message type " << type ...
```

在 `src/msg/Message.cc:decode_message`。碰到不认识的类型号，
返回空指针，调用方（`ProtocolV1::handle_message_footer` 的
`src/msg/async/ProtocolV1.cc:handle_message_footer` 附近）会当成解码失败，触发 fault。

所以「类型注册表」在这棵树里的实际形态是：
**`src/msg/Message.cc` 里那个几百行的 switch**。
加一条新消息类型，要做两件事：

1. 在某个头文件里定义 `MSG_FOO` 常量。
2. 在 `decode_message` 的 switch 里加一个 `case`。

漏掉第 2 步的后果是：发得出去，收不回来。

### 9.3.3 `msg_types.cc` 是什么，不是什么

这里要专门纠一个常见的误会。

`src/msg/msg_types.h` / `.cc` 这两个文件，跟「消息类型」**毫无关系**。
它们讲的是**实体名字和地址**：

| 符号 | 位置 | 含义 |
| --- | --- | --- |
| `class entity_name_t` | `msg_types.h:entity_name_t` | 实体身份，如 `osd.3`、`client.12345` |
| `entity_name_t::parse` | `msg_types.cc:parse` | 从字符串解析实体名 |
| `entity_name_t::dump` | `msg_types.cc:dump` | 打印实体名 |
| `TYPE_LEGACY = 1` | `msg_types.h:TYPE_LEGACY` | v1 地址类型 |
| `TYPE_MSGR2 = 2` | `msg_types.h:TYPE_MSGR2` | v2 地址类型 |
| `TYPE_ANY = 3` | `msg_types.h:TYPE_ANY` | 不限 |
| `TYPE_DEFAULT = TYPE_MSGR2` | `msg_types.h:TYPE_DEFAULT` | 解析时的默认地址类型 |

`entity_addr_t::type_str()` 把类型翻译成字符串（`msg_types.h:type_str`），
返回的是 `"v1"` / `"v2"` / `"any"` / `"cidr"`，
这就是配置里写 `v2:ip:3300` 那种地址时 `v2` 前缀的来源。

`is_legacy()` / `is_msgr2()` / `is_any()` 三个判定在
`src/msg/msg_types.h:entity_addr_t`。

顺带说清 `src/msg/msg_fmt.h`：这个文件只有 26 行，
内容是给 `entity_name_t` 写的 fmtlib 格式化器
（`src/msg/msg_fmt.h:fmt`），用来把 `osd.3` 打印成字符串。
**它和帧格式没有任何关系**，尽管名字很像。

### 9.3.4 消息类的继承关系

每个具体的消息类都要实现三个纯虚函数（`src/msg/Message.h:Message`）：

```cpp
virtual void decode_payload() = 0;
virtual void encode_payload(uint64_t features) = 0;
virtual std::string_view get_type_name() const = 0;
```

所以「消息类型」在代码里对应的是**一个 C++ 类**，不是一个注册表条目。
继承链上还有一层 `MOSDFastDispatchOp`，
它加了两个和 OSD 相关的抽象：`get_map_epoch()` 和
`get_spg()`（`src/messages/MOSDFastDispatchOp.h:get_spg`）。

`MOSDOp` 就继承自它（`src/messages/MOSDOp.h:MOSDOp`），
构造时把类型号写死：

```cpp
MOSDFastDispatchOp(CEPH_MSG_OSD_OP, HEAD_VERSION, COMPAT_VERSION)
```

在 `src/messages/MOSDOp.h:MOSDOp`。`HEAD_VERSION` 是 9，
`COMPAT_VERSION` 是 3（`src/messages/MOSDOp.h:HEAD_VERSION`）。

`get_type_name()` 返回 `"osd_op"`（`src/messages/MOSDOp.h:MOSDOp`），
这个字符串会出现在日志里，`ms_dump_on_send` 打开时还会打 payload 的十六进制。

## 9.4 编码与解码：虚函数设计

### 9.4.1 为什么是三个纯虚函数

`Message` 是抽象基类，具体消息类负责三件事：

- `encode_payload(features)`：把自己的字段写进 `payload` / `middle` / `data`。
- `decode_payload()`：从这三段里把字段读回来。
- `get_type_name()`：给日志和 dump 用的名字。

**泛型部分全在基类**。基类负责 CRC、长度、头尾，
子类只管「我的字段怎么摆」。这样加一条新消息，
不用碰 `Message` 基类，也不用碰传输层。

`features` 参数是给「同一个语义在不同版本里编码不同」的场合用的。
比如 `MOSDOp::encode_payload` 会看 `features` 里有没有
`CEPH_FEATURE_MSG_DATA_PREPEND` 来决定数据要不要带前置长度
（`src/messages/MOSDOp.h:MOSDOp` 起的实现）。

### 9.4.2 `Message::encode` 的执行顺序

`Message::encode` 定义在 `src/msg/Message.cc:encode`，
签名在 `src/msg/Message.h:encode`：

```cpp
void encode(uint64_t features, int crcflags, bool skip_header_crc = false);
```

顺序是这样的：

| 步 | 做什么 | 位置 |
| --- | --- | --- |
| 1 | 如果 payload 是空的，喊一声子类去编码 | `Message.cc:encode` |
| 2 | 子类编码完，若 `compat_version` 还是 0，默认设成 `version` | 同上 |
| 3 | 若开了 `MSG_CRC_HEADER`，算 front/middle 的 CRC | 同上 |
| 4 | 把三段长度写回头：`front_len`/`middle_len`/`data_len` | 同上 |
| 5 | 若开了 `MSG_CRC_HEADER` 且没让跳过，算头部 CRC | 同上 |
| 6 | 打上 `CEPH_MSG_FOOTER_COMPLETE` 标志 | 同上 |
| 7 | 若开了 `MSG_CRC_DATA`，算 data 的 CRC | 同上 |

第 1 步的 `empty_payload()` 判定在 `src/msg/Message.h:empty_payload`：

```cpp
bool empty_payload() const { return payload.length() == 0; }
```

这意味着：**如果子类已经把 payload 填好了，基类不会重编码**。
这是「半编码」优化——`ProtocolV1::send_message` 会提前把消息编码好放进队列，
发送时再补上最新的 `seq` 和 CRC（`src/msg/async/ProtocolV1.cc:send_message`）。

这时候 payload 非空，`encode` 就会跳过重编码，
但第 3 到第 7 步照跑，所以 CRC 和长度仍然是新的。

`skip_header_crc` 参数也是为这个场景准备的：
提前编码时 `seq` 还没定，算了头部 CRC 也是白算，
所以先跳过，等到真正写帧时再算（`src/msg/async/ProtocolV1.cc:randomize_out_seq`）。

### 9.4.3 `decode_payload` 与「部分解码」

解码的流程在 `decode_message` 里：

| 步 | 做什么 | 位置 |
| --- | --- | --- |
| 1 | 验 front / middle / data 的 CRC | `Message.cc:decode_message` |
| 2 | `switch (type)` 造出对象 | 同上 起 |
| 3 | 检查版本兼容 | 同上 |
| 4 | 调 `m->decode_payload()` | 同上 |

第 3 步值得看一眼：版本不兼容时不会立刻放弃，
而是尝试降级解码。`Message.cc:decode_message` 附近的逻辑是
「如果 `header.version` 比 `compat_version` 新，
看看能不能只解码兼容部分」。

`MOSDOp` 的解码尤其复杂，因为它支持**部分解码**：
对象名在 front，键值在 data，很多字段只有真正要处理这条 op 时才需要。

`MOSDOp` 里有 `partial_decode_needed` 和 `final_decode_needed`
两个 `std::atomic<bool>`（`src/messages/MOSDOp.h:partial_decode_needed`），
注释说「解码只对 pipe reader 抓到的消息需要」
（就在这两个字段的声明里）。

`MOSDOp::decode_payload` 在 `src/messages/MOSDOp.h:decode_payload`，
`MOSDOp::encode_payload` 在 `src/messages/MOSDOp.h:encode_payload`。

### 9.4.4 对象 → 字节 → 对象，一次往返

把上面两节合起来，一次完整的往返是这样：

```text
发送方：
  MOSDOp 对象
    ↓ encode_payload(features)      ← 子类虚函数
  payload / middle / data 三段
    ↓ Message::encode               ← 基类补长度、CRC
  带 header 的 Message 对象
    ↓ Protocol::write_message       ← 加 tag、写帧
  socket 字节流

接收方：
  socket 字节流
    ↓ Protocol 组帧                  ← 切出 header/front/middle/data/footer
  Message::decode_message
    ↓ 验 CRC
    ↓ switch(type) → make_message<T>()
    ↓ decode_payload()              ← 子类虚函数
  T 对象
```

中间没有第三种表示形式。线上格式不是「另一种消息类」，
而是同一个 `Message` 对象的字节投影。

## 9.5 发送路径：从 `send_to` 到 socket

### 9.5.1 `Messenger` 这一层

v22 里没有 `Messenger::send`。对外的发送入口是 `send_to`，
声明在 `src/msg/Messenger.h:Messenger`：

```cpp
virtual int send_to(Message* m, int type, const entity_addrvec_t& addrs) = 0;
```

三个参数分别是：要发的消息、目标实体类型（`CEPH_ENTITY_TYPE_OSD` 之类）、
目标地址向量。`AsyncMessenger` 实现了它（`src/msg/async/AsyncMessenger.cc:send_to`）。

实现的关键在最后一行（`src/msg/async/AsyncMessenger.cc:send_to`）：

```cpp
connect_to(type, addrs, false)->send_message(m);
```

也就是说 `send_to` **不负责找已有连接**，它每次都调 `connect_to`，
由 `connect_to` 决定是复用还是新建。

`AsyncMessenger::connect_to` 在 `src/msg/async/AsyncMessenger.cc:connect_to`，
做三件事：

| 步 | 做什么 | 位置 |
| --- | --- | --- |
| 1 | 目标是自己就返回 `local_connection` | `AsyncMessenger.cc:connect_to` |
| 2 | `_filter_addrs` 过滤掉不支持的地址 | 同上 |
| 3 | `_lookup_conn` 查已有连接，没有就 `create_connect` | 同上 |

第 1 步的「本地连接」很有意思：进程内自己发给自己的消息，
走的是 `AsyncConnection` 的 `is_loopback` 分支
（`src/msg/async/AsyncConnection.cc:fault`），
根本不碰 socket，而是直接交给 `dispatch_queue->local_delivery`。

`Messenger` 基类还挂了几个和发送相关的成员：

| 成员 | 位置 | 作用 |
| --- | --- | --- |
| `crcflags` | `src/msg/Messenger.h:Messenger` | CRC 开关 |
| `auth_client` / `auth_server` | 同上 | 客户端与服务端认证 |
| `comp_registry` | 同上 | 压缩器注册表 |

`Messenger` 还有一层策略：`SimplePolicyMessenger`
（`src/msg/SimplePolicyMessenger.h:SimplePolicyMessenger`）持有 `policy_set`
（`src/msg/SimplePolicyMessenger.h:policy_set`），里面是每个实体类型一条 `Policy`。

`Policy` 的字段在 `src/msg/Policy.h:Policy`，包含 `lossy`、`server`、
`standby`、`resetcheck`，以及 `throttler_bytes` 和 `throttler_messages`
两个限流器。

**注意 `SimplePolicyMessenger` 里没有任何发送逻辑**，
它只提供 `get_policy(type)` 这样的查询
（`src/msg/SimplePolicyMessenger.h:SimplePolicyMessenger`）。

### 9.5.2 `Connection` 这一层

`Connection` 是抽象基类，`src/msg/Connection.h:lock`：

```cpp
struct Connection : public RefCountedObjectSafe {
```

它有两个发送入口：`send_message(Message*)`
（`src/msg/Connection.h:send_message`，裸指针，内部包成 `ref_t`）和
`send_message2(MessageRef&&)`（`src/msg/Connection.h:send_message2`，转移所有权）。

两者最后都调到纯虚函数 `send_msg`（`src/msg/Connection.h:send_msg`）：

```cpp
virtual int send_msg(MessageRef&& m) = 0;
```

`Connection` 用引用计数（`RefCountedObjectSafe`），
`ConnectionRef` 就是 `ceph::ref_t<Connection>`（`src/msg/Connection.h:Connection`）。

### 9.5.3 `AsyncConnection::send_msg`

`AsyncConnection` 在 `src/msg/async/AsyncConnection.h:AsyncConnection`，
`send_msg` 的实现是 `src/msg/async/AsyncConnection.cc:send_msg`。
它做几件事：

| 步 | 做什么 | 位置 |
| --- | --- | --- |
| 1 | 连接正在关就返回 `-ESHUTDOWN` | `AsyncConnection.cc:send_msg` |
| 2 | 黑洞连接（测试用）直接丢弃 | 同上 |
| 3 | 没设优先级就给个默认值 | 同上 |
| 4 | 把发送方身份写进 header | 同上 |
| 5 | 把 `this` 挂到消息的 `connection` 上 | 同上 |
| 6 | loopback 连接走本地投递 | `AsyncConnection.cc:_infer_target_addr` |
| 7 | 交给 `protocol->send_message` | `send_msg` |

第 4 步 `m->get_header().src = async_msgr->get_myname();`
（`src/msg/async/AsyncConnection.cc:send_msg`）值得记一下：
**发送方身份是发送时才填的**，不是构造消息时填的。
所以同一条 `Message` 对象发给不同目标，头部的 `src` 都是同一个自己。

第 5 步 `m->set_connection(this)`（`src/msg/async/AsyncConnection.cc:send_msg`）让 handler 后面能通过
`m->get_connection()` 拿回连接——回复消息要靠它走同一条连接回去。

第 7 步 `protocol->send_message(std::move(m))`（`src/msg/async/AsyncConnection.cc:send_msg`）把消息交给了协议层。

### 9.5.4 `Protocol` 这一层：优先级队列

`Protocol` 是 msgr1 / msgr2 的共同抽象基类，
`src/msg/async/Protocol.h:Protocol`。它的纯虚函数里有两个和发送直接相关
（`send_message` 与 `write_message`）：

```cpp
virtual void send_message(MessageRef&& m) = 0;
virtual void read_event() = 0;
virtual void write_event() = 0;
```

`ProtocolV1::send_message` 在 `src/msg/async/ProtocolV1.cc:send_message`。
它的核心是**按优先级分队列**：

```cpp
std::map<int, std::deque<out_q_entry_t>, std::greater<int>> out_q;
```

声明在 `src/msg/async/ProtocolV1.h:out_q`。
`std::greater<int>` 意味着**键从大到小排**，取值时先取最大的优先级。

入队这行在 `src/msg/async/ProtocolV1.cc:send_message`：

```cpp
out_q[m->get_priority()].emplace_back(out_q_entry_t{std::move(bl), std::move(m), is_prepared});
```

优先级常量定义在 `src/include/msgr.h:CEPH_MSG_PRIO_LOW`：

| 常量 | 值 |
| --- | --- |
| `CEPH_MSG_PRIO_LOW` | 64 |
| `CEPH_MSG_PRIO_DEFAULT` | 127 |
| `CEPH_MSG_PRIO_HIGH` | 196 |
| `CEPH_MSG_PRIO_HIGHEST` | 255 |

`out_q` 是「优先级 → 该优先级的消息队列」的映射，
同一优先级内部是 FIFO，不同优先级之间严格按值排序。
高优先级的消息会插到低优先级前面，即使低优先级排得更早。

`ProtocolV2` 的结构一样，只是队列叫 `out_queue`
（`src/msg/async/ProtocolV2.h:ProtFuncPtr`），入队在
`src/msg/async/ProtocolV2.cc:send_keepalive`。

### 9.5.5 触发写事件

入队之后不会立刻写 socket。`ProtocolV1::send_message` 的最后几行
（`src/msg/async/ProtocolV1.cc:send_message`）：

```cpp
if (can_write != WriteStatus::REPLACING && !write_in_progress) {
  write_in_progress = true;
  connection->center->dispatch_event_external(connection->write_handler);
}
```

`connection->center` 是 `EventCenter`，`AsyncConnection` 有一个
`EventCenter center` 成员（`src/msg/async/Stack.h:center`）。
`dispatch_event_external` 把 `write_handler` 投到事件循环里，
由 `write_event` 回调处理。

这一步是典型的**异步写入模型**：调用方只管入队，
真正的 socket 写发生在 I/O 线程上。
`write_in_progress` 标志保证同一时刻只有一个写事件在排队。

`ProtocolV2` 的对应代码在 `src/msg/async/ProtocolV2.cc:send_message`，
多了一个 `state == STANDBY` 的判断。

### 9.5.6 `write_event`：真正组帧的地方

`ProtocolV1::write_event` 在 `src/msg/async/ProtocolV1.cc:write_event`。
它是个 do-while 循环，反复做三件事：

| 步 | 做什么 | 位置 |
| --- | --- | --- |
| 1 | 上一轮没写完的先续写 | `ProtocolV1.cc:is_queued` |
| 2 | 从优先级队列取下一条消息 | `ProtocolV1.cc:_get_next_outgoing` |
| 3 | 调 `write_message` 组帧写出 | `ProtocolV1.cc:write_event` |

第 2 步的 `_get_next_outgoing()`（`src/msg/async/ProtocolV1.cc:_get_next_outgoing`）
就是「从 `out_q` 里按优先级取第一条」：

```cpp
if (auto it = out_q.begin(); it != out_q.end()) {
  auto& q = it->second;
  out_entry = std::move(q.front());
  q.pop_front();
  ...
}
```

因为 `out_q` 是 `std::greater<int>`，`begin()` 就是最高优先级。

取出来的消息会放进 `sent` 列表（`src/msg/async/ProtocolV1.cc:write_event`），
除非连接是 lossy 的——lossy 连接不保证送达，就不占内存了。

### 9.5.7 `write_message`：一条消息怎么变成字节

`ProtocolV1::write_message` 在 `src/msg/async/ProtocolV1.cc:write_message`。
它组装的顺序是：

| 步 | 做什么 | 位置 |
| --- | --- | --- |
| 1 | 分配序号 `m->set_seq(++out_seq)` | `ProtocolV1.cc:write_message` |
| 2 | 算头部 CRC | `ProtocolV1.cc:randomize_out_seq` |
| 3 | 有会话密钥就签名 | `write_message` |
| 4 | 追加 tag `CEPH_MSGR_TAG_MSG` | `write_message` |
| 5 | 追加 `ceph_msg_header` | `write_message` |
| 6 | 追加 front/middle/data 三段 | `write_message` |
| 7 | 追加 footer | `randomize_out_seq` |
| 8 | 调 `connection->_try_send(more)` | `write_message` |

第 4 步和第 5 步就是线上帧的开头：

```cpp
connection->outgoing_bl.append(CEPH_MSGR_TAG_MSG);
connection->outgoing_bl.append((char *)&header, sizeof(header));
```

`outgoing_bl` 是 `AsyncConnection` 的成员
（`src/msg/async/AsyncConnection.h:outgoing_bl`），类型是 `ceph::buffer::list`。
它是一个**待发缓冲区**，累积了要写出去的字节。

第 6 步有个合并小消息的优化（`src/msg/async/ProtocolV1.cc:write_message`）：

```cpp
if ((bl.length() <= ASYNC_COALESCE_THRESHOLD) && (bl.get_num_buffers() > 1)) {
  for (const auto &pb : bl.buffers()) {
    connection->outgoing_bl.append((char *)pb.c_str(), pb.length());
  }
} else {
  connection->outgoing_bl.claim_append(bl);
}
```

`ASYNC_COALESCE_THRESHOLD = 256`（`src/msg/async/ProtocolV1.cc:ASYNC_COALESCE_THRESHOLD`）。
小于 256 字节且由多个 buffer 拼成时逐段 append，
目的是让 `outgoing_bl` 的内存布局更连续。

第 7 步有个兼容性分支：对方不支持 `CEPH_FEATURE_MSG_AUTH` 时，
改用老的 `ceph_msg_footer_old`（`src/msg/async/ProtocolV1.cc:write_message`）。

### 9.5.8 `_try_send`：真正落到 socket

`AsyncConnection::_try_send` 在 `src/msg/async/AsyncConnection.cc:_try_send`。
核心就一行：

```cpp
r = cs.send(outgoing_bl, more);
```

`cs` 是 `ConnectedSocket`，定义在 `src/msg/async/Stack.h:ConnectedSocket`。
它的 `send` 实现在 `src/msg/async/Stack.h:send`，
内部再往下就是 `PosixStack` 的 socket 写。

`_try_send` 的返回值是**还剩多少字节没写出去**，不是写了多少。
函数最后一行是 `return outgoing_bl.length();`（`src/msg/async/AsyncConnection.cc:_try_send`），
而 `cs.send` 返回的是实际写出的字节数。
所以三种返回的含义是：

| 返回 | 含义 | 后续动作 |
| --- | --- | --- |
| `0` | 全部写完 | `write_event` 继续取下一条消息 |
| `> 0` | 还剩 `r` 字节没写 | 注册 `EVENT_WRITABLE`，等可写时再续 |
| `< 0` | 出错 | 调 `fault()` 断连接 |

写不完时的处理在 `src/msg/async/AsyncConnection.cc:_try_send`：

```cpp
center->create_file_event(cs.fd(), EVENT_WRITABLE, write_handler);
```

即：注册一个可写事件，等 socket 可写了再回来续写。
写完之后再删掉这个事件（`src/msg/async/AsyncConnection.cc:_try_send`）。

顺带说，`_try_send` 里有两个故障注入点：
`ms_inject_socket_failures`（`src/msg/async/AsyncConnection.cc:_try_send`）随机关 socket，
`inject_network_congestion()` 模拟 `EAGAIN`；
测试里有用，线上不要开。

### 9.5.9 关于「批量发送」

任务清单里提到「批量发送在哪」。我在 `src/msg/` 整棵树里 grep 过
`batch` / `send_many` / `send_batch`，**没有找到任何批量发送 API**。
v22 的 messenger 不提供「一次发 N 条」的接口。

真正存在的「合并」有三处，都不是 API 层面的批量：

| 机制 | 位置 | 说明 |
| --- | --- | --- |
| 优先级队列 | `ProtocolV1.h:out_q` | 多条消息排在一个 `out_q` 里 |
| 待发缓冲区 | `AsyncConnection.h:outgoing_bl` | 多条消息的字节累积在 `outgoing_bl` |
| 小包合并 | `ProtocolV1.cc:write_message` | 小于 256 字节时逐段 append |

其中第二项是最接近「批量」的：一次 `cs.send()` 可能带走多条消息的字节。
这是**副作用**而不是接口——`write_event` 的 do-while 循环
（`src/msg/async/ProtocolV1.cc:write_event`）会把队列里的消息连续写进同一个
`outgoing_bl`，直到写不下或者队列空了。

因此，如果你在老文章里看到「Ceph messenger 有批量发送接口」，
在 v22 这棵树里找不到对应的东西。

### 9.5.10 发送路径一句话

`Objecter` 造出消息 → `Connection::send_message` 包引用计数 →
`AsyncConnection::send_msg` 补上 `header.src` →
`ProtocolV1::send_message` 编成字节进 `out_q[priority]` →

投 `write_handler` 事件 → `write_event` 里 `_get_next_outgoing`
按优先级取 → `write_message` 写 tag+header+三段+footer →
`_try_send` 把字节交给 `ConnectedSocket::send`。
带文件行号的完整表见 9.11.1。

## 9.6 接收路径：从 socket 到 handler

### 9.6.1 续传（continuation）状态机

msgr1 / msgr2 的读路径不是普通的函数调用，而是**续传状态机**。
这是 Ceph messenger 里最绕的一块，机制在 `src/msg/async/Protocol.h`。

四个核心宏在 `src/msg/async/Protocol.h:CONTINUATION`：

```cpp
#define CONTINUATION_DECL(C, F, ...)  ...
#define CONTINUATION(F) F##_cont
#define CONTINUE(F, ...) (F##_cont.setParams(__VA_ARGS__), &F##_cont)
#define CONTINUATION_RUN(CT) ...
```

用法是：每个读步骤写成一个「续传对象」，
一次 socket 读可能只读到半条消息，
所以每读一次就返回「下一步该干什么」，
由 `CONTINUATION_RUN` 驱动下一次读。

msgr1 的读步骤是一串 `CtPtr`（continuation pointer）函数：

| 步骤 | 位置 | 干什么 |
| --- | --- | --- |
| `wait_message` | `ProtocolV1.cc:wait_message` | 等 tag |
| `handle_message_header` | `ProtocolV1.cc:handle_message_header` | 读并验头部 |
| `throttle_message` | `ProtocolV1.cc:throttle_message` | 过消息数限流器 |
| `throttle_bytes` | `ProtocolV1.cc:throttle_bytes` | 过字节限流器 |
| `throttle_dispatch_queue` | `ProtocolV1.cc:throttle_dispatch_queue` | 过入队限流器 |
| `read_message_front` | `ProtocolV1.cc:read_message_front` | 读 front 段 |
| `read_message_middle` | `ProtocolV1.cc:read_message_middle` | 读 middle 段 |
| `read_message_data_prepare` | `ProtocolV1.cc:read_message_data_prepare` | 准备 data 段 |
| `read_message_data` | `ProtocolV1.cc:read_message_data` | 读 data 段 |
| `read_message_footer` | `ProtocolV1.cc:read_message_footer` | 读 footer |
| `handle_message_footer` | `ProtocolV1.cc:handle_message_footer` | 完整解码 + 派发 |

每个函数返回下一个续传对象，链子是这样串起来的：
`handle_message_header` 末尾
`return CONTINUE(throttle_message);`（`src/msg/async/ProtocolV1.cc:handle_message_header`），

`throttle_message` 末尾再 `return CONTINUE(throttle_bytes);`（`ProtocolV1.cc:throttle_message`），
`throttle_dispatch_queue` 才接到 `read_message_front`（`src/msg/async/ProtocolV1.cc:throttle_dispatch_queue`）。

### 9.6.2 组帧第一步：读 tag 和 header

`ProtocolV1::handle_message_header` 在 `src/msg/async/ProtocolV1.cc:handle_message_header`。
它拿到 socket 读上来的字节，先把头部结构体整个拷出来：

```cpp
current_header = *((ceph_msg_header *)buffer);
```

在 `src/msg/async/ProtocolV1.cc:handle_message_header`。

然后验头部 CRC（`src/msg/async/ProtocolV1.cc:randomize_out_seq`）：

```cpp
if (messenger->crcflags & MSG_CRC_HEADER) {
  __u32 header_crc = ceph_crc32c(0, (unsigned char *)&current_header,
                                 sizeof(current_header) - sizeof(current_header.crc));
  if (header_crc != current_header.crc) {
    return _fault();
  }
}
```

CRC 算的时候**排除了 `crc` 字段自己**（`sizeof(current_header) - sizeof(current_header.crc)`）。

验过了就清空上一条消息的缓冲，进入下一步：

```cpp
data_buf.clear();
front.clear();
middle.clear();
data.clear();
state = THROTTLE_MESSAGE;
return CONTINUE(throttle_message);
```

在 `src/msg/async/ProtocolV1.cc:throttle_message`。

### 9.6.3 限流：throttle 在组帧之前

注意上一步的状态是 `THROTTLE_MESSAGE`——**限流发生在还没读完消息的时候**。
`ProtocolV1::throttle_message` 在 `src/msg/async/ProtocolV1.cc:throttle_message`，
它检查 `connection->policy.throttler_messages`：

```cpp
if (!connection->policy.throttler_messages->get_or_fail()) {
  if (connection->register_time_events.empty()) {
    connection->register_time_events.insert(
        connection->center->create_time_event(
            cct->_conf->ms_client_throttle_retry_time_interval,
            connection->wakeup_handler));
  }
  return nullptr;
}
```

在 `src/msg/async/ProtocolV1.cc:throttle_message`。
拿不到令牌就注册一个定时事件，等
`ms_client_throttle_retry_time_interval`（`src/common/options/global.yaml.in`）
毫秒后再唤醒重试，返回空指针表示「这一步先停住」。

客户端被 OSD 限流时连接还在，消息却不再往下走，
日志里能看到 throttle 输出。

字节限流器是另一路：`ProtocolV1::throttle_bytes`
（`src/msg/async/ProtocolV1.cc:throttle_bytes`）按消息总长要令牌，
令牌在消息处理完或连接重置后归还
（同上）。

### 9.6.4 组帧中间：读三段和 footer

读完头部，后面的段长就都知道了：

- `read_message_front`（`ProtocolV1.cc:read_message_front`）按 `header.front_len` 读。
- `read_message_middle`（`ProtocolV1.cc:read_message_middle`）按 `header.middle_len` 读。
- `read_message_data_prepare`（`ProtocolV1.cc:read_message_data_prepare`）+ `read_message_data`（`ProtocolV1.cc:read_message_data`）
  按 `header.data_len` 读，并按 `data_off` 处理页对齐。
- `read_message_footer`（`ProtocolV1.cc:read_message_footer`）读定长 footer。

这些函数本身很短，难点在于「读多少字节由 socket 决定」，
所以每次读都要检查够不够，不够就注册续传等下次。

### 9.6.5 收完整条消息之后

`ProtocolV1::handle_message_footer` 在 `src/msg/async/ProtocolV1.cc:handle_message_footer`，
是整条接收路径的枢纽。它按顺序做：

| 步 | 做什么 | 位置 |
| --- | --- | --- |
| 1 | 调 `decode_message` 解码 | `ProtocolV1.cc:handle_message_footer` |
| 2 | 有会话密钥就验签名 | 同上 |
| 3 | 把限流器挂到消息上 | 同上 |
| 4 | 记下几个时间戳 | 同上 |
| 5 | 序号太旧就丢掉 | 同上 起 |
| 6 | 调 `ms_fast_preprocess` | 同上 |
| 7 | 能快派就快派，否则入队 | 同上 |

第 5 步是去重：`message->get_seq() <= cur_seq` 就丢
（`src/msg/async/ProtocolV1.cc:handle_message_footer`）。
这处理的是 TCP 重传导致的重复消息。

第 7 步是整个 Messenger 里最关键的一个分叉（`src/msg/async/ProtocolV1.cc:handle_message_footer`）：

```cpp
} else if (messenger->ms_can_fast_dispatch(*message)) {
  connection->lock.unlock();
  connection->dispatch_queue->fast_dispatch(message);
} else {
  auto p = message->get_priority();
  connection->dispatch_queue->enqueue(std::move(message), p, connection->conn_id);
}
```

**能快派就直接在 I/O 线程里派发，不进队列。**
不能快派才扔进 `DispatchQueue` 等 `ms_dispatch` 线程。

`ProtocolV2` 的对应代码在 `src/msg/async/ProtocolV2.cc:throttle_message`，
逻辑一模一样。

### 9.6.6 msgr2 的组帧

msgr2 的组帧机制完全不同，它有一个专门的 `FrameAssembler`
（`src/msg/async/frames_v2.h:FrameAssembler`）。

流程是：

| 步 | 位置 | 干什么 |
| --- | --- | --- |
| 1 | `ProtocolV2::read_frame`（`src/msg/async/ProtocolV2.cc:read_frame`） | 读 preamble，得知有几个段、各多长 |
| 2 | `ProtocolV2::read_frame_segment`（`src/msg/async/ProtocolV2.cc:read_frame_segment`） | 逐段读 |
| 3 | `ProtocolV2::handle_read_frame_dispatch`（`src/msg/async/ProtocolV2.cc:handle_read_frame_dispatch`） | 按 tag 分发到各 handler |
| 4 | `ProtocolV2::handle_frame_payload`（`src/msg/async/ProtocolV2.cc:handle_frame_payload`） | 再按 tag 分一次 |
| 5 | `ProtocolV2::handle_message`（`src/msg/async/ProtocolV2.cc:handle_message`） | 是 MESSAGE tag，走消息路径 |

第 4 步的 tag 分发在 `src/msg/async/ProtocolV2.cc:handle_frame_payload`，
处理这些帧：`HELLO`、`AUTH_REQUEST`、`AUTH_BAD_METHOD`、`AUTH_REPLY_MORE`、
`AUTH_REQUEST_MORE`、`AUTH_DONE`、`AUTH_SIGNATURE`。

还有 `CLIENT_IDENT`、`SERVER_IDENT`、`KEEPALIVE2`、`ACK`、
`COMPRESSION_REQUEST`、`COMPRESSION_DONE`。

tag 的完整枚举在 `src/msg/async/frames_v2.h:Tag`，
一共 22 个。

第 5 步 `handle_message` 里有个值得注意的设计：
msgr2 在线上的头是 `ceph_msg_header2`，但 `decode_message` 只认 `ceph_msg_header`。
所以这里做了一次**合成**（`src/msg/async/ProtocolV2.cc:handle_message`）：

```cpp
ceph_msg_header header{current_header.seq,
                       current_header.tid,
                       current_header.type,
                       current_header.priority,
                       current_header.version,
                       ceph_le32(msg_frame.front_len()),
                       ceph_le32(msg_frame.middle_len()),
                       ceph_le32(msg_frame.data_len()),
                       current_header.data_off,
                       peer_name,
                       current_header.compat_version,
                       current_header.reserved,
                       ceph_le32(0)};
```

也就是把 msgr2 的头「翻译」成 msgr1 的头：段长从帧里取，
`src` 用已知的 `peer_name`，CRC 填 0。
这样 `decode_message` 及其下游（包括那个几百行的 switch）两个协议共用。

另外 msgr2 的 `decode_message` 调用**不验 CRC**
（第二个参数 `crcflags` 传 0，`src/msg/async/ProtocolV2.cc:handle_message`）——
因为 msgr2 的 CRC 在尾块里，已经由 `FrameAssembler` 验过了。

### 9.6.7 接收路径一句话

`ConnectedSocket::read` 读字节 → `handle_message_header` 读 tag+header
并验 CRC → `throttle_message` 过限流 → 依次读 front / middle / data /
footer → `decode_message` 按类型号造出 C++ 对象 → `decode_payload`

解出内容 → `ms_fast_preprocess` → 要么 `fast_dispatch` 要么 `enqueue`。
带文件行号的完整表见 9.11.2。

## 9.7 `Dispatcher` 与 `DispatchQueue` 的分工

这两个名字长得像，职责却完全相反。
初学者最容易在这里绕晕，所以先用一张表把边界划清楚：

| | `Dispatcher` | `DispatchQueue` |
| --- | --- | --- |
| 是什么 | 一个**接口**，声明「我能处理哪些消息」 | 一个**队列**，管消息排队和线程 |
| 定义在 | `src/msg/Dispatcher.h:Dispatcher` | `src/msg/DispatchQueue.h:DispatchQueue` |
| 谁实现 | OSD、Objecter、HeartbeatDispatcher 等 | 只有 `Messenger` 自己有 |
| 回答什么问题 | 「这条消息归谁处理」 | 「这条消息什么时候处理、在哪个线程处理」 |
| 核心方法 | `ms_dispatch` / `ms_fast_dispatch` | `enqueue` / `fast_dispatch` / `entry` |

一句话概括：**`Dispatcher` 是「谁」，`DispatchQueue` 是「什么时候」。**

### 9.7.1 `Dispatcher`：声明谁能处理

`Dispatcher` 类在 `src/msg/Dispatcher.h:Dispatcher`，全是虚函数，
没有成员数据。它提供三组能力。

**第一组：普通派发。**

```cpp
virtual bool ms_dispatch(Message *m) { return false; }
```

在 `src/msg/Dispatcher.h:ms_dispatch`。返回 true 表示「我处理了」。

v22 里还加了一套带引用计数的版本 `ms_dispatch2`
（`src/msg/Dispatcher.h:ms_dispatch2`），返回 `dispatch_result_t`：

```cpp
enum { HANDLED, UNHANDLED, ACKNOWLEDGED };
```

在 `src/msg/Dispatcher.h:ACKNOWLEDGED`。
`ACKNOWLEDGED` 是给「我收下了但还没处理完」的场景用的，
比如 OSD 先把消息收进队列再慢慢做。
`fold_dispatch_result`（`src/msg/Dispatcher.h:fold_dispatch_result`）负责把多个
dispatcher 的结果合并。

**第二组：快速派发。**

```cpp
virtual bool ms_can_fast_dispatch_any() const { return false; }
virtual bool ms_can_fast_dispatch(const Message* m) const { return false; }
virtual void ms_fast_dispatch(Message *m) { ceph_abort(); }
```

在 `src/msg/Dispatcher.h:ms_can_fast_dispatch_any`、`src/msg/Dispatcher.h:ms_can_fast_dispatch`、`src/msg/Dispatcher.h:ms_fast_dispatch`。

这一组的语义是「我能不能在 I/O 线程里直接处理这条消息」。
能的话就不排队，延迟低得多。
`ms_can_fast_dispatch_any` 返回 true 时，
这个 dispatcher 会被额外登记到 `fast_dispatchers` 列表
（`src/msg/Messenger.h:Messenger`）。

**第三组：预处理和连接事件。**

`ms_fast_preprocess`（`src/msg/Dispatcher.h:ms_fast_preprocess`）在消息进队列前跑一次，
注释明确要求它「必须基本无锁」（`src/msg/Dispatcher.h:Dispatcher`）。

连接事件回调声明在 `src/msg/Dispatcher.h:Dispatcher`，
每个 dispatcher 自己挑要实现哪几个。

### 9.7.2 `Messenger` 侧：谁先谁后

`Messenger` 维护两个列表（`src/msg/Messenger.h:Messenger`）：

| 列表 | 元素 | 用途 |
| --- | --- | --- |
| `dispatchers` | `std::vector<PriorityDispatcher>` | 普通派发，按优先级排序 |
| `fast_dispatchers` | 同上 | 快派，只有 `ms_can_fast_dispatch_any()` 为 true 的才进 |

`PriorityDispatcher` 结构在 `src/msg/Messenger.h:Messenger`：

```cpp
struct PriorityDispatcher {
  priority_t priority;
  Dispatcher* dispatcher;
};
```

优先级常量在 `src/msg/Dispatcher.h:Dispatcher`：

| 常量 | 值 |
| --- | --- |
| `PRIORITY_HIGH` | `max() / 4` |
| `PRIORITY_DEFAULT` | `max() / 2` |
| `PRIORITY_LOW` | `(max() / 4) * 3` |

注册用两个方法：`add_dispatcher_head`（`src/msg/Messenger.h:add_dispatcher_head`）
和 `add_dispatcher_tail`（`src/msg/Messenger.h:add_dispatcher_tail`）。
前者插到列表头，后者插到尾巴——配合优先级做**稳定的同类排序**。

OSD 就用了这两个（`src/osd/OSD.cc:init`）：

| 调用 | 位置 | 理由 |
| --- | --- | --- |
| `client_messenger->add_dispatcher_tail(this)` | `OSD.cc:init` | 客户端消息排最后 |
| `cluster_messenger->add_dispatcher_head(this)` | 同上 | 集群消息排最前 |
| `objecter_messenger->add_dispatcher_head(service.objecter.get())` | 同上 | Objecter 优先 |

注意 `client_messenger` 那行用的是 `add_dispatcher_tail(&mgrc)`
在 `src/osd/OSD.cc:init`，OSD 自己也在那里。

### 9.7.3 `ms_deliver_dispatch`：按顺序问一遍

`Messenger::ms_deliver_dispatch` 在 `src/msg/Messenger.h:Messenger`：

```cpp
void ms_deliver_dispatch(const ceph::ref_t<Message> &m) {
  m->set_dispatch_stamp(ceph_clock_now());
  bool acked = false;
  for ([[maybe_unused]] const auto& [priority, dispatcher] : dispatchers) {
    auto r = Dispatcher::fold_dispatch_result(dispatcher->ms_dispatch2(m));
    if (std::holds_alternative<Dispatcher::HANDLED>(r)) {
      return;
    } else if (std::holds_alternative<Dispatcher::ACKNOWLEDGED>(r)) {
      acked = true;
    }
  }
  if (acked)
    return;
  lsubdout(cct, ms, 0) << "ms_deliver_dispatch: unhandled message " << m << ...;
  ceph_assert(!cct->_conf->ms_die_on_unhandled_msg);
}
```

关键点：

- **第一个返回 HANDLED 的 dispatcher 赢**，后面的不再问。
- 全都没处理但有 ACKNOWLEDGED，也不算错。
- 全都没处理 → 记一条日志。
  `ms_die_on_unhandled_msg`（`src/common/options/global.yaml.in`）为 true 时直接 abort。
  这是抓「消息类型没人认领」的好开关。

### 9.7.4 快派路径

快派路径更简单。`Messenger::ms_can_fast_dispatch`
（`src/msg/Messenger.h:Messenger`）只问 `fast_dispatchers`：

```cpp
bool ms_can_fast_dispatch(const Message& m) {
  for ([[maybe_unused]] const auto& [priority, dispatcher] : fast_dispatchers) {
    if (dispatcher->ms_can_fast_dispatch2(m)) {
      return true;
    }
  }
  return false;
}
```

`ms_fast_dispatch`（`src/msg/Messenger.h:ms_fast_dispatch`）同样只问这个列表，
找到能处理的就调它的 `ms_fast_dispatch2`。
**一个都没匹配上就 `ceph_abort()`**——
这是「说能快派结果没人接」的 bug 保护。

注意快派列表里的 dispatcher 是**按注册顺序问的**，
第一个说「我能处理这条」的就是它。

### 9.7.5 `DispatchQueue`：排队和线程

`DispatchQueue` 在 `src/msg/DispatchQueue.h:DispatchQueue`。它管四件事：

| 成员 | 位置 | 作用 |
| --- | --- | --- |
| `mqueue` | `DispatchQueue.h:DispatchQueue` | 待派发消息队列 |
| `dispatch_thread` | 同上 | 主派发线程 |
| `local_delivery_thread` | 同上 | 本地投递线程 |
| `dispatch_throttler` | 同上 | 派发限流器 |

队列本体是 `PrioritizedQueue<QueueItem, uint64_t>`（`src/msg/DispatchQueue.h:mqueue`），
模板在 `src/common/PrioritizedQueue.h:PrioritizedQueue`。
它按优先级分成多个子队列，每个子队列有自己的令牌桶。

两个关键参数：`ms_pq_max_tokens_per_priority`
（`src/common/options/global.yaml.in`）和
`ms_pq_min_cost`（`src/common/options/global.yaml.in`）。

入队逻辑在 `DispatchQueue::enqueue`（`src/msg/DispatchQueue.cc:enqueue`）：

```cpp
if (priority >= CEPH_MSG_PRIO_LOW) {
  mqueue.enqueue_strict(id, priority, std::move(item));
} else {
  mqueue.enqueue(id, priority, cost, std::move(item));
}
```

在 `src/msg/DispatchQueue.cc:enqueue`。
优先级达到 `CEPH_MSG_PRIO_LOW`（64）以上用**严格优先**（`enqueue_strict`），
低的用普通排队（`enqueue`），代价是 `m->get_cost()`。
严格优先的意思是：高优先级消息一来，低优先级队列直接让路。

### 9.7.6 两条派发线程

`DispatchQueue` 有两个线程，都在 `DispatchQueue::start` 里创建
（`src/msg/DispatchQueue.cc:start`）：

```cpp
dispatch_thread.create("ms_dispatch");
local_delivery_thread.create("ms_local");
```

| 线程 | 干什么 |
| --- | --- |
| `ms_dispatch` | 主派发循环，`DispatchQueue::entry`（`DispatchQueue.cc:entry`） |
| `ms_local` | 处理本地投递的消息，`run_local_delivery`（`DispatchQueue.cc:run_local_delivery`） |

`entry` 的主循环在 `src/msg/DispatchQueue.cc:entry`：
从 `mqueue` 取出 `QueueItem`，如果是「代码项」就调对应的
`ms_deliver_handle_*`（连接建立、重置、拒绝等），如果是消息就调
`msgr->ms_deliver_dispatch(m)`。

「代码项」用的是一个枚举（`src/msg/DispatchQueue.h:D_ACCEPT`）：
`D_CONNECT`、`D_ACCEPT`、`D_BAD_REMOTE_RESET`、`D_BAD_RESET`、
`D_CONN_REFUSED`。

对应的入队方法在 `src/msg/DispatchQueue.h:DispatchQueue`：
`queue_connect`、`queue_accept`、`queue_remote_reset`、
`queue_reset`、`queue_refused`。

它们用的是 `enqueue_strict`（`src/msg/DispatchQueue.h:queue_connect` 等），
也就是**最高优先级**——连接事件不能排在业务消息后面。

`run_local_delivery` 在 `src/msg/DispatchQueue.cc:run_local_delivery`，
处理 loopback 连接投递过来的消息（在里面入队并消费这条路径）。

它的流程是：先 `fast_preprocess`，再问 `can_fast_dispatch`，
能快派就快派，不能就入队（`src/msg/DispatchQueue.cc:run_local_delivery`）。

### 9.7.7 `DispatchQueue` 的快派入口

`DispatchQueue::fast_dispatch`（`src/msg/DispatchQueue.cc:fast_dispatch`）
直接转给 messenger：

它转手调 `msgr->ms_fast_dispatch(m)`。

`DispatchQueue::can_fast_dispatch`（`src/msg/DispatchQueue.cc:can_fast_dispatch`）
也是转给 messenger 的 `ms_can_fast_dispatch`。

也就是说 **`DispatchQueue` 在快派路径上只是个转发器**，
真正的决策逻辑全在 `Messenger` 里。

### 9.7.8 线程拓扑

把上面的线程拼起来，一个 OSD 进程里的相关线程是这样：

| 线程 | 数量 | 干什么 |
| --- | --- | --- |
| I/O 线程（`Worker` + `EventCenter`） | 每个 worker 一个 | 读写 socket、组帧、解码 |
| `ms_dispatch` | 每个 messenger 一个 | 从队列取消息，交给 dispatcher |
| `ms_local` | 每个 messenger 一个 | 处理本地投递 |
| OSD 自己的 op 线程池 | — | 真正执行 `MOSDOp` |

`Worker` 类在 `src/msg/async/Stack.h:Worker`，里面有一个
`EventCenter center`（`src/msg/async/Stack.h:center`）。

`AsyncMessenger` 有若干个 `Processor`（`src/msg/async/AsyncMessenger.h:Processor`），
每个 `Processor` 绑一个 `Worker`（`src/msg/async/AsyncMessenger.cc:AsyncMessenger`）。

`AsyncMessenger::ready` 里先启动所有 processor，再启动 dispatch queue
（`src/msg/async/AsyncMessenger.cc:ready`）：

```cpp
for (auto &&p : processors)
  p->start();
dispatch_queue.start();
```

这个顺序很重要：**先有 I/O 线程，再开派发线程**，
否则刚开始就可能收到消息但没人处理。

## 9.8 连接建立与认证：CephX 在哪一层

### 9.8.1 CephX 不是消息类型

这里也要纠正一个说法。

`CEPH_MSG_AUTH`（17，`src/include/ceph_fs.h:CEPH_MSG_AUTH`）确实存在，
对应的类 `MAuth` 在 `src/messages/MAuth.h:MAuth`。
但它是**客户端向 MON 申请票据**的协议，跟连接握手是两回事。

连接握手里的认证是**会话级**的：连接建立过程中协商一次，
协商完每条消息还带签名（如果开了会话密钥）。
它不占用任何消息类型号，也不经过 `decode_message` 那个 switch。

理解这一点的关键：`CephX` 不是一个消息，是一段**连接期协议**。

### 9.8.2 认证模式

`src/auth/Auth.h:AUTH_MODE_NONE` 定义了连接模式：

| 常量 | 值 | 位置 | 含义 |
| --- | --- | --- | --- |
| `AUTH_MODE_NONE` | 0 | `Auth.h:AUTH_MODE_NONE` | 不认证 |
| `AUTH_MODE_AUTHORIZER` | 1 | `Auth.h:AUTH_MODE_AUTHORIZER` | 用 authorizer 认证 |
| `AUTH_MODE_AUTHORIZER_MAX` | 9 | `Auth.h:AUTH_MODE_AUTHORIZER_MAX` | authorizer 模式的上界 |
| `AUTH_MODE_MON` | 10 | `Auth.h:AUTH_MODE_MON` | MON 模式 |
| `AUTH_MODE_MON_MAX` | 19 | `Auth.h:AUTH_MODE_MON_MAX` | MON 模式的上界 |

`EntityAuth`（`src/auth/Auth.h:EntityAuth`）保存一条连接上的认证状态：
用哪个方法、处于哪个模式、票据是什么。

CephX 的具体实现在 `src/auth/cephx/` 目录：

| 文件 | 作用 |
| --- | --- |
| `CephxProtocol.h` / `.cc` | 协议编码解码、加解密 |
| `CephxServiceHandler.h` / `.cc` | 服务端处理请求 |
| `CephxClientHandler.h` / `.cc` | 客户端构造请求 |
| `CephxSessionHandler.h` / `.cc` | 会话密钥管理 |

加解密的核心常量在 `src/auth/cephx/CephxProtocol.h:AUTH_ENC_MAGIC`：

```cpp
static constexpr uint64_t AUTH_ENC_MAGIC = 0xff009cad8826aa55ull;
```

它被用在四处：解密时校验和加密时写入（都用 `src/auth/cephx/CephxProtocol.h:AUTH_ENC_MAGIC`）。

### 9.8.3 msgr1 的握手流程

msgr1 的握手是「先交换 banner，再交换 connect 消息」。

**第一步：banner。**
客户端发 `CEPH_BANNER "ceph v027"`（`src/include/msgr.h:CEPH_BANNER`），
服务端回同样的 banner（msgr2 用的是 `CEPH_BANNER_V2_PREFIX "ceph v2\n"`，
`src/include/msgr.h:CEPH_BANNER_V2_PREFIX`）。

客户端侧代码在 `ProtocolV1::send_client_banner`，
服务端侧在 `ProtocolV1::send_server_banner`，
客户端等 banner 在 `wait_server_banner`（`src/msg/async/ProtocolV1.cc:wait_server_banner`）。

**第二步：connect 消息。**

客户端调 `ProtocolV1::send_connect_message`（`src/msg/async/ProtocolV1.cc:send_connect_message`），
构造一个 `ceph_msg_connect` 结构体（`src/include/msgr.h:ceph_msg_connect`）：

| 字段 | 位置 | 含义 |
| --- | --- | --- |
| `features` | `msgr.h:features` | 支持的特性位 |
| `host_type` | `msgr.h:host_type` | 自己的实体类型 |
| `global_seq` | `msgr.h:global_seq` | 本机发起的连接计数 |
| `connect_seq` | `msgr.h:connect_seq` | 本会话内的连接计数 |
| `protocol_version` | `msgr.h:protocol_version` | 协议版本 |
| `authorizer_protocol` | `msgr.h:authorizer_protocol` | 认证方法编号 |
| `authorizer_len` | `msgr.h:authorizer_len` | 认证数据长度 |
| `flags` | `msgr.h:flags` | `CEPH_MSG_CONNECT_LOSSY` 等 |

认证数据就跟在 `ceph_msg_connect` 结构体**后面**，
是一段 `bufferlist`（`src/msg/async/ProtocolV1.cc:send_connect_message`）：

```cpp
ceph::buffer::list bl;
bl.append((char *)&connect, sizeof(connect));
if (auth_bl.length()) {
  bl.append(auth_bl.c_str(), auth_bl.length());
}
```

这段 `auth_bl` 来自 `messenger->auth_client->get_auth_request`
（`src/msg/async/ProtocolV1.cc:send_connect_message`）。

**第三步：服务端处理。**
服务端在 `ProtocolV1::wait_connect_message`（`ProtocolV1.cc:wait_connect_message`）等，
然后 `handle_connect_message_1`、
`handle_connect_message_auth`、
`handle_connect_message_2` 逐步推进。

`handle_connect_message_2` 里定下对端的实体类型和 `Policy`
（`src/msg/async/ProtocolV1.cc:handle_connect_message_2` 起），
然后回一个 `ceph_msg_connect_reply`，
代码在 `ProtocolV1::send_connect_message_reply`。

服务端侧认证的核心在 `AuthServer::handle_auth_request`
（`src/auth/AuthServer.h:handle_auth_request`），
它调 `pick_con_mode`（`src/auth/AuthServer.h:pick_con_mode`）决定用哪种模式。

### 9.8.4 msgr2 的握手流程

msgr2 完全不同：它用一套独立的控制帧。

msgr2 的客户端流程（`src/msg/async/ProtocolV2.cc`）：

| 步 | 函数 | 位置 |
| --- | --- | --- |
| 1 | `_banner_exchange` | `src/msg/async/ProtocolV2.cc:_banner_exchange` |
| 2 | `_wait_for_peer_banner` | `src/msg/async/ProtocolV2.cc:_wait_for_peer_banner` |
| 3 | `handle_hello` | `src/msg/async/ProtocolV2.cc:handle_hello` |
| 4 | `handle_auth_request`（服务端侧） | `src/msg/async/ProtocolV2.cc:handle_auth_request` |
| 5 | `_handle_auth_request` | `src/msg/async/ProtocolV2.cc:_handle_auth_request` |
| 6 | `handle_auth_request_more` | `src/msg/async/ProtocolV2.cc:handle_auth_request_more` |
| 7 | `handle_auth_done` | `src/msg/async/ProtocolV2.cc:handle_auth_done` |
| 8 | `handle_client_ident`（服务端侧） | `src/msg/async/ProtocolV2.cc:handle_client_ident` |
| 9 | `handle_server_ident`（客户端侧） | `src/msg/async/ProtocolV2.cc:handle_server_ident` |

认证的往返是「AUTH_REQUEST → AUTH_REPLY_MORE → AUTH_REQUEST_MORE → AUTH_DONE」，
每个请求是一个 `AUTH_REQUEST` 控制帧，
响应可能是 `AUTH_REPLY_MORE`（还有后续）或 `AUTH_DONE`（完成）。

客户端侧的回调接口在 `src/auth/AuthClient.h`：

| 方法 | 位置 |
| --- | --- |
| `handle_auth_reply_more` | `src/auth/AuthClient.h:handle_auth_reply_more` |
| `handle_auth_done` | `src/auth/AuthClient.h:handle_auth_done` |
| `handle_auth_bad_method` | `src/auth/AuthClient.h:handle_auth_bad_method` |

`handle_auth_request`（`src/msg/async/ProtocolV2.cc:handle_auth_request`）里
服务端挑模式：

```cpp
auth_meta->con_mode = messenger->auth_server->pick_con_mode(
  connection->get_peer_type(), auth_meta->auth_method,
  request.preferred_modes());
```

在 `src/msg/async/ProtocolV2.cc:_auth_bad_method`。
挑不出来就 `_auth_bad_method(-EOPNOTSUPP)`。

### 9.8.5 会话密钥与签名

认证通过之后，如果开了会话密钥，
每条消息都会带签名。

签名写在 footer 的 `sig` 字段（`src/include/msgr.h:sig`）。
发送侧在 `ProtocolV1::write_message` 里：

```cpp
if (session_security.get() == NULL) {
  ...
} else {
  if (session_security->sign_message(m.get())) {
    ...
  }
}
```

在 `src/msg/async/ProtocolV1.cc:handle_message_footer`。
接收侧对应的是 `check_message_signature`
（`src/msg/async/ProtocolV1.cc:check_message_signature`）。

签名只在 `CEPH_FEATURE_MSG_AUTH` 特性打开时才写进 footer，
否则退化成 `ceph_msg_footer_old`（`src/msg/async/ProtocolV1.cc:write_message`）。

### 9.8.6 连接事件怎么回到 dispatcher

握手成功后，连接事件要通知到各个 `Dispatcher`。
路径是：`DispatchQueue::queue_connect` → `ms_dispatch` 线程 →
`Messenger::ms_deliver_handle_connect`（`src/msg/Messenger.h:Messenger`）→
逐个调 dispatcher 的 `ms_handle_connect`。

`Messenger` 侧这几个回调函数的位置：

| 回调 | 位置 |
| --- | --- |
| `ms_deliver_handle_connect` | `src/msg/Messenger.h:Messenger` |
| `ms_deliver_handle_fast_connect` | 同上 |
| `ms_deliver_handle_accept` | 同上 |
| `ms_deliver_handle_reset` | 同上 |
| `ms_deliver_handle_remote_reset` | 同上 |
| `ms_deliver_handle_refused` | 同上 |

OSD 实现了其中几个：`OSD::ms_handle_connect`、
`OSD::ms_handle_reset`（`src/osd/OSD.cc:ms_handle_reset`）、`OSD::ms_handle_refused`（`src/osd/OSD.cc:ms_handle_refused`）、
`OSD::ms_handle_fast_authentication`。

`ms_handle_fast_authentication` 特别值得注意：它对应
`Dispatcher::ms_handle_fast_authentication`
（`src/msg/Dispatcher.h:ms_handle_fast_authentication`），是给「连接刚建好、需要马上做点什么」
的场景用的，比如 OSD 收到连接后要立刻检查 caps。

## 9.9 线上压缩

### 9.9.1 只有 msgr2 支持

压缩是 msgr2 的特性，msgr1 没有。
协商通过两个控制帧完成：`COMPRESSION_REQUEST` 和 `COMPRESSION_DONE`
（tag 定义在 `src/msg/async/frames_v2.h:Tag`）。

帧结构体：

| 结构 | 位置 |
| --- | --- |
| `CompressionRequestFrame` | `src/msg/async/frames_v2.h:CompressionRequestFrame` |
| `CompressionDoneFrame` | `src/msg/async/frames_v2.h:CompressionDoneFrame` |

### 9.9.2 `CompressorRegistry`

协商的决策逻辑在 `CompressorRegistry`（`src/msg/compressor_registry.h:CompressorRegistry`），
它是 `Messenger` 的成员（`src/msg/Messenger.h:Messenger`）。

三个关键方法：

| 方法 | 位置 | 作用 |
| --- | --- | --- |
| `get_mode(peer_type, is_secure)` | `compressor_registry.h:get_mode` | 这个对端要不要压、怎么压 |
| `get_methods(peer_type)` | `compressor_registry.h:get_methods` | 我支持哪些算法 |
| `pick_method(peer_type, preferred)` | `compressor_registry.h:pick_method` | 从双方列表里挑一个 |

`get_methods` 只对 OSD 返回非空（`src/msg/compressor_registry.h:get_methods`）：

```cpp
switch (peer_type) {
  case CEPH_ENTITY_TYPE_OSD: return ms_osd_compression_methods;
  default: return {};
}
```

`get_min_compression_size` 同理（`src/msg/compressor_registry.h:get_min_compression_size`），
OSD 用 `ms_osd_compress_min_size`，其他对端返回 0（表示不压缩）。

`get_mode` 的实现（`src/msg/compressor_registry.cc:get_mode`）：

```cpp
if (is_secure && !ms_compress_secure) {
  return Compressor::COMP_NONE;
}
switch (peer_type) {
case CEPH_ENTITY_TYPE_OSD:
  return static_cast<Compressor::CompressionMode>(ms_osd_compress_mode);
default: return Compressor::COMP_NONE;
}
```

第一句是安全检查：**连接开了加密就不压缩**，
除非显式允许 `ms_compress_secure`。
理由写在配置项说明里（`src/common/options/global.yaml.in`）：
加密加压缩会降低安全性。

### 9.9.3 四个配置项

| 配置 | 位置 | 默认 | 作用 |
| --- | --- | --- | --- |
| `ms_osd_compress_mode` | `global.yaml.in` | `none` | 与 OSD 通信的压缩策略（none/force） |
| `ms_osd_compress_min_size` | `global.yaml.in` | `1_K` | 多小的消息才值得压 |
| `ms_osd_compression_algorithm` | `global.yaml.in` | `snappy` | 算法偏好列表 |
| `ms_compress_secure` | `global.yaml.in` | `false` | 允许加密连接上压缩 |

### 9.9.4 协商过程

客户端侧发请求（`ProtocolV2::send_compression_request`，
`src/msg/async/ProtocolV2.cc:send_compression_request`）：

```cpp
comp_meta.con_mode = static_cast<Compressor::CompressionMode>(
  messenger->comp_registry.get_mode(peer_type, auth_meta->is_mode_secure()));
auto comp_req_frame = CompressionRequestFrame::Encode(
  comp_meta.is_compress(), messenger->comp_registry.get_methods(peer_type));
```

在 `src/msg/async/ProtocolV2.cc:send_compression_request`。

服务端侧处理（`ProtocolV2::handle_compression_request`，
`src/msg/async/ProtocolV2.cc:handle_compression_request`）：

```cpp
if (mode != Compressor::COMP_NONE && request.is_compress()) {
  comp_meta.con_method =
    messenger->comp_registry.pick_method(peer_type, request.preferred_methods());
  if (comp_meta.con_method != Compressor::COMP_ALG_NONE) {
    comp_meta.con_mode = mode;
  }
}
```

在 `src/msg/async/ProtocolV2.cc:handle_compression_request`（`pick_method` 那行也在里面）。

`pick_method` 的实现（`src/msg/compressor_registry.cc:pick_method`）
是在「我支持的」和「对方要的」两个列表里找交集，
找不到就返回 `COMP_ALG_NONE`（不压缩）。

客户端收到应答后（`ProtocolV2::handle_compression_done`，
`src/msg/async/ProtocolV2.cc:handle_compression_done`）创建压缩处理器对：

```cpp
session_compression_handlers = ceph::compression::onwire::rxtx_t::create_handler_pair(
  cct, comp_meta, messenger->comp_registry.get_min_compression_size(connection->get_peer_type()));
```

在 `src/msg/async/ProtocolV2.cc:handle_compression_done`。

`rxtx_t` 在 `src/msg/async/compression_onwire.h:rxtx_t`，
里面有一个 `TxHandler`（`src/msg/async/compression_onwire.h:TxHandler`，负责压）和一个 `RxHandler`（`src/msg/async/compression_onwire.h:RxHandler`，负责解）。

### 9.9.5 压缩在哪一步生效

压缩不在 `Message::encode` 那一层。
它作用在**帧的段上**——具体哪一段被压，取决于实现。

从调用点看，压缩处理器是在 session 建立时装到连接上的，
之后 `ProtocolV2::handle_message` 解出来的 `msg_frame` 各段
会经过 `session_compression_handlers.rx` 解压。

**这一段我读得不够透**：我没有把 `TxHandler::compress`
（`src/msg/async/compression_onwire.h:compress`）和
`ProtocolV2` 写帧路径完整串起来，
不能确定「压缩是在 preamble 层做的还是在 segment 层做的」。
能确定的是：压缩粒度是帧的一个段，不是整条消息。

## 9.10 msgr1 与 msgr2 在 v22 里各自住在哪

### 9.10.1 两个协议都在 `src/msg/async/`

这是本章第三个要纠正的点。**msgr2 不在 `src/crimson/net/`**。

两个协议是并排放在 `src/msg/async/` 下的：

| 文件 | 内容 |
| --- | --- |
| `src/msg/async/Protocol.h` | 协议抽象基类 + 续传宏 |
| `src/msg/async/ProtocolV1.h` / `.cc` | msgr1 实现 |
| `src/msg/async/ProtocolV2.h` / `.cc` | msgr2 实现 |
| `src/msg/async/frames_v2.h` | msgr2 的帧结构 |
| `src/msg/async/compression_onwire.h` | msgr2 的线上压缩 |
| `src/msg/async/Stack.h` | 网络栈抽象 |
| `src/msg/async/AsyncMessenger.h` / `.cc` | 异步 messenger |

`ProtocolV1` 和 `ProtocolV2` 都继承 `Protocol`
（`src/msg/async/Protocol.h:Protocol`）。

`AsyncConnection` 构造时按地址类型选一个
（`src/msg/async/AsyncConnection.cc:AsyncConnection`）：本地连接用
`LoopbackProtocolV1`，msgr2 地址用 `ProtocolV2`，其余用 `ProtocolV1`。

`LoopbackProtocolV1` 继承自 `ProtocolV1`
（`src/msg/async/ProtocolV1.h:LoopbackProtocolV1`），是进程内自连用的。

选哪个由 `AsyncMessenger::should_use_msgr2` 决定
（`src/msg/async/AsyncMessenger.cc:should_use_msgr2`）：

```cpp
return !did_bind || get_myaddrs().has_msgr2();
```

没绑定就用 msgr2，绑定了就看本地地址里有没有 v2 地址。
注释解释了为什么不能不对称（`src/msg/async/AsyncMessenger.cc:should_use_msgr2`）：
一端用 v2 连、另一端用 v1 连回来，连接竞争检测会失效。

### 9.10.2 `src/crimson/net/` 是什么

`src/crimson/net/` 里**也有一套 `ProtocolV2`**，
但那是另一回事：Crimson 是 Ceph 的一个实验性重写分支，
用 seastar 异步框架，目标是只支持 msgr2。

它的 `SocketMessenger.cc:connect` 明确写着：

```cpp
ceph_abort_msg("ProtocolV1 is no longer supported");
```

而 Crimson 整个默认不编译（`CMakeLists.txt`）：

```cmake
option(WITH_CRIMSON "Build Crimson components" OFF)
```

所以 Crimson 和主线 messenger 是**两套平行实现**，
不是「主线 msgr2 住在 crimson 里」。
看主线 messenger 只需要看 `src/msg/`。

### 9.10.3 怎么在运行期确认走的是哪个协议

| 手段 | 命令 / 位置 | 说明 |
| --- | --- | --- |
| 看绑定地址 | `ceph -s` 的 `monmap` 或 `ceph status` | v2 地址带 `v2:` 前缀 |
| 看配置 | `ceph config get osd.0 ms_type` | 默认 `async+posix`（`global.yaml.in`） |
| 看协议日志 | OSD 日志级别 20 | `ProtocolV1` / `ProtocolV2` 的 `dendl` 会打出函数名 |

`ms_type` 的取值格式（`src/common/options/global.yaml.in`）是
`async+posix`、`async+dpdk`、`async+rdma`、`async+smc`。
前面 `async` 表示用异步 messenger，后面是传输层实现。

`Messenger::create` 会检查类型字符串（`src/msg/Messenger.cc:create`）：

```cpp
if (type == "random" || type.find("async") != std::string::npos)
  return new AsyncMessenger(cct, name, type, std::move(lname), nonce);
```

也就是只要类型里带 `async` 就走 `AsyncMessenger`。

### 9.10.4 三个 messenger 实例

OSD 里有多个 messenger，各管一张网络：

| Messenger | 用途 | 注册位置 |
| --- | --- | --- |
| `client_messenger` | 客户端连进来的 | `src/osd/OSD.cc:OSD` |
| `cluster_messenger` | 集群内部（OSD↔OSD/MON/MDS） | `src/osd/OSD.cc:init` |
| `objecter_messenger` | OSD 作为客户端访问别的 OSD | `src/osd/OSD.cc:final_init` |

还有心跳专用的 `hb_front_client_messenger` 等四个
（`src/osd/OSD.cc:OSD`），配的是 `HeartbeatDispatcher`
（`src/osd/OSD.h:HeartbeatDispatcher`）。

每个 messenger 有自己的 `DispatchQueue`，所以每个都有
一对 `ms_dispatch` / `ms_local` 线程。

### 9.10.5 msgr1 和 msgr2 的差别汇总

| 维度 | msgr1 | msgr2 |
| --- | --- | --- |
| 帧结构 | tag + 固定头 + 三段 + footer | preamble + 最多 4 段 + epilogue |
| 控制帧 | 无（用 tag 区分） | 22 种 tag 的控制帧 |
| 加密 | 只在 footer 加签名 | 整帧加密，段级 |
| 压缩 | 无 | 有（`COMPRESSION_REQUEST`/`DONE`） |
| 确认 | 单独的 `CEPH_MSGR_TAG_ACK` | 头部里的 `ack_seq` |
| CRC 位置 | 头部 + footer | 只在 epilogue |
| 状态 | 仍可用 | 默认 |

msgr1 在 v22 里没有被删除，但**新部署默认用 msgr2**：
`entity_addr_t::TYPE_DEFAULT = TYPE_MSGR2`（`src/msg/msg_types.h:entity_addr_t`）。

## 9.11 一条 `MOSDOp` 的完整调用链

前面十节是分层拆解，这一节把它们串成一条线。

场景：客户端要写一个对象到 PG 3.5，primary 是 osd.7。
这条 `MOSDOp` 从 `Objecter` 出发，落到 osd.7 的 PG 处理里。

```mermaid
flowchart TB
  A[Objecter 构造 MOSDOp] --> B[Messenger 编码上线]
  B --> C[OSD I/O 线程解码]
  C --> D[快派到 OSD::ms_fast_dispatch]
  D --> E[op_tracker 建 OpRequest]
```

```mermaid
flowchart TB
  E[OpRequest 就绪] --> F[enqueue_op 进 PG 队列]
  F --> G[dequeue_op 取出]
  G --> H[pg->do_request]
  H --> I[PrimaryLogPG::do_op]
```

### 9.11.1 客户端侧：从 Objecter 到 socket

| 步 | 位置 | 说明 |
| --- | --- | --- |
| 1 | `src/osdc/Objecter.cc:_prepare_osd_op` | `Objecter::_prepare_osd_op` 造出 `MOSDOp` 对象 |
| 2 | `src/osdc/Objecter.cc:_send_op` | `Objecter::_send_op` 拿到消息 |
| 3 | 同上 | `op->session->con->send_message(m)` |
| 4 | `src/msg/Connection.h:send_message` | `Connection::send_message` 包成 `ref_t` |
| 5 | `src/msg/async/AsyncConnection.cc:_infer_target_addr` | `AsyncConnection::send_msg` |
| 6 | `src/msg/async/AsyncConnection.cc:send_msg` | 填 `header.src` |
| 7 | 同上 | `m->set_connection(this)` |
| 8 | `src/msg/async/ProtocolV1.cc:send_message` | `ProtocolV1::send_message` |
| 9 | 同上 | 进 `out_q[priority]` |
| 10 | `src/msg/async/ProtocolV1.cc:write_message` | `write_message` 组帧 |
| 11 | 同上 | 写 tag + header |
| 12 | `src/msg/async/AsyncConnection.cc:_try_send` | `cs.send` 写 socket |

第 1 步的 `_prepare_osd_op` 在 `src/osdc/Objecter.cc:_send_op`，
它把用户的写请求翻译成 `MOSDOp`：填对象名、PG、操作码、写入的 buffer list。

第 2 步 `_send_op` 里有一个细节：
如果 PG 变了要重新编码（`src/osdc/Objecter.cc:_send_op`）：

```cpp
if (op->target.actual_pgid != m->get_spg()) {
  m->set_spg(op->target.actual_pgid);
  m->clear_payload();  // reencode
}
```

### 9.11.2 OSD 侧：从 socket 到 handler

| 步 | 位置 | 说明 |
| --- | --- | --- |
| 13 | `src/msg/async/ProtocolV1.cc:send_message` | I/O 线程读 header |
| 14 | `src/msg/async/ProtocolV1.cc:handle_message_header` | 拷出 `ceph_msg_header` |
| 15 | `src/msg/async/ProtocolV1.cc:randomize_out_seq` | 验头部 CRC |
| 16 | `src/msg/async/ProtocolV1.cc:throttle_message` | 过限流器 |
| 17 | `src/msg/async/ProtocolV1.cc:read_message_front` | 读 front/middle/data/footer |
| 18 | `src/msg/async/ProtocolV1.cc:handle_message_footer` | `decode_message` |
| 19 | `src/msg/Message.cc:decode_message` | `switch (type)` |
| 20 | 同上 | `case CEPH_MSG_OSD_OP:` → `make_message<MOSDOp>()` |
| 21 | `decode_message` | `MOSDOp::decode_payload()`（`src/messages/MOSDOp.h:MOSDOp`） |
| 22 | `handle_message_footer` | `ms_fast_preprocess` |
| 23 | `handle_message_footer` | 快派：`dispatch_queue->fast_dispatch` |
| 24 | `src/msg/Messenger.h:Messenger` | `Messenger::ms_fast_dispatch` |
| 25 | `src/osd/OSD.h:OSD` | `OSD::ms_can_fast_dispatch` 认下 `CEPH_MSG_OSD_OP` |
| 26 | `src/osd/OSD.cc:ms_fast_dispatch` | `OSD::ms_fast_dispatch` |

`OSD::ms_fast_dispatch`（`src/osd/OSD.cc:ms_fast_dispatch`）是个大 switch，
先处理一堆「自己就能搞定」的消息类型（ping、scrub、pg_create 等），
`CEPH_MSG_OSD_OP` 不在里面，落到最后：

```cpp
OpRequestRef op = op_tracker.create_request<OpRequest, Message*>(m);
```

在 `src/osd/OSD.cc:ms_fast_dispatch`。

### 9.11.3 从 `OpRequest` 到 PG

| 步 | 位置 | 说明 |
| --- | --- | --- |
| 27 | `src/osd/OSD.cc:OSD` | `op_tracker.create_request` 建 `OpRequest` |
| 28 | `src/osd/OSD.cc:enqueue_op` | `OSD::enqueue_op` 按 PG 分发 |
| 29 | `src/osd/OSD.cc:dequeue_op` | `OSD::dequeue_op` 从线程池取出 |
| 30 | 同上 | `pg->do_request(op, handle)` |
| 31 | `src/osd/PrimaryLogPG.cc:do_request` | `PrimaryLogPG::do_request` |
| 32 | `src/osd/PrimaryLogPG.cc:do_op_impl` | `PrimaryLogPG::do_op_impl` |
| 33 | `src/osd/PrimaryLogPG.cc:do_op` | `PrimaryLogPG::do_op` |
| 34 | `do_request` | `case CEPH_MSG_OSD_OP:` 分支 |

`OSD::enqueue_op`（`src/osd/OSD.cc:enqueue_op`）做的是「按 PG 归类」，
它算延迟、记 trace、按 PG 分发到各自的队列。
`OSD::dequeue_op`（`src/osd/OSD.cc:dequeue_op`）是 op 线程池的回调，
取出 op 后调 `pg->do_request`。

`PrimaryLogPG::do_request` 里有个 switch，
`case CEPH_MSG_OSD_OP:` 在 `src/osd/PrimaryLogPG.cc:do_request`，
转到 `do_op(op, &handle)`。

### 9.11.4 回复怎么回去

| 步 | 位置 | 说明 |
| --- | --- | --- |
| 35 | `src/osd/PrimaryLogPG.cc:finish_proxy_read` | 造 `MOSDOpReply` |
| 36 | `src/osd/PrimaryLogPG.cc:do_pg_op` | `osd->send_message_osd_client(reply, m->get_connection())` |
| 37 | `src/osd/OSD.h:send_message_osd_client` | `send_message_osd_client` → `con->send_message(m)` |
| 38 | `src/msg/async/AsyncConnection.cc:send_msg` | 走同一条发送路径回去 |
| 39 | `src/osdc/Objecter.cc:ms_fast_dispatch2` | 客户端 `Objecter::ms_fast_dispatch2` |
| 40 | `src/osdc/Objecter.cc:handle_osd_op_reply` | `Objecter::handle_osd_op_reply` |

第 36 步的 `send_message_osd_client` 定义在 `src/osd/OSD.h:send_message_osd_client`：

```cpp
void send_message_osd_client(Message *m, const ConnectionRef& con) {
  con->send_message(m);
}
```

第 39 步的 `Objecter::ms_fast_dispatch2`
（`src/osdc/Objecter.cc:ms_fast_dispatch2`）认 `CEPH_MSG_OSD_OPREPLY`
和 `CEPH_MSG_WATCH_NOTIFY` 两种类型：

```cpp
case CEPH_MSG_OSD_OPREPLY: {
  ...
  handle_osd_op_reply(cref.cast<MOSDOpReply>(m));
  return;
}
```

第 40 步 `handle_osd_op_reply` 在 `src/osdc/Objecter.cc:handle_osd_op_reply`。

### 9.11.5 快派还是排队

上面第 23 步走的是快派路径。这不是巧合：
`OSD::ms_can_fast_dispatch`（`src/osd/OSD.h:OSD`）
在 `case CEPH_MSG_OSD_OP:` 时返回 true。

这意味着 **`MOSDOp` 是在 OSD 的 I/O 线程里被 `ms_fast_dispatch` 接收的**，
不经过 `ms_dispatch` 线程的队列。

但真正干活还是在 op 线程池里：
`OSD::ms_fast_dispatch` 只建 `OpRequest`（`src/osd/OSD.cc:get_health_metrics`），
然后 `enqueue_op` 把 op 交给 PG 的队列，
真正的执行在 op 线程池的 `dequeue_op` 里。

**这条入口链第 01 章已经提过**：`ms_fast_dispatch` → `enqueue_op` → `dequeue_op`。

参见
[01 整体架构与一次写请求的完整链路](../../L2-architecture/learning-path/01-整体架构与一次写请求的完整链路.md)
里的 `OSD::ms_dispatch`（`src/osd/OSD.cc:ms_dispatch`）和
`OSD::ms_fast_dispatch`（`src/osd/OSD.cc:ms_fast_dispatch`）两处引用。

`OSD::ms_dispatch`（`src/osd/OSD.cc:ms_dispatch`）是**普通派发**路径，
处理那些没有走快派的消息。它拿 `osd_lock` 再调 `_dispatch`
（`src/osd/OSD.cc:_dispatch`）：

```cpp
bool OSD::ms_dispatch(Message *m)
{
  osd_lock.lock();
  if (is_stopping()) { osd_lock.unlock(); m->put(); return true; }
  _dispatch(m);
  osd_lock.unlock();
  return true;
}
```

### 9.11.6 客户端侧 `Objecter` 也是一个 Dispatcher

客户端的 `Objecter` 也继承 `Dispatcher`
（`src/osdc/Objecter.h:Objecter`），注册进 `objecter_messenger`
（`src/osd/OSD.cc:OSD`）。

它的 `ms_can_fast_dispatch_any()` 返回 true
（`src/osdc/Objecter.h:ms_can_fast_dispatch_any`），`ms_can_fast_dispatch` 只认
`CEPH_MSG_OSD_OPREPLY` 和 `CEPH_MSG_WATCH_NOTIFY`
两种。

所以**客户端收到的回复也是快派的**：在
`Objecter::ms_dispatch2`（`src/osdc/Objecter.cc:ms_dispatch2`）里，
`case CEPH_MSG_OSD_OPREPLY:` 直接
`ceph_abort("should be fast dispatched")`。

## 9.12 动手

### 9.12.1 客户端侧

客户端能直接看的东西不多，值得做的是看清线上跑哪种协议，以及打开消息层日志。

```bash
# 产生一条真实的 MOSDOp，并把消息层的调试日志打开
rados --debug-ms=1 -p rbd ls
rados --debug-ms=1 -p rbd put bench.bin /etc/hostname

# 抓包看 banner
tcpdump -i any -nn -A 'tcp port 6800 or tcp port 3300' | head -40
```

msgr2 客户端先发 `ceph v2\n`（`src/include/msgr.h:CEPH_BANNER_V2_PREFIX`，
发送点 `src/msg/async/ProtocolV2.cc:_wait_for_peer_banner`）；

msgr1 双方都发 `ceph v027`（`src/include/msgr.h:CEPH_BANNER`，
客户端 `src/msg/async/ProtocolV1.cc:send_client_banner`，服务端 `src/msg/async/ProtocolV1.cc:send_server_banner`）。

`debug_ms` 是真配置项：`src/common/subsys.h` 定义 `SUBSYS(ms, 0, 0)`，
`src/common/subsys.h` 按子系统批量生成 `debug_*`。

抓包里出现 `ceph v2` 就是 msgr2，出现 `ceph v027` 就是 msgr1。
msgr2 的客户端收到 msgr1 的 banner 会直接报错断开
（`src/msg/async/ProtocolV2.cc:_handle_peer_banner`）。

端口要分清：monitor 的 msgr2 默认端口是 3300
（`CEPH_MON_PORT_IANA`，`src/include/msgr.h:CEPH_MON_PORT_IANA`），
6789 是老的 `CEPH_MON_PORT_LEGACY`（`src/include/msgr.h:CEPH_MON_PORT_LEGACY`）；

OSD 从 6800 起绑（`ms_bind_port_min` 默认 6800，
`src/common/options/global.yaml.in`）。

`--debug-ms` 这个写法能生效，是因为配置项解析时会把短横线换成下划线
（`src/common/config.cc:parse_option` 拼出 `--<选项名>`，
`src/common/ceph_argparse.cc:va_ceph_argparse_witharg` 做归一化）。

### 9.12.2 服务端侧

OSD 的 admin socket 是这一层最顺手的观察窗。

```bash
# 列出这个 OSD 上有哪些 messenger 实例
ceph daemon osd.0 admin-socket messenger dump

# 看某一个 messenger 的连接详情（可选参数名是 msgr）
ceph daemon osd.0 admin-socket messenger dump msgr=client

# 看消息层的计数器
ceph daemon osd.0 admin-socket perf dump | grep msgr_

# 看此刻在途的请求
ceph daemon osd.0 admin-socket dump_ops_in_flight
ceph daemon osd.0 admin-socket dump_historic_ops
```

| 命令 | 注册位置 | 能看到什么 |
| --- | --- | --- |
| `messenger dump` | `src/msg/async/AsyncMessenger.cc:call` 分发，`src/msg/async/AsyncMessenger.cc:AsyncMessenger` 注册 | messenger 名字、监听地址、连接表 |
| `perf dump` | `src/common/ceph_context.cc:CephContext` 注册，`src/common/ceph_context.cc:_do_command` 处理 | `msgr_recv_messages` 等计数器 |
| `dump_ops_in_flight` | `src/osd/OSD.cc:final_init` | 已进 OSD、还没回的 op |

一个 OSD 上不止一个 messenger。`src/ceph_osd.cc:main` 建了七个，
客户端流量走 `client`，OSD 之间复制走 `cluster`，其余是心跳专用的。

计数器名字定义在 `src/msg/async/Stack.h:Worker`：
`msgr_recv_messages`、`msgr_send_messages`、`msgr_recv_bytes`、
`msgr_send_bytes`、`msgr_active_connections`、`msgr_created_connections`，

外加 `msgr_running_send_time`、`msgr_running_fast_dispatch_time` 两个耗时。
它们挂在 `AsyncMessenger::Worker-<id>` 这个 logger 下
（`src/msg/async/Stack.h:Worker`）。

要看压缩协商的结果，把消息层日志调到 10：

```bash
ceph config set osd.0 debug_ms 10
```

`debug_ms` 是运行时可改的（`src/common/config.cc:md_config_t` 设了 `FLAG_RUNTIME`），
值写 `10` 会被归一化成 `10/10`。

协商完成时 `ProtocolV2::handle_compression_done` 会打一行
`CompressionDoneFrame(is_compress=..., method=...)`
（`src/msg/async/ProtocolV2.cc:handle_compression_done`）。

### 9.12.3 断点表

在客户端进程（`rados` 或你的应用）挂 gdb，再在 OSD 进程挂一份，两边对着看。

| 想看什么 | 断在哪 | 期望看到 |
| --- | --- | --- |
| 消息从 messenger 交出去 | `src/msg/async/AsyncMessenger.cc:send_to` | `send_to` 入参是 `MOSDOp` |
| 连接层开始处理 | `src/msg/async/AsyncConnection.cc:send_msg` | `MessageRef&&` 已被移动 |
| 协议层入队 | `src/msg/async/ProtocolV1.cc:send_message` | `out_q[priority]` 里多一条 |
| 真正组帧 | `src/msg/async/ProtocolV1.cc:write_message` | `bl` 里有 tag+header+payload+footer |
| 落到 socket | `src/msg/async/AsyncConnection.cc:_try_send` | `_try_send` 返回没写出的字节数 |
| 对端读头 | `src/msg/async/ProtocolV1.cc:handle_message_header` | `current_header.type` 是类型号 |
| 造出 C++ 对象 | `src/msg/Message.cc:decode_message` | 返回一个 `MOSDOp` |
| 快派还是排队 | `src/msg/async/ProtocolV1.cc:handle_message_footer` | `fast_dispatch` 还是 `enqueue` |
| 快派进 handler | `src/osd/OSD.cc:ms_fast_dispatch` | `OSD::ms_fast_dispatch` 拿到消息 |
| 慢派进 handler | `src/osd/OSD.cc:ms_dispatch` | `OSD::ms_dispatch` 拿到消息 |
| 请求进 PG | `src/osd/OSD.cc:enqueue_op` | `OSD::enqueue_op` 入队 |
| PG 真正干活 | `src/osd/PrimaryLogPG.cc:do_op` | `PrimaryLogPG::do_op` |

msgr2 的对照组：`src/msg/async/ProtocolV2.cc:send_message`（发）、
`src/msg/async/ProtocolV2.cc:handle_message`（收）、
`src/msg/async/ProtocolV2.cc:send_compression_request`（压缩协商）。

### 9.12.4 源码阅读顺序

按这个顺序读，每一步都有前面读过的概念做支撑。

1. `src/include/msgr.h:ceph_msg_header` 和 `src/include/msgr.h:ceph_msg_footer`：两个头部结构体，10 分钟。
2. `src/msg/Message.cc:encode` 与 `src/msg/Message.cc:encode_trace`：`encode`/`decode` 骨架，20 分钟。
3. `src/msg/Message.cc:decode_trace`：类型号到类的 `switch`，15 分钟。
4. `src/msg/async/ProtocolV1.cc:send_message` 到 `src/msg/async/ProtocolV1.cc:write_message`：msgr1 的发，40 分钟。
5. `src/msg/async/ProtocolV1.cc:read_message_front` 到 `src/msg/async/ProtocolV1.cc:read_message_data`：msgr1 的收，40 分钟。
6. `src/msg/async/Protocol.h:CONTINUATION`：续传宏，读懂上面两段状态机，15 分钟。
7. `src/msg/DispatchQueue.cc:entry` 和 `src/msg/Messenger.h:Messenger`：派发分工，25 分钟。
8. `src/osd/OSD.cc:ms_fast_dispatch` 与 `src/osd/OSD.cc:enqueue_peering_evt`：接到 OSD 之后，20 分钟。

### 9.12.5 相关的测试文件

| 路径 | 目标名 | 覆盖什么 |
| --- | --- | --- |
| `src/test/msgr/test_msgr.cc` | `ceph_test_msgr` | 端到端：连接、认证、重连、双协议 |
| `src/test/msgr/test_frames_v2.cc` | `unittest_frames_v2` | msgr2 的帧编解码 |
| `src/test/msgr/test_comp_registry.cc` | `unittest_comp_registry` | 压缩插件注册表 |
| `src/test/msgr/perf_msgr_client.cc` | `ceph_perf_msgr_client` | 打流量的客户端 |
| `src/test/msgr/perf_msgr_server.cc` | `ceph_perf_msgr_server` | 接流量的服务端 |
| `src/test/msgr/test_async_driver.cc` | `ceph_test_async_driver` | 异步驱动 |
| `src/test/compressor/test_compression.cc` | `unittest_compression` | 压缩算法本体 |
| `src/test/compressor/compressor_plugin_example.cc` | `ceph_example` | 怎么写压缩插件 |
| `src/test/crimson/test_messenger.cc` | `unittest-seastar-messenger` | crimson 那套 messenger |

目标名在 `src/test/msgr/CMakeLists.txt`、`src/test/compressor/CMakeLists.txt`
和 `src/test/crimson/CMakeLists.txt` 里定义。

`src/test/msgr/test_msgr.cc` 里的 `SimpleTest`（`src/test/msgr/test_msgr.cc:SimpleTest`）和
`SimpleMsgr2Test`（`src/test/msgr/test_msgr.cc:SimpleMsgr2Test`）是最短的两条路径，值得先跑。

## 9.13 小结

- **帧有两套**：msgr1 是 tag + 固定头 + 三段 + 固定尾，msgr2 是 preamble + segment + epilogue。
- **类型注册只有一个入口**：`src/msg/Message.cc:decode_message` 的 `switch (type)`。
- **编解码靠三个纯虚函数**：`encode_payload`、`decode_payload`、`get_type_name`。
- **发送是异步的**：`send_to` 只把消息塞进 `out_q[priority]`。
- **接收是续传状态机**：msgr1 分五次读，header 到 footer。
- **派发分快慢两条**：快派在 I/O 线程进 handler，慢派排队给 `ms_dispatch` 线程。
- **CephX 不在消息层**：是握手期协商出的会话级结果，体现在 footer 的 `sig`。
- **压缩只有 msgr2 有**：靠两帧协商，粒度是一个 segment。

## 9.14 v22 对照表

| 老文章里通常这么写 | v22（本树）实际是 |
| --- | --- |
| 帧头在 `src/msg/msg_fmt.h` | 那文件只有 fmtlib 格式化器，头在 `src/include/msgr.h:ceph_msg_header` |
| 类型在 `src/msg/msg_types.cc` 注册 | 它管实体名和地址；注册是 `src/msg/Message.cc:decode_message` 的 `switch` |
| 有一个 `ceph_msg_type` 表 | 整棵树里没有这个符号 |
| 用 `Messenger::send` 发消息 | 接口叫 `send_to`（`src/msg/Messenger.h:Messenger`） |
| 有批量发送接口 | 没有用户可见的批量 API；批量在 `out_q[priority]` 出队时体现 |
| msgr2 在 `src/crimson/net/` | msgr2 在 `src/msg/async/`；crimson 是另一套 seastar 实现 |
| 测试在 `src/msg/test/` | 在 `src/test/msgr/`，另有 `src/test/compressor/`、`src/test/crimson/` |
| CephX 是一种消息类型 | 它是连接期的会话级认证，msgr2 走 `AUTH_*` 帧 |
| 压缩用全局开关 | 注册表在 `src/msg/compressor_registry.cc`，只有 msgr2 支持，要两帧协商 |
| `ceph osd perf dump` 能看消息层指标 | 本树没这条命令；用 `ceph daemon osd.0 admin-socket perf dump` |
| `debug_ms` 得手动加 | `debug_*` 按子系统批量生成（`src/common/config.cc:md_config_t`） |
| msgr1 已被弃用 | 仍在，`ms_bind_msgr1` 默认 true（`global.yaml.in`） |
| `Message` 的 `magic` 用来校验 | `magic` 只给日志看，线上防错位靠 CRC |
| 头部 CRC 在头里 | msgr1 是；msgr2 的头没有 `crc`，CRC 在尾块 |
| 派发就是 `ms_dispatch` | v22 分快派（`ms_fast_dispatch`）和慢派两条 |
| 压缩是整条消息压 | 粒度是帧的一个 segment |
| `osd perf` 属于 mon 命令 | `ceph osd perf` 在 mgr 侧只统计 commit/apply 延迟 |

## 9.15 相关阅读与源码入口

### 9.15.1 源码入口清单

| 想研究的东西 | 从哪读起 |
| --- | --- |
| 帧格式 | `src/include/msgr.h:ceph_msg_header`、`src/msg/async/frames_v2.h` |
| 消息类型与注册 | `src/include/ceph_fs.h`、`src/msg/Message.cc:decode_message` |
| 编解码 | `src/msg/Message.cc:encode`、`decode_message` |
| 收发路径 | `src/msg/async/ProtocolV1.cc:send_message`、`src/msg/async/ProtocolV1.cc:handle_message_header` |
| 派发分工 | `src/msg/Messenger.h:Messenger`、`src/msg/DispatchQueue.cc:pre_dispatch` |
| 认证与压缩 | `src/auth/cephx/`、`src/msg/compressor_registry.h` |
| OSD 侧落地 | `src/osd/OSD.cc:ms_fast_dispatch`、`src/osd/PrimaryLogPG.cc:do_op_impl` |

### 9.15.2 排查清单

- 消息发不出去：先 `ceph daemon osd.0 admin-socket messenger dump`，看连接在不在。
- 连接反复重建：看 `debug_ms` 日志里的 banner 交换，两端协议不对称就是它。
- 到了却不处理：查 `ms_can_fast_dispatch` 和 dispatcher 的注册顺序。
- 延迟高：看 `perf dump` 里的 `msgr_send_messages_queue_lat`（`src/msg/async/Stack.h:Worker`）。

### 9.15.3 继续往下读

- 上一章：[08 RADOS 对象语义](./08-RADOS对象语义.md)
- 下一章：[10 librados 客户端库那一侧](./10-librados客户端库那一侧.md)
- 全局索引：[Ceph 源码学习之路](../../L1-getting-started/ceph源码学习之路.md)
- 呼应：[01 整体架构与一次写请求的完整链路](../../L2-architecture/learning-path/01-整体架构与一次写请求的完整链路.md)
