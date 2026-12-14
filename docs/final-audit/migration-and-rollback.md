# 迁移与回滚

S0基线Alembic唯一head0047。既有0044—0047包含Memory生命周期、原生上下文代际、Plan发布意图和Document发布代际。任何新变更采用新迁移，不改写已发布迁移。生产/历史数据库存量未查询，未执行生产迁移或删除旧表、用户数据、索引。后续只对隔离临时数据库验证升级/回退；真实旧库退役仅交付方案。

## S1：0048

新增User.auth_revision、RefreshToken.revoked_at/revocation_reason及rotated_from索引，不改写0047或更早迁移，不删User/token行。已有active用户代际1兼容无ar旧JWT；已有disabled用户代际至少2，防止解封恢复旧凭据。正常轮换、手动logout、reset、disabled及盗用replay分开记录，不储存后继明文。

隔离临时PG中 `0048→0047→0048→0047→head` 验证通过（1 passed，8.05秒），ID及token hash保留。尚未执行生产升级。生产升级需评估索引/DDL锁及短暂停止认证写入；回退需停新代码并按逆序处理。回退后旧代码不识别auth_revision，必须由运营安全轮换JWT签名密钥并重新登录，不能把旧凭据重新有效称为安全回滚；本任务不自动改密钥或执行生产降级。
