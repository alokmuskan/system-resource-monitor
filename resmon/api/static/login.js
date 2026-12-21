/* Owner login page. Plain ES2020; posts JSON so cross-site forms cannot submit it. */
(() => {
  "use strict";

  const form = document.getElementById("login-form");
  const errorBox = document.getElementById("login-error");
  const input = document.getElementById("login-password");
  const submit = document.getElementById("login-submit");

  function nextPath() {
    const raw = new URLSearchParams(location.search).get("next") || "/dashboard";
    // Only allow same-site absolute paths; never protocol-relative or full URLs.
    return raw.startsWith("/") && !raw.startsWith("//") ? raw : "/dashboard";
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.hidden = true;
    const password = input.value;
    if (!password) { showError("Enter the owner password."); input.focus(); return; }
    submit.disabled = true;
    submit.textContent = "Signing in…";
    try {
      const res = await fetch("/api/v1/auth/login", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        if (res.status === 429) {
          const wait = body && body.error && body.error.details && body.error.details.retry_after_s;
          showError(wait ? `Too many attempts. Try again in ${wait} s.` : "Too many attempts. Try again soon.");
        } else if (res.status === 401) {
          showError("That password is not correct.");
        } else if (res.status === 400 && body && body.error && body.error.code === "auth_disabled") {
          showError("Login is not enabled on this server.");
        } else {
          showError("Could not sign in. Check that the server is reachable.");
        }
        input.select();
        return;
      }
      location.assign(nextPath());
    } catch (_) {
      showError("Could not reach the server. Try again.");
    } finally {
      submit.disabled = false;
      submit.textContent = "Sign in";
    }
  });
})();
