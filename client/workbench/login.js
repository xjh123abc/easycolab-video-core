const dialog = document.querySelector("#account-dialog");
const trigger = document.querySelector("#open-account");
const closeButton = document.querySelector("#account-close");
const status = document.querySelector("#account-status");
const error = document.querySelector("#account-error");
const code = document.querySelector("#auth-code");
const link = document.querySelector("#auth-link");
const startButton = document.querySelector("#auth-start");
const restartButton = document.querySelector("#auth-restart");
const submitButton = document.querySelector("#auth-submit");
const doneButton = document.querySelector("#account-done");

let account = { state: "unknown" };
let authorization = null;
let busy = false;
let accountRequest = null;
let accountVersion = 0;

function showMessage(element, message = "") {
  element.textContent = message;
  element.hidden = !message;
}

function setAccount(state, name) {
  const masked = typeof name === "string" && name.includes("*") ? name : undefined;
  const changed = account.state !== state || account.account !== masked;
  account = { state, account: masked };
  if (changed) document.dispatchEvent(new CustomEvent("easycolab:account-changed", { detail: { ...account } }));
}

function render() {
  const signedIn = account.state === "signed-in";
  trigger.dataset.state = account.state;
  trigger.setAttribute("aria-label", signedIn ? "Google Colab 账号，已登录" : "登录 Google Colab");
  document.querySelector("#account-trigger-label").textContent = signedIn ? "Google 账号" : "Google 登录";
  document.querySelector("#account-title").textContent = signedIn ? "Google Colab 账号" : "登录 Google Colab";
  document.querySelector("#account-description").textContent = signedIn
    ? "可以直接在工作台申请云卡和启动云端 ComfyUI。"
    : "登录后就能在工作台申请云卡、启动云端 ComfyUI。";
  document.querySelector("#account-sign-in").hidden = signedIn || !!authorization;
  document.querySelector("#account-authorization").hidden = signedIn || !authorization;
  document.querySelector("#account-signed-in").hidden = !signedIn;
  showMessage(document.querySelector("#account-display"), account.account);
  if (authorization) link.href = authorization.href;
  else link.removeAttribute("href");
  for (const control of [startButton, restartButton, submitButton, code]) control.disabled = busy;
}

function focusAccount(preferred) {
  if (!dialog.open) return;
  if (busy) closeButton.focus();
  else if (account.state === "signed-in") doneButton.focus();
  else (preferred || (authorization ? code : startButton)).focus();
}

async function postAuth(action, fields = {}) {
  let response;
  let data;
  try {
    response = await fetch("/_studio/api/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, ...fields }),
      cache: "no-store",
    });
    data = await response.json();
  } catch {
    throw new Error("暂时连不到工作台后台，请重试。");
  }
  if (!response.ok || !data?.ok) {
    const message = typeof data?.message === "string" ? data.message : "Google 授权没有完成，请重试。";
    throw Object.assign(new Error(message), { errorCode: data?.errorCode });
  }
  return data;
}

function refreshAccount() {
  if (accountRequest) return accountRequest;
  const version = accountVersion;
  accountRequest = (async () => {
    try {
      const response = await fetch("/_studio/api/account", { cache: "no-store" });
      const data = await response.json();
      if (!response.ok || !data?.ok) throw new Error();
      if (version !== accountVersion) return;
      const reportedState = ["unknown", "signed-in", "signed-out"].includes(data.state) ? data.state : null;
      const state = reportedState || (data.loggedIn === true ? "signed-in" : data.loggedIn === false ? "signed-out" : "unknown");
      setAccount(state, data.account);
    } catch {
      if (version === accountVersion) setAccount("unknown");
    } finally {
      accountRequest = null;
      render();
    }
  })();
  return accountRequest;
}

function openAccount() {
  if (dialog.open) return;
  showMessage(error);
  if (!busy) showMessage(status);
  render();
  dialog.showModal();
  focusAccount();
  void refreshAccount();
}

function officialUrl(value) {
  try {
    const url = new URL(value);
    if (url.origin === "https://accounts.google.com" && !url.username && !url.password) return url;
  } catch {
    // Invalid URLs use the same local error as any unexpected authorization domain.
  }
  throw new Error("无法打开 Google 授权页，请重新授权。");
}

function startPopup() {
  try {
    const popup = window.open("about:blank", "_blank");
    if (popup) popup.opener = null;
    return popup;
  } catch {
    return null;
  }
}

function showPopup(popup, url) {
  if (!popup || popup.closed) return false;
  try {
    popup.location.replace(url.href);
    return true;
  } catch {
    popup.close();
    return false;
  }
}

function cancelAuthorization() {
  if (!authorization) return;
  authorization = null;
  render();
  void postAuth("auth-cancel").catch(() => {});
}

async function startAuthorization() {
  if (busy) return;
  const popup = startPopup();
  busy = true;
  authorization = null;
  code.value = "";
  showMessage(error);
  showMessage(status, "正在准备 Google 授权页…");
  render();
  let opened = false;
  try {
    const result = await postAuth("auth-start");
    if (result.loggedIn === true) {
      if (popup) popup.close();
      accountVersion += 1;
      setAccount("signed-in", result.account);
      showMessage(status);
      return;
    }
    authorization = officialUrl(result.url);
    if (!dialog.open) {
      if (popup) popup.close();
      cancelAuthorization();
      return;
    }
    opened = showPopup(popup, authorization);
    document.querySelector("#auth-link-label").textContent = opened ? "再次打开 Google 授权页" : "打开 Google 授权页";
    showMessage(status, opened ? "Google 授权页已在浏览器打开。" : "点击下方链接打开 Google 授权页。");
  } catch (failure) {
    if (popup) popup.close();
    showMessage(status);
    showMessage(error, failure.message);
  } finally {
    busy = false;
    render();
    focusAccount(authorization && !opened ? link : null);
  }
}

async function completeAuthorization(event) {
  event.preventDefault();
  if (busy || !authorization) return;
  const value = code.value.trim();
  code.value = "";
  showMessage(error);
  if (!value) {
    showMessage(error, "请先粘贴 Google 页面显示的授权码。");
    code.focus();
    return;
  }
  busy = true;
  showMessage(status, "正在确认 Google Colab 登录…");
  render();
  try {
    const result = await postAuth("auth-complete", { code: value });
    authorization = null;
    accountVersion += 1;
    setAccount("signed-in", result.account);
    showMessage(status);
  } catch (failure) {
    if (failure.errorCode === "auth-expired") authorization = null;
    showMessage(status);
    showMessage(error, failure.message);
  } finally {
    busy = false;
    if (!dialog.open) cancelAuthorization();
    render();
    focusAccount();
  }
}

trigger.addEventListener("click", openAccount);
document.addEventListener("easycolab:request-login", openAccount);
closeButton.addEventListener("click", () => dialog.close());
doneButton.addEventListener("click", () => dialog.close());
startButton.addEventListener("click", startAuthorization);
restartButton.addEventListener("click", startAuthorization);
document.querySelector("#auth-code-form").addEventListener("submit", completeAuthorization);
dialog.addEventListener("close", () => {
  code.value = "";
  if (!busy) cancelAuthorization();
});
void refreshAccount();
if (new URLSearchParams(window.location.search).get("login") === "1") openAccount();
