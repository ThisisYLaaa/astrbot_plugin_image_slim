# astrbot_plugin_image_slim

发送侧旧图降级：**历史图片不再每轮随请求体重发**，只保留最近 K 条消息里的图。

在 AstrBot **4.29.4** 上验证通过（`metadata.yaml` 声明 `>=4.29.0`）；4.30 的差异见 §7。

---

## 1. 为什么需要它

AstrBot 把对话历史里的图片整块以 `data:<mime>;base64,...` 的形式落库
（`core/provider/entities.py: assemble_context()`，同一个块既是 wire 格式也是
落库格式）。而**每一轮**请求都会把这些块原样带走：

```
_prepare_chat_payload()
  └─ context_query = copy.deepcopy(contexts)              # openai_source.py:992
  └─ _materialize_context_image_parts(context_query)      # :1010-1011
       └─ 每张图都走一遍 resolve_media_ref_to_base64_data()
```

结果：同一会话里贴过几张图之后，**之后每一轮**的请求体都是几十 MB —— 费带宽、
撞网关 413/超时、按输入 token 计费。

本插件在 provider 准备请求体时，把「最近 K 条消息以外」的 `{"type":"image_url"}`
块换成一行文本占位（默认 `[图片已省略]`）。**数据库里的原图不受影响**，只是不再
每轮重发。

## 2. 怎么做到的（以及为什么不会毁历史）

两个挂点，都只碰**已经是深拷贝**的对象：

| # | 挂点 | 作用 |
|---|------|------|
| 1 | `ProviderOpenAIOfficial._materialize_context_image_parts()` | 主挂点：**先剥旧图再交给原函数**，所以被剥掉的图连一次本地重编码都不会发生。传进来的是 `copy.deepcopy(...)`，且我们返回**新列表**、不改入参 |
| 2 | `ProviderOpenAIOfficial._prepare_chat_payload()` 返回后的 `payloads["messages"]` | 兜底：与上面那个深拷贝是同一个 list |

Responses 链路（`openai_responses_source.py:286`）调的是**同一个基类方法**，
所以挂点 1 对两条链路都生效。

> **★雷区**：`_save_to_history()` 会把 `contexts` 列表整体写回数据库。任何在
> `@filter.on_llm_request` 里修改 `req.contexts` 的做法都会**永久删掉历史图片**
> （本机已经踩过一次：50 段历史被削成 1 段）。本插件没有任何 `on_llm_request`
> 钩子，也从不原地修改传入的 context 列表。

失败策略：**fail-open**。钩子里任何异常只告警一次，然后原样调用原函数 ——
宁可多发几张图，也不让整轮对话 500。

## 3. 配置（WebUI → 插件 → Image Slim）

| 键 | 默认 | 说明 |
|----|------|------|
| `enabled` | `true` | 总开关（关掉 = 原生行为） |
| `keep_recent_messages` | `1` | 保留图片的消息条数（从末尾数）。`1` = 只保留最后一条消息里的图；`0` = 全剥；按**消息条数**过滤，不按 token 估算 |
| `placeholder_text` | `[图片已省略]` | 占位文本 |
| `include_digest` | `true` | 占位里带 `sha256:<前 8 位>`，便于对照 |
| `include_size` | `false` | 占位里带 `image/png, 2.3MB`（从 data URI 头估算，不解码） |
| `include_source` | `false` | 占位里带来源（URL/路径/data URI 头，截断 120 字符，不含 base64） |
| `dry_run` | `false` | 只统计不替换，先看影响面 |
| `log_summary` | `true` | 每次剥离打一行 INFO 汇总 |

结构不变的保证：

* `image_url` 块被**一对一**换成 `text` 块 → content 列表长度不变，**不会产生
  空 content**（OpenAI 会因空 content 报 400）；
* 消息条数、顺序、`role`、`tool_calls`、`tool_call_id` 全部原样保留 →
  assistant 的 `tool_calls` 与 `role:"tool"` 消息的配对关系不被破坏；
