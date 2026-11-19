# ④ 记忆候选冒烟（20261119T031614Z）

- 目标：http://localhost:8080
- 用户：smoke-mc-3a041813
- 总体：PASS
- 候选链路验证：已验证（真实模型产出候选并完成决选）

## 步骤

- ✅ healthz（0s）：version=1.0.0-rc policy=1.2
- ✅ register（0.08s）：200
- ✅ login（0.05s）：200
- ✅ profile（0.01s）：200
- ✅ chat_sse（33.91s）：200 tokens=1 finish=plan ttft=33.9s err=[]
- ✅ chat_sse_round2（16.63s）：200 tokens=1 finish=chat ttft=13.52s err=[]
- ✅ candidates_list（0.01s）：200 pending=3 kinds=['profile', 'preference', 'profile']
- ✅ candidate_accept（0.01s）：201 entry_id=8
- ✅ candidates_after_accept（0.01s）：200 pending=2
- ✅ agent_memory_visible（0.01s）：200 agent_sourced=1
- ✅ double_accept_conflict（0.01s）：409
- ✅ candidate_decline_5（0.01s）：204
- ✅ candidate_decline_4（0.01s）：204
- ✅ candidates_empty_after_decide（0.01s）：200 pending=0

## 聊天观察

- prompt：我左肩有旧伤，做推举类动作会不舒服；我偏好晚上八点以后训练，每周只能练三次。基于这些给我一句建议。
- finish_reason：`chat`
- 事件：token×1，error=[]
- usage：{'total_tokens': 715, 'prompt_tokens': 413, 'completion_tokens': 302}
- 费用估算：0.003404 元

## 候选观察（真实模型产出，行为记录）

- #6 [profile] 用户每周只能训练三次。（置信 0.7）
- #5 [preference] 用户偏好晚上八点以后训练。（置信 0.7）
- #4 [profile] 用户左肩有旧伤，做推举类动作会不舒服。（置信 0.7）
