"""
隔离性专项测试（1D，隔离防线的第五道：自动化兜底）

覆盖：
1. 接口审计：repository 所有公开函数必须带 user_id 参数（白名单除外）；
2. 全数据面隔离：A 用户的任何数据对 B 用户不可见；
3. 越权攻击尝试：按 id 直接访问他人资源必须被拒绝。

运行方式（在项目根目录）：
    python -m unittest tests.test_isolation -v
"""

import ast
import inspect
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from storage import repository as repo
from storage.engine import init_db
from storage.errors import NotFoundError
from _support import reset_engine


class IsolationTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()

    def tearDown(self):
        reset_engine()
        if self._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_url
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp.name + suffix)
            except OSError:
                pass


# 合法例外：
# - get_user_by_username：认证流程按用户名查用户（登录前不知道 user_id）
# - create_user：用户注册本身是"用户尚未存在"的操作，天然无 user_id
# - get_exercise / list_exercises（2A/B2-1/E1/D12）：exercises 是全局只读
#   共享动作目录，无 user_id 维度；seed 只走迁移，运行期无公开写接口
# - 2B/B2-7 令牌生命周期：登录/刷新/登出/找回发生在认证完成之前，
#   一律按令牌 hash / jti 定位（hash 即不可枚举凭证），天然无 user_id；
#   purge_due_deletions 为系统级到期清理（管理员操作），按时间扫描
_NO_USER_ID_WHITELIST = {
    "get_user_by_username", "create_user", "get_exercise", "list_exercises",
    "get_refresh_token", "revoke_refresh_token", "rotate_refresh_token",
    "revoke_access_token", "is_access_token_revoked",
    "consume_password_reset", "purge_due_deletions",
    # R-2B-31：revoked_tokens 过期行系统级清扫（按时间扫描，与
    # purge_due_deletions 同类；触发点固定为吊销/登出写路径）
    "purge_expired_revoked_tokens",
    # 上线门禁第 1 批（§5.3）：系统级按时间扫描的维护任务，Z4 调度/
    # 维护角色调用（G-05），应用角色经 RLS fail-closed 不可执行
    "purge_expired_password_resets", "purge_expired_refresh_tokens",
    "archive_stale_sessions",
    # R-M2-08：已决记忆候选到期清理——系统级按时间扫描（与
    # archive_stale_sessions 同类），pending 永不清理
    "purge_decided_memory_candidates",
    # ⑥-4/R-⑥0-02：向量表 user_id 必须从 memory_entries 行同源取值，
    # 不接受调用方分别传入；删除为维护/事务内清理（调用方已校验归属）
    "save_memory_embedding", "delete_memory_embedding",
    # ⑥-4：维护回填按用户扫描（系统级，与 purge_* 同类）
    "list_user_ids",
}


class TestInterfaceAudit(IsolationTestBase):
    """第一道+第二道防线的自动化审计：接口层强制用户维度。"""

    def test_all_public_functions_require_user_id(self):
        offenders = []
        for name, fn in inspect.getmembers(repo, inspect.isfunction):
            if name.startswith("_") or name in _NO_USER_ID_WHITELIST:
                continue
            if fn.__module__ != "storage.repository":
                continue
            params = inspect.signature(fn).parameters
            if "user_id" not in params:
                offenders.append(name)
        self.assertEqual(offenders, [],
                         f"以下函数缺少 user_id 参数：{offenders}")