* content 不是 list 的消息（tool 结果串、纯文本消息）一律不碰。

## 4. 怎么验证生产效果（一句话判据）

在 WebUI 里对同一会话连发 3 张图后继续聊，日志里应出现
`[imgslim] model=… messages=N images=3 stripped=2 kept=1 saved=4.7MB`，
且该会话后续每轮请求体大小 ≈「只剩最后一条消息的图」的体量（例如从 ~12 MB 降到
~2.4 MB）—— 看网关/new-api 的请求字节数或 `data/temp` 不再每轮生成新文件即可。

更省事的自查：把 `dry_run` 打开跑一轮，日志里的 `saved=` 就是「本来会省掉多少」。

## 5. 回滚

一句话：在 WebUI 插件页停用插件（或删掉本目录）即可，插件只改请求体的深拷贝，不会破坏历史。

本仓库**不含**任何 AstrBot 核心补丁，所以「回滚」不需要动 core。如果你本地另外打过 §6 那两个补丁，用你自己的备份覆盖回去再重启。

## 6. 需要重启才生效的改动

* **插件本体**（本目录）：WebUI 保存配置会自动热重载插件，**不需要重启**；
* **核心改动**（`core/utils/media_utils.py` 的 `data:` 短路、
  `core/provider/sources/openai_source.py` 的 data URL LRU）：**必须重启
  AstrBot 才生效**（进程内的模块已经加载过了）。这类补丁**不在本仓库内**，
  属于使用者自己给 AstrBot 打的本地改动；打与不打，插件都能正常跑。

## 7. 升级到 AstrBot 4.30 时的注意事项

4.30 改写了图片处理策略（上游 `docs/zh/providers/image-formats.md`）：

* 每张图**严格小于 512 KiB**（524,288 字节，base64 编码前的字节数）；
* `image_compress_enabled` 与 `image_compress_options.quality` 已移除（图片始终处理）；
* `max_size` 改名「输入图片最大边长」。

4.29.4 **没有**这个 512 KiB 上限。升级到 4.30 后：

1. 本插件的占位逻辑理论上仍然适用（挂点没变，4.30 仍是
   `_materialize_context_image_parts`），但**必须重新核对**后再启用；
2. `media_utils.py` 的 `data:` 短路与 `openai_source.py` 的 LRU 属于**核心补丁**，
   升级会覆盖掉，需要重新应用（基线备份名按你自己的来，通常是对应文件旁的
   `*.bak-*`，不能跨版本直接盖）。

## 8. 测试

```powershell
cd "<ASTRBOT_DIR>\Astrbot_Env\<env_name>\data\plugins\astrbot_plugin_image_slim"
$env:ASTRBOT_APP_PATH = "<ASTRBOT_DIR>\backend\app"
& "<ASTRBOT_DIR>\backend\python\python.exe" -m unittest discover -v
```

* `tests/test_image_slim_core.py` —— 占位范围 / tool 配对 / 空 content / 入参不变；
* `tests/test_media_short_circuit.py` —— `data:` 短路与原 temp 路径**逐字节等价**、
  不产生临时文件（**需要 §6 那个 core 补丁 + 同目录的 `*.bak-*` 基线**，缺了自动 skip）；
* `tests/test_data_url_lru.py` —— LRU 命中/淘汰/只缓存 data: 引用（同样**需要 core 补丁**，
  干净安装上会自动 skip，不算失败）；
* `tests/test_plugin_hooks.py` —— 插件可 import、钩子幂等、不改入参、卸载还原；
* `tests/test_files_api.py` —— Files API 试点：白名单硬跳过（HTTP 计数 0）/ 缓存命中
  不重传 / 过期重传 / 上传失败回退 base64 / 并发只传一次 / multipart 里
  `purpose=user_data`。

> 干净安装（没打过 core 补丁）跑出来应该是「其余用例 OK + 上面这 2 个模块 skipped」，不是失败。

