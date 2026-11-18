import { useCallback, useEffect, useState } from "react";

import { api, ApiError } from "../api/client";

/** 档案字段（tools/profile.py 契约；训练/饮食双线共用一份档案）。 */
interface ProfileForm {
  sex: string;
  age: string;
  height_cm: string;
  weight_kg: string;
  primary_goal: string;
  goal_horizon_weeks: string;
  environment: string;
  days_per_week: string;
  session_minutes: string;
  experience: string;
  daily_activity: string;
  dietary_restrictions: string;   // 逗号分隔输入
  eat_out_freq: string;
  diseases: string;
  injuries: string;
  medications: string;
  /** 红线筛查三题（R-FE-03）：空串=未回答，保存前必须作答，
   *  禁止默认 false 绕过 B2-5 健康红线。 */
  pregnancy: "" | "yes" | "no";            // 仅女性显示并必填
  ed_weight_distress: "" | "yes" | "no";
  ed_binge_purge: "" | "yes" | "no";
}

const EMPTY: ProfileForm = {
  sex: "male", age: "", height_cm: "", weight_kg: "",
  primary_goal: "减脂", goal_horizon_weeks: "12",
  environment: "商业健身房", days_per_week: "3",
  session_minutes: "30-60", experience: "新手(<6月)",
  daily_activity: "久坐", dietary_restrictions: "",
  eat_out_freq: "几乎自己做饭", diseases: "无", injuries: "无",
  medications: "无",
  pregnancy: "", ed_weight_distress: "", ed_binge_purge: "",
};

const GOALS = ["减脂", "增肌", "维持健康", "提升力量", "改善体态"];
const ENVIRONMENTS = ["商业健身房", "居家无器械", "居家哑铃", "户外"];
const EXPERIENCES = ["新手(<6月)", "初级(6-12月)", "中级(1-3年)",
  "高级(3年+)"];
const ACTIVITIES = ["久坐", "轻度活动", "中度活动", "重度活动"];

