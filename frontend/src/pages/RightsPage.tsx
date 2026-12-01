import { useEffect, useState } from "react";

import { api, ApiError, getPolicyVersion } from "../api/client";
import { useAuth } from "../store/auth";

/** 数据权利页：导出（JSON/CSV）、隐私同意、账号删除/恢复。
 * R-FE-08：政策版本由后端 /healthz 下发，不再硬编码。 */
export default function RightsPage() {
  const { user, refreshAccount, logout } = useAuth();
  const [error, setError] = useState<string | null>(null);
  const [tip, setTip] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [password, setPassword] = useState("");
  const [policyVersion, setPolicyVersion] = useState("");

  useEffect(() => {
    void getPolicyVersion().then(setPolicyVersion).catch(() => undefined);
  }, []);

  const run = async (fn: () => Promise<void>, okMsg: string) => {
    setError(null);
    setTip(null);
    try {
      await fn();
      if (okMsg) setTip(okMsg);
    } catch (e) {
      setError(e instanceof ApiError ? `${e.detail}（${e.code}）`
        : String(e));
    }
  };

  const exportJson = () => void run(async () => {
    const data = await api<Record<string, unknown>>("/api/v1/export");
    const blob = new Blob([JSON.stringify(data, null, 2)],
                          { type: "application/json" });
    triggerDownload(blob, "fitness-export.json");
  }, "JSON 导出已开始下载");

  const exportCsv = () => void run(async () => {
    const text = await api<string>("/api/v1/export/csv", { rawText: true });
    const blob = new Blob(["\ufeff" + text], { type: "text/csv" });
    triggerDownload(blob, "fitness-export.csv");
  }, "CSV 导出已开始下载");

  function triggerDownload(blob: Blob, filename: string) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  }

  const giveConsent = () => void run(async () => {
    const version = await getPolicyVersion();
    await api("/api/v1/account/consent", {
      method: "POST", body: { version } },
    );
    await refreshAccount();
    setPolicyVersion(version);
    setTip(`已记录隐私政策 v${version} 同意`);
  }, "");

  const deleteAccount = () => void run(async () => {
    await api("/api/v1/account/delete", {
      method: "POST", body: { password },
    });
    setConfirming(false);
    setPassword("");
    await logout();
  }, "账号已删除");

  return (
    <div>
      <h2>数据权利</h2>
      <p className="muted small">
        你的数据可查、可导出、可删除。删除为墓碑软删（宽限期内可恢复），
        保留期内备份仍可能含你的数据（详见隐私政策）。
      </p>
      {error && <div className="error-banner">{error}</div>}
      {tip && <div className="card" style={{ color: "var(--ok)",
        fontSize: 13 }}>{tip}</div>}

      <div className="card">
        <h3 style={{ marginTop: 0 }}>隐私同意</h3>
        <p className="small">
          当前政策版本 v{policyVersion || "…"}；
          {user && user.consent_up_to_date
            ? "你的同意已覆盖当前版本。"
            : "你的同意尚未覆盖当前版本，请重新确认。"}
        </p>
        {user && user.privacy_clauses && (
          <div className="small muted" style={{ textAlign: "left" }}>
            <p style={{ marginBottom: 4 }}>
              <strong>消息保留（v1.1 起）：</strong>
              {user.privacy_clauses.message_retention}
            </p>
            <p style={{ marginBottom: 4 }}>
              <strong>外部 AI 处理（v1.2 起）：</strong>
              {user.privacy_clauses.ai_data_flow}
            </p>
            <p style={{ marginBottom: 4 }}>
              <strong>记忆向量化（v1.3 起）：</strong>
              {user.privacy_clauses.embedding}
            </p>
          </div>
        )}
        <button className="btn" onClick={giveConsent}>同意当前版本</button>
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>导出我的数据</h3>
        <p className="muted small">JSON 为全量结构化导出；CSV 带 BOM，
          可直接用 Excel 打开。</p>
        <div style={{ display: "flex", gap: 8 }}>
          <button className="btn primary" onClick={exportJson}>
            导出 JSON</button>
          <button className="btn" onClick={exportCsv}>导出 CSV</button>
        </div>
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0, color: "var(--danger)" }}>删除账号</h3>
        {!confirming ? (
          <button className="btn danger"
                  onClick={() => setConfirming(true)}>我要删除账号</button>
        ) : (
          <div>
            <p className="small" style={{ color: "var(--danger)" }}>
              删除后即刻无法登录与访问数据；宽限期内可凭口令撤销删除。
              此操作不可绕过，请确认。
            </p>
            <div className="field" style={{ maxWidth: 320 }}>
              <label>输入密码确认</label>
              <input type="password" value={password}
                     onChange={(e) => setPassword(e.target.value)} />
            </div>
            <div style={{ display: "flex", gap: 8 }}>
              <button className="btn danger" disabled={!password}
                      onClick={deleteAccount}>确认删除</button>
              <button className="btn ghost"
                      onClick={() => setConfirming(false)}>取消</button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
