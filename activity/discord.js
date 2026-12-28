import { DiscordSDK } from "@discord/embedded-app-sdk";

const READY_TIMEOUT_MS = 5000;
const LAYOUT_MODES = {
  0: "focused",
  1: "pip",
  2: "grid",
};

function notifyConnection(status) {
  window.dispatchEvent(new CustomEvent("activity:connection", { detail: status }));
}

function notifyLayout(layout) {
  document.body.dataset.layout = layout;
  window.dispatchEvent(new CustomEvent("activity:layout", { detail: layout }));
}

async function connect() {
  const params = new URLSearchParams(location.search);
  const match = location.hostname.match(/^(\d+)\.discordsays\.com$/);
  const clientId = match?.[1];
  const frameId = params.get("frame_id");

  if (!clientId || !frameId || window.parent === window) {
    notifyConnection("Discord の外");
    return;
  }

  let sdk;
  try {
    // console を Discord へ転送しないよう無効化する
    sdk = new DiscordSDK(clientId, { disableConsoleLogOverride: true });
  } catch {
    notifyConnection("接続失敗");
    return;
  }

  notifyConnection("接続中");

  const readyTimer = setTimeout(() => {
    notifyConnection("応答なし");
  }, READY_TIMEOUT_MS);

  try {
    await sdk.ready();
  } catch {
    clearTimeout(readyTimer);
    notifyConnection("接続失敗");
    return;
  }

  clearTimeout(readyTimer);
  notifyConnection("接続済み");

  try {
    await sdk.subscribe("ACTIVITY_LAYOUT_MODE_UPDATE", (data) => {
      const layout = LAYOUT_MODES[data?.layout_mode] ?? "focused";
      notifyLayout(layout);
    });
  } catch {
    notifyConnection("接続済み(購読失敗)");
  }
}

connect();
