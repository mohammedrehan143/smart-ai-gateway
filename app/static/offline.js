/**
 * Smart AI Gateway Offline-First Engine (IndexedDB + Queue + Conflict Detection)
 * Security invariant: NEVER stores API keys or provider credentials in browser storage.
 */
(function (global) {
  const DB_NAME = "smartai_offline_db";
  const DB_VERSION = 1;
  const STORES = {
    DRAFTS: "workflow_drafts",
    QUEUE: "request_queue",
    RESULTS: "cached_results",
  };

  function openDb() {
    return new Promise((resolve, reject) => {
      if (!global.indexedDB) {
        reject(new Error("IndexedDB not supported"));
        return;
      }
      const req = global.indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = (e) => {
        const db = e.target.result;
        if (!db.objectStoreNames.contains(STORES.DRAFTS)) {
          db.createObjectStore(STORES.DRAFTS, { keyPath: "id" });
        }
        if (!db.objectStoreNames.contains(STORES.QUEUE)) {
          db.createObjectStore(STORES.QUEUE, { keyPath: "idempotency_key" });
        }
        if (!db.objectStoreNames.contains(STORES.RESULTS)) {
          db.createObjectStore(STORES.RESULTS, { keyPath: "cache_key" });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function withStore(storeName, mode, fn) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(storeName, mode);
      const store = tx.objectStore(storeName);
      const result = fn(store);
      tx.oncomplete = () => resolve(result && "result" in result ? result.result : result);
      tx.onerror = () => reject(tx.error);
    });
  }

  function generateIdempotencyKey(prefix = "idem") {
    const rand = Math.random().toString(36).slice(2, 10);
    return `${prefix}_${Date.now()}_${rand}`;
  }

  function stripSensitiveFields(obj) {
    if (!obj || typeof obj !== "object") return obj;
    const copy = Array.isArray(obj) ? obj.map(stripSensitiveFields) : { ...obj };
    if (!Array.isArray(copy)) {
      for (const k of ["api_key", "gateway_key", "authorization", "x-gateway-key", "secret", "token"]) {
        delete copy[k];
      }
    }
    return copy;
  }

  const OfflineStore = {
    async saveDraft(draft) {
      const now = Date.now();
      const existing = draft.id ? await this.getDraft(draft.id) : null;
      let conflict = false;
      let serverSnapshot = null;

      // Conflict detection: if server_version advanced after draft.base_version
      if (existing && draft.base_version && existing.updated_at > draft.base_version && existing.sync_state === "Completed") {
        conflict = true;
        serverSnapshot = { ...existing };
      }

      const record = {
        id: draft.id || `draft_${now}_${Math.random().toString(36).slice(2, 6)}`,
        title: draft.title || "Untitled Workflow Draft",
        objective: draft.objective || "",
        tasks: Array.isArray(draft.tasks) ? draft.tasks : [],
        language: draft.language || "en",
        sync_state: draft.sync_state || "Draft",
        updated_at: now,
        base_version: draft.base_version || now,
        conflict,
        server_snapshot: serverSnapshot,
      };
      await withStore(STORES.DRAFTS, "readwrite", (s) => s.put(record));
      return record;
    },

    async getDraft(id) {
      return withStore(STORES.DRAFTS, "readonly", (s) => s.get(id));
    },

    async listDrafts() {
      const items = await withStore(STORES.DRAFTS, "readonly", (s) => s.getAll());
      return (items || []).sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
    },

    async resolveConflict(id, resolution) {
      const draft = await this.getDraft(id);
      if (!draft) return null;
      if (resolution === "keep_server" && draft.server_snapshot) {
        const restored = { ...draft.server_snapshot, conflict: false, server_snapshot: null };
        await withStore(STORES.DRAFTS, "readwrite", (s) => s.put(restored));
        return restored;
      }
      const updated = { ...draft, conflict: false, server_snapshot: null, base_version: Date.now() };
      await withStore(STORES.DRAFTS, "readwrite", (s) => s.put(updated));
      return updated;
    },

    async enqueueRequest(endpoint, payload, requestType = "orchestration_execute", draftId = null) {
      const item = {
        idempotency_key: generateIdempotencyKey("off"),
        endpoint,
        request_type: requestType,
        payload: stripSensitiveFields(payload),
        draft_id: draftId,
        state: "Queued",
        attempts: 0,
        next_retry_at: Date.now(),
        created_at: Date.now(),
        error: null,
      };
      await withStore(STORES.QUEUE, "readwrite", (s) => s.put(item));
      if (draftId) {
        const d = await this.getDraft(draftId);
        if (d) {
          d.sync_state = "Queued";
          await withStore(STORES.DRAFTS, "readwrite", (s) => s.put(d));
        }
      }
      return item;
    },

    async listQueue() {
      const items = await withStore(STORES.QUEUE, "readonly", (s) => s.getAll());
      return (items || []).sort((a, b) => (a.created_at || 0) - (b.created_at || 0));
    },

    async cacheResult(cacheKey, data) {
      const record = {
        cache_key: cacheKey,
        data: stripSensitiveFields(data),
        cached_at: Date.now(),
      };
      await withStore(STORES.RESULTS, "readwrite", (s) => s.put(record));
    },

    async getCachedResult(cacheKey) {
      return withStore(STORES.RESULTS, "readonly", (s) => s.get(cacheKey));
    },

    async syncQueue(executorFn, forceRetry = false) {
      if (!navigator.onLine) return { synced: 0, failed: 0, skipped: 0 };
      const items = await this.listQueue();
      let synced = 0;
      let failed = 0;
      let skipped = 0;
      const now = Date.now();

      for (const item of items) {
        if (item.state === "Completed") continue;
        if (!forceRetry && item.state === "Failed" && item.attempts >= 5) {
          skipped++;
          continue;
        }
        if (!forceRetry && item.next_retry_at && item.next_retry_at > now) {
          skipped++;
          continue;
        }

        item.state = "Syncing";
        await withStore(STORES.QUEUE, "readwrite", (s) => s.put(item));
        try {
          const result = await executorFn(item);
          item.state = "Completed";
          item.error = null;
          await withStore(STORES.QUEUE, "readwrite", (s) => s.put(item));
          if (item.draft_id) {
            const d = await this.getDraft(item.draft_id);
            if (d) {
              d.sync_state = "Completed";
              d.updated_at = Date.now();
              await withStore(STORES.DRAFTS, "readwrite", (s) => s.put(d));
            }
          }
          if (result) {
            await this.cacheResult(item.idempotency_key, result);
          }
          synced++;
        } catch (err) {
          item.attempts = (item.attempts || 0) + 1;
          // Bounded exponential backoff: 1s, 2s, 4s, 8s, 16s, max 30s
          const backoffMs = Math.min(30000, 1000 * Math.pow(2, item.attempts - 1));
          item.next_retry_at = Date.now() + backoffMs;
          item.state = "Failed";
          item.error = err && err.message ? err.message : "Sync failed";
          await withStore(STORES.QUEUE, "readwrite", (s) => s.put(item));
          if (item.draft_id) {
            const d = await this.getDraft(item.draft_id);
            if (d) {
              d.sync_state = "Failed";
              await withStore(STORES.DRAFTS, "readwrite", (s) => s.put(d));
            }
          }
          failed++;
        }
      }
      return { synced, failed, skipped };
    },
  };

  global.SmartAIOffline = OfflineStore;
})(window);
