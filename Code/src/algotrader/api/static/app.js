// The two passkey prompts (E17-S01). Everything else on the page is htmx.
//
// WebAuthn speaks ArrayBuffers and the server speaks base64url, so most of this
// file is that conversion. Nothing is decided here: the server checks it all.
"use strict";

(() => {
  const token = document.querySelector('meta[name="csrf-token"]').content;
  const message = document.getElementById("message");
  // Never "nothing was changed": the work may be done and only the answer lost.
  const NO_ANSWER = "The dashboard did not answer. Reload the page before trying again.";

  const say = (text) => {
    if (message) message.textContent = text;
  };

  const toBytes = (text) => {
    const plain = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(plain, (c) => c.charCodeAt(0));
  };

  const toText = (buffer) => {
    const plain = String.fromCharCode(...new Uint8Array(buffer));
    return btoa(plain).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };

  const post = (path, body) =>
    fetch(path, {
      method: "POST",
      credentials: "same-origin",
      redirect: "error",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(htmx.config.timeout), // set in base.html, for both
    });

  // The server's own sentence when it refuses; it never says more than it should.
  const answered = async (response) => {
    if (response.ok) return true;
    say(await response.text());
    return false;
  };

  const whyNoPrompt = (error) =>
    error.name === "NotAllowedError"
      ? "The passkey prompt was cancelled or timed out."
      : `This browser could not use a passkey (${error.name}).`;

  const signIn = async () => {
    say("");
    const asked = await post("/login/passkey/options", {});
    if (!(await answered(asked))) return;
    const options = await asked.json();
    options.challenge = toBytes(options.challenge);
    let credential;
    try {
      credential = await navigator.credentials.get({ publicKey: options });
    } catch (error) {
      say(whyNoPrompt(error));
      return;
    }
    const { response } = credential;
    const done = await post("/login/passkey", {
      id: credential.id,
      rawId: toText(credential.rawId),
      type: credential.type,
      response: {
        clientDataJSON: toText(response.clientDataJSON),
        authenticatorData: toText(response.authenticatorData),
        signature: toText(response.signature),
        userHandle: response.userHandle ? toText(response.userHandle) : null,
      },
    });
    if (await answered(done)) window.location.assign("/");
  };

  const enrol = async (event) => {
    event.preventDefault();
    say("");
    const label = document.getElementById("label").value.trim();
    const code = document.getElementById("enrolment-code").value;
    const asked = await post("/passkeys/options", { label, code });
    if (!(await answered(asked))) return;
    const options = await asked.json();
    options.challenge = toBytes(options.challenge);
    options.user.id = toBytes(options.user.id);
    options.excludeCredentials = options.excludeCredentials.map((c) => ({
      ...c,
      id: toBytes(c.id),
    }));
    let credential;
    try {
      credential = await navigator.credentials.create({ publicKey: options });
    } catch (error) {
      say(whyNoPrompt(error));
      return;
    }
    const done = await post("/passkeys", {
      label,
      code,
      credential: {
        id: credential.id,
        rawId: toText(credential.rawId),
        type: credential.type,
        response: {
          clientDataJSON: toText(credential.response.clientDataJSON),
          attestationObject: toText(credential.response.attestationObject),
        },
      },
    });
    if (await answered(done)) window.location.reload();
  };

  const guarded = (action) => (event) => action(event).catch(() => say(NO_ANSWER));

  // htmx says nothing when no answer comes. It is said where the answer would have
  // gone, so that what stands there is not taken for current.
  for (const lost of ["htmx:sendError", "htmx:timeout"]) {
    document.addEventListener(lost, (event) => {
      event.detail.target.textContent = NO_ANSWER;
    });
  }

  document.getElementById("passkey-login")?.addEventListener("click", guarded(signIn));
  document.getElementById("enrol")?.addEventListener("submit", guarded(enrol));
})();