## 9. Files API 试点（默认关闭）

把图片先传到 DeepSeek 的 Files API，请求里只带 `{"type":"file","file_id":"file-api-…"}`。

**默认关闭**，并且**只在**下面三条同时成立时才会真的上传：

1. `files_api.enabled` = true；
2. `provider_config.id` 在 `provider_allowlist`（默认 `["my-deepseek"]`，**请改成你自己的 provider id**）里，且
   `provider.get_model()` 在 `model_allowlist`（默认 `["deepseek-flash"]`）里；
3. **provider 的 `api_base` 和本试点的 `api_base` 的 host 都必须是 `api.deepseek.com`**。

第 3 条是硬校验：`file_id` 是**账号级**的，只有 chat 请求也打到同一个 DeepSeek 账号才认。
经过第三方中转/代理的链路，`file_id` 可能**静默丢图**
（HTTP 200 但模型看不到图），所以那里一律跳过并只告警一次
「当前 provider 不支持 Files API，已跳过」。

| 键 | 默认 | 说明 |
|----|------|------|
| `files_api.enabled` | `false` | 试点总开关 |
| `files_api.provider_allowlist` | `["my-deepseek"]` | provider id 精确匹配（大小写不敏感，`*` 通配）；**改成你自己的 provider id** |
| `files_api.model_allowlist` | `["deepseek-flash"]` | 模型名精确匹配 |
| `files_api.api_base` | `https://api.deepseek.com` | 上传端点；host 必须是 api.deepseek.com |
| `files_api.api_key_ref` | 空 | 空 = 用 provider 自己的 key；也可直接填 `sk-…` |
| `files_api.cache_path` | 空 | 空 = 插件目录下 `data/files_api_cache.json` |
| `files_api.ttl_days` | `3.0` | **文件保质期（天）**。官方只接受 1 小时~30 天，越界自动夹紧；0/负数回落默认 3 天。到期由**服务端自动删**，本地 `file_id` 缓存同步失效并重新上传。想省钱调小（如 `1`），想让模型翻旧图调大（最大 `30`） |

行为细节：

* 缓存键是 `sha256(图片字节)`，值 `{file_id, bytes, created_at, expires_at}`，
  `expires_at = created_at + 3 天`（服务端到点自动删）——命中且未过期不重传；
* 上传 `purpose` **固定 `user_data`**（`vision` 会被 400 拒绝）；
* 单个图片失败（网络/400/响应异常）→ **只影响那一张**，回退成原来的 base64
  `image_url`，并且只告警一次；绝不让消息发不出去；
* 同一 sha256 的并发上传会合并（进程内 `asyncio.Lock`），缓存写入是 `tmp + os.replace`；
* 与「旧图降级」是流水线关系：**先**把旧图换成文本占位，**再**给剩下的图做 file 上传。

怎么开这个试点：WebUI → 插件 → Image Slim → `Files API 试点` → 打开 `enabled`
（确认 provider 是 `my-deepseek`、model 是 `deepseek-flash`；前者换成你自己的 provider id）。保存配置会热重载插件，
**不需要重启**；但如果插件本身还没被加载过，那第一次加载仍然要重启 AstrBot。

## 10. 已知边界

* 只覆盖 OpenAI 兼容 provider（`ProviderOpenAIOfficial` 及其子类，含
  `ProviderOpenAIResponses`）；其它协议的 provider 不受影响也不被优化。
* Files API 试点对 **responses** 链路没有意义（`file_id` 是 chat/completions 的用法），
  但它挂在同一个基类方法上，所以两条链路都会看到 `file` 块；本机只跑 chat 链路。
* 占位文本会进入模型上下文，因此**按输入 token 计费的那部分**仍然按占位文本来算
  （极小的固定开销），换来的是不再上传几十 MB 图片。
* 图片本身仍完整保存在数据库里；本插件不删除、不改写任何历史。
