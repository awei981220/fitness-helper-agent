import { useCallback, useEffect, useState } from "react";

import { api, ApiError } from "../api/client";
import type { MemoryItem, RecallHit } from "../api/types";

const KIND_LABEL: Record<string, string> = {
  profile: "画像", fact: "事实", preference: "偏好",
};

/**
 * 记忆页（① 批记忆写入 A 的入口 + ④ 批记忆写入 B 的预留位）：
 * - 显式保存：POST /memories（source=user）；
 * - 召回检索：GET /memories/recall?q=；
 * - 墓碑删除：DELETE /memories/{id}；
 * - "记忆候选确认"组件：④ 批（Agent 提取 + 用户确认）落地位置，
 *   当前为占位插槽，避免届时返工页面结构。
 */
export default function MemoriesPage() {
  const [items, setItems] = useState<MemoryItem[]>([]);
  const [kind, setKind] = useState("");
  const [newKind, setNewKind] = useState("fact");
  const [newContent, setNewContent] = useState("");
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<RecallHit[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tip, setTip] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const path = kind ? `/api/v1/memories?kind=${kind}`
        : "/api/v1/memories";
      const data = await api<{ items: MemoryItem[] }>(path);
      setItems(data.items);
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    }
  }, [kind]);

  useEffect(() => {
    void load();
  }, [load]);

  const save = async () => {
    setError(null);
    setTip(null);
    try {
      await api("/api/v1/memories", {
        method: "POST",
        body: { kind: newKind, content: newContent },
      });
      setNewContent("");
      setTip("已保存为长期记忆");
      await load();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    }
  };

  const remove = async (id: number) => {
    setError(null);
    try {
      await api(`/api/v1/memories/${id}`, { method: "DELETE" });
      await load();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    }
  };

  const search = async () => {
    setError(null);
    if (!query.trim()) {
      setHits(null);
      return;
    }
    try {
      const data = await api<{ items: RecallHit[] }>(
        `/api/v1/memories/recall?q=${encodeURIComponent(query)}`);
      setHits(data.items);
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    }
  };

  return (
    <div>
      <h2>长期记忆</h2>
      <p className="muted small">
        你显式保存的事实与偏好会注入 Agent 上下文，用于个性化回答；
        可随时删除（墓碑留痕，可审计）。
      </p>
      {error && <div className="error-banner">{error}</div>}
      {tip && <div className="card" style={{ color: "var(--ok)",
        fontSize: 13 }}>{tip}</div>}

      <div className="card">
        <h3 style={{ marginTop: 0 }}>保存新记忆</h3>
        <div className="mem-form">
          <select value={newKind} style={{ width: 100 }}
                  onChange={(e) => setNewKind(e.target.value)}>
            <option value="fact">事实</option>
            <option value="preference">偏好</option>
            <option value="profile">画像</option>
          </select>
          <textarea value={newContent} maxLength={2000}
                    placeholder="例如：左肩旧伤，推类动作需避开颈后推举"
                    onChange={(e) => setNewContent(e.target.value)} />
          <button className="btn primary" disabled={!newContent.trim()}
                  onClick={() => void save()}>保存</button>
        </div>
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>记忆候选确认（④ 批预留）</h3>
        <div className="candidate-slot">
          后续版本将在此展示 Agent 从对话中提取的记忆候选，
          由你确认后写入——当前为预留插槽，组件接口已按此位置设计。
        </div>
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>召回检索</h3>
        <div className="mem-form">
          <input style={{ flex: 1 }} value={query}
                 placeholder="输入关键词试试召回效果"
                 onChange={(e) => setQuery(e.target.value)}
                 onKeyDown={(e) => e.key === "Enter" && void search()} />
          <button className="btn" onClick={() => void search()}>检索</button>
        </div>
        {hits && (
          <div className="mem-grid" style={{ marginTop: 12 }}>
            {hits.length === 0 && <div className="muted small">
              未召回相关记忆</div>}
            {hits.map((h) => (
              <div key={h.entry_id} className="mem-item">
                <span className="kind">{KIND_LABEL[h.kind] ?? h.kind}</span>
                <span className="content">{h.content}</span>
                <span className="meta">score {h.score.toFixed(0)}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>全部记忆</h3>
        <div style={{ marginBottom: 12 }}>
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="">全部类型</option>
            <option value="fact">事实</option>
            <option value="preference">偏好</option>
            <option value="profile">画像</option>
          </select>
        </div>
        <div className="mem-grid">
          {items.length === 0 && <div className="muted small">
            暂无记忆，先在上方保存一条</div>}
          {items.map((m) => (
            <div key={m.id} className="mem-item">
              <span className="kind">{KIND_LABEL[m.kind] ?? m.kind}</span>
              <span className="content">{m.content}</span>
              <span className="meta">
                {m.source === "user" ? "你保存的" : `来源 ${m.source}`}
              </span>
              <button className="btn danger"
                      onClick={() => void remove(m.id)}>删除</button>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
