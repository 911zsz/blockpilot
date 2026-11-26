"use strict";
const form = document.querySelector("#access-form");
const result = document.querySelector("#result");
const button = form.querySelector("button");
const mode = document.documentElement.dataset.mode;
const password = document.querySelector("#password");
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  result.hidden = true;
  result.classList.remove("good");
  const value = password.value;
  const confirmation = document.querySelector("#confirmation");
  if (mode === "setup" && value !== confirmation.value) {
    result.textContent = "两次密码输入不一致";
    result.hidden = false;
    return;
  }
  button.disabled = true;
  try {
    const response = await fetch(form.action, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(mode === "mail" ? { code: value } : { password: value }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "请求未完成");
    form.reset();
    if (mode === "login") {
      location.replace("/");
      return;
    }
    result.textContent = mode === "mail" ? "授权码已验证并保存。新设备的首次登录会发邮件通知。"
      : "密码已保存。你可以用手机打开公网入口。";
    result.classList.add("good");
  } catch (error) {
    result.textContent = error.message;
  } finally {
    result.hidden = false;
    button.disabled = false;
  }
});
