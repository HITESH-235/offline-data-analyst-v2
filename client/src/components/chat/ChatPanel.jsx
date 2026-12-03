import { calculationSources } from "../dataset/analysisPackage";
import React, { useState, useRef, useEffect } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import CalculationDetails from "./CalculationDetails";
import { useProject } from "../../context/ProjectContext";
import { Send, Bot, User, Table2, ArrowUpRight, CircleCheck, CircleX, TriangleAlert, LoaderCircle } from "lucide-react";

import { chatPresentation, chatContent } from "./resultPresentation";
import { progressState, STAGES } from "./progressState";
import { clarificationReplyMatchesScope } from "../../context/chatRequest.js";

function ChatProgress({ message }) {
  const [now, setNow] = useState(() => performance.now());
  useEffect(() => {
    if (!message.pending) return;
    const timer = setInterval(() => setNow(performance.now()), 250);
    return () => clearInterval(timer);
  }, [message.pending]);
  const { stage, elapsed, pending } = progressState(message, now);
  const StatusIcon = stage === 'completed' ? CircleCheck : ['failed', 'timed_out', 'cancelled'].includes(stage) ? CircleX
    : ['incomplete', 'clarification', 'unsupported'].includes(stage) ? TriangleAlert : LoaderCircle;
  return (
    <div className="chat-progress" data-stage={stage} data-pending={pending} aria-busy={pending}>
      <StatusIcon size={14} aria-hidden="true" />
      <span role="status" title={message.datasetSource || message.datasetName}>{STAGES[stage] ?? 'Working'}{message.datasetName ? ` · ${message.datasetName}` : ''}</span>
      {Number.isFinite(elapsed) && <span className="elapsed">{(elapsed / 1000).toFixed(1)} s</span>}
    </div>
  );
}

