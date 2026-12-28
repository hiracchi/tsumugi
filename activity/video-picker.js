(() => {
  "use strict";

  // 1 ファイル版では選択の UI を出さない
  if (window.ACTIVITY_CLIPS) return;

  const CLIPS = ["idle", "working", "speaking", "approval", "done", "troubled"];
  const CLIP_PATTERN = /^jarvis-(idle|working|speaking|approval|done|troubled)\.mp4$/i;
  const MAX_MP4_BYTES = 50 * 1024 * 1024;
  const MAX_ZIP_BYTES = 200 * 1024 * 1024;
  const MAX_EOCD_SEARCH = 22 + 65535;
  const EXTRA_LIST_LIMIT = 5;
  const AUTO_CLOSE_MS = 6000;
  const COMPACT_AUTO_CLOSE_MS = 8000;
  const PLAY_CHECK_TIMEOUT_MS = 5000;
  const COMPACT_MEDIA_QUERY = "(max-height: 300px), (max-width: 320px)";

  const stage = document.querySelector(".stage");
  const controls = document.querySelector(".controls");
  if (!stage) return;

  // 隠しファイル入力
  const fileInput = document.createElement("input");
  fileInput.type = "file";
  fileInput.multiple = true;
  fileInput.accept = ".mp4,.zip,video/mp4,application/zip";
  fileInput.hidden = true;
  document.body.append(fileInput);

  // 映像が無いときの案内オーバーレイ
  const overlay = document.createElement("div");
  overlay.className = "picker-overlay";
  overlay.hidden = true;

  const title = document.createElement("h2");
  title.className = "picker-title";
  title.textContent = "映像がありません";

  const overlayButton = document.createElement("button");
  overlayButton.type = "button";
  overlayButton.className = "picker-button";
  overlayButton.textContent = "動画を選ぶ";

  const desc1 = document.createElement("p");
  desc1.className = "picker-desc";
  desc1.textContent = "jarvis-*.mp4(6本)か jarvis-videos.zip を選んでください。";

  const desc2 = document.createElement("p");
  desc2.className = "picker-desc";
  desc2.textContent = "選んだ動画はこの画面の中だけで使い、外へは送りません。";

  const desc3 = document.createElement("p");
  desc3.className = "picker-desc";
  desc3.textContent = "選ぶ画面が開かないときは、ここにファイルをドラッグして落としてください。";

  const storageNote = document.createElement("p");
  storageNote.className = "picker-storage-note";
  storageNote.hidden = true;
  storageNote.textContent = "この環境では保存できないため、次回も選ぶ必要があります。";

  overlay.append(title, overlayButton, desc1, desc2, desc3, storageNote);
  stage.append(overlay);

  // 確認用ボタンの並びに「動画を選ぶ」「保存した動画を消す」を追加
  if (controls) {
    const controlsChoose = document.createElement("button");
    controlsChoose.type = "button";
    controlsChoose.className = "picker-controls-choose";
    controlsChoose.textContent = "動画を選ぶ";
    controlsChoose.addEventListener("click", () => fileInput.click());

    const controlsClear = document.createElement("button");
    controlsClear.type = "button";
    controlsClear.className = "picker-controls-clear";
    controlsClear.textContent = "保存した動画を消す";
    controlsClear.addEventListener("click", () => enqueue(() => processClear()));

    controls.append(controlsChoose, controlsClear);
  }

  // 結果を知らせる小さな通知
  const toast = document.createElement("aside");
  toast.className = "picker-toast";
  toast.setAttribute("role", "status");
  toast.hidden = true;

  const toastBody = document.createElement("div");
  toastBody.className = "picker-toast-body";

  const toastClose = document.createElement("button");
  toastClose.type = "button";
  toastClose.className = "picker-toast-close";
  toastClose.textContent = "閉じる";

  toast.append(toastBody, toastClose);
  document.body.append(toast);

  const compactMedia = window.matchMedia(COMPACT_MEDIA_QUERY);
  let toastTimer = null;
  let lastToastAutoClose = false;
  let taskQueue = Promise.resolve();

  function enqueue(task) {
    const next = taskQueue.then(task, task);
    taskQueue = next.catch(() => {});
    return next;
  }

  function isCompactToast() {
    const layout = document.body.dataset.layout;
    return compactMedia.matches || layout === "pip" || layout === "grid";
  }

  function syncToastTimer() {
    if (toast.hidden || lastToastAutoClose) return;
    if (isCompactToast()) {
      if (toastTimer === null) {
        toastTimer = setTimeout(hideToast, COMPACT_AUTO_CLOSE_MS);
      }
    } else if (toastTimer !== null) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
  }

  function hideToast() {
    clearTimeout(toastTimer);
    toastTimer = null;
    toast.hidden = true;
  }

  function showToast(lines, autoClose) {
    clearTimeout(toastTimer);
    toastTimer = null;
    lastToastAutoClose = Boolean(autoClose);
    toastBody.replaceChildren();
    for (const line of lines) {
      const p = document.createElement("p");
      p.textContent = line;
      toastBody.append(p);
    }
    toast.hidden = false;
    if (lastToastAutoClose) {
      toastTimer = setTimeout(hideToast, AUTO_CLOSE_MS);
    } else if (isCompactToast()) {
      toastTimer = setTimeout(hideToast, COMPACT_AUTO_CLOSE_MS);
    }
  }

  function formatNameList(names, limit = EXTRA_LIST_LIMIT) {
    if (names.length <= limit) return names.join("、");
    const head = names.slice(0, limit).join("、");
    return `${head} ほか${names.length - limit}件`;
  }

  function baseNameOf(path) {
    return String(path || "").split(/[\\/]/).pop() ?? "";
  }

  function parseClipName(fileName) {
    const base = baseNameOf(fileName);
    const match = base.match(CLIP_PATTERN);
    return { clip: match ? match[1].toLowerCase() : null, base };
  }

  function isZipFile(file) {
    const name = (file.name || "").toLowerCase();
    const type = (file.type || "").toLowerCase();
    return name.endsWith(".zip") || type === "application/zip" || type === "application/x-zip-compressed";
  }

  async function isMp4Header(blob) {
    if (!blob || blob.size < 8) return false;
    try {
      const buf = await blob.slice(0, 8).arrayBuffer();
      const b = new Uint8Array(buf);
      return b[4] === 0x66 && b[5] === 0x74 && b[6] === 0x79 && b[7] === 0x70;
    } catch {
      return false;
    }
  }

  function canPlayMp4(blob) {
    let url;
    try {
      url = URL.createObjectURL(blob);
    } catch {
      return Promise.resolve(false);
    }

    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.preload = "auto";

    return new Promise((resolve) => {
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        video.removeEventListener("loadeddata", onLoadedData);
        video.removeEventListener("loadedmetadata", onLoadedMetadata);
        video.removeEventListener("error", onError);
        video.removeAttribute("src");
        video.load();
        URL.revokeObjectURL(url);
        resolve(ok);
      };
      const onLoadedData = () => finish(true);
      const onLoadedMetadata = () => {
        if (video.videoWidth > 0) finish(true);
      };
      const onError = () => finish(false);
      const timer = setTimeout(() => finish(true), PLAY_CHECK_TIMEOUT_MS);

      video.addEventListener("loadeddata", onLoadedData);
      video.addEventListener("loadedmetadata", onLoadedMetadata);
      video.addEventListener("error", onError);
      video.src = url;
      video.load();
    });
  }

  function isIgnoredZipEntry(rawName) {
    if (!rawName || rawName.endsWith("/") || rawName.endsWith("\\")) return true;
    const parts = rawName.split(/[\\/]/);
    if (parts.some((p) => p === "__MACOSX")) return true;
    const base = parts[parts.length - 1] ?? "";
    return !base || base.startsWith("._");
  }

  function zipErrorText(zipName, reason) {
    return `${zipName}: ${reason}。展開してから mp4 を選んでください。`;
  }

  /**
   * Central Directory まで検証して対象エントリのメタデータを返す。
   */
  async function readZipDirectory(file) {
    if (file.size > MAX_ZIP_BYTES) {
      return { ok: false, reason: "zip が大きすぎます(200MB まで)" };
    }
    if (file.size < 22) {
      return { ok: false, reason: "zip が壊れています" };
    }

    const tailStart = Math.max(0, file.size - MAX_EOCD_SEARCH);
    let tailBytes;
    try {
      tailBytes = new Uint8Array(await file.slice(tailStart, file.size).arrayBuffer());
    } catch {
      return { ok: false, reason: "zip を読み込めません" };
    }

    const tailView = new DataView(tailBytes.buffer, tailBytes.byteOffset, tailBytes.byteLength);
    let eocdOffset = -1;
    for (let i = tailBytes.length - 22; i >= 0; i -= 1) {
      if (tailView.getUint32(i, true) === 0x06054b50) {
        const commentLen = tailView.getUint16(i + 20, true);
        if (i + 22 + commentLen === tailBytes.length) {
          eocdOffset = i;
          break;
        }
      }
    }
    if (eocdOffset < 0) {
      return { ok: false, reason: "zip が壊れています" };
    }

    // ZIP64 EOCD Locator の有無を確認
    if (eocdOffset >= 20 && tailView.getUint32(eocdOffset - 20, true) === 0x07064b50) {
      return { ok: false, reason: "ZIP64 形式の zip には対応していません" };
    }

    const diskNum = tailView.getUint16(eocdOffset + 4, true);
    const cdDisk = tailView.getUint16(eocdOffset + 6, true);
    const diskEntries = tailView.getUint16(eocdOffset + 8, true);
    const totalEntries = tailView.getUint16(eocdOffset + 10, true);
    const cdSize = tailView.getUint32(eocdOffset + 12, true);
    const cdOffset = tailView.getUint32(eocdOffset + 16, true);

    if (
      diskEntries === 0xffff ||
      totalEntries === 0xffff ||
      cdSize === 0xffffffff ||
      cdOffset === 0xffffffff
    ) {
      return { ok: false, reason: "ZIP64 形式の zip には対応していません" };
    }
    if (diskNum !== 0 || cdDisk !== 0 || diskEntries !== totalEntries) {
      return { ok: false, reason: "分割された zip には対応していません" };
    }

    const eocdFileOffset = tailStart + eocdOffset;
    if (cdOffset + cdSize > eocdFileOffset) {
      return { ok: false, reason: "zip が壊れています" };
    }

    let cdBytes;
    try {
      cdBytes = new Uint8Array(await file.slice(cdOffset, cdOffset + cdSize).arrayBuffer());
    } catch {
      return { ok: false, reason: "zip を読み込めません" };
    }

    const cdView = new DataView(cdBytes.buffer, cdBytes.byteOffset, cdBytes.byteLength);
    const decoder = new TextDecoder("utf-8", { fatal: false });
    const entries = [];
    let offset = 0;

    for (let i = 0; i < totalEntries; i += 1) {
      if (offset + 46 > cdBytes.length) {
        return { ok: false, reason: "zip が壊れています" };
      }
      if (cdView.getUint32(offset, true) !== 0x02014b50) {
        return { ok: false, reason: "zip が壊れています" };
      }

      const flags = cdView.getUint16(offset + 8, true);
      const method = cdView.getUint16(offset + 10, true);
      const compressedSize = cdView.getUint32(offset + 20, true);
      const uncompressedSize = cdView.getUint32(offset + 24, true);
      const nameLen = cdView.getUint16(offset + 28, true);
      const extraLen = cdView.getUint16(offset + 30, true);
      const commentLen = cdView.getUint16(offset + 32, true);
      const localHeaderOffset = cdView.getUint32(offset + 42, true);

      const nextOffset = offset + 46 + nameLen + extraLen + commentLen;
      if (nextOffset <= offset || nextOffset > cdBytes.length) {
        return { ok: false, reason: "zip が壊れています" };
      }

      if (
        compressedSize === 0xffffffff ||
        uncompressedSize === 0xffffffff ||
        localHeaderOffset === 0xffffffff
      ) {
        return { ok: false, reason: "ZIP64 形式の zip には対応していません" };
      }

      const nameBytes = cdBytes.subarray(offset + 46, offset + 46 + nameLen);
      const rawName = decoder.decode(nameBytes);

      entries.push({
        rawName,
        flags,
        method,
        compressedSize,
        localHeaderOffset,
      });

      offset = nextOffset;
    }

    return { ok: true, entries };
  }

  async function extractZipEntry(file, entry) {
    if (entry.localHeaderOffset + 30 > file.size) {
      return { ok: false, errorType: "corrupt" };
    }
    let lfhBytes;
    try {
      lfhBytes = new Uint8Array(
        await file.slice(entry.localHeaderOffset, entry.localHeaderOffset + 30).arrayBuffer(),
      );
    } catch {
      return { ok: false, errorType: "corrupt" };
    }

    const lfhView = new DataView(lfhBytes.buffer, lfhBytes.byteOffset, lfhBytes.byteLength);
    if (lfhView.getUint32(0, true) !== 0x04034b50) {
      return { ok: false, errorType: "corrupt" };
    }

    const lfhNameLen = lfhView.getUint16(26, true);
    const lfhExtraLen = lfhView.getUint16(28, true);
    const dataStart = entry.localHeaderOffset + 30 + lfhNameLen + lfhExtraLen;
    const dataEnd = dataStart + entry.compressedSize;
    if (dataStart > file.size || dataEnd > file.size) {
      return { ok: false, errorType: "corrupt" };
    }

    if (entry.method === 0) {
      if (entry.compressedSize > MAX_MP4_BYTES) {
        return { ok: false, errorType: "too_large" };
      }
      try {
        const buf = await file.slice(dataStart, dataEnd).arrayBuffer();
        return { ok: true, blob: new Blob([buf], { type: "video/mp4" }) };
      } catch {
        return { ok: false, errorType: "corrupt" };
      }
    }

    if (entry.method === 8) {
      if (typeof DecompressionStream !== "function") {
        return { ok: false, errorType: "no_decompression" };
      }
      let ds;
      try {
        ds = new DecompressionStream("deflate-raw");
      } catch {
        return { ok: false, errorType: "no_decompression" };
      }

      const compressedBlob = file.slice(dataStart, dataEnd);
      const reader = compressedBlob.stream().pipeThrough(ds).getReader();
      const chunks = [];
      let totalBytes = 0;

      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          totalBytes += value.byteLength;
          if (totalBytes > MAX_MP4_BYTES) {
            await reader.cancel().catch(() => {});
            return { ok: false, errorType: "too_large" };
          }
          chunks.push(value);
        }
      } catch {
        await reader.cancel().catch(() => {});
        return { ok: false, errorType: "corrupt" };
      }

      return { ok: true, blob: new Blob(chunks, { type: "video/mp4" }) };
    }

    return { ok: false, errorType: "unsupported_method" };
  }

  function addZipError(state, msg) {
    if (!state.zipErrors.includes(msg)) state.zipErrors.push(msg);
  }

  async function processZipFile(file, state) {
    const zipName = baseNameOf(file.name) || "zip";
    const dir = await readZipDirectory(file);
    if (!dir.ok) {
      addZipError(state, zipErrorText(zipName, dir.reason));
      return;
    }

    for (const entry of dir.entries) {
      if (isIgnoredZipEntry(entry.rawName)) continue;

      const { clip, base } = parseClipName(entry.rawName);
      if (!clip) {
        state.unused.push(base);
        continue;
      }

      if (entry.flags & 0x0001) {
        addZipError(state, zipErrorText(base, "暗号化された zip は読めません"));
        continue;
      }
      if (entry.method !== 0 && entry.method !== 8) {
        addZipError(state, zipErrorText(base, "対応していない圧縮形式です"));
        continue;
      }

      const extracted = await extractZipEntry(file, entry);
      if (!extracted.ok) {
        if (extracted.errorType === "too_large") {
          state.tooLarge.push(base);
        } else if (extracted.errorType === "no_decompression") {
          addZipError(state, zipErrorText(zipName, "このブラウザは zip を展開できません"));
        } else if (extracted.errorType === "unsupported_method") {
          addZipError(state, zipErrorText(base, "対応していない圧縮形式です"));
        } else {
          addZipError(state, zipErrorText(base, "zip が壊れているか読み込めません"));
        }
        continue;
      }

      if (!(await isMp4Header(extracted.blob))) {
        state.notVideo.push(base);
        continue;
      }
      if (!(await canPlayMp4(extracted.blob))) {
        state.unplayable.push(base);
        continue;
      }

      if (state.chosen.has(clip)) {
        state.duplicates.add(`jarvis-${clip}.mp4`);
      }
      state.chosen.set(clip, extracted.blob);
    }
  }

  async function processFiles(files) {
    const state = {
      chosen: new Map(),
      duplicates: new Set(),
      unused: [],
      notVideo: [],
      unplayable: [],
      tooLarge: [],
      zipErrors: [],
    };

    for (const file of files) {
      if (isZipFile(file)) {
        await processZipFile(file, state);
        continue;
      }

      const { clip, base } = parseClipName(file.name);
      if (!clip) {
        state.unused.push(base || file.name || "(名前なし)");
        continue;
      }
      if (file.size > MAX_MP4_BYTES) {
        state.tooLarge.push(base);
        continue;
      }
      if (!(await isMp4Header(file))) {
        state.notVideo.push(base);
        continue;
      }
      if (!(await canPlayMp4(file))) {
        state.unplayable.push(base);
        continue;
      }

      if (state.chosen.has(clip)) {
        state.duplicates.add(`jarvis-${clip}.mp4`);
      }
      state.chosen.set(clip, file);
    }

    const lines = [];
    if (state.chosen.size === 0) {
      // 使えるファイルが無かった場合は今の映像を変えない
      const status = await window.videoSource.getStatus();
      lines.push(`6本中 ${status.availableClips.length}本を使えます。`);
      if (state.unused.length > 0) {
        lines.push(`使わなかったファイル(名前が違います): ${formatNameList(state.unused)}`);
      }
      if (state.notVideo.length > 0) {
        lines.push(`動画ではありません: ${formatNameList(state.notVideo)}`);
      }
      if (state.unplayable.length > 0) {
        lines.push(
          `再生できません(壊れているか、H.264 に未対応です): ${formatNameList(state.unplayable)}`,
        );
      }
      if (state.tooLarge.length > 0) {
        lines.push(`大きすぎます(1本 50MB まで): ${formatNameList(state.tooLarge)}`);
      }
      for (const msg of state.zipErrors) {
        lines.push(msg);
      }
      if (lines.length === 1) {
        lines.push("使える動画が見つかりませんでした。");
      }
      showToast(lines, false);
      return;
    }

    const saveResult = await window.videoSource.saveClips(state.chosen);
    window.dispatchEvent(new CustomEvent("activity:videos-changed"));

    const available = saveResult.availableClips;
    const missing = CLIPS.filter((clip) => !available.includes(clip));
    lines.push(`6本中 ${available.length}本を使えます。`);

    if (missing.length > 0) {
      const missingNames = missing.map((clip) => `jarvis-${clip}.mp4`);
      if (missing.includes("idle")) {
        lines.push(`足りないもの: ${missingNames.join("、")}`);
        lines.push("jarvis-idle.mp4 がないため、一部の状態は映像が出ません");
      } else {
        lines.push(`足りないもの: ${missingNames.join("、")}(待機の映像で代えます)`);
      }
    }
    if (state.duplicates.size > 0) {
      lines.push(
        `同じ名前が複数あったため、後のものを使いました: ${formatNameList([...state.duplicates])}`,
      );
    }
    if (state.unused.length > 0) {
      lines.push(`使わなかったファイル(名前が違います): ${formatNameList(state.unused)}`);
    }
    if (state.notVideo.length > 0) {
      lines.push(`動画ではありません: ${formatNameList(state.notVideo)}`);
    }
    if (state.unplayable.length > 0) {
      lines.push(
        `再生できません(壊れているか、H.264 に未対応です): ${formatNameList(state.unplayable)}`,
      );
    }
    if (state.tooLarge.length > 0) {
      lines.push(`大きすぎます(1本 50MB まで): ${formatNameList(state.tooLarge)}`);
    }
    for (const msg of state.zipErrors) {
      lines.push(msg);
    }

    if (saveResult.saved) {
      lines.push("このブラウザに保存しました。次回は選び直さずに使えます。");
    } else {
      lines.push("保存できませんでした。次回も選ぶ必要があります。");
      storageNote.hidden = false;
    }

    const hasProblem =
      missing.length > 0 ||
      state.duplicates.size > 0 ||
      state.unused.length > 0 ||
      state.notVideo.length > 0 ||
      state.unplayable.length > 0 ||
      state.tooLarge.length > 0 ||
      state.zipErrors.length > 0 ||
      !saveResult.saved;

    showToast(lines, !hasProblem);
  }

  async function processClear() {
    const result = await window.videoSource.clearClips();
    if (result.ok) {
      window.dispatchEvent(new CustomEvent("activity:videos-changed"));
      showToast(["保存した動画を消しました。"], true);
    } else {
      showToast(["消せませんでした。"], false);
    }
  }

  function hasFilesTransfer(event) {
    const types = event.dataTransfer?.types;
    return Boolean(types && Array.from(types).includes("Files"));
  }

  overlayButton.addEventListener("click", () => fileInput.click());
  toastClose.addEventListener("click", hideToast);
  compactMedia.addEventListener?.("change", syncToastTimer);
  if (typeof MutationObserver === "function") {
    new MutationObserver(syncToastTimer).observe(document.body, {
      attributes: true,
      attributeFilter: ["data-layout"],
    });
  }

  fileInput.addEventListener("change", () => {
    const files = Array.from(fileInput.files ?? []);
    fileInput.value = "";
    if (files.length > 0) enqueue(() => processFiles(files));
  });

  document.addEventListener("dragover", (event) => {
    if (!hasFilesTransfer(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    overlay.classList.add("is-dragging");
  });

  document.addEventListener("dragleave", (event) => {
    if (event.relatedTarget === null) {
      overlay.classList.remove("is-dragging");
    }
  });

  document.addEventListener("drop", (event) => {
    overlay.classList.remove("is-dragging");
    const files = Array.from(event.dataTransfer?.files ?? []);
    if (!hasFilesTransfer(event) && files.length === 0) return;
    event.preventDefault();
    if (files.length > 0) enqueue(() => processFiles(files));
  });

  window.addEventListener("activity:media-status", (event) => {
    overlay.hidden = event.detail !== "missing";
  });

  window.videoSource.getStatus().then((status) => {
    if (!status.storageAvailable) {
      storageNote.hidden = false;
    }
  });
})();
