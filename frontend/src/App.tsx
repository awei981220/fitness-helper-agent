import { Navigate, NavLink, Route, Routes } from "react-router-dom";

import { useAuth } from "./store/auth";
import ChatPage from "./pages/ChatPage";
import LoginPage from "./pages/LoginPage";
import MemoriesPage from "./pages/MemoriesPage";
import ProfilePage from "./pages/ProfilePage";
import RightsPage from "./pages/RightsPage";

export default function App() {
  const { user, logout } = useAuth();

  if (user === null) {
    return <div className="page-center muted">加载中…</div>;
  }
  if (user === false) {
    return (
      <Routes>
        <Route path="*" element={<LoginPage />} />
      </Routes>
    );
  }

  return (
    <div className="shell">
      <aside className="sidenav">
        <div className="brand">健身助手</div>
        <nav>
          <NavLink to="/chat">对话</NavLink>
          <NavLink to="/profile">档案</NavLink>
          <NavLink to="/memories">记忆</NavLink>
          <NavLink to="/rights">数据权利</NavLink>
        </nav>
        <div className="side-foot">
          <div className="muted small">{user.username}</div>
          <button className="btn ghost" onClick={() => void logout()}>
            退出登录
          </button>
        </div>
      </aside>
      <main className="content">
        <Routes>
          <Route path="/" element={<Navigate to="/chat" replace />} />
          <Route path="/chat" element={<ChatPage />} />
          <Route path="/profile" element={<ProfilePage />} />
          <Route path="/memories" element={<MemoriesPage />} />
          <Route path="/rights" element={<RightsPage />} />
          <Route path="*" element={<Navigate to="/chat" replace />} />
        </Routes>
      </main>
    </div>
  );
}
