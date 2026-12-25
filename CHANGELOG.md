# 更新日志

## v3.0.2 (2026-12-25)

- 新增：自动迁移旧版插件数据。v3.0.0 把 `metadata.yaml` 的 author 从 `YourName` 改为 `twh808`，AstrBot 的 KV 按 `author/name` 隔离，旧数据留在 `yourname/astrbot_plugin_kuwo` 命名空间；本版启动时自动读取旧命名空间的 `kuwo_data` 并合并到新命名空间（写迁移标记，只迁一次）。
- 兼容更早期 `data/kuwo_data.json` 文件存储：自动合并到新数据并备份为 `kuwo_data.json.migrated.bak`。
- 兼容旧账号字段形态（list/dict/`phone#password` 单账号字段），按手机号去重补全；新命名空间里刚重建的空记录会继承旧记录的授权次数、绑定账号、提现记录与定时配置（已有新密码优先保留）。
- 旧版验证码/提现 cron 自动转为新默认；极早期 `auth_limit=0`（旧语义为“无限制”）自动迁移为 `-1`。
- 辅助文件 `sm_device_ids.json`、`umo_map.json`、`withdraw_sessions.json` 自动迁移到 AstrBot 推荐的 `data/plugin_data/astrbot_plugin_kuwo/` 持久化目录（更新插件不再丢失）。

## v3.0.1 (2026-12-25)

- 修复：授权次数为 0 时，定时获取验证码 / 立即获取 / 管理员发码 / 整点前自动发码全部被拦截，导致日志只显示“执行验证码定时任务”却不发送 `sendCode` 请求。
  - 现在**发验证码不再校验授权次数**（发码不扣授权，只有提现成功才扣授权并校验次数）。
  - 授权次数为 0 时提现仍会被拦截，属正常业务限制；需要提现到「酷我管理 → 修改授权次数」给对应用户加次数。
- 修复：验证码定时任务刚执行完时，调度器可能立刻再触发一次“整点前自动发码”，造成重复发码；新增 30 秒内去重。
- 启动日志会输出版本号 `v3.0.1`，便于确认新版本已生效。
- 旧版验证码 cron（`15 55 / 15 57 / 12 55`）加载时自动迁移为 `20 58 8,12,16,19 * * *`。

## v3.0.0 (2026-12-24)

- 同一会话发码 → 确认：会话状态落盘 `withdraw_sessions.json`，确认不再重新登录。
- 参数对齐真机 H5：`quotaId=30002`、`type=tixian`、重复 `appuid/appUid`、`verificationId`、iOS UA、`source=kwplayer_ip_12.1.2.0_TJ.ipa` 等。
- 整点快发：`PreparedRequest` + 连接池 + 预热 + 线程 `sleep_until` 并发发射，支持 `hedge`/`hedge_gap`。
- 支持 `sms_api` / adb 自动取码与 `verifyBindPhone (apiv=7)` 预校验。
