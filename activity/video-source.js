(() => {
  "use strict";

  // 映像の基準パス(あとで取得方法を差し替えるときはこのファイルだけを直す)
  const MEDIA_BASE = "media";
  const CLIPS = ["idle", "working", "speaking", "approval", "done", "troubled"];
  const DB_NAME = "tsumugi-activity";
  const STORE_NAME = "clips";
  const IDB_TIMEOUT_MS = 3000;

  const memoryClips = new Map();
  let activeDb = null;
  let storageAvailable = false;

  function openDatabase() {
    let idb;
    try {
      idb = window.indexedDB;
    } catch {
      return Promise.resolve(null);
    }
    if (!idb || typeof idb.open !== "function") {
      return Promise.resolve(null);
    }
    return new Promise((resolve) => {
      let settled = false;
      const done = (db) => {
        if (settled) {
          if (db) db.close();
          return;
        }
        settled = true;
        clearTimeout(timer);
        resolve(db);
      };
      const timer = setTimeout(() => done(null), IDB_TIMEOUT_MS);

      let request;
      try {
        request = idb.open(DB_NAME, 1);
      } catch {
        done(null);
        return;
      }

      request.onupgradeneeded = () => {
        const db = request.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME);
        }
      };
      request.onblocked = () => done(null);
      request.onerror = () => done(null);
      request.onsuccess = () => {
        const db = request.result;
        if (settled) {
          db.close();
          return;
        }
        db.onversionchange = () => {
          db.close();
          if (activeDb === db) activeDb = null;
        };
        done(db);
      };
    });
  }

  function loadStoredClips(db) {
    return new Promise((resolve) => {
      let settled = false;
      const done = (ok) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(ok);
      };
      const timer = setTimeout(() => done(false), IDB_TIMEOUT_MS);

      try {
        const tx = db.transaction(STORE_NAME, "readonly");
        const store = tx.objectStore(STORE_NAME);
        for (const clip of CLIPS) {
          const req = store.get(clip);
          req.onsuccess = () => {
            if (req.result instanceof Blob && !memoryClips.has(clip)) {
              memoryClips.set(clip, req.result);
            }
          };
        }
        tx.oncomplete = () => done(true);
        tx.onerror = () => done(false);
        tx.onabort = () => done(false);
      } catch {
        done(false);
      }
    });
  }

  const readyPromise = (async () => {
    try {
      if (window.ACTIVITY_CLIPS) return;
      const db = await openDatabase();
      if (!db) {
        storageAvailable = false;
        return;
      }
      const loaded = await loadStoredClips(db);
      if (!loaded) {
        try {
          db.close();
        } catch {}
        storageAvailable = false;
        return;
      }
      activeDb = db;
      storageAvailable = true;
    } catch {
      if (activeDb) {
        try {
          activeDb.close();
        } catch {}
        activeDb = null;
      }
      storageAvailable = false;
    }
  })();

  function getAvailableClips() {
    return CLIPS.filter((clip) => memoryClips.has(clip));
  }

  function writeClipsToDb(db, entries) {
    return new Promise((resolve) => {
      let settled = false;
      const done = (ok) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(ok);
      };
      const timer = setTimeout(() => done(false), IDB_TIMEOUT_MS);

      try {
        const tx = db.transaction(STORE_NAME, "readwrite");
        const store = tx.objectStore(STORE_NAME);
        for (const [clip, blob] of entries) {
          store.put(blob, clip);
        }
        tx.oncomplete = () => done(true);
        tx.onerror = () => done(false);
        tx.onabort = () => done(false);
      } catch {
        done(false);
      }
    });
  }

  function clearClipsFromDb(db) {
    return new Promise((resolve) => {
      let settled = false;
      const done = (ok) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(ok);
      };
      const timer = setTimeout(() => done(false), IDB_TIMEOUT_MS);

      try {
        const tx = db.transaction(STORE_NAME, "readwrite");
        const store = tx.objectStore(STORE_NAME);
        store.clear();
        tx.oncomplete = () => done(true);
        tx.onerror = () => done(false);
        tx.onabort = () => done(false);
      } catch {
        done(false);
      }
    });
  }

  window.videoSource = {
    getClipNames() {
      return [...CLIPS];
    },

    async getStatus() {
      await readyPromise;
      return {
        storageAvailable,
        availableClips: getAvailableClips(),
      };
    },

    async saveClips(entries) {
      await readyPromise;
      const validEntries = [];
      for (const [clip, blob] of entries) {
        if (CLIPS.includes(clip) && blob instanceof Blob) {
          memoryClips.set(clip, blob);
          validEntries.push([clip, blob]);
        }
      }
      if (validEntries.length === 0) {
        return { saved: storageAvailable, availableClips: getAvailableClips() };
      }
      if (!activeDb || !storageAvailable) {
        return { saved: false, availableClips: getAvailableClips() };
      }
      const saved = await writeClipsToDb(activeDb, validEntries);
      return { saved, availableClips: getAvailableClips() };
    },

    async clearClips() {
      await readyPromise;
      if (!activeDb) {
        memoryClips.clear();
        return { ok: true, availableClips: [] };
      }
      const cleared = await clearClipsFromDb(activeDb);
      if (!cleared) {
        return { ok: false, availableClips: getAvailableClips() };
      }
      memoryClips.clear();
      return { ok: true, availableClips: [] };
    },
  };

  /**
   * 状態に対応する映像の URL を返す。取得できない場合は null を返す。
   * 取得方法は未定のため、差し替えやすいようこの関数に集約する。
   */
  window.resolveClipUrl = async (clip) => {
    const embedded = window.ACTIVITY_CLIPS?.[clip];
    if (embedded) {
      const bytes = Uint8Array.from(atob(embedded), (c) => c.charCodeAt(0));
      return URL.createObjectURL(new Blob([bytes], { type: "video/mp4" }));
    }
    if (window.ACTIVITY_CLIPS) return null;

    await readyPromise;

    const chosen = memoryClips.get(clip) || memoryClips.get("idle");
    if (chosen) {
      return URL.createObjectURL(chosen);
    }

    const path = `${MEDIA_BASE}/jarvis-${clip}.mp4`;
    if (location.protocol === "file:") return path;

    try {
      const response = await fetch(path);
      const contentType = (response.headers.get("Content-Type") || "").trim().toLowerCase();
      if (!response.ok || !contentType.startsWith("video/")) {
        return null;
      }
      const blob = await response.blob();
      return URL.createObjectURL(blob);
    } catch {
      return null;
    }
  };
})();