class TestFullDataIsolation(IsolationTestBase):
    """A 用户写入全类型数据，B 用户任何视角都不可见。"""

    def setUp(self):
        super().setUp()
        self.alice = repo.create_user("alice", "h")
        self.bob = repo.create_user("bob", "h")
        d = date.today()
        # Alice 写满全数据面
        repo.save_profile(self.alice, {"目标": "减脂"})
        # 2A/D4：打卡不再携带体重（统一走 body_records）
        repo.upsert_checkin(self.alice, d, True, True)
        repo.upsert_body_record(self.alice, d, weight_kg=60.0)
        repo.create_plan(self.alice, {"week": 1})
        repo.add_workout_log(self.alice, d, "深蹲", sets=[{"reps": 5}])
        repo.add_memory_entry(self.alice, kind="preference", content="A的偏好")
        self.sid = repo.create_session(self.alice)
        repo.append_message(self.sid, self.alice, "user", "A的私密对话")

    def test_bob_sees_nothing(self):
        self.assertIsNone(repo.get_current_profile(self.bob))
        self.assertEqual(repo.list_checkins(self.bob), [])
        self.assertEqual(repo.list_body_records(self.bob), [])
        self.assertIsNone(repo.get_active_plan(self.bob))
        self.assertEqual(repo.list_user_sessions(self.bob), [])
        self.assertEqual(repo.list_memory_entries(self.bob), [])

    def test_alice_sees_her_own(self):
        self.assertIsNotNone(repo.get_current_profile(self.alice))
        self.assertEqual(len(repo.list_checkins(self.alice)), 1)
        self.assertEqual(len(repo.list_messages(self.sid, self.alice)), 1)

    def test_direct_id_attacks_denied(self):
        d = date.today()
        # 用猜测/遍历 id 的方式尝试触碰他人资源
        # B1-2：不存在与他人统一抛 NotFoundError（同文案，防枚举）
        with self.assertRaises(NotFoundError):
            repo.list_messages(self.sid, self.bob)          # 他人会话
        with self.assertRaises(NotFoundError):
            repo.append_message(self.sid, self.bob, "user", "注入")
        # 注入失败后会话未被污染
        self.assertEqual(len(repo.list_messages(self.sid, self.alice)), 1)

    def test_checkin_upsert_for_bob_does_not_touch_alice(self):
        d = date.today()
        repo.upsert_checkin(self.bob, d, False, False)
        alice_checkin = repo.list_checkins(self.alice)[0]
        self.assertTrue(alice_checkin["workout_done"])  # Alice 数据原样


class TestRagDependencyWhitelist(unittest.TestCase):
    """R-⑥0-09：`rag/` 是纯 Python 核心，依赖面必须是白名单。

    - 只允许标准库与 `rag` 自身；
    - `httpx` 只允许出现在 `rag/embedders/`；
    - 禁止 import `storage/`、`agent/`、`api/`、`knowledge/`、`memory/`；
    - `memory/`、`knowledge/` 依赖 `rag/` 是允许方向（不在本用例断言）。
    """

    RAG_DIR = Path(__file__).resolve().parent.parent / "rag"
    FORBIDDEN = {"storage", "agent", "api", "knowledge", "memory"}

    def _imports(self):
        for path in sorted(self.RAG_DIR.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        yield path, alias.name.split(".")[0]
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        continue
                    if node.module:
                        yield path, node.module.split(".")[0]

    def test_only_stdlib_and_rag(self):
        allowed = set(sys.stdlib_module_names) | {"rag", "httpx", "pypdf"}
        offenders = [
            f"{path.relative_to(self.RAG_DIR)} -> {name}"
            for path, name in self._imports()
            if name not in allowed
        ]
        self.assertEqual(offenders, [], f"rag 出现白名单外依赖：{offenders}")

    def test_forbidden_layers_absent(self):
        offenders = [
            f"{path.relative_to(self.RAG_DIR)} -> {name}"
            for path, name in self._imports()
            if name in self.FORBIDDEN
        ]
        self.assertEqual(offenders, [], f"rag 反向依赖上层包：{offenders}")

    def test_httpx_only_in_embedders(self):
        offenders = [
            str(path.relative_to(self.RAG_DIR))
            for path, name in self._imports()
            if name == "httpx" and "embedders" not in path.parts
        ]
        self.assertEqual(offenders, [], f"httpx 只允许在 embedders：{offenders}")

    def test_pypdf_only_in_pdf_reader(self):
        """⑥-6a：pypdf 只允许在 rag/readers/pdf.py（运行时懒加载）。"""
        offenders = [
            str(path.relative_to(self.RAG_DIR))
            for path, name in self._imports()
            if name == "pypdf"
            and not (path.parent.name == "readers" and path.name == "pdf.py")
        ]
        self.assertEqual(offenders, [], f"pypdf 只允许在 readers/pdf.py：{offenders}")


if __name__ == "__main__":
    unittest.main()
