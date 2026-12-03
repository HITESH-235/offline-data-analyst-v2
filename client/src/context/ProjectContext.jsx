import React, { createContext, useState, useEffect, useContext, useRef } from "react";

import { isAnalysisSource } from './catalogSelection.js';
import { chatRequestBody, clarificationReplyMatchesScope } from './chatRequest.js';
import { requestWatchdog } from "./requestWatchdog.js";

const ProjectContext = createContext(null);

const BACKEND_URL = import.meta.env.VITE_API_URL || "http://127.0.0.1:8000/api/v1";
const DEFAULT_DATABASE_SCOPED_MODE = true;

async function loadSavedAnalyses(projectId, signal) {
    const response = await fetch(`${BACKEND_URL}/projects/${encodeURIComponent(projectId)}/analyses`, { signal });
    if (!response.ok) throw new Error("Could not load saved analyses.");
    return response.json();
}

async function loadChatHistory(projectId, before, signal) {
  const suffix = before ? `?before=${encodeURIComponent(before)}` : '';
  const response = await fetch(`${BACKEND_URL}/projects/${encodeURIComponent(projectId)}/messages${suffix}`, { signal });
  if (!response.ok) throw new Error("Could not load past chats.");
  return response.json();
}

async function responseError(response, fallback) {
  const payload = await response.json().catch(() => null);
  const detail = payload?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map(item => {
    const path = Array.isArray(item.loc) ? item.loc.slice(1).join('.') : '';
    return path ? `${path}: ${item.msg}` : item.msg;
  }).join(' ');
  return fallback;
}

