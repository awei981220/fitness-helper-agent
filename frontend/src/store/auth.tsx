import { createContext, useCallback, useContext, useEffect, useState }
  from "react";
import type { ReactNode } from "react";

import { api, authLogin, authLogout, hasAccessToken, refreshTokens,
         setAccessToken } from "../api/client";
import type { AccountInfo } from "../api/types";

interface AuthState {
  /** null=加载中；false=未登录；对象=已登录 */
  user: AccountInfo | false | null;
  login: (mode: "login" | "register", username: string, password: string,
          consentVersion?: string) => Promise<void>;
  logout: () => Promise<void>;
  refreshAccount: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AccountInfo | false | null>(null);

  const loadAccount = useCallback(async () => {
    const info = await api<AccountInfo>("/api/v1/account");
    setUser(info);
  }, []);

  // 启动恢复：refresh Cookie 仍在 → 静默续期并加载账户；否则登出态
  useEffect(() => {
    (async () => {
      try {
        await refreshTokens();
        await loadAccount();
      } catch {
        setAccessToken(null);
        setUser(false);
      }
    })();
  }, [loadAccount]);

  // access 15 分钟过期：提前 60s 后台续期（心跳式保活）
  useEffect(() => {
    if (!user) return;
    const timer = window.setInterval(() => {
      if (hasAccessToken()) {
        refreshTokens().catch(() => setUser(false));
      }
    }, 14 * 60 * 1000);
    return () => window.clearInterval(timer);
  }, [user]);

  const login = useCallback(
    async (mode: "login" | "register", username: string, password: string,
           consentVersion?: string) => {
      await authLogin(mode, username, password, consentVersion);
      await loadAccount();
    }, [loadAccount]);

  const logout = useCallback(async () => {
    await authLogout();
    setUser(false);
  }, []);

  const refreshAccount = useCallback(async () => {
    await loadAccount();
  }, [loadAccount]);

  return (
    <AuthContext.Provider value={{ user, login, logout, refreshAccount }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth 必须在 AuthProvider 内使用");
  return ctx;
}