export default function ProfilePage() {
  const [form, setForm] = useState<ProfileForm>(EMPTY);
  const [schemaVersion, setSchemaVersion] = useState<number | null>(null);
  const [history, setHistory] = useState<Record<string, unknown>[]>([]);
  const [dietTarget, setDietTarget] = useState<Record<string, unknown> | null>(
    null);
  const [error, setError] = useState<string | null>(null);
  const [savedTip, setSavedTip] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const data = await api<{ profile: Record<string, unknown> | null;
                               schema_version: number | null }>(
        "/api/v1/profile");
      if (data.profile) {
        setSchemaVersion(data.schema_version);
        const p = data.profile;
        const list = (v: unknown) => Array.isArray(v) ? v.join(",") : "";
        setForm({
          sex: String(p["sex"] ?? "male"),
          age: String(p["age"] ?? ""),
          height_cm: String(p["height_cm"] ?? ""),
          weight_kg: String(p["weight_kg"] ?? ""),
          primary_goal: String(p["primary_goal"] ?? "减脂"),
          goal_horizon_weeks: String(p["goal_horizon_weeks"] ?? "12"),
          environment: String(p["environment"] ?? "商业健身房"),
          days_per_week: String(p["days_per_week"] ?? "3"),
          session_minutes: String(p["session_minutes"] ?? "30-60"),
          experience: String(p["experience"] ?? "新手(<6月)"),
          daily_activity: String(p["daily_activity"] ?? "久坐"),
          dietary_restrictions: list(p["dietary_restrictions"]),
          eat_out_freq: String(p["eat_out_freq"] ?? "几乎自己做饭"),
          diseases: list(p["diseases"]) || "无",
          injuries: list(p["injuries"]) || "无",
          medications: String(p["medications"] ?? "无"),
          pregnancy: p["pregnancy"] === true ? "yes"
            : p["pregnancy"] === false ? "no" : "",
          ed_weight_distress: p["ed_weight_distress"] === true ? "yes"
            : p["ed_weight_distress"] === false ? "no" : "",
          ed_binge_purge: p["ed_binge_purge"] === true ? "yes"
            : p["ed_binge_purge"] === false ? "no" : "",
        });
      }
      const h = await api<{ history: Record<string, unknown>[] }>(
        "/api/v1/profile/history");
      setHistory(h.history);
      try {
        const d = await api<Record<string, unknown>>("/api/v1/diet/target");
        setDietTarget(d);
      } catch {
        setDietTarget(null); // 档案未建好时无目标，非错误
      }
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const set = (key: keyof ProfileForm) =>
    (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
      setForm((f) => ({ ...f, [key]: e.target.value }));

  const save = async () => {
    setError(null);
    setSavedTip(null);
    // R-FE-03 fail-closed：红线三题未作答即阻止保存（女性孕产必填；
    // 男性孕产恒 false，由后端一致性校验兜底）。
    if (form.sex === "female" && form.pregnancy === "") {
      setError("健康信息：请回答是否怀孕或备孕");
      return;
    }
    for (const [q, label] of [
      [form.ed_weight_distress, "是否因体重/进食感到强烈痛苦"],
      [form.ed_binge_purge, "近 3 个月是否有暴食/催吐行为"],
    ] as const) {
      if (q === "") {
        setError(`健康信息：请回答「${label}」`);
        return;
      }
    }
    const toList = (s: string) => s.split(/[,，]/).map((x) => x.trim())
      .filter(Boolean);
    const num = (s: string) => (s.trim() === "" ? undefined : Number(s));
    const bool = (v: "" | "yes" | "no") => v === "yes";
    const profile: Record<string, unknown> = {
      sex: form.sex,
      age: num(form.age),
      height_cm: num(form.height_cm),
      weight_kg: num(form.weight_kg),
      primary_goal: form.primary_goal,
      goal_horizon_weeks: num(form.goal_horizon_weeks),
      environment: form.environment,
      days_per_week: num(form.days_per_week),
      session_minutes: form.session_minutes,
      experience: form.experience,
      daily_activity: form.daily_activity,
      dietary_restrictions: toList(form.dietary_restrictions),
      eat_out_freq: form.eat_out_freq,
      diseases: toList(form.diseases),
      injuries: toList(form.injuries),
      medications: form.medications,
      pregnancy: form.sex === "female" ? bool(form.pregnancy) : false,
      ed_weight_distress: bool(form.ed_weight_distress),
      ed_binge_purge: bool(form.ed_binge_purge),
    };
    try {
      await api("/api/v1/profile", {
        method: "PUT",
        body: { profile, expected_version: schemaVersion ?? undefined },
      });
      setSavedTip("已保存（红线评估将在下次生成计划前自动重跑）");
      await load();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    }
  };

  return (
    <div>
      <h2>个人档案</h2>
      {error && <div className="error-banner">{error}</div>}
      {savedTip && <div className="card" style={{ color: "var(--ok)",
        fontSize: 13 }}>{savedTip}</div>}

      <div className="card">
        <h3 style={{ marginTop: 0 }}>训练侧</h3>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr",
                      gap: 12 }}>
          <div className="field">
            <label>性别</label>
            <select value={form.sex} onChange={set("sex")}>
              <option value="male">男</option>
              <option value="female">女</option>
            </select>
          </div>
          <div className="field">
            <label>年龄</label>
            <input type="number" value={form.age} onChange={set("age")} />
          </div>
          <div className="field">
            <label>身高（cm）</label>
            <input type="number" value={form.height_cm}
                   onChange={set("height_cm")} />
          </div>
          <div className="field">
            <label>体重（kg）</label>
            <input type="number" value={form.weight_kg}
                   onChange={set("weight_kg")} />
          </div>
          <div className="field">
            <label>主目标</label>
            <select value={form.primary_goal} onChange={set("primary_goal")}>
              {GOALS.map((g) => <option key={g}>{g}</option>)}
            </select>
          </div>
          <div className="field">
            <label>目标周期（周）</label>
            <input type="number" value={form.goal_horizon_weeks}
                   onChange={set("goal_horizon_weeks")} />
          </div>
          <div className="field">
            <label>训练环境</label>
            <select value={form.environment} onChange={set("environment")}>
              {ENVIRONMENTS.map((g) => <option key={g}>{g}</option>)}
            </select>
          </div>
          <div className="field">
            <label>每周天数</label>
            <input type="number" min={1} max={7} value={form.days_per_week}
                   onChange={set("days_per_week")} />
          </div>
          <div className="field">
            <label>单次时长</label>
            <select value={form.session_minutes}
                    onChange={set("session_minutes")}>
              {["30-60", "60-90", "90+"].map((g) =>
                <option key={g}>{g}</option>)}
            </select>
          </div>
          <div className="field">
            <label>经验</label>
            <select value={form.experience} onChange={set("experience")}>
              {EXPERIENCES.map((g) => <option key={g}>{g}</option>)}
            </select>
          </div>
          <div className="field">
            <label>日常活动量</label>
            <select value={form.daily_activity}
                    onChange={set("daily_activity")}>
              {ACTIVITIES.map((g) => <option key={g}>{g}</option>)}
            </select>
          </div>
        </div>
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>饮食侧</h3>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr",
                      gap: 12 }}>
          <div className="field">
            <label>饮食忌口（逗号分隔）</label>
            <input value={form.dietary_restrictions}
                   onChange={set("dietary_restrictions")}
                   placeholder="如：乳糖不耐受, 不吃牛肉" />
          </div>
          <div className="field">
            <label>外食频率</label>
            <input value={form.eat_out_freq} onChange={set("eat_out_freq")} />
          </div>
        </div>
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>健康信息（红线筛查用）</h3>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr",
                      gap: 12 }}>
          <div className="field">
            <label>疾病史（逗号分隔）</label>
            <input value={form.diseases} onChange={set("diseases")} />
          </div>
          <div className="field">
            <label>伤病（逗号分隔）</label>
            <input value={form.injuries} onChange={set("injuries")} />
          </div>
          <div className="field">
            <label>用药</label>
            <input value={form.medications} onChange={set("medications")} />
          </div>
          {form.sex === "female" && (
            <div className="field">
              <label>是否怀孕或备孕（必填）</label>
              <select value={form.pregnancy}
                      onChange={set("pregnancy")}>
                <option value="">请选择</option>
                <option value="no">否</option>
                <option value="yes">是</option>
              </select>
            </div>
          )}
          <div className="field">
            <label>是否因体重/进食感到强烈痛苦（必填）</label>
            <select value={form.ed_weight_distress}
                    onChange={set("ed_weight_distress")}>
              <option value="">请选择</option>
              <option value="no">否</option>
              <option value="yes">是</option>
            </select>
          </div>
          <div className="field">
            <label>近 3 个月是否有暴食/催吐行为（必填）</label>
            <select value={form.ed_binge_purge}
                    onChange={set("ed_binge_purge")}>
              <option value="">请选择</option>
              <option value="no">否</option>
              <option value="yes">是</option>
            </select>
          </div>
        </div>
      </div>

      <button className="btn primary" onClick={() => void save()}>保存档案</button>

      {dietTarget && (
        <div className="card" style={{ marginTop: 16 }}>
          <h3 style={{ marginTop: 0 }}>饮食目标（由当前档案直算）</h3>
          <pre className="small" style={{ overflowX: "auto" }}>{JSON.stringify(
            dietTarget, null, 2)}</pre>
        </div>
      )}

      {history.length > 0 && (
        <div className="card" style={{ marginTop: 16 }}>
          <h3 style={{ marginTop: 0 }}>档案历史（版本留痕）</h3>
          <table className="simple">
            <thead><tr><th>行 ID</th><th>版本</th><th>更新时间</th></tr></thead>
            <tbody>
              {history.slice(0, 10).map((h: Record<string, unknown>) => (
                <tr key={String(h["id"] ?? h["row_id"] ?? "")}>
                  <td>{String(h["id"] ?? h["row_id"] ?? "-")}</td>
                  <td>{String(h["schema_version"] ?? "-")}</td>
                  <td>{String(h["updated_at"] ?? h["created_at"] ?? "-")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
