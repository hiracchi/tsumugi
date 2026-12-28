"use strict";

// 状態と、映像・表示の対応。ここだけを直せば見せ方が変わる。
// mode: loop = 繰り返し、once = 1 回流して待機へ、still = 静止画
const STATES = {
  idle: { button: "待機", label: "待機中", icon: "○", clip: "idle", mode: "loop", text: "ご用があれば、お申し付けください。" },
  listening: { button: "聞き取り", label: "聞き取り中", icon: "◉", clip: "idle", mode: "loop", text: "お話をうかがっています。" },
  thinking: { button: "考え中", label: "考え中", icon: "…", clip: "working", mode: "loop", text: "内容を整理しています。" },
  running: { button: "実行中", label: "作業中", icon: "▶", clip: "working", mode: "loop", text: "指示された作業を進めています。" },
  waiting: { button: "返事待ち", label: "返事待ち", icon: "?", clip: "idle", mode: "loop", text: "質問へのお返事をお待ちしています。" },
  approval: { button: "承認待ち", label: "承認待ち", icon: "!", clip: "approval", mode: "loop", text: "あなたの承認が必要です。内容をご確認ください。" },
  speaking: { button: "話す", label: "応答中", icon: "♪", clip: "speaking", mode: "loop", text: "お答えしています。" },
  done: { button: "完了", label: "完了", icon: "✓", clip: "done", mode: "once", text: "作業が終わりました。" },
  error: { button: "エラー", label: "問題が発生", icon: "✕", clip: "troubled", mode: "loop", text: "うまくいきませんでした。ログをご確認ください。" },
  offline: { button: "切断", label: "接続なし", icon: "⊘", clip: "idle", mode: "still", text: "状態を受け取れません。作業は続いている可能性があります。" },
};

const AUTO_INTERVAL_MS = 5500;
const LOAD_TIMEOUT_MS = 4000;
const PAINT_TIMEOUT_MS = 200;
const FADE_MS = 250;
const FADE_TIMEOUT_MS = 1000;

const params = new URLSearchParams(location.search);
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const playButton = document.querySelector(".play-button");
const mediaError = document.querySelector(".media-error");
const autoButton = document.querySelector(".auto-button");

let [front, back] = document.querySelectorAll(".stage video");
let current = "idle";
let request = 0; // 状態を指定した回数。同じ done を押し直したときに最初から流すために使う
let shownRequest = 0;
let switching = false;
let autoTimer = null;
let doneTimer = null;
let videosGeneration = 0;
let pendingVideoReset = false;
let abortCurrentLoad = null;

function notifyMediaStatus(status) {
  window.dispatchEvent(new CustomEvent("activity:media-status", { detail: status }));
}

function revokeBlobUrl(url) {
  if (typeof url === "string" && url.startsWith("blob:")) {
    URL.revokeObjectURL(url);
  }
}

function resetVideos() {
  const pendingPromises = Array.from(clipUrls.values());
  clipUrls.clear();
  const urlsToRevoke = [];

  for (const video of [front, back]) {
    const src = video.getAttribute("src") || video.src;
    if (src) urlsToRevoke.push(src);
    video.pause();
    for (const anim of video.getAnimations?.() ?? []) anim.cancel();
    video.removeAttribute("src");
    video.load();
    delete video.dataset.clip;
    video.classList.remove("visible");
  }

  for (const url of urlsToRevoke) revokeBlobUrl(url);
  for (const promise of pendingPromises) {
    promise.then(revokeBlobUrl, () => {});
  }

  clearTimeout(doneTimer);
  doneTimer = null;
  playButton.hidden = true;
  shownRequest = 0;
}

// 映像の URL 解決結果をクリップごとに Promise でキャッシュする(null と例外は残さない)
const clipUrls = new Map();

function clipUrl(clip) {
  if (clipUrls.has(clip)) return clipUrls.get(clip);

  const promise = Promise.resolve()
    .then(() => window.resolveClipUrl(clip))
    .then(
      (url) => {
        if (!url && clipUrls.get(clip) === promise) clipUrls.delete(clip);
        return url ?? null;
      },
      (error) => {
        if (clipUrls.get(clip) === promise) clipUrls.delete(clip);
        throw error;
      },
    );
  clipUrls.set(clip, promise);
  return promise;
}

