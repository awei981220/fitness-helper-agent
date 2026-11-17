"""隐私政策版本与保留策略告知（上线门禁 G-18/G-29）。

消息 180 天归档删除属保留策略变更，必须用户可见：隐私政策升版
（本条告知入 v1.1），consent 版本随更新由用户重新同意（record_consent
机制已有）；用户可见文案在前端联调批落地，本批先在 API 账户信息
响应附 message_retention_days 字段（api/routes/account.py）。

版本沿革：
- v1.0：初版（同意机制上线：consent 记录导出/删除/账号权利，无
  消息自动清理条款）；
- v1.1（本批）：新增消息明细保留条款——会话闲置或关闭超过 180 天后
  消息明细归档删除；保留最新归档窗口的会话摘要（角色分布与首末内容
  摘录）与完整时间线；早期归档正文不永久保留；账号删除流程不受影响。
"""

from storage import repository as repo

PRIVACY_POLICY_VERSION = "1.1"

# 保留策略告知条款（隐私政策 v1.1 增量条款全文；前端联调批展示用）
MESSAGE_RETENTION_CLAUSE = (
    "会话闲置或关闭超过 180 天后，消息明细将被归档删除；保留最新归档"
    "窗口的会话摘要（角色分布与首末内容摘录）与完整时间线，早期归档"
    "正文不永久保留；账号删除仍走即时软删 + 30 天宽限 + 硬删流程，"
    "不受影响。")

# 与 repository 的保留期常量同源（单一事实源在 storage 层）
MESSAGE_RETENTION_DAYS = repo.MESSAGE_RETENTION_DAYS
