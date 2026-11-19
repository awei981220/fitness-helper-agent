import { useEffect, useState } from "react";
import type { FormEvent } from "react";

import { ApiError, getPolicyClauses, getPolicyVersion } from "../api/client";
import { useAuth } from "../store/auth";

/** R-FE-08：政策版本不再硬编码，启动时由后端 /healthz 下发。 */
export default function LoginPage() {
  const { login } = useAuth();
  const [mode, setMode] = useState<"login" | "register">("login");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [consent, setConsent] = useState(false);
  const [policyVersion, setPolicyVersion] = useState<string | null>(null);
  const [clauses, setClauses] = useState<ReturnType<
    typeof getPolicyClauses>>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    void getPolicyVersion()
      .then((v) => {
        setPolicyVersion(v);
        setClauses(getPolicyClauses());   // R-35-01：随版本一并下发
      })
      // R-FE-10：版本拉取失败保持 null（未知），注册一律拦截
      .catch(() => setPolicyVersion(null));
  }, []);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    // R-FE-10：政策版本未知（healthz 失败/未返回）时禁止注册，
    // 避免无 consent_version 提交导致 consent_up_to_date=false
    if (mode === "register" && !policyVersion) {
      setError("隐私政策版本加载中或不可用，暂不能注册，请稍后重试");
      return;
    }
    if (mode === "register" && !consent) {
      setError("注册需同意隐私政策（当前版本 " + policyVersion + "）");
      return;
    }
    setBusy(true);
    try {
      await login(mode, username, password,
                  mode === "register" ? (policyVersion ?? undefined)
                  : undefined);
    } catch (err) {
      setError(err instanceof ApiError
        ? `${err.detail}（${err.code}）` : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="page-center">
      <div className="card login-wrap">
        <h1>健身助手</h1>
        <div className="muted small">训练 · 饮食 双线智能规划</div>
        <div className="login-tabs">
          <button className={mode === "login" ? "btn primary" : "btn"}
                  onClick={() => setMode("login")}>登录</button>
          <button className={mode === "register" ? "btn primary" : "btn"}
                  onClick={() => setMode("register")}>注册</button>
        </div>
        {error && <div className="error-banner">{error}</div>}
        <form onSubmit={(e) => void onSubmit(e)}>
          <div className="field">
            <label>用户名</label>
            <input value={username} required minLength={3} maxLength={64}
                   onChange={(e) => setUsername(e.target.value)} />
          </div>
          <div className="field">
            <label>密码（至少 8 位）</label>
            <input type="password" value={password} required
                   minLength={mode === "register" ? 8 : 1}
                   onChange={(e) => setPassword(e.target.value)} />
          </div>
          {mode === "register" && (
            <div className="field">
              {clauses && (
                <div className="small muted policy-clauses">
                  <p><strong>消息保留：</strong>{clauses.message_retention}</p>
                  <p><strong>外部 AI 处理：</strong>{clauses.ai_data_flow}</p>
                </div>
              )}
              <label>
                <input type="checkbox" checked={consent}
                       onChange={(e) => setConsent(e.target.checked)} />
                {" "}我已阅读并同意隐私政策
                {policyVersion ? ` v${policyVersion}` : "（版本加载中…）"}
              </label>
            </div>
          )}
          <button className="btn primary" disabled={busy} style={{
            width: "100%",
          }}>
            {busy ? "处理中…" : mode === "login" ? "登录" : "注册并登录"}
          </button>
        </form>
      </div>
    </div>
  );
}