function isStill() {
  return reducedMotion.matches || STATES[current].mode === "still";
}

async function play(video) {
  try {
    await video.play();
    if (video === front || video === back) playButton.hidden = true;
  } catch (error) {
    // AbortError は切り替えで中断されただけ。自動再生の禁止だけを知らせる
    if (error.name === "NotAllowedError") {
      const wasHidden = playButton.hidden;
      playButton.hidden = false;
      if (wasHidden) window.dispatchEvent(new CustomEvent("activity:autoplay-blocked"));
    }
  }
}

/** 裏の video に映像を読み込み、結果を "ok" / "missing" / "error" / "aborted" で返す。 */
async function load(video, clip, gen) {
  let url;
  try {
    url = await clipUrl(clip);
  } catch {
    return gen !== videosGeneration ? "aborted" : "error";
  }
  if (gen !== videosGeneration || clip !== STATES[current].clip) return "aborted";
  if (!url) return "missing";
  return new Promise((resolve) => {
    let settled = false;
    const finish = (status) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (abortCurrentLoad === onAbort) abortCurrentLoad = null;
      video.removeEventListener("canplay", onReady);
      video.removeEventListener("error", onError);
      resolve(status);
    };
    const onReady = () => finish("ok");
    const onError = () => finish("error");
    const onAbort = () => finish("aborted");
    abortCurrentLoad = onAbort;
    const timer = setTimeout(
      () => finish(video.readyState >= 2 ? "ok" : "error"),
      LOAD_TIMEOUT_MS,
    );
    video.addEventListener("canplay", onReady);
    video.addEventListener("error", onError);
    video.dataset.clip = clip;
    video.src = url;
    video.load();
  });
}

function nextPaint() {
  return new Promise((resolve) => {
    let settled = false;
    let raf1 = 0;
    let raf2 = 0;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      cancelAnimationFrame(raf1);
      cancelAnimationFrame(raf2);
      resolve();
    };
    const timer = setTimeout(finish, PAINT_TIMEOUT_MS);
    raf1 = requestAnimationFrame(() => {
      if (settled) return;
      raf2 = requestAnimationFrame(finish);
    });
  });
}

/** video を重ねて表示し、不透明になりきるまで待つ。 */
async function fadeIn(video) {
  video.classList.add("visible");
  if (reducedMotion.matches) return;
  // このアニメーション自体の完了を待つ。画面が隠れて進まないときは打ち切る
  const fade = video.animate([{ opacity: 0 }, { opacity: 1 }], { duration: FADE_MS });
  let timer;
  try {
    await Promise.race([
      fade.finished.catch(() => {}),
      new Promise((resolve) => {
        timer = setTimeout(resolve, FADE_TIMEOUT_MS);
      }),
    ]);
  } finally {
    clearTimeout(timer);
    fade.cancel();
  }
}

/** 静止画や映像が無いときは ended が来ないので、完了状態を時間で待機に戻す。 */
function scheduleDoneTimer() {
  const state = STATES[current];
  const hasActiveVideo =
    front.dataset.clip === state.clip && front.classList.contains("visible");
  if (state.mode === "once" && (reducedMotion.matches || !hasActiveVideo)) {
    if (doneTimer === null) {
      doneTimer = setTimeout(() => {
        doneTimer = null;
        setState("idle");
      }, 5000);
    }
  } else {
    clearTimeout(doneTimer);
    doneTimer = null;
  }
}

/** 表の映像の再生方法を、今の状態に合わせる。 */
function applyMode() {
  scheduleDoneTimer();
  const state = STATES[current];
  if (front.dataset.clip !== state.clip) return;

  front.loop = state.mode === "loop";
  if (state.mode === "once" && shownRequest !== request) front.currentTime = 0;
  shownRequest = request;

  if (isStill()) {
    front.pause();
    playButton.hidden = true;
  } else if (!(front.ended && state.mode === "once")) {
    play(front);
  }
}

