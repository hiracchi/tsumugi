(() => {
  "use strict";

  const params = new URLSearchParams(location.search);
  if (params.get("controls") === "0") return;

  const CHECK_INTERVAL_MS = 250;
  const STALL_THRESHOLD_MS = 500;
  const LAYOUT_HISTORY_LIMIT = 5;

  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const playButton = document.querySelector(".play-button");

  const panel = document.createElement("aside");
  panel.className = "diag";
  panel.setAttribute("aria-label", "状態の確認表示");

  const connLine = document.createElement("div");
  const layoutLine = document.createElement("div");
  const stallLine = document.createElement("div");
  const autoplayLine = document.createElement("div");
  panel.append(connLine, layoutLine, stallLine, autoplayLine);
  document.body.append(panel);

  let connectionText = "Discord の外";
  let currentLayout = null;
  let layoutChanges = 0;
  const layoutHistory = [];
  let autoplayBlockedCount = 0;

  let lastVideo = null;
  let lastClip = "";
  let lastTime = 0;
  let stallStart = null;
  let stallLastAt = 0;
  let stallCount = 0;
  let stallTotalMs = 0;
  let stallMaxMs = 0;

  function formatSeconds(ms) {
    return (ms / 1000).toFixed(1);
  }

  function render(now = performance.now()) {
    connLine.textContent = `接続: ${connectionText}`;

    const layoutNow = currentLayout ?? "-";
    const historyText = layoutHistory.length > 0 ? ` [${layoutHistory.join("→")}]` : "";
    layoutLine.textContent = `表示の形: ${layoutNow} (${layoutChanges}回${historyText})`;

    let count = stallCount;
    let totalMs = stallTotalMs;
    let maxMs = stallMaxMs;
    if (stallStart !== null) {
      const activeMs = now - stallStart;
      if (activeMs >= STALL_THRESHOLD_MS) {
        count += 1;
        totalMs += activeMs;
        if (activeMs > maxMs) maxMs = activeMs;
      }
    }
    stallLine.textContent =
      `映像の停止: ${count}回 / 合計 ${formatSeconds(totalMs)}秒 / 最長 ${formatSeconds(maxMs)}秒`;

    autoplayLine.textContent =
      autoplayBlockedCount === 0
        ? "自動再生の停止: なし"
        : `自動再生の停止: あり(${autoplayBlockedCount}回)`;
  }

  function visibleFrontVideo() {
    const videos = document.querySelectorAll(".stage video.visible");
    if (videos.length === 0) return null;
    if (videos.length === 1) return videos[0];

    let top = videos[0];
    let topZ = Number.parseInt(getComputedStyle(top).zIndex, 10) || 0;
    for (let i = 1; i < videos.length; i += 1) {
      const z = Number.parseInt(getComputedStyle(videos[i]).zIndex, 10) || 0;
      if (z >= topZ) {
        top = videos[i];
        topZ = z;
      }
    }
    return top;
  }

  function commitStall(endAt) {
    if (stallStart === null) return;
    const duration = endAt - stallStart;
    if (duration >= STALL_THRESHOLD_MS) {
      stallCount += 1;
      stallTotalMs += duration;
      if (duration > stallMaxMs) stallMaxMs = duration;
    }
    stallStart = null;
  }

  function resetBaseline(video, clipKey) {
    commitStall(stallLastAt);
    lastVideo = video;
    lastClip = clipKey;
    lastTime = video ? video.currentTime : 0;
  }

  function checkStall() {
    const now = performance.now();
    const video = visibleFrontVideo();
    if (!video) {
      resetBaseline(null, "");
      render(now);
      return;
    }

    const clipKey = `${video.dataset.clip ?? ""}:${video.currentSrc || video.src}`;
    const isStillState = document.body.dataset.state === "offline" || reducedMotion.matches;
    const isPlayButtonShown = playButton !== null && !playButton.hidden;

    if (
      document.hidden ||
      video !== lastVideo ||
      clipKey !== lastClip ||
      video.ended ||
      isStillState ||
      isPlayButtonShown
    ) {
      resetBaseline(video, clipKey);
      render(now);
      return;
    }

    const currentTime = video.currentTime;
    if (currentTime === lastTime) {
      if (stallStart === null) stallStart = now;
      stallLastAt = now;
    } else {
      commitStall(now);
      lastTime = currentTime;
    }

    render(now);
  }

  window.addEventListener("activity:connection", (event) => {
    connectionText = String(event.detail ?? "Discord の外");
    render();
  });

  window.addEventListener("activity:layout", (event) => {
    const next = String(event.detail ?? "");
    if (!next || next === currentLayout) return;
    currentLayout = next;
    layoutChanges += 1;
    layoutHistory.push(next);
    if (layoutHistory.length > LAYOUT_HISTORY_LIMIT) layoutHistory.shift();
    render();
  });

  window.addEventListener("activity:autoplay-blocked", () => {
    autoplayBlockedCount += 1;
    render();
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) resetBaseline(lastVideo, lastClip);
  });

  render();
  setInterval(checkStall, CHECK_INTERVAL_MS);
})();