export const ChatPanel = ({ datasetName, onOpenResult }) => {
  const { chatHistory, sendChatMessage, selectClarification, chatLoading, chatDatasetId, clarificationMessage,
    activeProjectId, loadChatHistory, databases, databaseScopeId, setDatabaseScopeId,
    databaseScopedMode, setDatabaseScopedMode } = useProject();
  const [showPast, setShowPast] = useState(false);
  const [past, setPast] = useState(null);
  const [pastError, setPastError] = useState('');
  const [loadingPast, setLoadingPast] = useState(false);
  useEffect(() => {
    if (!showPast) return;
    const controller = new AbortController();
    setPast(null); setPastError(''); setLoadingPast(true);
    loadChatHistory(activeProjectId, null, controller.signal).then(page => {
      if (!controller.signal.aborted) setPast({ ...page, projectId: activeProjectId });
    }).catch(error => { if (!controller.signal.aborted) setPastError(error.message); })
      .finally(() => { if (!controller.signal.aborted) setLoadingPast(false); });
    return () => controller.abort();
  }, [showPast, activeProjectId, loadChatHistory]);
  useEffect(() => {
    const deleted = ({ detail }) => setPast(previous => {
      if (previous?.projectId !== detail.projectId) return previous;
      return { ...previous, messages: previous.messages.map(message => {
        if (message.id !== detail.analysisId) return message;
        let metadata = {}; try { metadata = JSON.parse(message.metadata_json || '{}'); } catch { /* Legacy metadata. */ }
        delete metadata.results; delete metadata.chart_base64; delete metadata.artifacts; delete metadata.analysis_package; metadata.analysis_deleted = true;
        return { ...message, metadata_json: JSON.stringify(metadata) };
      }) };
    });
    window.addEventListener('analysis-deleted', deleted);
    return () => window.removeEventListener('analysis-deleted', deleted);
  }, []);
  useEffect(() => {
    if (showPast && past?.projectId === activeProjectId) scrollRef.current?.scrollIntoView();
  }, [showPast, past?.projectId, activeProjectId]);
  const older = async () => {
    const projectId = activeProjectId; setLoadingPast(true); setPastError('');
    try {
      const page = await loadChatHistory(projectId, past.before);
      setPast(previous => previous?.projectId === projectId ? { ...page, projectId, messages: [...page.messages, ...previous.messages] } : previous);
    } catch (error) { setPastError(error.message); }
    finally { setLoadingPast(false); }
  };
  const visibleHistory = showPast ? (past?.projectId === activeProjectId ? past.messages : []) : chatHistory;
  const [inputText, setInputText] = useState("");
  const [replyTarget, setReplyTarget] = useState(null);
  const scrollRef = useRef(null);
  const inputRef = useRef(null);
  const scopedDatabase = databases.find(database => database.id === databaseScopeId);
  const clarificationId = clarificationMessage?.clarification?.id;
  const isReplyingToClarification = clarificationReplyMatchesScope(replyTarget, {
    projectId: activeProjectId, databaseScopeId, databaseScopedMode, clarificationId,
  });
  const canSend = Boolean(activeProjectId && (databaseScopedMode ? scopedDatabase : chatDatasetId)) && !chatLoading;
  const currentTarget = databaseScopedMode ? scopedDatabase?.filename : datasetName;

  useEffect(() => {
    if (replyTarget && !clarificationReplyMatchesScope(replyTarget, {
      projectId: activeProjectId, databaseScopeId, databaseScopedMode, clarificationId,
    })) setReplyTarget(null);
  }, [replyTarget, activeProjectId, databaseScopeId, databaseScopedMode, clarificationId]);

  const handleSend = (e) => {
    e.preventDefault();
    if (!inputText.trim() || !canSend) return;
    const message = inputText.trim();
    setInputText("");
    if (isReplyingToClarification) {
      const target = replyTarget;
      sendChatMessage(message, { kind: 'free_text', ...target }).finally(() => {
        setReplyTarget(current => current?.clarificationId === target.clarificationId ? null : current);
      });
    } else sendChatMessage(message);
  };

  const beginClarificationReply = (clarification) => {
    const projectId = clarification.project_id ?? activeProjectId;
    if (projectId !== activeProjectId || !databases.some(database => database.id === clarification.database_id)) return;
    setDatabaseScopedMode(true);
    setDatabaseScopeId(clarification.database_id);
    setReplyTarget({
      projectId,
      databaseId: clarification.database_id,
      tableScope: clarification.table_scope ?? null,
      clarificationId: clarification.id,
    });
    inputRef.current?.focus();
  };

  // Scroll to bottom on updates
  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollIntoView({ behavior: "smooth" });
    }
  }, [chatHistory, chatLoading]);

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", position: "relative" }}>
      {/* Header title */}
      <div className="analyst-heading" style={{ padding: "16px", borderBottom: "1px solid var(--border-color)", background: "var(--bg-card)" }}>
        <h3 style={{ fontSize: "14px", fontWeight: "600", textTransform: "uppercase", color: "var(--text-secondary)" }}>
          AI Analyst
        </h3>
        <span className="eyebrow">Ask · explore · understand</span>
        <button className="btn btn-secondary past-chat-toggle" aria-pressed={showPast} onClick={() => setShowPast(value => !value)}>{showPast ? "Back to current chat" : "Past chats"}</button>
        <p className="chat-dataset" title={databaseScopedMode ? `${scopedDatabase?.filename || ''} · ${databaseScopeId || ''}` : datasetName}>
          {currentTarget || (databaseScopedMode ? 'Choose a database below' : 'Select a table to browse')}
          {databaseScopedMode && scopedDatabase && <small>Database scope · {scopedDatabase.context_version_id ? 'context active' : 'no context'}</small>}
        </p>
        <div className="database-chat-controls">
          <label className="database-chat-toggle">
            <input type="checkbox" checked={databaseScopedMode} onChange={event => setDatabaseScopedMode(event.target.checked)} />
            <span>Database-scoped analysis <small>Turn off to chat with a table</small></span>
          </label>
          {databaseScopedMode && <>
            <label className="database-chat-label" htmlFor="database-chat-select">Working database</label>
            <select id="database-chat-select" className="input-text database-chat-select" value={databaseScopeId || ''}
              onChange={event => setDatabaseScopeId(event.target.value || null)}>
              <option value="">Select an uploaded SQLite database</option>
              {databases.map(database => <option key={database.id} value={database.id}>{database.filename} · {database.id.slice(0, 15)}</option>)}
            </select>
            {scopedDatabase && <p className="database-chat-note">
              {scopedDatabase.context_version_id ? `Context revision ${scopedDatabase.context_version_id.slice(0, 8)} is active.` : 'No semantic context is attached.'}
              {' '}A table selected for browsing does not restrict this request.
            </p>}
          </>}
        </div>
      </div>

      {/* Message Feed list */}
      <div className="chat-feed" style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column" }}>
        {showPast && <div className="past-chat-status"><p>Saved conversation · {visibleHistory.length} messages loaded</p>{loadingPast && <p role="status">Loading past chats…</p>}{pastError && <p role="alert">{pastError}</p>}{past?.has_more && <button className="btn btn-secondary" disabled={loadingPast} onClick={older}>Load older messages</button>}</div>}
        {showPast && !visibleHistory.length ? <p>{loadingPast ? "" : "No saved messages for this project."}</p> : visibleHistory.length === 0 ? (
          <div style={{ display: "flex", flex: 1, alignItems: "center", justifyContent: "center", height: "100%", flexDirection: "column", color: "var(--text-muted)", fontSize: "13px", gap: "8px" }}>
            <Bot size={36} color="var(--accent-color)" />
            <span>{databaseScopedMode ? "Start with a question about the selected database." : chatDatasetId ? "Start with a question about your data." : "Choose a table in Projects, or opt in to database-scoped analysis."}</span>
            {(chatDatasetId || databaseScopedMode) && ["Summarize this dataset.", "Which columns have missing values?"].map((question) => (
              <button
                key={question}
                type="button"
                className="btn btn-secondary"
                disabled={!canSend}
                onClick={() => {
                  setInputText(question);
                  inputRef.current?.focus();
                }}
              >
                {question}
              </button>
            ))}
          </div>
        ) : (
          visibleHistory.map((msg, index) => {
            const isUser = msg.role === "user";
            
            // Check metadata if exists
            let meta = {};
            if (msg.metadata_json) {
              try {
                meta = JSON.parse(msg.metadata_json) ?? {};
              } catch {
                // Older messages may not have valid metadata.
              }
            }

            const calculation = msg.calculation ?? meta.calculation;
            const analysisPackage=msg.analysis_package ?? meta.analysis_package;
            const result = analysisPackage ? analysisPackage.tables?.[0]?.result : msg.results ?? meta.results;
            const resultStep = calculation?.steps?.findLast(
              (step) => step.status === "succeeded" && (step.tool !== "run_code" || result?.analysis_kind === 'correlation')
            );

            const narrativeStatistics = !analysisPackage && resultStep?.tool === "statistics" && resultStep?.parameters?.return_table !== true;
            const hasResult = !narrativeStatistics && Array.isArray(result?.data) && result?.columns?.length > 0;
            const artifacts = msg.artifacts ?? meta.artifacts ?? [];
            const sourceStep = artifacts.length ? calculation?.steps?.findLast(step => step.status === 'succeeded') : resultStep;
            const canOpen = chatPresentation(analysisPackage, result, resultStep, artifacts, msg.scalar_answer ?? meta.scalar_answer).hasDetail && (hasResult || artifacts.length > 0);
            const tables = calculationSources(analysisPackage,sourceStep?.tables ?? (msg.datasetId ? [msg.datasetId] : []));

            return (
              <div
                key={msg.id || index}
                className={`chat-turn ${isUser ? "user-turn" : "analyst-turn"}`}
                style={{
                  display: "flex",
                  gap: "12px",
                  flexDirection: isUser ? "row-reverse" : "row",
                  alignItems: "flex-start"
                }}
              >
                {/* Icon wrapper */}
                <div
                  style={{
                    padding: "8px",
                    borderRadius: "50%",
                    background: "var(--accent-glow)",
                    border: "1px solid",
                    borderColor: isUser ? "var(--accent-color)" : "var(--success-color)",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center"
                  }}
                >
                  {isUser ? <User size={14} /> : <Bot size={14} />}
                </div>

                {/* Dialog Content Bubble */}
                <div
                  className={`glass-panel chat-message ${msg.pending ? "chat-pending" : ""}`}
                  style={{
                    padding: "14px",
                    maxWidth: "88%",
                    minWidth: 0,
                    overflowWrap: "anywhere",
                    borderRadius: "12px",
                    fontSize: "13.5px",
                    background: isUser ? "var(--accent-glow)" : "var(--bg-card)"
                  }}
                >
                  <div className="message-author">{isUser ? "You" : "Analyst"}{showPast && msg.created_at && <time className="past-message-time" dateTime={msg.created_at}>{new Date(msg.created_at).toLocaleString()}</time>}</div>
                  {!isUser && progressState({ ...msg, metadata: meta }).stage && <ChatProgress message={{ ...msg, metadata: meta,
                    datasetName: tables.length ? tables.map(source => source.split('::').at(-1)).join(' + ') : msg.datasetName,
                    datasetSource: tables.join(' · '),
                  }} />}

                  {/* Message body text with Markdown formatting */}
                  <div className="markdown-content">
                    <ReactMarkdown remarkPlugins={[remarkGfm]}>{chatContent(msg.content ?? "", canOpen)}</ReactMarkdown>
                  </div>

                  {!showPast && msg === clarificationMessage && msg.clarification && (
                    <div className="chat-clarification-options" role="group" aria-label="Clarification choices">
                      {(msg.clarification.options ?? []).map(option => (
                        <button key={option.id} type="button" className="btn btn-secondary" disabled={chatLoading}
                          onClick={() => selectClarification(msg.clarification.id, option)}>
                          {option.label}
                        </button>
                      ))}
                      {!msg.clarification.options?.length && msg.clarification.database_id && <>
                        <button type="button" className="btn btn-secondary" disabled={chatLoading || (msg.clarification.project_id && msg.clarification.project_id !== activeProjectId) || !databases.some(database => database.id === msg.clarification.database_id)}
                          aria-pressed={isReplyingToClarification && replyTarget?.clarificationId === msg.clarification.id}
                          onClick={() => beginClarificationReply(msg.clarification)}>
                          {isReplyingToClarification && replyTarget?.clarificationId === msg.clarification.id
                            ? 'Replying to this clarification' : 'Reply to this clarification'}
                        </button>
                        <button type="button" className="btn btn-secondary" disabled={chatLoading}
                          onClick={() => setReplyTarget(null)}>
                          Start a fresh question
                        </button>
                      </>}
                      {!msg.clarification.options?.length && msg.clarification.database_id && (msg.clarification.project_id && msg.clarification.project_id !== activeProjectId || !databases.some(database => database.id === msg.clarification.database_id)) &&
                        <p role="status">This database is no longer available. Start a fresh question.</p>}
                    </div>
                  )}

                  {canOpen && (
                    <button
                      type="button"
                      className="btn btn-secondary chat-result-card"
                      onClick={() => onOpenResult({ id: msg.savedMessageId ?? msg.id, result, artifacts, tables, calculation, analysisPackage, question: msg.question ?? meta.question })}
                    >
                      <Table2 className="result-link-icon" size={16} aria-hidden="true" />
                      <span className="result-link-copy">
                        <span className="result-link-label">{analysisPackage && analysisPackage.status !== "complete" ? "Open incomplete result" : "Open result"}</span>
                        <span className="result-link-meta">
                          <span className="result-link-source" title={tables.join(" · ") || "Source unavailable"}>{tables.join(" · ") || "Source unavailable"}</span>
                          <span className="result-link-count">{result?.analysis_kind === 'correlation' ? `${result.row_count} × ${result.row_count} matrix · Heatmap` : hasResult ? `${result.data.length.toLocaleString()} rows` : `${artifacts.length} generated chart${artifacts.length === 1 ? "" : "s"}`}</span>
                        </span>
                      </span>
                      <ArrowUpRight size={15} aria-hidden="true" />
                    </button>
                  )}

                  {(msg.analysis_deleted || meta.analysis_deleted) && <p className="chart-footnote">This analysis was deleted.</p>}
                  {!isUser && <CalculationDetails calculation={calculation} analysisPackage={analysisPackage} />}

                  {meta.chart_base64 && !artifacts.length && <p className="chart-footnote">This older chart has no typed artifact and cannot be safely previewed. Generate it again to open it in Result.</p>}
                </div>
              </div>
            );
          })
        )}

        <div ref={scrollRef} />
      </div>

      {/* Input container footer */}
      {!showPast && <form className="chat-composer" onSubmit={handleSend} style={{ padding: "16px", borderTop: "1px solid var(--border-color)", background: "var(--bg-card)", display: "flex", gap: "8px" }}>
        <textarea
          ref={inputRef}
          rows={2}
          aria-label="Question for the analyst"
          className="input-text"
          placeholder={isReplyingToClarification ? "Reply to the documented metric clarification…" : databaseScopedMode ? scopedDatabase ? "Ask a question about this database…" : "Select a database above" : chatDatasetId ? "Ask a question about your data…" : "Select a table or enable database scope"}
          value={inputText}
          onChange={(e) => setInputText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              handleSend(e);
            }
          }}
          disabled={databaseScopedMode ? !scopedDatabase : !chatDatasetId}
        />
        <button
          className="btn btn-primary"
          style={{ padding: "10px" }}
          type="submit"
          aria-label="Send question"
          disabled={!canSend || !inputText.trim()}
        >
          <Send size={16} />
        </button>
      </form>}
    </div>
  );
};
export default ChatPanel;