/**
 * 表の映像を今の状態に合わせる。切り替えは常に 1 つずつ進め、
 * 途中で状態が変わったら、終わってから最新の状態へ進む。
 */
async function sync() {
  if (switching) return;
  switching = true;
  let needResync = false;
  try {
    while (front.dataset.clip !== STATES[current].clip) {
      const gen = videosGeneration;
      const clip = STATES[current].clip;
      const result = await load(back, clip, gen);
      if (gen !== videosGeneration) {
        needResync = true;
        break;
      }
      if (clip !== STATES[current].clip || result === "aborted") continue; // 読み込み中に状態が変わった
      if (result !== "ok") {
        if (result === "missing") {
          mediaError.hidden = true;
          notifyMediaStatus("missing");
        } else {
          // 前の映像を残したまま知らせる
          mediaError.textContent =
            "映像を再生できません(ファイルがないか、H.264 に未対応です)";
          mediaError.hidden = false;
          notifyMediaStatus("error");
        }
        applyMode();
        return;
      }
      mediaError.hidden = true;
      back.loop = STATES[current].mode === "loop";
      if (!isStill()) await play(back);
      if (gen !== videosGeneration) {
        needResync = true;
        break;
      }
      await nextPaint();
      if (gen !== videosGeneration) {
        needResync = true;
        break;
      }

      // 新しい映像を上に重ね、出きるまで古い映像を下に残す(黒画面を出さない)
      back.style.zIndex = "2";
      front.style.zIndex = "1";
      await fadeIn(back);
      if (gen !== videosGeneration) {
        needResync = true;
        break;
      }
      front.classList.remove("visible");
      front.pause();
      [front, back] = [back, front];
      shownRequest = request;
    }
    if (!needResync && !pendingVideoReset) {
      mediaError.hidden = true;
      notifyMediaStatus("ok");
      applyMode();
    }
  } finally {
    switching = false;
    if (pendingVideoReset) {
      pendingVideoReset = false;
      resetVideos();
      needResync = true;
    }
  }
  if (needResync) {
    sync();
  }
}

function setState(name) {
  if (!Object.hasOwn(STATES, name)) return;
  current = name;
  request += 1;
  clearTimeout(doneTimer);
  doneTimer = null;

  const state = STATES[name];
  document.body.dataset.state = name;
  document.querySelector(".status-icon").textContent = state.icon;
  document.querySelector(".status-label").textContent = state.label;
  document.querySelector(".status-description").textContent = state.text;
  document.querySelector(".status-note").hidden = !reducedMotion.matches;
  for (const button of document.querySelectorAll(".state-buttons button")) {
    button.setAttribute("aria-pressed", String(button.dataset.state === name));
  }
  sync();
}

function setAuto(on) {
  clearInterval(autoTimer);
  autoTimer = null;
  autoButton.setAttribute("aria-pressed", String(on));
  if (!on) return;
  const names = Object.keys(STATES);
  let index = names.indexOf(current);
  autoTimer = setInterval(() => {
    index = (index + 1) % names.length;
    setState(names[index]);
  }, AUTO_INTERVAL_MS);
}

for (const [name, state] of Object.entries(STATES)) {
  const button = document.createElement("button");
  button.type = "button";
  button.dataset.state = name;
  button.textContent = state.button;
  button.addEventListener("click", () => {
    setAuto(false);
    setState(name);
  });
  document.querySelector(".state-buttons").append(button);
}

for (const video of [front, back]) {
  video.muted = true;
  video.addEventListener("ended", () => {
    if (video === front && current === "done") setState("idle");
  });
}

autoButton.addEventListener("click", () => setAuto(autoTimer === null));
playButton.addEventListener("click", () => {
  playButton.hidden = true;
  play(front);
});
reducedMotion.addEventListener("change", () => setState(current));
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !switching) applyMode();
});
window.addEventListener("activity:videos-changed", () => {
  videosGeneration += 1;
  if (switching) {
    pendingVideoReset = true;
    abortCurrentLoad?.();
    return;
  }
  resetVideos();
  sync();
});

if (params.get("controls") === "0") document.querySelector(".controls").hidden = true;

const initial = params.get("state");
setState(Object.hasOwn(STATES, initial) ? initial : "idle");