export const ProjectProvider = ({ children }) => {
  const [projects, setProjects] = useState([]);
  const [activeProjectId, setActiveProjectId] = useState(null);
  const [activeProjectName, setActiveProjectName] = useState("Default Project");
  const [datasets, setDatasets] = useState([]);
  const [databases, setDatabases] = useState([]);
  const [databaseScopeId, setDatabaseScopeId] = useState(null);
  const [databaseScopedMode, setDatabaseScopedMode] = useState(DEFAULT_DATABASE_SCOPED_MODE);
  const [activeDatasetId, setActiveDatasetId] = useState(null);
  const [activeDatasetPreview, setActiveDatasetPreview] = useState(null);
  const [activeDatasetProfile, setActiveDatasetProfile] = useState(null);
  const [historyByProject, setHistoryByProject] = useState({});
  const chatHistory = historyByProject[activeProjectId] ?? [];
  const projectSelection = useRef({ id: null });
  const datasetRequest = useRef(0);
  const pendingProjects = useRef(new Set());
  const [isLoading, setIsLoading] = useState(false);
  const chatLoading = chatHistory.some((message) => message.pending);
  const clarificationMessage = chatHistory.findLast(message => message.role === "assistant" && message.savedMessageId);
  const chatDatasetId = activeDatasetId ?? clarificationMessage?.clarification?.dataset_id;

  const deleteSavedAnalysis = async (projectId, analysisId) => {
    const response = await fetch(`${BACKEND_URL}/projects/${encodeURIComponent(projectId)}/analyses/${encodeURIComponent(analysisId)}`, { method: 'DELETE' });
    if (!response.ok) throw new Error('Could not delete this saved analysis. Try again.');
    setHistoryByProject(previous => ({ ...previous, [projectId]: (previous[projectId] || []).map(message => {
      if (message.id !== analysisId && message.savedMessageId !== analysisId) return message;
      return { ...message, results: null, artifacts: [], analysis_package:null, analysis_deleted: true };
    }) }));
    window.dispatchEvent(new CustomEvent('analysis-deleted', { detail: { projectId, analysisId } }));
  };

  // 1. Fetch Projects List
  const loadProjects = async () => {
    try {
      const response = await fetch(`${BACKEND_URL}/projects`);
      if (response.ok) {
        const data = await response.json();
        setProjects(data);
        if (data.length > 0) {
          const selectedId = projectSelection.current.id;
          if (!data.some(project => project.id === selectedId)) {
            selectProject(data[0].id, data[0].name);
          } else await loadProjectDatasets(selectedId);
        } else {
          // Auto-create default project if none exists
          await createProject("Default Project");
        }
      }
    } catch (error) {
      console.error("Failed to load projects:", error);
    }
  };

  // Project uploads and the shared read-only catalog remain separate backend
  // authorities, but both are returned as selectable tables by this route.
  const loadProjectDatasets = async (projectId) => {
    const selection = projectSelection.current;
    if (selection.id !== projectId) return;
    try {
      const [datasetResponse, databaseResponse] = await Promise.all([
        projectId
          ? fetch(`${BACKEND_URL}/datasets/project/${encodeURIComponent(projectId)}`)
          : fetch(`${BACKEND_URL}/datasets/catalog`),
        projectId
          ? fetch(`${BACKEND_URL}/datasets/project/${encodeURIComponent(projectId)}/databases`)
          : Promise.resolve(null),
      ]);
      const tables = datasetResponse.ok ? await datasetResponse.json() : null;
      const items = databaseResponse?.ok ? await databaseResponse.json() : null;
      if (selection !== projectSelection.current) return;
      if (tables) setDatasets(tables);
      if (items) {
        setDatabases(items);
        setDatabaseScopeId(current => current && items.some(item => item.id === current) ? current : null);
      } else if (!projectId) {
        setDatabases([]);
        setDatabaseScopeId(null);
      }
    } catch (error) {
      console.error("Failed to fetch project datasets:", error);
    }
  };

  // 3. Select Active Project
  const selectProject = async (id, name) => {
    projectSelection.current = { id };
    datasetRequest.current++;
    setActiveProjectId(id);
    setActiveProjectName(name);
    setDatasets([]);
    setDatabases([]);
    setActiveDatasetId(null);
    setActiveDatasetPreview(null);
    setActiveDatasetProfile(null);
    setDatabaseScopedMode(DEFAULT_DATABASE_SCOPED_MODE);
    setDatabaseScopeId(null);
    setIsLoading(false);
    await loadProjectDatasets(id);
  };

  // 4. Create Project
  const createProject = async (name) => {
    setIsLoading(true);
    try {
      const response = await fetch(`${BACKEND_URL}/projects/`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name })
      });
      if (response.ok) {
        const newProj = await response.json();
        await loadProjects();
        selectProject(newProj.id, newProj.name);
        return newProj;
      }
    } catch (error) {
      console.error("Create project failed:", error);
    } finally {
      setIsLoading(false);
    }
  };

  // 5. Rename Project
  const renameProject = async (id, newName) => {
    try {
      const response = await fetch(`${BACKEND_URL}/projects/${id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ new_name: newName })
      });
      if (response.ok) {
        const updated = await response.json();
        await loadProjects();
        if (activeProjectId === id) {
          setActiveProjectName(updated.name);
        }
      }
    } catch (error) {
      console.error("Rename project failed:", error);
    }
  };

  // 6. Delete Project
  const deleteProject = async (id) => {
    try {
      const response = await fetch(`${BACKEND_URL}/projects/${id}`, {
        method: "DELETE"
      });
      if (response.ok) {
        if (projectSelection.current.id === id) {
          projectSelection.current = { id: null };
          setActiveProjectId(null);
          setActiveProjectName("");
        }
        await loadProjects();
      }
    } catch (error) {
      console.error("Delete project failed:", error);
    }
  };

  // 7. Select Catalog Dataset
  const selectDataset = async (datasetId) => {
    if (!isAnalysisSource(datasetId, datasets)) return;
    const request = ++datasetRequest.current;
    setActiveDatasetId(datasetId);
    setActiveDatasetPreview(null);
    setActiveDatasetProfile(null);
    setIsLoading(true);
    try {
      // Get preview
      const dataset = datasets.find(item => item.id === datasetId);
      const uploadTable = dataset?.parent_db?.startsWith('upload-');
      const previewPath = uploadTable
        ? `/datasets/project/${encodeURIComponent(activeProjectId)}/${encodeURIComponent(datasetId)}/preview`
        : `/datasets/${encodeURIComponent(datasetId)}/preview`;
      const prevResp = await fetch(`${BACKEND_URL}${previewPath}`);
      if (prevResp.ok) {
        const prevData = await prevResp.json();
        if (request === datasetRequest.current) setActiveDatasetPreview(prevData);
      }
      
      // Get profile
      const profResp = await fetch(`${BACKEND_URL}/datasets/${encodeURIComponent(datasetId)}/profile`);
      if (profResp.ok) {
        const profData = await profResp.json();
        if (request === datasetRequest.current) setActiveDatasetProfile(profData);
      }
    } catch (error) {
      console.error("Load dataset details failed:", error);
    } finally {
      if (request === datasetRequest.current) setIsLoading(false);
    }
  };

  const uploadDatabase = async (file) => {
    const selection = projectSelection.current;
    if (!selection.id || !file) throw new Error('Choose a project and a SQLite database file.');
    const body = new FormData();
    body.append('file', file);
    try {
      const response = await fetch(`${BACKEND_URL}/datasets/project/${encodeURIComponent(selection.id)}`, {
        method: 'POST', body,
      });
      if (selection !== projectSelection.current) return;
      if (!response.ok) throw new Error(await responseError(response, 'Could not upload this SQLite database.'));
      const uploaded = await response.json();
      if (selection !== projectSelection.current) return;
      await loadProjectDatasets(selection.id);
      if (selection === projectSelection.current) return uploaded;
    } catch (error) {
      if (selection === projectSelection.current) throw error;
    }
  };

  const replaceDatabaseContext = async (databaseId, file) => {
    if (!activeProjectId || !databases.some(database => database.id === databaseId)) {
      throw new Error('Choose a database uploaded to the current project.');
    }
    const document = await file.text();
    const response = await fetch(`${BACKEND_URL}/datasets/project/${encodeURIComponent(activeProjectId)}/${encodeURIComponent(databaseId)}/context`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: document,
    });
    if (!response.ok) throw new Error(await responseError(response, 'Context was not replaced. The active revision is unchanged.'));
    const version = await response.json();
    await loadProjectDatasets(activeProjectId);
    return version;
  };

  // Restore only the actionable turn. The rest of the conversation remains in Past chats.
  useEffect(() => {
    if (!activeProjectId) return;
    const projectId = activeProjectId;
    const controller = new AbortController();
    fetch(`${BACKEND_URL}/projects/${encodeURIComponent(projectId)}/pending-clarification`,
      { signal: controller.signal })
      .then(response => response.ok ? response.json() : null)
      .then(message => {
        if (!message || controller.signal.aborted || pendingProjects.current.has(projectId)) return;
        setHistoryByProject(previous => {
          if (previous[projectId]?.length) return previous;
          return { ...previous, [projectId]: [{ ...message, savedMessageId: message.id }] };
        });
      })
      .catch(() => {}); // A missing restoration response should not block new chat.
    return () => controller.abort();
  }, [activeProjectId]);

  // 8. Post a typed chat message or select a saved clarification option.
  const sendChatMessage = async (msg, continuation) => {
    const isChoice = continuation?.kind === 'choice';
    const isTextReply = continuation?.kind === 'free_text';
    const scopedDatabase = databaseScopedMode && databases.find(database => database.id === databaseScopeId);
    if (!activeProjectId || (isTextReply && !clarificationReplyMatchesScope(continuation, {
      projectId: activeProjectId, databaseScopeId, databaseScopedMode,
      clarificationId: clarificationMessage?.clarification?.id,
    })) || (!isChoice && !isTextReply && (databaseScopedMode
      ? !scopedDatabase
      : !isAnalysisSource(chatDatasetId, datasets)))) return null;
    const projId = isTextReply ? continuation.projectId : activeProjectId;
    const dsId = scopedDatabase ? null : chatDatasetId;
    if (pendingProjects.current.has(projId)) return;
    pendingProjects.current.add(projId);

    const id = crypto.randomUUID();
    const pendingId = id + "-reply";
    const startedAt = performance.now();
    const datasetName = isChoice ? null : scopedDatabase?.filename || datasets.find((dataset) => dataset.id === dsId)?.filename || dsId;
    const updateHistory = (update) => setHistoryByProject((previous) => ({
      ...previous,
      [projId]: update(previous[projId] ?? []),
    }));
    const updateReply = (update) => updateHistory((messages) => messages.map(
      (message) => message.id === pendingId ? { ...message, ...update } : message
    ));
    updateHistory((messages) => [
      ...messages,
      { id, role: "user", content: msg },
      { id: pendingId, role: "assistant", pending: true, startedAt, datasetId: dsId, datasetName, stage: "connecting" },
    ]);

    const watchdog = requestWatchdog((Number(import.meta.env.VITE_CHAT_REQUEST_TIMEOUT_SECONDS) || 135) * 1000);
    try {
      const endpoint = isChoice ? "clarification" : "message";
      const body = isChoice
        ? { project_id: projId, clarification_id: continuation.clarificationId, option_id: continuation.optionId }
        : chatRequestBody(projId, msg, {
          databaseScopedMode: isTextReply || databaseScopedMode,
          databaseScopeId: isTextReply ? continuation.databaseId : scopedDatabase?.id,
          datasetId: dsId,
          clarificationId: isTextReply ? continuation.clarificationId : null,
          tableScope: isTextReply ? continuation.tableScope : null,
        });
      const response = await watchdog.wait(fetch(`${BACKEND_URL}/chat/${endpoint}/stream`, {
        signal: watchdog.signal,
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }));
      const serverBudget = Number(response.headers.get("X-Request-Timeout-Seconds"));
      if (serverBudget > 0) watchdog.setBudget((serverBudget + 5) * 1000);
      if (!response.ok || !response.body) throw new Error("Could not start the analysis.");

      let buffer = "";
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      try {
        while (true) {
          const { value, done } = await watchdog.wait(reader.read());
          if (done) throw new Error("The connection closed before the analyst finished.");
          buffer += value;
          const lines = buffer.split("\n");
          buffer = lines.pop();
          for (const line of lines) {
            if (!line.trim()) continue;
            const event = JSON.parse(line);
            if (event.stage === "unsupported" || event.stage === "completed" || event.stage === "failed" || event.stage === "incomplete" || event.stage === "clarification" || event.stage === "timed_out" || event.stage === "cancelled") {
              const result = event.result ?? {};
              if ((isChoice || isTextReply) && event.status_code === 409) {
                updateHistory(messages => messages.map(message => message.clarification?.id === continuation.clarificationId
                  ? { ...message, clarification: null } : message));
              }
              updateReply({
                ...result,
                id: pendingId,
                savedMessageId: result.id,
                content: result.content ?? event.error ?? "The analysis failed.",
                pending: false,
                stage: event.stage,
                elapsedMs: performance.now() - startedAt,
              });
              return { ...result, stage: event.stage, status_code: event.status_code, error: event.error };
            }
            updateReply({ stage: event.stage });
          }
        }
      } finally {
        reader.cancel().catch(() => {});
      }
    } catch (error) {
      updateReply({ pending: false, stage: watchdog.expired ? "timed_out" : "failed", content: error.message, elapsedMs: performance.now() - startedAt });
      return { error: error.message, stage: watchdog.expired ? "timed_out" : "failed" };
    } finally {
      watchdog.dispose();
      pendingProjects.current.delete(projId);
    }
  };

  const expandRanking = async (projectId, analysisId, outputId, limit, signal) => {
    const path = [projectId, analysisId, outputId].map(encodeURIComponent);
    const response = await fetch(`${BACKEND_URL}/projects/${path[0]}/analyses/${path[1]}/outputs/${path[2]}/expand`, {
      method: "POST", signal, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ limit }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Could not expand this ranking.");
    return data;
  };

  // 9. Generate Executive Report
  const generateReport = async (title, content) => {
    if (!activeProjectId) return;
    try {
      const response = await fetch(`${BACKEND_URL}/analysis/reports/generate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: activeProjectId,
          title,
          content
        })
      });
      if (response.ok) {
        return await response.json();
      }
    } catch (error) {
      console.error("Report generation failed:", error);
    }
  };

  // Initial load
  useEffect(() => {
    loadProjects();
  }, []);

  return (
    <ProjectContext.Provider value={{
      projects,
      activeProjectId,
      activeProjectName,
      datasets,
      databases,
      databaseScopeId,
      databaseScopedMode,
      setDatabaseScopeId: (id) => setDatabaseScopeId(databases.some(database => database.id === id) ? id : null),
      setDatabaseScopedMode,
      activeDatasetId,
      activeDatasetPreview,
      activeDatasetProfile,
      chatHistory,
      isLoading,
      chatLoading,
      chatDatasetId,
      clarificationMessage,
      createProject,
      renameProject,
      deleteProject,
      selectProject,
      selectDataset,
      uploadDatabase,
      replaceDatabaseContext,
      sendChatMessage,
      selectClarification: (clarificationId, option) => sendChatMessage(option.label, { kind: 'choice', clarificationId, optionId: option.id }),
      loadSavedAnalyses,
      expandRanking,
      deleteSavedAnalysis,
      loadChatHistory,
      generateReport
    }}>
      {children}
    </ProjectContext.Provider>
  );
};

export const useProject = () => useContext(ProjectContext);
