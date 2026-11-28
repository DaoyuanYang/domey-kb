# API 设计规范

适用范围：Atlas 数据平台对外 OpenAPI 及内部服务间 REST 调用。评审入口：架构组周会（周三）。

## REST 约定与版本化

- 资源用名词复数：`/api/v1/dashboards`；动作用 HTTP 动词表达，创建用 `POST`，不搞 `/createDashboard` 这种。
- 版本放路径：`/api/v1`。破坏性变更升大版本并保留旧版 6 个月；新增字段、新增端点不算破坏性。**看板**相关端点因 v3.7 要加外部分享，12 月会新增 `/dashboards/{id}/shares`，不改旧接口。
- 时间统一 RFC 3339 带时区；金额最小单位（分）避免浮点。

## 错误码表（节选）

| HTTP | code | 含义 |
|---|---|---|
| 400 | `invalid_param` | 参数校验失败，message 里给字段名 |
| 401 | `token_expired` | token 过期，客户端应轮换后重试 |
| 403 | `tenant_forbidden` | 跨租户访问被拒，禁止重试 |
| 409 | `resource_conflict` | 版本冲突，返回最新 `etag` |
| 429 | `rate_limited` | 限流，响应头带 `Retry-After` |
| 500 | `internal_error` | 服务端异常，message 只放 trace id |

## 分页、幂等与鉴权

- 分页用游标：`?cursor=xxx&limit=50`，上限 200；禁止 offset 深翻页（大数据量下会拖垮查询）。
- 写操作幂等：客户端传 `Idempotency-Key` 头，服务端 24 小时内去重，返回首次结果。
- 鉴权用 Bearer token，默认有效期 2 小时；刷新 token 走 `/auth/rotate`，**轮换**窗口 30 秒，旧 token 在窗口内仍可用，保证长连接任务不断。私有化客户可把有效期调到 24 小时，配置项 `AUTH_TOKEN_TTL`。
- 所有端点必须过租户中间件；新增接口在 CI 里没有 `tenant_id` 测试用例的直接挂掉。
